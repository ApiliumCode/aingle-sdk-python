"""
AIngle Cortex client.

A small, synchronous HTTP client for the AIngle Cortex REST API, the verifiable
memory cortex for AI agents. Built on httpx.
"""

from __future__ import annotations

import json as _json
import re
from typing import Any
from urllib.parse import quote

import httpx

from .types import (
    AIngleError,
    BatchInsertResult,
    CreateTriple,
    DagAction,
    DagVerification,
    Health,
    MemoryStats,
    PredicatesResult,
    QueryResult,
    RecallResult,
    RememberResponse,
    Stats,
    SubjectsResult,
    Triple,
    TripleList,
    Value,
    parse_batch_insert,
    parse_health,
    parse_memory_stats,
    parse_query_result,
    parse_recall_result,
    parse_stats,
    parse_triple,
    parse_triple_list,
)

DEFAULT_BASE_URL = "http://127.0.0.1:19090"
DEFAULT_TIMEOUT = 30.0


def _name(value: str) -> str:
    """Cortex renders named nodes as <name> but expects bare names in queries."""
    return value[1:-1] if value.startswith("<") and value.endswith(">") else value


def _value(value: Value) -> Value:
    if isinstance(value, dict):
        if value.keys() != {"node"} or not isinstance(value["node"], str):
            raise ValueError("Expected a single node IRI")
        return {"node": _name(value["node"])}
    return value


def _identifier(value: str) -> str:
    if value in ("", ".", ".."):
        raise ValueError("Expected a resource identifier")
    return quote(value, safe="")


