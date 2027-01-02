import copy
import json
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
from blake3 import blake3
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aingle_sdk import AIngleError
from aingle_sdk.transactions import (
    ConditionError,
    Mutation,
    TransactionClient,
    TransactionConflictError,
    fact_id,
    verify_receipt,
)

VECTOR = json.loads(Path(__file__).with_name("transaction-vector.json").read_bytes())
PIN = VECTOR["signer"]
REQUEST = VECTOR["request"]
BODY = json.dumps(REQUEST).encode()
RECEIPT = VECTOR["receipt"]
BASE = REQUEST["base"]
NEXT = RECEIPT["action"]["hash"]
EDITOR = Ed25519PrivateKey.generate()
CLIENT = TransactionClient("http://127.0.0.1:19090", token="test-token", signer=PIN)


def test_real_cortex_receipt_and_fact_id():
    assert verify_receipt(RECEIPT, BODY, signer=PIN) == NEXT
    assert verify_receipt(dict(RECEIPT, replayed=True), BODY, signer=PIN) == NEXT
    old = dict(REQUEST["insert"][0], object={"node": "urn:person:Ana"})
    assert fact_id(old) == REQUEST["remove"][0]["id"]
    assert fact_id(dict(old, object="urn:person:Ana")) != fact_id(old)


@pytest.mark.parametrize(
    "path,value",
    [
        ("signer", "00" * 32),
        ("request.base", "00" * 32),
        ("request.actor.account", "someone"),
        ("request.actor.key", "11" * 32),
        ("request.actor.signature.0", True),
        ("request.remove.0.subject", "urn:other"),
        ("request.remove.0.id", "aa" * 32),
        ("request.insert.1.object", "other"),
        ("receipt.replayed", 1),
        ("receipt.action.hash", "00" * 32),
        ("receipt.action.parents", []),
        ("receipt.action.seq", 2.0),
        ("receipt.action.timestamp", "2027-01-02T00:00:00Z"),
        ("receipt.action.author", "<user:other>"),
        ("receipt.action.verification.public_key", "00" * 32),
        ("receipt.action.verification.signature", "00" * 64),
        ("receipt.action.verification.spec", "other"),
        ("receipt.action.verification.canonical.payload_json", "{}"),
        ("receipt.action.verification.canonical.author_json", "{}"),
        ("receipt.action.verification.canonical.parents", [NEXT]),
        ("receipt.action.verification.canonical.seq", False),
    ],
)
def test_tampering(path, value):
    vector = copy.deepcopy(VECTOR)
    parent = vector
    *parts, last = path.split(".")
    for part in parts:
        parent = parent[int(part) if part.isdigit() else part]
    parent[int(last) if last.isdigit() else last] = value
    with pytest.raises(ValueError):
        verify_receipt(
            vector["receipt"],
            json.dumps(vector["request"]).encode(),
            signer=vector["signer"],
        )


def prepare(**changes):
    params = dict(
        base=BASE,
        account="alice",
        private_key=EDITOR,
        insert=REQUEST["insert"],
        remove=REQUEST["remove"],
    )
    return CLIENT.prepare(**{**params, **changes})


def test_sign_in_wire_order_without_mutating_caller():
    rows = [dict(reversed(list(row.items()))) for row in REQUEST["insert"]]
    request = json.loads(prepare(insert=rows))
    assert request["insert"] == rows
    assert list(rows[0])[0] == "object"
    ops = json.loads(RECEIPT["action"]["verification"]["canonical"]["payload_json"])[
        "Batch"
    ]["ops"][:-1]
    raw = json.dumps(ops, ensure_ascii=False, separators=(",", ":")).encode()
    message = "\n".join(
        (
            "aingle-user-v1",
            PIN,
            BASE,
            "alice",
            request["actor"]["key"],
            blake3(raw).hexdigest(),
        )
    )
    EDITOR.public_key().verify(
        bytes(request["actor"]["signature"]), blake3(message.encode()).digest()
    )


