<img src="https://raw.githubusercontent.com/ApiliumCode/aingle/main/assets/aingle.svg" width="56" height="56" alt="AIngle">

# AIngle SDK for Python

This 1.0.0rc1 client targets Córtex and Studio 1.0.0-rc.1. Use
`AIngleClient` for the REST graph and operational memory, `HistoryClient` for
authenticated historical reads and the optional Connect producer for writes.
Install the transactions extra for signed writes and receipt verification.

## Installation

Download the wheel and verify its SHA-256 from the [RC1 release](https://github.com/ApiliumCode/aingle-sdk-python/releases/tag/v1.0.0-rc.1). Install it with `python -m pip install "./aingle_sdk-1.0.0rc1-py3-none-any.whl[transactions]"`.

From the candidate checkout with Python 3.9 or later, run

```bash
python -m pip install ".[connect,transactions]"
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

## Check the provenance of a graph subject

Call `dag_history` on the REST client to read the newest DAG actions first. Pass either a bare subject or the subject returned by a triple query. Supply a trusted Ed25519 public key from your configuration as 64 hex digits.

```python
with AIngleClient() as client:
    for row in client.dag_history("urn:order:7", limit=10):
        if row.signature_status == "signed":
            check = client.verify_dag_action(row.hash, pinned_key)
            print(row.hash, check.valid)
```

A `signed` entry carries a signature. The check asks Córtex to verify that action against the supplied key. The SDK rejects a response for a different action or key. A false result means the signature check failed. This is a server verdict. Independent verification requires the signed payload from `GET /api/v1/dag/action/{hash}`. Treat the displayed summary as descriptive text.

## Submit a signed graph transaction

Install with `python -m pip install ".[transactions]"` from this checkout.
Ask the operator for the transaction origin, a dedicated bearer token, the
node's independently confirmed Ed25519 public key (64 lowercase hex characters)
and an editor account bound to your public key. Keep your Ed25519 private key
local. The client accepts HTTPS or loopback HTTP, disables environment proxies
and never follows redirects. Only transaction routes receive the token.

To replace one known fact at its original revision, prepare the signed request
in one line. The helper computes the original fact ID, preserves the subject
and predicate, and rejects an unchanged object. It returns immutable bytes
without contacting the node.

```python
body = client.prepare_replace(old, new_object, base=base, account="alice", private_key=key)
```

This example transfers ownership and allows one optional retry.

```python
from aingle_sdk.transactions import (
    TransactionClient, TransactionConflictError, verify_receipt,
)


def replace_owner(origin, token, node_key, private_key, base, save_pending,
                  *, allow_rebase=False):
    client = TransactionClient(origin, token=token, signer=node_key)
    old = {"subject": "urn:project:Atlas", "predicate": "urn:example:owner",
           "object": {"node": "urn:person:Ana"}}
    body = client.prepare_replace(
        old, {"node": "urn:person:Luis"},
        base=base, account="alice", private_key=private_key,
    )
    save_pending(body)
    try:
        receipt = client.submit(body)
    except TransactionConflictError as err:
        if err.code != "rebase_required" or not allow_rebase:
            raise
        body = err.rebase(private_key=private_key)
        save_pending(body)
        receipt = client.submit(body)  # At most one explicit rebase.
    return verify_receipt(receipt, body, signer=node_key), receipt
```

- For a batch, call `client.prepare(base=base, account=account, private_key=key,
  insert=rows, remove=deletions)`. Build each deletion with
  `{"id": fact_id(old), "subject": old["subject"]}` using `fact_id` from
  `aingle_sdk.transactions`.
- Supply the base hash of the state you edited. For a fresh insertion, use
  `client.head()["base"]` and omit `remove`. The client checks the returned
  signer against the configured pin. The head itself is a server response.
- Supply a `cryptography` Ed25519PrivateKey. Each object is a string literal
  or a single `{"node": "..."}` reference. Each deletion names the original
  subject and fact ID. The SDK signs ordered deletions followed by ordered
  insertions. Each fact may appear once. The request limit is 50,000 changes
  and 32 MiB of JSON. Each term must contain 1–65,535 UTF-8 bytes with no NUL.
  Use Studio for protected events, approvals and SHACL validation.
- Implement `save_pending` as a durable private write of the exact request
  bytes before each submission. If a response is lost, call
  `client.submit(saved_bytes)` again, including after a restart. A replay
  returns the original action with `replayed=True`. A new base creates a
  different signed request. The client never retries or re-signs automatically.
- A 409 `conflict` requires review. Only `rebase_required` allows the original
  editor to sign the same operations at the returned base. Enable this only
  if independent changes cannot invalidate other assumptions your edit made.
  The server checks the edited subject and predicate pairs, including transient
  changes. It cannot infer other facts your application read.
- `submit` checks the saved editor signature, exact ordered operations, author,
  parent, action hash and pinned node signature. Keep the receipt and request
  together. `verify_receipt(receipt, saved_bytes, signer=node_key)` repeats
  these checks offline and returns the verified action hash. It raises
  `ValueError` on failure. The signatures cover the action. The replay flag
  and current head are separate server claims.
- Invalid input raises `ValueError`. Transport errors raise `AIngleError` with
  status zero. HTTP rejection and invalid receipts also raise `AIngleError`
  with the response status. `TransactionConflictError` exposes `code` and `base`.

### Signed upsert and conditional edits

Each helper reads once with `client.lookup(subject, predicate)` and prepares
a signed edit. Use the transaction client and durable save function above
to save the bytes before submitting.

```python
row = {"subject": "urn:project:Atlas", "predicate": "urn:example:owner",
       "object": {"node": "urn:person:Luis"}}
editor = {"account": "alice", "private_key": private_key}
plan = client.prepare_upsert(row, **editor)
if plan.transaction is not None:
    save_pending(plan.transaction)
    receipt = client.submit(plan.transaction)
```

`plan.kind` is `insert` for absence or `replace` for one different value.
Equal values return `unchanged` with the observed `plan.base`, no transaction
and no receipt. For an exact precondition, use
`client.prepare_compare_and_set(row, expected, **editor)` with a literal,
a node or `None` for absence. To delete only a matching value, use
`client.prepare_delete_if(subject, predicate, expected, **editor)`.
A literal and a node with identical text differ. A mismatch or multiple
values raise `ConditionError` with `code` set to `expected_mismatch` or
`multiple_values` before signing, even if the desired value is present.

A lookup requires a writer grant for the subject prefix and exact predicate.
The writer disables lookup by default. It returns up to 64 values and the base
from a single read. Treat the values as a server response. The verified receipt
covers the signed edit at that base.

After a stale rejection, review and prepare again with a fresh lookup, even for
`rebase_required`. Never rebase these conditional edits. If delivery is uncertain,
first reconcile by resubmitting the exact saved transaction.

To test on an idle disposable writer, configure the writer with
`AINGLE_TX_LOOKUP_GRANTS=[{"subject_prefix":"urn:sdk:upsert:","predicate":"urn:status"}]`
and run `python examples/live_upserts.py`
with the same five transaction environment variables listed below.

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
| `dag_history(subject, *, limit=50)` | List recent DAG actions for one subject. |
| `verify_dag_action(action_hash, public_key)` | Ask Córtex to check a signature against a trusted key. |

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
python -m pip install -e ".[connect,transactions,dev]"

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
public signature vectors and isolated HTTP tests.

To exercise a disposable transaction-enabled writer, set `AINGLE_TX_URL`
(origin only), `AINGLE_TX_TOKEN`, `AINGLE_TX_SIGNER`, `AINGLE_TX_ACCOUNT` and
`AINGLE_TX_SEED` (32-byte test editor seed in hex) in the process environment.
Run `python examples/live_transactions.py` with no concurrent writers. It
creates a unique subject, replaces the value, replays both requests and
checks the verified action hashes and unchanged head. It leaves the signed
test changes in that writer's history.

With the same disposable setup, run `python examples/live_conflicts.py` to
test a stale replacement and an independent edit. The example changes one
value and restores it, confirms the competing edit still conflicts, then
explicitly re-signs the independent edit once. It adds four signed revisions.

## License

This SDK remains under [Apache 2.0](LICENSE). You can use it in commercial applications. AIngle Community 0.17 uses [MPL 2.0](https://www.mozilla.org/MPL/2.0/) for the engine. Separate Enterprise modules and services are offered by contract. Earlier engine releases keep their original terms.

## Links

- [AIngle Core](https://github.com/ApiliumCode/aingle)
- [Documentation](https://docs.apilium.com)
