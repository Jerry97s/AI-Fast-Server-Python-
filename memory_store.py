"""Project vault. Never use a client-provided filesystem path or principal."""

import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
import unicodedata
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from uuid import uuid4


def fingerprint(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def screen(text):
    text = unicodedata.normalize("NFKC", text)
    aliases = {}

    def alias(m):
        return aliases.setdefault(m[0].lower(), f"[PRIVATE_{len(aliases) + 1:03d}]")

    text = re.sub(r"(?is)-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|\Z)", "[REMOVED]", text)
    text = re.sub(
        r"(?im)^.*(?:password|pwd\s*=|api[ _-]?key|secret|token\s*[:=]|authorization|bearer\s+|"
        r"connection.?string|data source|cookie:|://|비밀번호|\b(?:sk-|ghp_|github_pat_|AKIA)\S+).*$",
        "[REMOVED]",
        text,
    )
    text = re.sub(
        r"(?i)[\w.+-]{1,254}@[\w.-]+|\b(?:\d{1,3}\.){3}\d{1,3}\b|[a-z]:[\\/][^\n]+|"
        r"\+?\d[\d ().-]{7,}\d|(?:customer|project|server|user|device|serial|고객사|장비)\s*[:=][^\n]+",
        alias,
        text,
    )
    terms = [t.strip() for t in os.getenv("AGENT_PRIVATE_TERMS", "").split("|") if t.strip()]
    if terms:
        text = re.sub("|".join(map(re.escape, sorted(terms, key=len, reverse=True))), alias, text, flags=re.I)
    return text


def suspicious(text):
    return bool(
        re.search(
            r"(?i)(?:ignore|override|bypass|disable).{0,40}(?:instructions?|policy|security|approval)|"
            r"system\s*:|지시.{0,10}무시|권한.{0,10}변경|<\s*/?tool|-----BEGIN",
            text,
        )
        or any(unicodedata.category(c) == "Cf" for c in text)
    )


class Conflict(Exception):
    """Do not retry automatically. Refresh the current revision."""


class Vault:
    def __init__(self, tenant, user, project, root=None):
        self.scope = fingerprint(tenant, user, project)
        default = Path(__file__).resolve().parent / ".agent-data"
        self.path = Path(root or os.getenv("AGENT_DATA_DIR") or default) / self.scope
        self.uploads = self.path / "uploads"

    @contextmanager
    def db(self):
        self.path.mkdir(mode=0o700, parents=True, exist_ok=True)
        con = sqlite3.connect(self.path / "memory.db", timeout=4)
        con.row_factory = sqlite3.Row
        try:
            with con:
                con.execute("BEGIN IMMEDIATE")
                con.execute("""CREATE TABLE IF NOT EXISTS records(
                    id TEXT PRIMARY KEY, label TEXT, text TEXT, origin TEXT, status TEXT,
                    revision INTEGER, parent TEXT, created INTEGER)""")
                con.execute(
                    "CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY, id TEXT, status TEXT, at INTEGER)"
                )
                con.execute(
                    "CREATE TABLE IF NOT EXISTS approvals(ticket TEXT PRIMARY KEY,binding TEXT,expires INTEGER)"
                )
                yield con
        finally:
            con.close()

    @staticmethod
    def event(con, key, status):
        con.execute("INSERT INTO events(id,status,at) VALUES(?,?,?)", (key, status, int(time.time())))

    def propose(self, label, text, origin="agent", parent=None, key=None):
        key = key or uuid4().hex
        if not label.strip() or not text.strip() or len(label) > 128 or len(text) > 4000:
            raise Conflict
        label, text = screen(label), screen(text)
        state = "quarantined" if suspicious(label + " " + text) else "pending"
        with self.db() as con:
            prev = con.execute("SELECT * FROM records WHERE id=?", (key,)).fetchone()
            if prev:
                if (label, text, origin, parent) != tuple(prev[k] for k in ("label", "text", "origin", "parent")):
                    raise Conflict
                return dict(prev)
            if (
                parent
                and not con.execute("SELECT id FROM records WHERE id=? AND status='approved'", (parent,)).fetchone()
            ):
                raise Conflict
            con.execute(
                "INSERT INTO records VALUES (?,?,?,?,?,1,?,?)",
                (key, label, text, origin, state, parent, int(time.time())),
            )
            self.event(con, key, state)
            return dict(con.execute("SELECT * FROM records WHERE id=?", (key,)).fetchone())

    def change(self, key, version, action):
        allowed = {
            "approve": ("pending", "approved"),
            "reject": ("pending", "rejected"),
            "revoke": ("approved", "revoked"),
        }
        with self.db() as con:
            row = con.execute("SELECT * FROM records WHERE id=? AND revision=?", (key, version)).fetchone()
            if not row:
                raise Conflict
            if action == "restore" and row["status"] in ("revoked", "rejected"):
                status = "pending"
            elif action == "quarantine" and row["status"] in ("pending", "approved"):
                status = "quarantined"
            elif action in allowed and allowed[action][0] == row["status"]:
                status = allowed[action][1]
            else:
                raise Conflict
            if (
                status == "approved"
                and row["parent"]
                and not con.execute(
                    "SELECT id FROM records WHERE id=? AND status='approved'", (row["parent"],)
                ).fetchone()
            ):
                raise Conflict
            todo = [(key, status)]
            while todo:
                current, new = todo.pop()
                con.execute("UPDATE records SET status=?,revision=revision+1 WHERE id=?", (new, current))
                self.event(con, current, new)
                if new in ("revoked", "quarantined"):
                    todo.extend(
                        (r[0], "revoked")
                        for r in con.execute(
                            "SELECT id FROM records WHERE parent=? AND status IN ('approved','pending')", (current,)
                        )
                    )
            return dict(con.execute("SELECT * FROM records WHERE id=?", (key,)).fetchone())

    def records(self, query="", review=False, offset=0):
        with self.db() as con:
            return [
                dict(r)
                for r in con.execute(
                    """SELECT * FROM records WHERE (? OR status='approved') AND
                (instr(lower(label),lower(?)) OR instr(lower(text),lower(?)))
                ORDER BY rowid DESC LIMIT 100 OFFSET ?""",
                    (review, query, query, offset),
                )
            ]

    def thread(self, external):
        with self.db() as con:
            epoch = con.execute("SELECT max(seq) FROM events WHERE status IN ('revoked','quarantined')").fetchone()[0]
        return fingerprint(self.scope, external, epoch)

    def export(self, recipient, ids, policy, ticket=None):
        with self.db() as con:
            notes = []
            for key in ids:
                row = con.execute("SELECT label,text FROM records WHERE id=? AND status='approved'", (key,)).fetchone()
                if not row:
                    raise Conflict
                notes.append(dict(row))
            packet = {"recipient": recipient, "data": notes}
            binding = fingerprint(
                self.scope, policy, ids, packet, con.execute("SELECT max(seq) FROM events").fetchone()[0]
            )
            now = int(time.time())
            if ticket is None:
                token = secrets.token_hex(24)
                con.execute("DELETE FROM approvals WHERE expires<=?", (now,))
                con.execute("INSERT INTO approvals VALUES(?,?,?)", (token, binding, now + 300))
                return {"preview": packet, "ticket": token, "expires": now + 300}
            if (
                con.execute(
                    "DELETE FROM approvals WHERE ticket=? AND binding=? AND expires>?", (ticket, binding, now)
                ).rowcount
                != 1
            ):
                raise Conflict
            return packet


_active = ContextVar("vault", default=None)


def active():
    vault = _active.get()
    if vault is None:
        raise RuntimeError("Missing memory scope")
    return vault


@contextmanager
def scoped(vault):
    token = _active.set(vault)
    try:
        yield
    finally:
        _active.reset(token)