@pytest.mark.parametrize(
    "change",
    [
        {"account": "ab\ncd"},
        {"base": BASE.upper()},
        {"insert": [], "remove": []},
        {"insert": [dict(REQUEST["insert"][0], object=3)]},
        {"insert": [dict(REQUEST["insert"][0], object="")]},
        {"insert": [dict(REQUEST["insert"][0], object="x\0y")]},
        {"insert": [dict(REQUEST["insert"][0], object="é" * 32768)]},
        {"insert": [REQUEST["insert"][0]] * 50001},
        {"insert": [dict(REQUEST["insert"][0], provenance={})]},
        {"insert": [dict(REQUEST["insert"][0], object={"node": "urn:x", "extra": 1})]},
        {"insert": [REQUEST["insert"][0]] * 2},
        {"insert": [dict(REQUEST["insert"][0], object={"node": "urn:person:Ana"})]},
        {"insert": [dict(REQUEST["insert"][0], predicate="urn:aingle:studio:shacl")]},
        {"insert": [dict(REQUEST["insert"][0], subject="urn:aingle:event:v1:x")]},
        {"remove": REQUEST["remove"] * 2},
        {"remove": [{"id": BASE}]},
        {"remove": [{"id": "x", "subject": "urn:y"}]},
    ],
)
def test_invalid_input(change):
    with pytest.raises(ValueError):
        prepare(**change)


@pytest.fixture
def endpoint(monkeypatch):
    responses, requests = [], []

    def handler(request):
        requests.append(request)
        assert request.headers["Authorization"] == "Bearer test-token"
        suffix = "/head" if request.method == "GET" else ""
        if request.method == "POST" and b'"actor"' not in request.content:
            suffix = "/lookup"
            assert request.headers["Content-Type"] == "application/json"
            assert json.loads(request.content) == {
                "subject": "urn:s",
                "predicate": "urn:p",
            }
        assert request.url.path == "/api/v1/transactions" + suffix
        result = responses.pop(0)
        if result is None:
            raise httpx.ReadError("Connection lost")
        return httpx.Response(
            result.status_code,
            headers=result.headers,
            stream=httpx.ByteStream(result.content),
        )

    @contextmanager
    def mock_stream(*args, **kwargs):
        assert kwargs["trust_env"] is False
        assert kwargs["follow_redirects"] is False
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            kwargs.pop("trust_env")
            with client.stream(*args, **kwargs) as response:
                yield response

    monkeypatch.setattr(httpx, "stream", mock_stream)
    yield responses, requests


def test_exact_replay_after_lost_response(endpoint):
    responses, requests = endpoint
    responses.extend(
        [
            httpx.Response(200, json={"base": BASE, "signer": PIN}),
            None,
            httpx.Response(200, json=dict(RECEIPT, replayed=True)),
        ]
    )
    assert CLIENT.head()["base"] == BASE
    with pytest.raises(AIngleError) as error:
        CLIENT.submit(BODY)
    assert error.value.status == 0
    assert CLIENT.submit(BODY)["replayed"]
    assert requests[1].content == requests[2].content == BODY


ROW = dict(subject="urn:s", predicate="urn:p", object={"node": "urn:v"})
PARAMS = dict(account="alice", private_key=EDITOR)


def snapshot(values, **changes):
    data = {"base": BASE, "signer": PIN, "values": values, **changes}
    return httpx.Response(200, json=data)


def test_upsert_exact_edits_and_stale_delivery(endpoint):
    responses, requests = endpoint
    responses.extend(
        [
            snapshot([]),
            snapshot([]),
            snapshot(["urn:v"]),
            snapshot([ROW["object"]]),
            snapshot([ROW["object"]]),
            httpx.Response(409, json={"base": NEXT, "code": "rebase_required"}),
        ]
    )
    insert = CLIENT.prepare_upsert(ROW, **PARAMS)
    assert insert == Mutation("insert", BASE, prepare(insert=[ROW], remove=[]))
    assert CLIENT.prepare_compare_and_set(ROW, None, **PARAMS) == insert
    old = dict(ROW, object="urn:v")
    replace = CLIENT.prepare_compare_and_set(ROW, "urn:v", **PARAMS)
    assert replace == Mutation(
        "replace", BASE, CLIENT.prepare_replace(old, ROW["object"], base=BASE, **PARAMS)
    )
    assert CLIENT.prepare_upsert(ROW, **PARAMS) == Mutation("unchanged", BASE, None)
    delete = CLIENT.prepare_delete_if("urn:s", "urn:p", ROW["object"], **PARAMS)
    removal = {"id": fact_id(ROW), "subject": "urn:s"}
    assert delete == Mutation("delete", BASE, prepare(insert=[], remove=[removal]))
    with pytest.raises(TransactionConflictError) as error:
        CLIENT.submit(replace.transaction)
    assert error.value.code == "rebase_required"
    assert len(requests) == 6 and requests[-1].content == replace.transaction


