"""Authenticated, read-only client for Studio's local History v1 service."""

from __future__ import annotations

import hmac
import json
import re
import secrets
import time
from typing import Any

import httpx

from ._wire import iri, unique
from .types import AIngleError

_HEX = re.compile("[0-9a-f]{64}")
_NS = "urn:aingle:decision:v1:"
_LINKS = {_NS + name for name in ("agent", "dependsOn", "supersedes")}
_LITERALS = {_NS + name for name in ("kind", "occurredAt", "summary", "digest")}
_IMPACT = {"decision", "action", "outcome"}
_KINDS = _IMPACT | {"memory", "correction", "fact", "unknown"}
_ROW = {"subject", "predicate", "object", "depth", "actor", "origin", "id"}
_RESULT = {
    "native",
    "signer",
    "base",
    "target",
    "subject",
    "rows",
    "missing",
    "truncated",
}


def _hex(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX.fullmatch(value))


def _within(value: Any, minimum: int, maximum: int) -> bool:
    return type(value) is int and minimum <= value <= maximum


def _check(valid: object) -> None:
    if not valid:
        raise AIngleError(200, "Invalid History response")


def _validate_row(row: dict[str, Any], max_depth: int) -> None:
    _check(row.keys() in (_ROW, _ROW | {"verifiedProducer"}))
    _check(_hex(row["id"]) and _hex(row["origin"]) and iri(row["subject"]))
    _check(_within(row["depth"], 0, max_depth))
    actor = row["actor"]
    if actor is not None:
        _check(isinstance(actor, dict) and actor.keys() == {"account", "key"})
        _check(
            _hex(actor["key"])
            and re.fullmatch(r"[A-Za-z0-9._@-]{1,80}", actor["account"])
        )
    if "verifiedProducer" in row:
        _check(re.fullmatch(r"[A-Za-z0-9._-]{1,96}", row["verifiedProducer"]))
    value = row["object"]
    if row["predicate"] in _LINKS:
        _check(
            isinstance(value, dict) and value.keys() == {"node"} and iri(value["node"])
        )
    else:
        _check(row["predicate"] in _LITERALS and isinstance(value, str))


def _validate_result(data: dict[str, Any], query: dict[str, Any]) -> None:
    impact = "depth" in query
    key = "decisions" if impact else "records"
    limit, depth = query["limit"], query.get("depth", 1)
    _check(data.keys() == _RESULT | {key} and data["native"] is True)
    _check(all(data[k] == query[k] for k in ("base", "target", "subject")))
    _check(type(data["truncated"]) is bool)
    missing = data["missing"]
    _check(
        isinstance(missing, list)
        and len(missing) <= limit + 1
        and all(map(iri, missing))
    )
    _check(isinstance(data[key], list) and len(data[key]) <= limit)
    _check(isinstance(data["rows"], list) and len(data["rows"]) <= 1024)
    rows = {}
    counts: dict[str, int] = {}
    for row in data["rows"]:
        _check(isinstance(row, dict))
        _validate_row(row, depth)
        _check(row["id"] not in rows)
        rows[row["id"]] = row
        node = row["subject"]
        counts[node] = counts.get(node, 0) + 1
        _check(counts[node] <= 64)
    _check(len(counts) <= limit + int(impact))
    seen = set()
    fields = {"subject", "kind", "depth"} | ({"path"} if impact else set())
    for item in data[key]:
        _check(isinstance(item, dict) and item.keys() == fields)
        subject = item["subject"]
        _check(iri(subject) and subject not in seen)
        seen.add(subject)
        _check(item["kind"] in (_IMPACT if impact else _KINDS))
        _check(_within(item["depth"], int(impact), depth))
        if not impact:
            _check(item["depth"] == int(subject != query["subject"]))
            continue
        path = item["path"]
        _check(isinstance(path, list) and len(path) == item["depth"])
        current = query["subject"]
        visited = {current}
        for step, edge in enumerate(path, 1):
            _check(_hex(edge) and edge in rows)
            row = rows[edge]
            _check(row["predicate"] == _NS + "dependsOn" and row["depth"] == step)
            _check(row["object"] == {"node": current})
            current = row["subject"]
            _check(current not in visited)
            visited.add(current)
        _check(current == subject)


