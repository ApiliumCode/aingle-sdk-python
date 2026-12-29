import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from aingle_sdk import AIngleError
from aingle_sdk.connect import SignedEvent, send_event, sign_event

VECTOR = json.loads(Path(__file__).with_name("connect-vector.json").read_bytes())
RAW = VECTOR["raw"].encode("utf-8")
EVENT = json.loads(RAW)
ACTION = "ab" * 32


def test_shared_vector():
    signed = SignedEvent(RAW, VECTOR["signature"])
    key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(VECTOR["publicKey"]))
    signed.verify(key)
    assert signed.digest == VECTOR["digest"]
    assert signed.subject == VECTOR["subject"]
    with pytest.raises(InvalidSignature):
        SignedEvent(RAW + b" ", signed.signature).verify(key)
    with pytest.raises(InvalidSignature):
        signed.verify(Ed25519PrivateKey.generate().public_key())


def test_typed_relations_are_scoped_and_unambiguous():
    key = Ed25519PrivateKey.generate()
    target = "urn:aingle:entity:v1:" + EVENT["source"] + ":Account:" + "a" * 64
    relation = {"predicate": "urn:aingle:relation:v1:paidBy", "object": target}
    event = sign_event(dict(EVENT, relations=[relation]), key)
    event.verify(key.public_key())
    for bad in [
        None,
        [],
        [relation, relation],
        [dict(relation, object=target.upper())],
        [dict(relation, predicate="urn:aingle:decision:v1:agent")],
        [dict(relation, extra="not-allowed")],
    ]:
        with pytest.raises(ValueError):
            sign_event(dict(EVENT, relations=bad), key)


def test_shared_relations_match_cross_language_vector_and_reject_bad_scopes():
    key = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
    target = "urn:aingle:shared:v1:" + "b" * 64 + ":Account:" + "a" * 64
    link = {"predicate": "urn:aingle:relation:v1:paidBy", "object": target}
    signed = sign_event(dict(EVENT, relations=[link]), key)
    signed.verify(key.public_key())
    assert signed.signature == (
        "d5ef0c44efa3f6aa9ef240f3374e46094eb97116855778d1a89cd61d005a48b1"
        "745b6f2c403cfa4325b8ce5aa0fd4d69ff8cb6f35fc4e5501bdc59c7e0b9ac0c"
    )
    for bad in (
        target.replace("bb", "b", 1),
        target.replace("bb", "Bb", 1),
        target.replace("Account", "_Account"),
        target[:-1] + "A",
        target + "\n",
        target.replace("shared", "entity"),
        target.replace("shared:v1", "shared:v2"),
    ):
        with pytest.raises(ValueError):
            sign_event(dict(EVENT, relations=[dict(link, object=bad)]), key)


def test_sign_exact_utf8_once():
    key = Ed25519PrivateKey.generate()
    signed = sign_event(EVENT, key)
    assert signed.body == RAW
    spaced = sign_event(b" " + RAW, key)
    assert spaced.signature != signed.signature
    assert spaced.subject == signed.subject
    assert spaced.digest != signed.digest
    key.public_key().verify(
        bytes.fromhex(spaced.signature), b"aingle-connect-v1\n " + RAW
    )
    correction = sign_event(
        dict(
            EVENT,
            kind="correction",
            id="next",
            supersedes=signed.subject,
            occurredAt="2026-03-10T11:00:00.123456789+01:00",
        ),
        key,
    )
    correction.verify(key.public_key())


@pytest.mark.parametrize(
    "change",
    [
        {"source": "not valid"},
        {"id": ""},
        {"summary": " "},
        {"summary": "a" * 2049},
        {"dependsOn": ["urn:x", "urn:x"]},
        {"dependsOn": [VECTOR["subject"]]},
        {"agent": "file:///tmp/x"},
        {"kind": "correction"},
        {"supersedes": "urn:old"},
        {"kind": "correction", "supersedes": VECTOR["subject"]},
        {"occurredAt": "2026-02-29T11:00:00Z"},
        {"occurredAt": "2026-01-01T10:00:00"},
        {"dependsOn": [f"urn:{i}" for i in range(33)]},
        {"other": "no"},
    ],
)
def test_reject_invalid_event(change):
    with pytest.raises(ValueError):
        sign_event({**EVENT, **change}, Ed25519PrivateKey.generate())


@pytest.mark.parametrize(
    "body", [RAW + b" " * 16384, RAW[:-1] + b',"id":"wrong"}', b"\xff", b"[]"]
)
def test_reject_invalid_bytes(body):
    with pytest.raises(ValueError):
        sign_event(body, Ed25519PrivateKey.generate())


@pytest.fixture
def webhook():
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            requests.append(
                (
                    self.path,
                    self.headers,
                    self.rfile.read(int(self.headers["Content-Length"])),
                )
            )
            status, body = responses.pop(0)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            if status == 307:
                self.send_header("Location", "/elsewhere")
            self.end_headers()
            self.wfile.write(body)

    responses, requests = [], []
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield server.server_port, responses, requests
        finally:
            server.shutdown()
            thread.join()


def receipt(**changes):
    return json.dumps(
        {
            "subject": VECTOR["subject"],
            "digest": VECTOR["digest"],
            "action": ACTION,
            "duplicate": False,
            **changes,
        }
    ).encode()


def test_loopback_retries_identical_bytes_and_classifies_errors(webhook, monkeypatch):
    port, responses, requests = webhook
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    responses.extend(
        [
            (503, b'{"error":"unavailable"}'),
            (201, receipt()),
            (200, receipt(duplicate=True)),
            (409, b'{"error":"collision"}'),
            (307, b""),
        ]
    )
    signed = sign_event(EVENT, Ed25519PrivateKey.generate())
    with pytest.raises(AIngleError, match="unavailable"):
        send_event(signed, port=port)
    first = send_event(signed, port=port)
    second = send_event(signed, port=port)
    assert not first.duplicate and second.duplicate
    assert first.action == second.action == ACTION
    for code, text in [(409, "collision"), (307, "Connect error")]:
        with pytest.raises(AIngleError, match=text) as err:
            send_event(signed, port=port)
        assert err.value.status == code
    assert len(requests) == 5
    for path, headers, body in requests:
        assert path == "/v1/events"
        assert body == RAW
        assert headers.get_all("X-AIngle-Signature") == [signed.signature]
        assert headers.get_all("Content-Length") == [str(len(RAW))]
        assert headers.get_all("Content-Type") == ["application/json"]
        assert "Transfer-Encoding" not in headers


@pytest.mark.parametrize(
    "status,body",
    [
        (201, receipt(subject="urn:other")),
        (201, receipt(digest="0" * 64)),
        (201, receipt(action="xyz")),
        (200, receipt()),
        (201, receipt(duplicate=0)),
        (201, receipt()[:-1] + b',"duplicate":false}'),
        (201, b"[]"),
        (201, b"x" * 4097),
        (202, receipt()),
    ],
)
def test_invalid_receipts_rejected(webhook, status, body):
    port, responses, _ = webhook
    responses.append((status, body))
    with pytest.raises(AIngleError):
        send_event(SignedEvent(RAW, VECTOR["signature"]), port=port)


@pytest.mark.parametrize("port", [True, 0, 65536, "48189@elsewhere"])
def test_only_loopback_port_allowed(port):
    with pytest.raises(ValueError):
        send_event(SignedEvent(RAW, VECTOR["signature"]), port=port)