@pytest.mark.parametrize(
    "values,expected,code",
    [
        ([], "missing", "expected_mismatch"),
        ([ROW["object"]], None, "expected_mismatch"),
        ([ROW["object"]], "urn:v", "expected_mismatch"),
        (["urn:v", ROW["object"]], "urn:v", "multiple_values"),
    ],
)
def test_preconditions_checked_before_noop(endpoint, values, expected, code):
    responses, requests = endpoint
    responses.append(snapshot(values))
    with pytest.raises(ConditionError) as error:
        CLIENT.prepare_compare_and_set(ROW, expected, **PARAMS)
    assert error.value.code == code and error.value.base == BASE
    assert len(requests) == 1


@pytest.mark.parametrize(
    "response",
    [
        snapshot([], signer=NEXT),
        snapshot([], base=""),
        snapshot(None),
        snapshot([None]),
        snapshot([{"node": "x", "extra": False}]),
        snapshot(["x"] * 65),
        snapshot([], extra=True),
        httpx.Response(409, json={"base": NEXT, "code": "rebase_required"}),
        httpx.Response(403, json={"error": "private"}),
    ],
)
def test_lookup_rejects_bad_snapshot(endpoint, response):
    responses, requests = endpoint
    responses.append(response)
    with pytest.raises(AIngleError) as error:
        CLIENT.prepare_upsert(ROW, **PARAMS)
    assert not isinstance(error.value, TransactionConflictError)
    assert len(requests) == 1


def test_ambiguous_upsert_and_wrong_delete_leave_values_alone(endpoint):
    responses, requests = endpoint
    responses.extend([snapshot([ROW["object"], "other"]), snapshot(["urn:v"])])
    with pytest.raises(ConditionError, match="multiple_values"):
        CLIENT.prepare_upsert(ROW, **PARAMS)
    with pytest.raises(ConditionError, match="expected_mismatch"):
        CLIENT.prepare_delete_if("urn:s", "urn:p", ROW["object"], **PARAMS)
    assert len(requests) == 2


def test_upsert_rejects_invalid_input_without_io(endpoint):
    for bad in [None, 123, {}, {"node": ""}]:
        with pytest.raises(ValueError):
            CLIENT.prepare_upsert(dict(ROW, object=bad), **PARAMS)
        with pytest.raises(ValueError):
            CLIENT.prepare_delete_if("urn:s", "urn:p", bad, **PARAMS)
    assert not endpoint[1]


@pytest.mark.parametrize("code", ["conflict", "rebase_required"])
def test_only_explicit_rebase_of_independent_edit(endpoint, code):
    responses, requests = endpoint
    responses.append(httpx.Response(409, json={"base": NEXT, "code": code}))
    body = prepare()
    with pytest.raises(TransactionConflictError) as error:
        CLIENT.submit(body)
    conflict = error.value
    assert conflict.code == code and conflict.base == NEXT
    with pytest.raises(ValueError):
        conflict.rebase(private_key=Ed25519PrivateKey.generate())
    if code == "conflict":
        with pytest.raises(ValueError):
            conflict.rebase(private_key=EDITOR)
    else:
        retry = conflict.rebase(private_key=EDITOR)
        assert retry == prepare(base=NEXT)
        assert retry != body
    assert len(requests) == 1