class AIngleClient:
    """
    Client for the AIngle Cortex REST API.

    Example:
        ```python
        from aingle_sdk import AIngleClient

        client = AIngleClient()
        result = client.remember("note", {"text": "buy milk"}, tags=["todo"])
        hits = client.recall(text="milk")
        print(hits[0].data)
        ```
    """

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        token: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"

        self._http = httpx.Client(
            base_url=self.base_url,
            headers=headers,
            timeout=timeout,
        )

    def __enter__(self) -> AIngleClient:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def close(self) -> None:
        """Close the underlying HTTP connection pool."""
        self._http.close()

    # --- internal helpers -------------------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any | None = None,
    ) -> Any:
        clean_params = None
        if params is not None:
            clean_params = {k: v for k, v in params.items() if v is not None}

        try:
            response = self._http.request(
                method,
                path,
                params=clean_params,
                json=json,
            )
        except httpx.HTTPError as exc:  # network / transport failure
            raise AIngleError(0, str(exc)) from exc

        if not response.is_success:
            raise AIngleError(response.status_code, self._error_message(response))

        if response.status_code == 204 or not response.content:
            return None
        return response.json()

    @staticmethod
    def _error_message(response: httpx.Response) -> str:
        try:
            body = response.json()
        except ValueError:
            return response.text or response.reason_phrase
        if isinstance(body, dict):
            for key in ("message", "error", "detail"):
                val = body.get(key)
                if isinstance(val, str):
                    return val
        return response.text or response.reason_phrase

    # --- health & stats ---------------------------------------------------

    def health(self) -> Health:
        """GET /api/v1/health"""
        return parse_health(self._request("GET", "/api/v1/health"))

    def stats(self) -> Stats:
        """GET /api/v1/stats"""
        return parse_stats(self._request("GET", "/api/v1/stats"))

    # --- memory -----------------------------------------------------------

    def remember(
        self,
        entry_type: str,
        data: Any,
        *,
        tags: list[str] | None = None,
        importance: float = 0.0,
        embedding: list[float] | None = None,
    ) -> RememberResponse:
        """POST /api/v1/memory/remember"""
        body: dict[str, Any] = {
            "entry_type": entry_type,
            "data": data,
            "tags": tags or [],
            "importance": importance,
        }
        if embedding is not None:
            body["embedding"] = embedding
        raw = self._request("POST", "/api/v1/memory/remember", json=body)
        return RememberResponse(id=raw["id"])

    def recall(
        self,
        *,
        text: str | None = None,
        tags: list[str] | None = None,
        entry_type: str | None = None,
        min_importance: float | None = None,
        limit: int | None = None,
    ) -> list[RecallResult]:
        """POST /api/v1/memory/recall"""
        body: dict[str, Any] = {"tags": tags or []}
        if text is not None:
            body["text"] = text
        if entry_type is not None:
            body["entry_type"] = entry_type
        if min_importance is not None:
            body["min_importance"] = min_importance
        if limit is not None:
            body["limit"] = limit
        raw = self._request("POST", "/api/v1/memory/recall", json=body)
        return [parse_recall_result(r) for r in raw]

    def search(
        self,
        *,
        embedding: list[float],
        k: int,
        min_similarity: float = 0.0,
        entry_type: str | None = None,
        tags: list[str] | None = None,
    ) -> list[RecallResult]:
        """POST /api/v1/memory/search (vector / semantic search)"""
        body: dict[str, Any] = {
            "embedding": embedding,
            "k": k,
            "min_similarity": min_similarity,
        }
        if entry_type is not None:
            body["entry_type"] = entry_type
        if tags is not None:
            body["tags"] = tags
        raw = self._request("POST", "/api/v1/memory/search", json=body)
        return [parse_recall_result(r) for r in raw]

    def memory_stats(self) -> MemoryStats:
        """GET /api/v1/memory/stats"""
        return parse_memory_stats(self._request("GET", "/api/v1/memory/stats"))

    def forget(self, id: str) -> None:
        """DELETE /api/v1/memory/{id}"""
        self._request("DELETE", f"/api/v1/memory/{_identifier(id)}")

    # --- triples ----------------------------------------------------------

    def create_triple(self, subject: str, predicate: str, object: Value) -> Triple:
        """POST /api/v1/triples"""
        body = {
            "subject": _name(subject),
            "predicate": _name(predicate),
            "object": _value(object),
        }
        return parse_triple(self._request("POST", "/api/v1/triples", json=body))

    def list_triples(
        self,
        *,
        subject: str | None = None,
        predicate: str | None = None,
        object: Value | None = None,
        limit: int | None = None,
        offset: int | None = None,
    ) -> TripleList:
        """GET /api/v1/triples"""
        params: dict[str, Any] = {
            "subject": subject,
            "predicate": predicate,
            # URL filters are strings. JSON-quote literals such as "42" or
            # '{"node":"urn:x"}' so they do not become integers or links.
            "object": _json.dumps(_value(object), allow_nan=False)
            if object is not None
            else None,
            "limit": limit,
            "offset": offset,
        }
        return parse_triple_list(self._request("GET", "/api/v1/triples", params=params))

    def create_triples(self, triples: list[CreateTriple]) -> BatchInsertResult:
        """POST /api/v1/triples/batch"""
        body = {
            "triples": [
                {
                    "subject": _name(t.subject),
                    "predicate": _name(t.predicate),
                    "object": _value(t.object),
                }
                for t in triples
            ]
        }
        return parse_batch_insert(
            self._request("POST", "/api/v1/triples/batch", json=body)
        )

    def get_triple(self, id: str) -> Triple:
        """GET /api/v1/triples/{id}"""
        return parse_triple(self._request("GET", f"/api/v1/triples/{_identifier(id)}"))

    def delete_triple(self, id: str) -> None:
        """DELETE /api/v1/triples/{id}"""
        self._request("DELETE", f"/api/v1/triples/{_identifier(id)}")

    # --- query ------------------------------------------------------------

    def query(
        self,
        *,
        subject: str | None = None,
        predicate: str | None = None,
        object: Value | None = None,
        limit: int | None = None,
    ) -> QueryResult:
        """POST /api/v1/query"""
        body: dict[str, Any] = {}
        if subject is not None:
            body["subject"] = _name(subject)
        if predicate is not None:
            body["predicate"] = _name(predicate)
        if object is not None:
            body["object"] = _value(object)
        if limit is not None:
            body["limit"] = limit
        return parse_query_result(self._request("POST", "/api/v1/query", json=body))

    def subjects(
        self,
        *,
        predicate: str | None = None,
        limit: int | None = None,
    ) -> SubjectsResult:
        """GET /api/v1/query/subjects"""
        params = {
            "predicate": _name(predicate) if predicate is not None else None,
            "limit": limit,
        }
        raw = self._request("GET", "/api/v1/query/subjects", params=params)
        return SubjectsResult(
            subjects=list(raw.get("subjects", [])), total=raw.get("total", 0)
        )

    def predicates(
        self,
        *,
        subject: str | None = None,
        limit: int | None = None,
    ) -> PredicatesResult:
        """GET /api/v1/query/predicates"""
        params = {
            "subject": _name(subject) if subject is not None else None,
            "limit": limit,
        }
        raw = self._request("GET", "/api/v1/query/predicates", params=params)
        return PredicatesResult(
            predicates=list(raw.get("predicates", [])), total=raw.get("total", 0)
        )

    def dag_history(self, subject: str, *, limit: int = 50) -> list[DagAction]:
        """Read the most recent actions for a subject, newest first."""
        subject = _name(subject)
        if not subject.strip() or type(limit) is not int or limit < 1:
            raise ValueError("Expected a subject and positive history limit")
        rows = self._request(
            "GET", "/api/v1/dag/history", params={"subject": subject, "limit": limit}
        )
        if not isinstance(rows, list) or len(rows) > limit:
            raise AIngleError(200, "Invalid DAG history")
        actions = []
        for row in rows:
            if (
                not isinstance(row, dict)
                or not _hex32(row.get("hash"))
                or row.get("signature_status")
                not in ("signed", "unsigned", "unsigned_by_design")
                or row.get("signed") is not (row["signature_status"] == "signed")
            ):
                raise AIngleError(200, "Invalid DAG action summary")
            try:
                actions.append(
                    DagAction(
                        hash=row["hash"],
                        parents=row["parents"],
                        author=row["author"],
                        seq=row["seq"],
                        timestamp=row["timestamp"],
                        payload_type=row["payload_type"],
                        payload_summary=row["payload_summary"],
                        signed=row["signed"],
                        signature_status=row["signature_status"],
                        content_hash=row.get("content_hash"),
                    )
                )
            except KeyError as exc:
                raise AIngleError(200, "Incomplete DAG action summary") from exc
        return actions

    def verify_dag_action(self, action_hash: str, public_key: str) -> DagVerification:
        """Ask Cortex to check an action against an independently pinned public key."""
        if not _hex32(action_hash) or not _hex32(public_key):
            raise ValueError("Expected 64 hex digits for action hash and public key")
        action_hash, public_key = action_hash.lower(), public_key.lower()
        result = self._request(
            "GET",
            f"/api/v1/dag/verify/{action_hash}",
            params={"public_key": public_key},
        )
        if (
            not isinstance(result, dict)
            or type(result.get("valid")) is not bool
            or result.get("action_hash") != action_hash
            or result.get("public_key") != public_key
            or not isinstance(result.get("detail"), str)
            or not result["detail"]
        ):
            raise AIngleError(200, "Inconsistent DAG verification response")
        return DagVerification(
            valid=result["valid"],
            action_hash=action_hash,
            public_key=public_key,
            detail=result["detail"],
        )


def _hex32(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch("[a-fA-F0-9]{64}", value) is not None
