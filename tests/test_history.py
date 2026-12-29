import hashlib
import hmac
import json
import re
import secrets
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from aingle_sdk import AIngleError
from aingle_sdk.history import HistoryClient

SIGNER = "01" * 32
BASE = "02" * 32
TARGET = "03" * 32
EDGE = "04" * 32
NS = "urn:aingle:decision:v1:"
SUBJECT = "urn:source:東京"
NODE = "urn:aingle:event:v1:lab:test"
QUERY = {"subject": SUBJECT, "base": BASE, "target": TARGET}


@pytest.fixture
def history(monkeypatch):
    secret = secrets.token_bytes(32)
    requests, responses = [], []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = self.rfile.read(int(self.headers["Content-Length"]))
            nonce = self.headers["X-AIngle-Nonce"]
            stamp = self.headers["X-AIngle-Time"]
            key = self.headers["X-AIngle-Key"]
            tag = self.headers["X-AIngle-Mac"]
            assert re.fullmatch("[0-9a-f]{32}", nonce)
            assert stamp.isdecimal() and key == "reader"
            assert "Cookie" not in self.headers
            assert (
                secret.hex() not in str(self.headers)
                and secret.hex().encode() not in body
            )
            prefix = "\n".join(
                ("aingle-history-request-v1", SIGNER, key, stamp, nonce, self.path, "")
            )
            assert (
                tag
                == hmac.new(secret, prefix.encode() + body, hashlib.sha256).hexdigest()
            )
            requests.append((self.path, nonce, json.loads(body)))
            status, data, mode = responses.pop(0)
            raw = data if isinstance(data, bytes) else json.dumps(data).encode()
            mac = hmac.new(
                secret,
                b"aingle-history-response-v1\n" + tag.encode() + b"\n" + raw,
                hashlib.sha256,
            ).hexdigest()
            self.send_response(status)
            self.send_header("Set-Cookie", "ignore=me")
            if status == 307:
                self.send_header("Location", "/elsewhere")
            if mode != "missing":
                self.send_header("X-AIngle-Mac", mac if mode != "wrong" else "0" * 64)
            if mode == "double":
                self.send_header("X-AIngle-Mac", mac)
            self.end_headers()
            self.wfile.write(raw)

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            grant = {
                "keyId": "reader",
                "signer": SIGNER,
                "secret": secret.hex(),
                "endpoint": f"http://127.0.0.1:{server.server_port}",
            }
            client = HistoryClient.from_grant(grant)
            assert secret.hex() not in repr(client)
            yield client, requests, responses
        finally:
            server.shutdown()
            thread.join()


def report():
    return {
        **QUERY,
        "native": True,
        "signer": SIGNER,
        "truncated": False,
        "missing": [SUBJECT],
        "rows": [
            {
                "id": EDGE,
                "origin": TARGET,
                "subject": NODE,
                "predicate": NS + "dependsOn",
                "object": {"node": SUBJECT},
                "depth": 1,
                "actor": {"account": "account", "key": "05" * 32},
                "verifiedProducer": "lab",
            }
        ],
        "decisions": [
            {"subject": NODE, "kind": "decision", "depth": 1, "path": [EDGE]}
        ],
    }


def test_authenticated_queries(history):
    client, requests, responses = history
    head = {"signer": SIGNER, "base": BASE}
    memory = report()
    memory["rows"][0]["predicate"] = NS + "agent"
    memory["records"] = memory.pop("decisions")
    del memory["records"][0]["path"]
    responses.extend([(200, head, "ok"), (200, memory, "ok"), (200, report(), "ok")])
    assert client.head() == head
    assert client.memory(**QUERY) == memory
    assert client.impact(**QUERY, depth=2, limit=1) == report()
    assert len({nonce for _, nonce, _ in requests}) == 3
    assert [(path, body) for path, _, body in requests] == [
        ("/v1/history/head", {}),
        ("/v1/history/memory", {**QUERY, "limit": 32}),
        ("/v1/history/impact", {**QUERY, "depth": 2, "limit": 1}),
    ]


@pytest.mark.parametrize("mode", ["wrong", "missing", "double"])
def test_response_mac_checked_before_parsing(history, mode):
    client, _, responses = history
    responses.append((200, b"\xff", mode))
    with pytest.raises(AIngleError, match="authentication"):
        client.head()


@pytest.mark.parametrize("status", [307, 401, 403, 409, 429])
def test_status_only_and_no_redirect(history, status):
    client, requests, responses = history
    responses.append((status, b"sensitive text", "missing"))
    with pytest.raises(AIngleError) as err:
        client.head()
    assert len(requests) == 1 and err.value.status == status
    assert "sensitive" not in str(err.value)


def test_rejects_bad_envelopes_and_paths(history):
    client, _, responses = history
    good = report()
    edge = good["rows"][0]
    decision = good["decisions"][0]
    invalid = [
        {"base": TARGET},
        {"target": BASE},
        {"signer": BASE},
        {"subject": NODE},
        {"native": 1},
        {"truncated": 1},
        {"extra": "body"},
        {"rows": [edge, edge]},
        {"rows": [dict(edge, source="private")]},
        {"rows": [dict(edge, predicate=NS + "body00")]},
        {"rows": [dict(edge, predicate=NS + "supersedes")]},
        {"rows": [dict(edge, object={"node": NODE})]},
        {"rows": [dict(edge, actor={"key": "malformed"})]},
        {"decisions": [dict(decision, path=[TARGET])]},
        {"decisions": [dict(decision, subject="urn:other")]},
        {"decisions": [dict(decision, depth=2)]},
        {"decisions": [decision, decision]},
    ]
    for changed in invalid:
        responses.append((200, {**good, **changed}, "ok"))
        with pytest.raises(AIngleError, match="Invalid History response"):
            client.impact(**QUERY, limit=1)
    responses.append((200, b'{"base":"x","base":"y"}', "ok"))
    with pytest.raises(AIngleError):
        client.head()
    responses.append((200, b"x" * (4 * 1024**2 + 1), "ok"))
    with pytest.raises(AIngleError, match="4 MiB"):
        client.head()


def test_invalid_config_and_query_never_send(history):
    client, requests, _ = history
    for endpoint in [
        "http://localhost:48190",
        "http://127.0.0.1:48190/path",
        "http://127.0.0.1:10@host",
        "http://127.0.0.1:65536",
    ]:
        with pytest.raises(ValueError):
            HistoryClient.from_grant(
                dict(
                    endpoint=endpoint,
                    keyId="r",
                    signer=SIGNER,
                    secret=secrets.token_hex(32),
                )
            )
    for change in [
        {"depth": True},
        {"depth": 9},
        {"limit": 129},
        {"limit": 0},
        {"base": "unknown"},
        {"target": "A" * 64},
        {"subject": "not an IRI"},
    ]:
        with pytest.raises(ValueError):
            client.impact(**{**QUERY, **change})
    assert requests == []
