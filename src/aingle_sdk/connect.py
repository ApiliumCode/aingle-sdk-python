"""Optional producer for the local Studio Connect v1 webhook."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import httpx
from blake3 import blake3
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from ._wire import iri as _iri
from ._wire import unique as _unique
from .types import AIngleError

_DOMAIN = b"aingle-connect-v1\n"
_NAME = re.compile(r"[A-Za-z0-9._-]{1,96}")
_TIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,9})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)
_KINDS = {"memory", "decision", "action", "outcome", "correction", "fact"}
_REQUIRED = {"source", "id", "kind", "agent", "occurredAt", "summary"}


def _subject(body: bytes) -> str:
    if not isinstance(body, bytes) or not 1 <= len(body) <= 16 * 1024:
        raise ValueError("Expected 1–16384 bytes of UTF-8 JSON")
    try:
        event = json.loads(body.decode("utf-8"), object_pairs_hook=_unique)
    except RecursionError as exc:
        raise ValueError("Invalid event JSON") from exc
    if not isinstance(event, dict) or not (
        _REQUIRED
        <= event.keys()
        <= _REQUIRED | {"dependsOn", "supersedes", "relations"}
    ):
        raise ValueError("Missing or unexpected Connect fields")
    if not all(isinstance(event[key], str) for key in _REQUIRED):
        raise ValueError("Required Connect fields must be strings")
    if not all(_NAME.fullmatch(event[key]) for key in ("source", "id")):
        raise ValueError("Invalid source or id")
    if event["kind"] not in _KINDS or not _iri(event["agent"]):
        raise ValueError("Invalid kind or agent")
    if not _TIME.fullmatch(event["occurredAt"]):
        raise ValueError("Expected an RFC 3339 timestamp with timezone")
    # Validate the calendar and clock separately for Python 3.9, which does
    # not parse Z or nanosecond fractions with datetime.fromisoformat.
    datetime.fromisoformat(event["occurredAt"][:19])
    summary = event["summary"]
    if not summary.strip() or len(summary) > 2048 or "\0" in summary:
        raise ValueError("Invalid summary")
    subject = f"urn:aingle:event:v1:{event['source']}:{event['id']}"
    if "relations" in event:
        links = event["relations"]
        if not isinstance(links, list) or not 1 <= len(links) <= 4:
            raise ValueError("Invalid relationships")
        seen = set()
        for link in links:
            if not isinstance(link, dict) or link.keys() != {"predicate", "object"}:
                raise ValueError("Invalid relationship")
            predicate, target = link["predicate"], link["object"]
            if not (
                isinstance(predicate, str)
                and isinstance(target, str)
                and re.fullmatch(
                    "urn:aingle:relation:v1:[A-Za-z][A-Za-z0-9_]{0,47}", predicate
                )
                and predicate not in seen
                and re.fullmatch(
                    "urn:aingle:(?:entity:v1:"
                    + re.escape(event["source"])
                    + "|shared:v1:[0-9a-f]{64}):"
                    + "[A-Za-z][A-Za-z0-9_]{0,47}:[0-9a-f]{64}",
                    target,
                )
            ):
                raise ValueError("Invalid relationship")
            seen.add(predicate)
    deps = event.get("dependsOn", [])
    if (
        not isinstance(deps, list)
        or len(deps) > 32
        or not all(_iri(dep) for dep in deps)
        or len(set(deps)) != len(deps)
        or subject in deps
    ):
        raise ValueError("Invalid dependsOn")
    if ("supersedes" in event) != (event["kind"] == "correction") or (
        "supersedes" in event
        and (not _iri(event["supersedes"]) or event["supersedes"] == subject)
    ):
        raise ValueError("Expected supersedes only for corrections")
    # Reject isolated surrogate escapes even in pre-serialized JSON.
    for text in [*deps, event["agent"], summary, event.get("supersedes", "")]:
        text.encode("utf-8")
    return subject


@dataclass(frozen=True)
class SignedEvent:
    """Replayable bytes and detached signature. No key is retained."""

    body: bytes = field(repr=False)
    signature: str
    subject: str = field(init=False)
    digest: str = field(init=False)

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-f0-9]{128}", self.signature):
            raise ValueError("Invalid Ed25519 signature encoding")
        object.__setattr__(self, "subject", _subject(self.body))
        object.__setattr__(self, "digest", blake3(self.body).hexdigest())

    def verify(self, public_key: Ed25519PublicKey) -> None:
        """Verify against an independently provisioned producer key."""
        public_key.verify(bytes.fromhex(self.signature), _DOMAIN + self.body)


@dataclass(frozen=True)
class Receipt:
    subject: str
    digest: str
    action: str
    duplicate: bool


def sign_event(
    event: dict[str, Any] | bytes, private_key: Ed25519PrivateKey
) -> SignedEvent:
    """Sign exact UTF-8 bytes or serialize an event once in field order."""
    body = (
        event
        if isinstance(event, bytes)
        else json.dumps(
            event, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")
    )
    _subject(body)  # Reject invalid input before asking the caller's key to sign.
    return SignedEvent(body, private_key.sign(_DOMAIN + body).hex())


def _receipt(event: SignedEvent, status: int, body: bytes) -> Receipt:
    try:
        data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        data = None
    if status not in (200, 201):
        message = data.get("error") if isinstance(data, dict) else None
        raise AIngleError(
            status, message if isinstance(message, str) else "Connect error"
        )
    if (
        not isinstance(data, dict)
        or data.get("subject") != event.subject
        or data.get("digest") != event.digest
        or data.get("duplicate") is not (status == 200)
        or not isinstance(data.get("action"), str)
        or not re.fullmatch(r"[a-f0-9]{64}", data["action"])
    ):
        raise AIngleError(status, "Invalid Connect receipt")
    return Receipt(event.subject, event.digest, data["action"], data["duplicate"])


def send_event(
    event: SignedEvent, *, port: int = 48189, timeout: float = 30.0
) -> Receipt:
    """Deliver once to Studio on IPv4 loopback. Retry with the same SignedEvent."""
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Expected a loopback port between 1 and 65535")
    headers = {
        "Content-Type": "application/json",
        "X-AIngle-Signature": event.signature,
        "Accept-Encoding": "identity",
    }
    try:
        with httpx.stream(
            "POST",
            f"http://127.0.0.1:{port}/v1/events",
            headers=headers,
            content=event.body,
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
        ) as response:
            body = bytearray()
            for chunk in response.iter_raw():
                if len(body) + len(chunk) > 4096:
                    raise AIngleError(
                        response.status_code, "Oversized Connect response"
                    )
                body.extend(chunk)
            return _receipt(event, response.status_code, bytes(body))
    except httpx.HTTPError as exc:
        raise AIngleError(0, "Connect transport failed") from exc