class HistoryClient:
    """A project-pinned reader. The secret never travels to the service."""

    def __init__(self, *, port: int, signer: str, key_id: str, secret: str):
        if not (
            _within(port, 1, 65535)
            and _hex(signer)
            and _hex(secret)
            and isinstance(key_id, str)
            and re.fullmatch("[A-Za-z0-9._-]{1,64}", key_id)
        ):
            raise ValueError("Invalid History credentials")
        self._origin = f"http://127.0.0.1:{port}"
        self._signer = signer
        self._key_id = key_id
        self._secret = bytes.fromhex(secret)

    @classmethod
    def from_grant(cls, grant: dict[str, str]) -> HistoryClient:
        """Construct from the JSON object in a trusted .aingle-reader file."""
        if not isinstance(grant, dict) or grant.keys() != {
            "endpoint",
            "keyId",
            "signer",
            "secret",
        }:
            raise ValueError("Invalid History grant")
        endpoint = grant["endpoint"]
        if not isinstance(endpoint, str) or not re.fullmatch(
            r"http://127\.0\.0\.1:[1-9][0-9]{0,4}", endpoint
        ):
            raise ValueError("Expected a loopback History origin")
        return cls(
            port=int(endpoint.rsplit(":", 1)[1]),
            signer=grant["signer"],
            key_id=grant["keyId"],
            secret=grant["secret"],
        )

    def head(self) -> dict[str, Any]:
        """Fetch the current authenticated project head."""
        return self._post("head", {})

    def memory(
        self, subject: str, *, base: str, target: str, limit: int = 32
    ) -> dict[str, Any]:
        """Read an agent or event at a specific revision under the current base."""
        return self._post(
            "memory", dict(subject=subject, base=base, target=target, limit=limit)
        )

    def impact(
        self, subject: str, *, base: str, target: str, limit: int = 32, depth: int = 4
    ) -> dict[str, Any]:
        """Read dependent decisions and check each returned path."""
        if not _within(depth, 1, 8):
            raise ValueError("Expected depth between 1 and 8")
        return self._post(
            "impact",
            dict(subject=subject, base=base, target=target, limit=limit, depth=depth),
        )

    def _post(self, op: str, query: dict[str, Any]) -> dict[str, Any]:
        if op != "head" and not (
            iri(query["subject"])
            and _hex(query["target"])
            and _hex(query["base"])
            and _within(query["limit"], 1, 128)
        ):
            raise ValueError("Invalid History request")
        body = json.dumps(query, ensure_ascii=False, separators=(",", ":")).encode()
        if len(body) > 8192:
            raise ValueError("History request exceeds 8 KiB")
        path = f"/v1/history/{op}"
        stamp, nonce = str(int(time.time())), secrets.token_hex(16)
        prefix = (
            f"aingle-history-request-v1\n{self._signer}\n{self._key_id}\n"
            f"{stamp}\n{nonce}\n{path}\n"
        ).encode("ascii")
        tag = hmac.digest(self._secret, prefix + body, "sha256").hex()
        headers = {
            "Content-Type": "application/json",
            "Accept-Encoding": "identity",
            "Host": self._origin.removeprefix("http://"),
            "X-AIngle-Key": self._key_id,
            "X-AIngle-Time": stamp,
            "X-AIngle-Nonce": nonce,
            "X-AIngle-Mac": tag,
        }
        try:
            with httpx.stream(
                "POST",
                self._origin + path,
                headers=headers,
                content=body,
                timeout=30,
                follow_redirects=False,
                trust_env=False,
            ) as response:
                if response.status_code != 200:
                    raise AIngleError(response.status_code, "History request rejected")
                mac = response.headers.get("X-AIngle-Mac")
                if not mac or not _hex(mac):
                    raise AIngleError(200, "Invalid History authentication")
                expected = hmac.new(
                    self._secret,
                    f"aingle-history-response-v1\n{tag}\n".encode("ascii"),
                    "sha256",
                )
                raw = bytearray()
                for chunk in response.iter_raw():
                    if len(raw) + len(chunk) > 4 * 1024**2:
                        raise AIngleError(200, "History response exceeds 4 MiB")
                    expected.update(chunk)
                    raw.extend(chunk)
                if not hmac.compare_digest(mac, expected.hexdigest()):
                    raise AIngleError(200, "Invalid History authentication")
        except httpx.HTTPError:
            raise AIngleError(0, "History transport failed") from None
        try:
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
            if not isinstance(data, dict) or data.get("signer") != self._signer:
                raise ValueError
            if op == "head":
                _check(data.keys() == {"base", "signer"} and _hex(data["base"]))
            else:
                _validate_result(data, query)
            return data
        except (ValueError, KeyError, TypeError, RecursionError):
            raise AIngleError(200, "Invalid History response") from None
