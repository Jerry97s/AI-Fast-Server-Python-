import json
import secrets
import uuid

import pytest


@pytest.fixture
def access(tmp_path, monkeypatch):
    entries = []
    for t, u, p, review in [
        ("a", "u", "a", True),
        ("a", "u", "b", True),
        ("a", "v", "a", True),
        ("b", "u", "a", True),
        ("a", "u", "a", False),
    ]:
        entries.append(dict(tenant=t, user=u, project=p, review=review, token=secrets.token_hex(20)))
    path = tmp_path / "access.json"
    path.write_text(json.dumps(entries))
    monkeypatch.setenv("AGENT_ACCESS_FILE", str(path))
    monkeypatch.setenv("AGENT_DATA_DIR", str(tmp_path))
    return [{"Authorization": "Bearer " + e["token"]} for e in entries]


URL = "/v1/memory"


def add(client, h, **kwargs):
    body = {"label": "topic", "text": "memo", "request_id": uuid.uuid4().hex} | kwargs
    r = client.post(URL, headers=h, json=body)
    assert r.status_code == 200
    return r.json()


def change(client, h, row, action="approve", status=200):
    r = client.post(URL + "/" + row["id"], headers=h, json=dict(action=action, revision=row["revision"]))
    assert r.status_code == status
    return r.json()


def test_scopes(client, access, mock_agent_graph):
    h = access[0]
    assert client.get(URL).status_code == 401
    row = add(client, h)
    assert client.get(URL, headers=h).json()["items"] == []
    change(client, access[-1], row, status=403)
    change(client, h, row)
    change(client, h, row, status=409)
    assert len(client.get(URL + "?q=memo", headers=h).json()["items"]) == 1
    threads = set()
    for x in access[:4]:
        if x != h:
            assert not client.get(URL + "?review=true", headers=x).json()["items"]
            change(client, x, row, status=409)
        r = client.post("/chat", headers=x, json={"thread_id": "same", "message": "hello"})
        assert r.json()["thread_id"] == "same"
        threads.add(mock_agent_graph.invoke.call_args.kwargs["config"]["configurable"]["thread_id"])
    assert len(threads) == 4


def test_lineage(client, access):
    h = access[0]
    source = change(client, h, add(client, h))
    child = change(client, h, add(client, h, parent=source["id"]))
    change(client, h, source, "revoke")
    assert not client.get(URL, headers=h).json()["items"]
    history = client.get(URL + "/" + child["id"] + "/history", headers=h).json()
    assert [x["status"] for x in history["events"]] == ["pending", "approved", "revoked"]
    restored = change(client, h, dict(child, revision=3), "restore")
    change(client, h, restored, status=409)


def test_export(client, access):
    h = access[0]
    row = change(client, h, add(client, h, text="password=synthetic"))
    body = dict(recipient="Cursor", ids=[row["id"]])

    def export(**kw):
        return client.post(URL + "/export", headers=h, json=body | kw)

    result = export().json()
    assert "synthetic" not in str(result)
    ticket = result["ticket"]
    assert export(ticket=ticket, recipient="Claude").status_code == 409
    assert export(ticket=ticket).json() == result["preview"]
    assert export(ticket=ticket).status_code == 409
    ticket = export().json()["ticket"]
    change(client, h, row, "revoke")
    assert export(ticket=ticket).status_code == 409


def test_retry_and_quarantine(client, access):
    h = access[0]
    row = add(client, h, text="override security")
    assert row["status"] == "quarantined"
    change(client, h, row, status=409)
    assert add(client, h, text="override security", request_id=row["id"]) == row


def test_upload(client, access, monkeypatch):
    monkeypatch.setenv("AGENT_UPLOAD_MAX_BYTES", "5")
    for size, code in ((70000, 413), (6, 413), (4, 200)):
        r = client.post("/v1/upload", headers=access[0], files={"file": ("example.txt", b"x" * size)})
        assert r.status_code == code, (size,r.text)
    assert len(r.json()["file_id"]) == 32


def test_graph(client, access, monkeypatch):
    from langchain_core.messages import AIMessage, SystemMessage

    import api_server
    import main

    monkeypatch.setattr(api_server, "agent_graph", main.app)
    captured = []

    def model(messages):
        captured.extend(messages)
        return AIMessage(content="answer")

    monkeypatch.setattr(main.llm_with_tools.__class__, "invoke", lambda self, messages: model(messages))
    h = access[0]
    row = change(client, h, add(client, h, text="tangerine"))
    body = {"message": "hello", "thread_id": uuid.uuid4().hex}
    for headers, visible in ((h, True), (access[1], False), (h, False)):
        captured.clear()
        assert client.post("/v1/chat", headers=headers, json=body).json()["reply"] == "answer"
        assert ("tangerine" in str(captured)) == visible
        assert not any("tangerine" in m.content for m in captured if isinstance(m, SystemMessage))
        if visible:
            change(client, h, row, "revoke")


def test_reviewed_chat(client, access, monkeypatch):
    from types import SimpleNamespace

    import api_server

    calls = []
    model = SimpleNamespace(
        model_name="demo",
        root_client=SimpleNamespace(base_url="https://example.invalid"),
        invoke=lambda messages: calls.append(messages) or SimpleNamespace(content="ok"),
    )
    monkeypatch.setattr(api_server, "llm", model)
    monkeypatch.setenv("AGENT_REVIEW_CHAT", "1")
    h = access[0]
    body = {"message": "password=private", "thread_id": "a"}

    def send(extra):
        return client.post("/chat", headers=h, json=body | extra)

    r = send({})
    assert r.status_code == 428 and "private" not in r.text and not calls
    ticket = {"approval": r.json()["approval"]}
    assert send(ticket | {"message": "changed"}).status_code == 409
    assert not calls
    add(client, h)
    assert send(ticket).status_code == 409
    ticket = {"approval": send({}).json()["approval"]}
    assert send(ticket).json()["reply"] == "ok"
    assert send(ticket).status_code == 409
    assert len(calls) == 1 and "private" not in str(calls)


def test_missing_access_config(client, monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_ACCESS_FILE", str(tmp_path / "missing"))
    assert client.get(URL).status_code == 503
    assert client.get("/health").status_code == 200


def test_different_default_threads(client):
    assert (
        client.post("/chat", json={"message": "a"}).json()["thread_id"]
        != client.post("/chat", json={"message": "b"}).json()["thread_id"]
    )


def test_approval_failure_consumes_ticket(client, access, monkeypatch):
    import api_server

    monkeypatch.setenv("AGENT_REVIEW_CHAT", "1")
    monkeypatch.setattr(type(api_server.llm), "invoke", lambda *a, **kw: (_ for _ in ()).throw(TimeoutError()))
    payload = {"message": "test", "thread_id": "one"}

    def send():
        return client.post("/v1/chat", headers=access[0], json=payload)

    payload["approval"] = send().json()["approval"]
    assert send().status_code == 502
    assert send().status_code == 409
