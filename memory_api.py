import json
import os
import secrets
import uuid
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from memory_store import Conflict, Vault, fingerprint

router = APIRouter(prefix="/v1/memory")


def identity(request, legacy):
    """Protected deployments map each credential to one scope in an operator-owned file."""
    path = os.getenv("AGENT_ACCESS_FILE")
    auth = request.headers.get("authorization", "")
    if path is not None:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
            if not isinstance(data, list) or not data:
                raise ValueError
            match = None
            seen = set()
            for entry in data:
                token = entry["token"]
                fields = [entry[k] for k in ("tenant", "user", "project")]
                if (
                    not all(isinstance(v, str) and v.strip() for v in fields + [token])
                    or len(token) < 32
                    or token in seen
                ):
                    raise ValueError
                seen.add(token)
                if secrets.compare_digest(auth.encode(), ("Bearer " + token).encode()):
                    match = (
                        Vault(*fields),
                        entry.get("review") is True,
                        fingerprint(data, os.getenv("AGENT_PRIVATE_TERMS")),
                    )
            if match:
                return match
        except OSError, ValueError, TypeError, KeyError:
            raise HTTPException(503, "Access configuration unavailable.") from None
        raise HTTPException(401, "Authentication required.")
    if legacy:
        if not secrets.compare_digest(auth.encode(), ("Bearer " + legacy).encode()):
            raise HTTPException(401, "Authentication required.")
    elif not request.client or request.client.host not in ("127.0.0.1", "::1", "testclient"):
        raise HTTPException(403, "Configure access before remote use.")
    return Vault("local", "owner", "default"), True, fingerprint(legacy, os.getenv("AGENT_PRIVATE_TERMS"))


def reviewer(request):
    if not request.state.review:
        raise HTTPException(403, "Review permission required.")
    return request.state.vault


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Note(Input):
    label: str = Field(min_length=1, max_length=128)
    text: str = Field(min_length=1, max_length=4000)
    origin: Literal["user", "file", "web", "agent"] = "user"
    parent: uuid.UUID | None = None
    request_id: uuid.UUID = Field(default_factory=uuid.uuid4)


class Decision(Input):
    action: Literal["approve", "reject", "revoke", "quarantine", "restore"]
    revision: int = Field(ge=1)


class Transfer(Input):
    recipient: Literal["Codex", "Cursor", "Claude", "Other"]
    ids: list[uuid.UUID] = Field(min_length=1, max_length=50)
    ticket: str | None = Field(None, min_length=48, max_length=48)


@router.post("")
def add(body: Note, request: Request):
    origin = body.origin if request.state.review else "agent"
    return request.state.vault.propose(
        body.label, body.text, origin, body.parent.hex if body.parent else None, body.request_id.hex
    )


@router.get("")
def listing(request: Request, q: str = "", review: bool = False, offset: int = 0):
    vault = reviewer(request) if review else request.state.vault
    return {"items": vault.records(q, review, max(0, offset))}


@router.post("/export")
def export(body: Transfer, request: Request):
    return reviewer(request).export(body.recipient, [k.hex for k in body.ids], request.state.policy, body.ticket)


@router.post("/{key}")
def decide(key: uuid.UUID, body: Decision, request: Request):
    return reviewer(request).change(key.hex, body.revision, body.action)


@router.get("/{key}/history")
def history(key: uuid.UUID, request: Request):
    with reviewer(request).db() as con:
        return {"events": [dict(r) for r in con.execute("SELECT * FROM events WHERE id=? ORDER BY seq", (key.hex,))]}


async def memory_failure(request, exc):
    conflict = isinstance(exc, Conflict)
    return JSONResponse(
        status_code=409 if conflict else 503,
        content={
            "error": {
                "code": "conflict" if conflict else "storage",
                "message": "Refresh and review current data."
                if conflict
                else "Storage unavailable. Refresh before retrying.",
            }
        },
    )
