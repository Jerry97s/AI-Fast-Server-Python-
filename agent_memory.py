"""HTTP client and offline, synthetic isolation checks."""

import argparse
import json
import os
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

from memory_store import Conflict, Vault, active, scoped


def doctor():
    with tempfile.TemporaryDirectory() as directory:

        def vault(user, project):
            return Vault("synthetic", user, project, Path(directory))

        a, b, c = vault("one", "a"), vault("one", "b"), vault("two", "a")
        note = a.propose("label", "unique observation")
        checks = {"pending hidden": not a.records()}
        a.change(note["id"], 1, "approve")
        checks["search"] = bool(a.records("unique")) and not b.records("unique") and not c.records()
        checks["sessions"] = len({v.thread("same") for v in (a, b, c)}) == 3
        with scoped(a):
            with scoped(b):
                checks["context"] = not active().records()
            checks["restore scope"] = bool(active().records())
        try:
            c.export("Cursor", [note["id"]], "test")
        except Conflict:
            checks["export"] = True
        else:
            checks["export"] = False
        checks["sensitive line"] = "example" not in b.propose("label", "password=example")["text"]
        checks["upload folders"] = len({v.uploads for v in (a, b, c)}) == 3
        print(json.dumps(checks))
        return int(not all(checks.values()))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["doctor", "list", "add", "decide", "export", "history"])
    parser.add_argument("key", nargs="?")
    parser.add_argument("--review", action="store_true")
    args = parser.parse_args()
    if args.command == "doctor":
        if args.key != "isolation":
            parser.error("Use doctor isolation")
        return doctor()
    path = "/v1/memory"
    if args.command in ("decide", "history"):
        import uuid

        path += "/" + uuid.UUID(args.key).hex + ("/history" if args.command == "history" else "")
    elif args.command == "export":
        path += "/export"
    elif args.command == "list" and args.review:
        path += "?review=true"
    data = None if args.command in ("list", "history") else json.dumps(json.load(sys.stdin)).encode()
    token = os.getenv("AGENT_CLIENT_TOKEN", "")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    port = int(os.getenv("AGENT_API_PORT", "8787"))
    request = urllib.request.Request(f"http://127.0.0.1:{port}" + path, data, headers)
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect).open(
            request, timeout=15
        ) as reply:
            print(reply.read().decode())
    except OSError:
        sys.exit("Request failed. Refresh before retrying a change.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
