<img src="https://raw.githubusercontent.com/ApiliumCode/aingle/main/assets/aingle.svg" width="56" height="56" alt="AIngle">

# AIngle SDK for Python

Version 0.15.0 supports AIngle Córtex and Studio 0.15.0. Use
`AIngleClient` for the REST graph and operational memory, `HistoryClient` for
authenticated historical reads and the optional Connect producer for writes.

## Installation

Download the wheel and its SHA-256 checksum from [GitHub Releases](https://github.com/ApiliumCode/aingle-sdk-python/releases/tag/v0.15.0). Verify the checksum and install with Python 3.9 or later. REST and History clients
work without the `[connect]` extra.

```bash
python -m pip install "./aingle_sdk-0.15.0-py3-none-any.whl[connect]"
```

## Quick Start

```python
from aingle_sdk import AIngleClient

with AIngleClient() as client:
    saved = client.remember(
        "note",
        {"text": "Ada prefers dark roast coffee"},
        tags=["preference"],
        importance=0.7,
    )
    for hit in client.recall(tags=["preference"], limit=5):
        print(hit.relevance, hit.data)
```

## Read a Studio project's history

Ask the project operator for a private `.aingle-reader` grant with the
`memory` and/or `impact` scopes. Keep it outside source control and restrict
file access to the reader. Confirm the project signer over a trusted channel.
History uses a dedicated loopback listener. It does not need a Studio session
token or a Connect producer key.

```python
import json
from pathlib import Path
from aingle_sdk.history import HistoryClient

grant = json.loads(Path("/private/risk.aingle-reader").read_bytes())
history = HistoryClient.from_grant(grant)
base = history.head()["base"]
memory = history.memory("urn:agent:lab", base=base, target=base)
impact = history.impact("urn:evidence:abc", base=base, target=base, depth=4)
for entry in impact["decisions"]:
    print(entry["subject"], entry["path"])
if impact["truncated"] or impact["missing"]:
    print("Partial results or missing metadata", impact["missing"])
```

For credentials supplied by a secret manager, construct
`HistoryClient(port=port, signer=signer, key_id=key_id, secret=secret)`.
The signer and secret are lowercase hex strings of 32 bytes each. The client
uses only `http://127.0.0.1:<port>`. Each call authenticates its request with
a fresh nonce and checks the response MAC before decoding JSON. The MAC
authenticates the local service. Independent verification of an individual
signature requires its original evidence and a trusted key.

Use the current `base` and an earlier `target` hash to inspect an earlier state.
The default `limit` is 32 records (1–128). Impact walks at most `depth` hops
(1–8, default 4). Each path lists row IDs from the evidence to a dependent
decision, action or outcome. The client checks the project and revision
bindings, public fields, size limits and path links. A stale base can return
409. Fetch a fresh head and explicitly choose whether to retain the target.
Check the grant on 401 or 403 and back off on 429. Rejected calls raise
`AIngleError` without including the remote response body.

## Send signed evidence to Studio

Enable Connect on an editable Studio project. Register your producer's public
Ed25519 key under the source name `lab` with the operator. Supply your own
`Ed25519PrivateKey` from `cryptography` to this function. Only the body and
signature travel to the webhook.

```python
from aingle_sdk.connect import sign_event, send_event


def record_decision(private_key, port=48189):
    event = {
        "source": "lab",
        "id": "d1",
        "kind": "decision",
        "agent": "urn:agent:lab",
        "occurredAt": "2026-12-29T10:00:00Z",
        "summary": "Review approved",
        "dependsOn": ["urn:evidence:abc"],
    }
    signed = sign_event(event, private_key)
    receipt = send_event(signed, port=port)
    return receipt.action, receipt.duplicate
```

- Studio retains the exact body in history. Keep secrets, document contents and
  personal data out of events. A correction uses a new ID, `kind="correction"`
  and `supersedes` set to the old subject. REST `forget()` only affects memory.
- An optional `relations` list adds one to four signed RDF links. For example,
  use `{"predicate": "urn:aingle:relation:v1:paidBy", "object": "urn:aingle:entity:v1:bank:Account:" + opaque_id}`
  for source `bank`. Supply a pseudonymous identifier of 64 lowercase hex
  characters. Each predicate must be unique. The SDK signs the supplied
  identifiers as given. Use the Connect observer to pseudonymize source fields.
  Only `dependsOn` expresses evidence dependencies for impact analysis.
- A Studio observer with an approved cross-source mapping can also emit
  `urn:aingle:shared:v1:<scope>:<Entity>:<digest>`. The scope and digest each
  contain 64 lowercase hexadecimal characters. The SDK checks the format and
  signs the link as supplied. Studio controls approval. Keep the correlation
  secret out of the event.
- `sign_event` accepts a dictionary or exact UTF-8 JSON bytes up to 16 KiB.
  The signature covers `b"aingle-connect-v1\n"` followed by the body. The
  immutable `SignedEvent` carries `body`, lowercase hex `signature`, `subject`
  and the BLAKE3 `digest`. Use `signed.verify(trusted_public_key)` to check a
  detached signature, including after reconstructing `SignedEvent(body, signature)`.
- `send_event` makes one POST to `http://127.0.0.1:<port>/v1/events`, with no
  environment proxy or redirects. A 201 receipt indicates a new event and a
  200 receipt indicates a duplicate. The SDK checks the subject and digest,
  the action hash format and the status against the duplicate flag. This
  acknowledgement alone cannot prove inclusion in a signed workspace history.
  Inspect memory, impact and revision evidence in Studio.
- On a disconnect, 5xx or `409 conflict`, back off and call `send_event` again
  with the **same signed object**. For retries across restarts, preserve
  `signed.body` and `signed.signature` securely before the first attempt.
  `409 collision` indicates a reused ID with different evidence. Investigate
  `witnessConflict` separately. Invalid input raises `ValueError`. HTTP and
  receipt errors raise `AIngleError` with `status` and `message`. A transport
  failure has status zero.

## Configuration

| Parameter  | Type            | Default                     | Description                          |
|------------|-----------------|-----------------------------|--------------------------------------|
| `base_url` | `str`           | `http://127.0.0.1:19090`    | AIngle Cortex base URL.              |
| `token`    | `str` or `None` | `None`                      | Optional bearer token for a namespace. |
| `timeout`  | `float`         | `30.0`                      | Request timeout in seconds.          |

Pass a token when a namespace requires authentication:

```python
client = AIngleClient(base_url="https://cortex.example.com", token="my-token")
```

## API Reference

All REST methods are synchronous and raise `AIngleError(status, message)` on any
non-2xx response.

### Health and stats

| Method           | Description                            |
|------------------|----------------------------------------|
| `health()`       | Service health and component status.   |
| `stats()`        | Graph and server statistics.           |

### Memory

| Method                                                  | Description                              |
|---------------------------------------------------------|------------------------------------------|
| `remember(entry_type, data, *, tags, importance, embedding)` | Store a memory, returns `{ id }`.   |
| `recall(*, text, tags, entry_type, min_importance, limit)`   | Recall memories by text or tags.    |
| `search(*, embedding, k, min_similarity, entry_type, tags)`  | Vector / semantic search.           |
| `memory_stats()`                                        | Short and long term memory counts.       |
| `forget(id)`                                            | Delete a memory by id.                   |

Vector search reads long-term memory. Recently remembered short-term entries
may appear in `recall()` before they appear in `search()`.

### Triples (semantic graph)

The triple `object` is an untagged value: `str`, `int`, `float`, `bool`, or a
node reference `{"node": "http://example.org/thing"}`. Use the `node_ref`
helper to build a node reference.
List filters preserve literal types, so `"42"`, `42`, `'{"node":"urn:x"}'`
and `node_ref("urn:x")` are distinct. You can reuse the `<name>` form returned
by Cortex in patterns and node references.

```python
from aingle_sdk import node_ref

client.create_triple("ada", "likes", "coffee")
client.create_triple("ada", "knows", node_ref("http://example.org/grace"))
```

| Method                                                       | Description                       |
|--------------------------------------------------------------|-----------------------------------|
| `create_triple(subject, predicate, object)`                  | Insert one triple.                |
| `create_triples(triples)`                                   | Insert a list of `CreateTriple` objects. |
| `list_triples(*, subject, predicate, object, limit, offset)` | List triples with filters.        |
| `get_triple(id)`                                             | Fetch a triple by id.             |
| `delete_triple(id)`                                          | Delete a triple by id.            |

### Query

| Method                                          | Description                          |
|-------------------------------------------------|--------------------------------------|
| `query(*, subject, predicate, object, limit)`   | Pattern match over triples.          |
| `subjects(*, predicate, limit)`                 | Distinct subjects, optional filter.  |
| `predicates(*, subject, limit)`                 | Distinct predicates, optional filter. |

## Error handling

```python
from aingle_sdk import AIngleClient, AIngleError

client = AIngleClient()
try:
    client.get_triple("does-not-exist")
except AIngleError as err:
    print(err.status, err.message)
```

## Development

```bash
# Install dev dependencies.
python -m pip install -e ".[connect,dev]"

# Run tests.
python -m pytest
AINGLE_CORTEX_BIN=/path/to/aingle-cortex python -m pytest tests/test_cortex.py

# Type checking.
mypy src

# Linting.
ruff check src tests
ruff format --check src tests
python -m build
```

The live REST test launches its own loopback process and temporary database.
It skips when `AINGLE_CORTEX_BIN` is unset. The other tests use the shared
public signature vector and an isolated local HTTP server.

## License

This SDK remains under [Apache 2.0](LICENSE). You can use it in commercial applications. AIngle Community 0.17 uses [MPL 2.0](https://www.mozilla.org/MPL/2.0/) for the engine. Separate Enterprise modules and services are offered by contract. Earlier engine releases keep their original terms.

## Links

- [AIngle Core](https://github.com/ApiliumCode/aingle)
- [Documentation](https://docs.apilium.com)