@pytest.mark.parametrize(
    "status,data",
    [
        (307, {}),
        (403, {"error": "private text"}),
        (201, RECEIPT),
        (409, {"code": "rebase_required", "base": BASE}),
        (409, {"code": "rebase_required", "base": "invalid"}),
        (409, {"code": "unknown", "base": NEXT}),
        (200, {"action": None, "replayed": False}),
    ],
)
def test_no_redirect_or_retry_or_unverified_success(endpoint, status, data):
    responses, requests = endpoint
    responses.append(
        httpx.Response(status, json=data, headers={"Location": "/elsewhere"})
    )
    with pytest.raises(AIngleError) as error:
        CLIENT.submit(BODY)
    assert not isinstance(error.value, TransactionConflictError)
    assert error.value.status == status
    assert "private text" not in str(error.value)
    assert len(requests) == 1


def test_reject_wrong_pin_and_duplicate_fields(endpoint):
    responses, requests = endpoint
    responses.append(httpx.Response(200, json={"signer": BASE, "base": BASE}))
    with pytest.raises(AIngleError):
        CLIENT.head()
    with pytest.raises(ValueError):
        CLIENT.submit(BODY[:-1] + b',"insert":[]}')
    with pytest.raises(ValueError):
        CLIENT.submit(json.dumps(dict(REQUEST, base=NEXT)).encode())
    assert len(requests) == 1


def test_conflict_for_current_base_does_not_allow_resigning(endpoint):
    responses, _ = endpoint
    responses.append(httpx.Response(409, json={"base": BASE, "code": "conflict"}))
    with pytest.raises(TransactionConflictError) as error:
        CLIENT.submit(prepare())
    with pytest.raises(ValueError):
        error.value.rebase(private_key=EDITOR)


def test_another_valid_request_cannot_claim_this_receipt():
    with pytest.raises(ValueError):
        verify_receipt(
            RECEIPT, prepare(account=REQUEST["actor"]["account"]), signer=PIN
        )


@pytest.mark.parametrize(
    "origin",
    [
        "http://example.org",
        "https://alice:secret@example.org",
        "https://example.org/api",
        "https://example.org?x=y",
        "https://example.org#fragment",
        "file:///tmp/x",
    ],
)
def test_bad_origin(origin):
    with pytest.raises(ValueError):
        TransactionClient(origin, token="test", signer=PIN)


@pytest.mark.parametrize("token", ["", "abc\nDEF", "text with spaces"])
def test_bad_token(token):
    with pytest.raises(ValueError):
        TransactionClient("https://example.org", token=token, signer=PIN)


def test_prepare_replace_preserves_the_exact_fact_and_signs_one_batch():
    old = dict(REQUEST["insert"][0], object={"node": "urn:person:Ana"})
    new = {"node": "urn:person:Luis"}
    body = CLIENT.prepare_replace(
        old, new, base=BASE, account="alice", private_key=EDITOR
    )
    assert isinstance(body, bytes)
    assert body == prepare(insert=[REQUEST["insert"][0]])
    old["object"]["node"] = "urn:person:someone"
    new["node"] = "urn:person:else"
    assert json.loads(body)["insert"] == [REQUEST["insert"][0]]
    assert json.loads(body)["remove"] == REQUEST["remove"]


def test_replace_distinguishes_literal_and_named_node():
    old = dict(REQUEST["insert"][0], object="urn:person:Luis")
    new = {"node": old["object"]}
    body = CLIENT.prepare_replace(
        old, new, base=BASE, account="alice", private_key=EDITOR
    )
    assert json.loads(body)["remove"] == [
        {"id": fact_id(old), "subject": old["subject"]}
    ]
    assert json.loads(body)["insert"] == [REQUEST["insert"][0]]


@pytest.mark.parametrize("old", REQUEST["insert"])
def test_replace_rejects_noop(old):
    with pytest.raises(ValueError, match="different"):
        CLIENT.prepare_replace(
            old,
            copy.deepcopy(old["object"]),
            base=BASE,
            account="alice",
            private_key=EDITOR,
        )


@pytest.mark.parametrize(
    "old,new",
    [
        ({"subject": "urn:x"}, "value"),
        (dict(REQUEST["insert"][0], id=BASE), "value"),
        (REQUEST["insert"][0], {"node": "urn:new", "predicate": "urn:override"}),
        (REQUEST["insert"][0], None),
    ],
)
def test_replace_rejects_invalid_facts(old, new):
    with pytest.raises(ValueError):
        CLIENT.prepare_replace(old, new, base=BASE, account="alice", private_key=EDITOR)
