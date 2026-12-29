"""Shared Studio wire-format checks. Keep history independent of signing extras."""

import re
from typing import Any

_IRI = re.compile(r'(?:https?://|urn:)[^<>"{}|\\^\x00-\x20]{1,1024}')


def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Repeated JSON key")
        result[key] = value
    return result


def iri(value: Any) -> bool:
    return isinstance(value, str) and len(value) <= 1024 and bool(_IRI.fullmatch(value))
