"""Signed Córtex transactions and offline verification of their action receipts."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Literal

import httpx
from blake3 import blake3
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from ._wire import unique
from .types import AIngleError

_DOMAIN = "aingle-user-v1"
_MAX_REQUEST = 32 * 1024**2
_ENDPOINT = "/api/v1/transactions"
_HEX = re.compile("[0-9a-f]{64}")
_ACCOUNT = re.compile("[A-Za-z0-9._@-]{1,80}")


def _hex(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX.fullmatch(value))


def _encode(obj: Any) -> bytes:
    return json.dumps(
        obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode()


def _decode(raw: bytes) -> dict[str, Any]:
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    except RecursionError as exc:
        raise ValueError("Invalid transaction JSON") from exc
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    return data


def _term(value: Any) -> bool:
    return (
        isinstance(value, str) and "\0" not in value and 0 < len(value.encode()) < 65536
    )


def _insertion(row: dict[str, Any]) -> dict[str, Any]:
    if not (
        isinstance(row, dict)
        and row.keys() == {"subject", "predicate", "object"}
        and _term(row["subject"])
        and _term(row["predicate"])
    ):
        raise ValueError("Invalid transaction insertion")
    obj = row["object"]
    if isinstance(obj, dict) and obj.keys() == {"node"} and _term(obj["node"]):
        obj = {"node": obj["node"]}
    elif not _term(obj):
        raise ValueError("Expected a string or node reference")
    # Rust serializes struct fields in declaration order, regardless of input order.
    return {"subject": row["subject"], "predicate": row["predicate"], "object": obj}


def fact_id(insertion: dict[str, Any]) -> str:
    """Compute TripleId::from_triple for a string or named node insertion."""

    return _fact_id(_insertion(insertion))


def _fact_id(row: dict[str, Any]) -> str:
    def string(value: str) -> bytes:
        data = value.encode()
        n = len(data)
        # Standard bincode unsigned length, measured in UTF-8 bytes.
        if n < 251:
            return bytes([n]) + data
        return b"\xfb" + n.to_bytes(2, "little") + data

    obj = row["object"]
    encoded = (
        b"\x01" + string(obj)
        if isinstance(obj, str)
        else b"\x00\x00" + string(obj["node"])
    )
    return blake3(
        b"\x00" + string(row["subject"]) + row["predicate"].encode() + encoded
    ).hexdigest()


def _operations(
    insert: list[dict[str, Any]], remove: list[dict[str, str]]
) -> list[dict[str, Any]]:
    if not (
        isinstance(insert, list)
        and isinstance(remove, list)
        and 1 <= len(insert) + len(remove) <= 50_000
    ):
        raise ValueError("Invalid transaction change count")
    ids: set[str] = set()
    ops: list[dict[str, Any]] = []
    # Bound the total before serializing a batch of potentially large terms.
    size = 0
    for deletion in remove:
        if not (
            isinstance(deletion, dict)
            and deletion.keys() == {"id", "subject"}
            and _hex(deletion["id"])
            and _term(deletion["subject"])
            and deletion["id"] not in ids
        ):
            raise ValueError("Expected distinct fact IDs and original subjects")
        ids.add(deletion["id"])
        size += len(_encode(deletion))
        if size > _MAX_REQUEST:
            raise ValueError("Transaction exceeds 32 MiB")
    if remove:
        ops.append(
            {
                "TripleDelete": {
                    "triple_ids": [list(bytes.fromhex(r["id"])) for r in remove],
                    "subjects": [r["subject"] for r in remove],
                }
            }
        )
    triples = []
    for row in insert:
        triple = _insertion(row)
        if (
            triple["subject"].startswith(
                ("urn:aingle:approval:v1:", "urn:aingle:event:v1:")
            )
            or triple["predicate"] == "urn:aingle:studio:shacl"
        ):
            raise ValueError("Reserved Studio transaction field")
        identity = _fact_id(triple)
        if identity in ids:
            raise ValueError("A fact may occur only once in a transaction")
        ids.add(identity)
        size += len(_encode(triple))
        if size > _MAX_REQUEST:
            raise ValueError("Transaction exceeds 32 MiB")
        triples.append(triple)
    if triples:
        ops.append({"TripleInsert": {"triples": triples}})
    return ops


def _digest(
    signer: str, base: str, account: str, key: str, ops: list[dict[str, Any]]
) -> bytes:
    if not (
        _hex(signer)
        and _hex(base)
        and _hex(key)
        and signer != key
        and isinstance(account, str)
        and _ACCOUNT.fullmatch(account)
    ):
        raise ValueError("Invalid transaction base, account or key")
    message = "\n".join(
        (_DOMAIN, signer, base, account, key, blake3(_encode(ops)).hexdigest())
    )
    return blake3(message.encode()).digest()


def _prepare(
    signer: str,
    base: str,
    account: str,
    private_key: Ed25519PrivateKey,
    insert: list[dict[str, Any]],
    remove: list[dict[str, str]],
) -> bytes:
    ops = _operations(insert, remove)
    key = private_key.public_key().public_bytes_raw().hex()
    signature = private_key.sign(_digest(signer, base, account, key, ops))
    actor = dict(account=account, key=key, signature=list(signature))
    body = _encode(dict(base=base, actor=actor, insert=insert, remove=remove))
    if len(body) > _MAX_REQUEST:
        raise ValueError("Transaction exceeds 32 MiB")
    return body


def _check_request(
    body: bytes, signer: str
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not isinstance(body, bytes) or len(body) > _MAX_REQUEST:
        raise ValueError("Expected saved transaction bytes")
    req = _decode(body)
    actor = req.get("actor")
    if not (
        req.keys() == {"base", "actor", "insert", "remove"}
        and isinstance(actor, dict)
        and actor.keys() == {"account", "key", "signature"}
        and isinstance(actor["signature"], list)
        and len(actor["signature"]) == 64
        and all(type(b) is int and 0 <= b < 256 for b in actor["signature"])
    ):
        raise ValueError("Invalid signed transaction")
    ops = _operations(req["insert"], req["remove"])
    digest = _digest(signer, req["base"], actor["account"], actor["key"], ops)
    try:
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(actor["key"]))
        key.verify(bytes(actor["signature"]), digest)
    except InvalidSignature as exc:
        raise ValueError("Invalid transaction signature") from exc
    return req, ops


def _field(data: bytes) -> bytes:
    return len(data).to_bytes(8, "little") + data


def verify_receipt(receipt: dict[str, Any], request: bytes, *, signer: str) -> str:
    """Verify both signatures offline. Return the action hash or raise ValueError."""
    req, ops = _check_request(request, signer)
    return _verify_action(receipt, signer, req, ops)


def _verify_action(
    receipt: dict[str, Any], signer: str, req: dict[str, Any], ops: list[dict[str, Any]]
) -> str:
    actor, base = req["actor"], req["base"]
    account = actor["account"]
    ops.append(
        {
            "Custom": {
                "payload_type": _DOMAIN,
                "payload_summary": account,
                "payload": {k: actor[k] for k in ("account", "key", "signature")},
                "subject": None,
            }
        }
    )
    # Build exactly the expected canonical payload. Comparing its bytes rejects
    # extra operations, duplicate members and JSON bool/int substitutions.
    author = _encode({"Named": "user:" + account})
    payload = _encode({"Batch": {"ops": ops}})
    try:
        action = receipt["action"]
        proof = action["verification"]
        canonical = proof["canonical"]
        seq = canonical["seq"]
        stamp = canonical["timestamp_rfc3339"]
        if not (
            type(receipt["replayed"]) is bool
            and action["signed"] is True
            and action["signature_status"] == "signed"
            and proof["public_key"] == signer
            and proof["key_id"] == signer
            and proof["spec"] == "aingle-dag-action-v1"
            and proof["signature_alg"] == "ed25519"
            and proof["hash_alg"] == "blake3-256"
            and proof["signed_message"] == "action_hash_bytes"
            and re.fullmatch("[0-9a-f]{128}", proof["signature"])
            and action["parents"] == canonical["parents"] == [base]
            and type(seq) is int
            and 0 < seq < (1 << 64)
            and type(action["seq"]) is int
            and action["seq"] == seq
            and _term(stamp)
            and action["timestamp"] == stamp
            and action["author"] == f"<user:{account}>"
            and action["payload_type"] == "batch"
            and action["payload_summary"] == f"{len(ops)} ops"
            and action["content_hash"] is None
            and canonical["author_json"] == author.decode()
            and canonical["payload_json"] == payload.decode()
        ):
            raise ValueError("Transaction receipt does not match request or pin")
        message = (
            (1).to_bytes(8, "little")
            + bytes.fromhex(base)
            + _field(author)
            + seq.to_bytes(8, "little")
            + stamp.encode()
            + _field(payload)
        )
        digest = blake3(message).digest()
        if digest.hex() != action["hash"]:
            raise ValueError("Invalid transaction action hash")
        node = Ed25519PublicKey.from_public_bytes(bytes.fromhex(signer))
        node.verify(bytes.fromhex(proof["signature"]), digest)
        return digest.hex()
    except (InvalidSignature, KeyError, TypeError) as exc:
        raise ValueError("Invalid transaction receipt") from exc


class TransactionConflictError(AIngleError):
    """The node rejected a stale request. Only rebase_required permits re-signing."""

    def __init__(self, code: str, base: str, request: bytes, signer: str):
        super().__init__(409, code)
        self.code = code
        self.base = base
        self._request = request
        self._signer = signer

    def rebase(self, *, private_key: Ed25519PrivateKey) -> bytes:
        """Sign independent edits at the proposed base without I/O.

        For upserts and conditional edits, repeat the lookup instead. The
        signed bytes alone do not preserve application preconditions.
        """
        req, _ = _check_request(self._request, self._signer)
        actor = req["actor"]
        if self.code != "rebase_required" or self.base == req["base"]:
            raise ValueError("Conflicting edits require review")
        if private_key.public_key().public_bytes_raw().hex() != actor["key"]:
            raise ValueError("Expected the original editor key")
        return _prepare(
            self._signer,
            self.base,
            actor["account"],
            private_key,
            req["insert"],
            req["remove"],
        )


class ConditionError(ValueError):
    """A local predicate check prevented signing. No edit was submitted."""

    def __init__(self, code: str, base: str):
        super().__init__(code)
        self.code = code
        self.base = base


@dataclass(frozen=True)
class Mutation:
    """A decision at one writer revision. Only unchanged has no transaction."""

    kind: Literal["insert", "replace", "delete", "unchanged"]
    base: str
    transaction: bytes | None


class TransactionClient:
    """Pin a node and use a dedicated bearer credential for transaction routes only."""

    def __init__(
        self, base_url: str, *, token: str, signer: str, timeout: float = 30.0
    ):
        url = httpx.URL(base_url)
        if not (
            url.host
            and (
                url.scheme == "https"
                or (
                    url.scheme == "http"
                    and url.host in ("127.0.0.1", "::1", "localhost")
                )
            )
            and url.raw_path == b"/"
            and not url.userinfo
            and not url.fragment
            and _hex(signer)
            and isinstance(token, str)
            and re.fullmatch("[!-~]+", token)
        ):
            raise ValueError("Invalid transaction origin, token or signer")
        self._endpoint = str(url.copy_with(path=_ENDPOINT))
        self._signer = signer
        self._token = token
        self._timeout = timeout

    def head(self) -> dict[str, Any]:
        """Get the current base and check the returned signer against the pin."""
        result = self._send(None)
        if result.get("signer") != self._signer or not _hex(result.get("base")):
            raise AIngleError(200, "Invalid transaction head or node signer")
        return result

    def lookup(self, subject: str, predicate: str) -> dict[str, Any]:
        """Read the values and base together from the pinned writer."""
        if not (_term(subject) and _term(predicate)):
            raise ValueError("Invalid lookup terms")
        result = self._send(
            _encode(dict(subject=subject, predicate=predicate)), lookup=True
        )
        try:
            if not (
                result.keys() == {"signer", "base", "values"}
                and result["signer"] == self._signer
                and _hex(result["base"])
                and isinstance(result["values"], list)
                and len(result["values"]) <= 64
            ):
                raise ValueError
            for value in result["values"]:
                _insertion(dict(subject=subject, predicate=predicate, object=value))
        except ValueError as exc:
            raise AIngleError(200, "Invalid transaction lookup") from exc
        return result

    def prepare_upsert(
        self, triple: dict[str, Any], *, account: str, private_key: Ed25519PrivateKey
    ) -> Mutation:
        """Read once, then sign an insert or exact replacement if needed."""
        return self._mutation(_insertion(triple), account, private_key)

    def prepare_compare_and_set(
        self,
        triple: dict[str, Any],
        expected: str | dict[str, str] | None,
        *,
        account: str,
        private_key: Ed25519PrivateKey,
    ) -> Mutation:
        """Require one exact value, or None for absence, before preparing a set."""
        row = _insertion(triple)
        if expected is not None:
            expected = _insertion(dict(row, object=expected))["object"]
        return self._mutation(
            row, account, private_key, conditional=True, expected=expected
        )

    def prepare_delete_if(
        self,
        subject: str,
        predicate: str,
        expected: str | dict[str, str],
        *,
        account: str,
        private_key: Ed25519PrivateKey,
    ) -> Mutation:
        """Sign a deletion only if the expected object is the sole value."""
        row = _insertion(dict(subject=subject, predicate=predicate, object=expected))
        return self._mutation(
            row,
            account,
            private_key,
            conditional=True,
            expected=row["object"],
            delete=True,
        )

    def _mutation(
        self,
        row: dict[str, Any],
        account: str,
        private_key: Ed25519PrivateKey,
        *,
        conditional: bool = False,
        expected: str | dict[str, str] | None = None,
        delete: bool = False,
    ) -> Mutation:
        snapshot = self.lookup(row["subject"], row["predicate"])
        base, values = snapshot["base"], snapshot["values"]
        if len(values) > 1:
            raise ConditionError("multiple_values", base)
        current = values[0] if values else None
        if conditional and current != expected:
            raise ConditionError("expected_mismatch", base)
        if not delete and current == row["object"]:
            return Mutation("unchanged", base, None)
        remove = []
        if values:
            old = dict(row, object=current)
            remove.append({"id": _fact_id(old), "subject": row["subject"]})
        body = self.prepare(
            base=base,
            account=account,
            private_key=private_key,
            insert=[] if delete else [row],
            remove=remove,
        )
        return Mutation(
            "delete" if delete else "replace" if values else "insert", base, body
        )

    def prepare(
        self,
        *,
        base: str,
        account: str,
        private_key: Ed25519PrivateKey,
        insert: list[dict[str, Any]] | None = None,
        remove: list[dict[str, str]] | None = None,
    ) -> bytes:
        """Sign locally. Save these immutable bytes before the first submit."""
        return _prepare(
            self._signer,
            base,
            account,
            private_key,
            [] if insert is None else insert,
            [] if remove is None else remove,
        )

    def prepare_replace(
        self,
        existing: dict[str, Any],
        new_object: str | dict[str, str],
        *,
        base: str,
        account: str,
        private_key: Ed25519PrivateKey,
    ) -> bytes:
        """Sign one atomic replacement at the revision where existing was read."""
        old = _insertion(existing)
        if old["object"] == new_object:
            raise ValueError("The replacement object must be different")
        return self.prepare(
            base=base,
            account=account,
            private_key=private_key,
            remove=[{"id": _fact_id(old), "subject": old["subject"]}],
            insert=[dict(old, object=new_object)],
        )

    def submit(self, request: bytes) -> dict[str, Any]:
        """Submit once and verify both signatures. Retry with exactly the same bytes."""
        req, ops = _check_request(request, self._signer)
        receipt = self._send(request, req["base"])
        try:
            _verify_action(receipt, self._signer, req, ops)
        except ValueError as exc:
            raise AIngleError(200, "Invalid transaction receipt") from exc
        return receipt

    def _send(
        self, body: bytes | None, base: str | None = None, *, lookup: bool = False
    ) -> dict[str, Any]:
        headers = {
            "Authorization": "Bearer " + self._token,
            "Accept-Encoding": "identity",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            with httpx.stream(
                "GET" if body is None else "POST",
                self._endpoint
                + ("/lookup" if lookup else "/head" if body is None else ""),
                headers=headers,
                content=body,
                timeout=self._timeout,
                follow_redirects=False,
                trust_env=False,
            ) as response:
                status = response.status_code
                if status != 200 and not (base is not None and status == 409):
                    raise AIngleError(status, "Transaction request rejected")
                limit = 4096 if body is None or status == 409 else 64 * 1024**2
                raw = bytearray()
                for chunk in response.iter_raw():
                    if len(raw) + len(chunk) > limit:
                        raise AIngleError(status, "Oversized transaction response")
                    raw.extend(chunk)
                try:
                    data = _decode(bytes(raw))
                except ValueError as exc:
                    raise AIngleError(status, "Invalid transaction response") from exc
        except httpx.HTTPError as exc:
            raise AIngleError(0, "Transaction transport failed") from exc
        if status == 409 and body is not None:
            if not (
                data.keys() == {"code", "base"}
                and data["code"] in ("conflict", "rebase_required")
                and _hex(data["base"])
                and (data["code"] == "conflict" or data["base"] != base)
            ):
                raise AIngleError(status, "Invalid transaction conflict")
            raise TransactionConflictError(
                data["code"], data["base"], body, self._signer
            )
        return data
