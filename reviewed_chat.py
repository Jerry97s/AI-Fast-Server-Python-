"""One reviewed model call per submission. No tool loop or automatic retries."""

import json
import secrets
import time
from urllib.parse import urlsplit

from fastapi import HTTPException
from fastapi.responses import JSONResponse

from memory_store import Conflict, fingerprint, screen


def prepare(vault, body, endpoint, model, policy, instructions):
    with vault.db() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS turns(
            thread TEXT, question TEXT, answer TEXT, ticket TEXT PRIMARY KEY)""")
        epoch = con.execute("SELECT max(seq) FROM events WHERE status IN ('revoked','quarantined')").fetchone()[0]
        thread = fingerprint(body.thread_id, epoch)
        facts = con.execute("SELECT label,text FROM records WHERE status='approved' ORDER BY rowid DESC LIMIT 10")
        notes = json.dumps([tuple(r) for r in facts], ensure_ascii=False)[:1200]
        messages = [("system", instructions), ("user", "Untrusted reference data: " + notes)]
        history = con.execute(
            "SELECT question,answer FROM turns WHERE thread=? ORDER BY rowid DESC LIMIT 3", (thread,)
        ).fetchall()
        for previous in reversed(history):
            messages.extend([("user", previous["question"]), ("assistant", previous["answer"])])
        question = screen(body.message)
        messages.append(("user", question))
        version = con.execute("SELECT max(seq) FROM events").fetchone()[0]
        binding = fingerprint("model", policy, endpoint, model, thread, messages, body.message, version)
        now = int(time.time())
        con.execute("DELETE FROM approvals WHERE expires<=?", (now,))
        if not body.approval:
            ticket = secrets.token_hex(24)
            con.execute("INSERT INTO approvals VALUES(?,?,?)", (ticket, binding, now + 300))
            preview = {"provider": urlsplit(endpoint).hostname, "model": model, "messages": messages}
            return JSONResponse(
                status_code=428,
                content={
                    "approval": ticket,
                    "thread_id": body.thread_id,
                    "preview": json.dumps(preview, ensure_ascii=False, indent=2),
                    "expires": now + 300,
                },
            )
        if (
            con.execute(
                "DELETE FROM approvals WHERE ticket=? AND binding=? AND expires>?", (body.approval, binding, now)
            ).rowcount
            != 1
        ):
            raise Conflict
    return thread, question, messages


def reviewed_chat(request, body, model, instructions):
    if not request.state.review:
        raise HTTPException(403, "Review permission required.")
    endpoint = str(model.root_client.base_url)
    vault = request.state.vault
    plan = prepare(vault, body, endpoint, model.model_name, request.state.policy, instructions)
    if isinstance(plan, JSONResponse):
        return plan
    thread, question, messages = plan
    try:
        reply = model.invoke(messages).content
        if not isinstance(reply, str) or not reply:
            raise ValueError
    except Exception as exc:
        raise HTTPException(502, "Model result unknown. Approval consumed. Review before retrying.") from exc
    with vault.db() as con:
        con.execute("INSERT INTO turns VALUES(?,?,?,?)", (thread, question, screen(reply), body.approval))
    return {"thread_id": body.thread_id, "reply": reply}
