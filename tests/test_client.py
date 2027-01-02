import json

import httpx
import pytest

from aingle_sdk import AIngleClient, AIngleError, node_ref


@pytest.mark.parametrize(
    "value", ["false", False, 0, "0", "null", "", '{"node":"urn:x"}', node_ref("urn:x")]
)
def test_list_encodes_typed_filters(monkeypatch, value):
    def request(method, path, *, params, json):
        assert (method, path) == ("GET", "/api/v1/triples")
        assert params == {"object": expected, "offset": 0}
        return httpx.Response(200, json={"triples": [], "total": 0})

    expected = json.dumps(value)
    with AIngleClient() as client:
        monkeypatch.setattr(client._http, "request", request)
        assert client.list_triples(object=value, offset=0).total == 0


def test_query_reuses_cortex_display_names(monkeypatch):
    def request(method, path, *, params, json):
        assert json == {
            "subject": "urn:s",
            "predicate": "urn:p",
            "object": {"node": "urn:o"},
        }
        return httpx.Response(200, json={"matches": [], "total": 0})

    with AIngleClient() as client:
        monkeypatch.setattr(client._http, "request", request)
        client.query(subject="<urn:s>", predicate="<urn:p>", object=node_ref("<urn:o>"))


def test_redirect_is_an_error(monkeypatch):
    with AIngleClient() as client:
        monkeypatch.setattr(
            client._http, "request", lambda *a, **kw: httpx.Response(307)
        )
        with pytest.raises(AIngleError) as err:
            client.health()
        assert err.value.status == 307


def test_dag_provenance_matches_requested_key_and_action(monkeypatch):
    action, key = "a" * 64, "b" * 64
    row = dict(
        hash=action,
        parents=[],
        author="node",
        seq=1,
        timestamp="t",
        payload_type="insert",
        payload_summary="s",
        signed=True,
        signature_status="signed",
    )
    result = dict(valid=False, public_key=key, action_hash=action, detail="wrong key")

    def request(method, path, *, params, json):
        assert method == "GET"
        if path == "/api/v1/dag/history":
            assert params == {"subject": "urn:a+&ñ", "limit": 4}
            return httpx.Response(200, json=[row])
        assert path == f"/api/v1/dag/verify/{action}"
        assert params == {"public_key": key}
        return httpx.Response(200, json=result)

    with AIngleClient() as client:
        monkeypatch.setattr(client._http, "request", request)
        entry = client.dag_history("<urn:a+&ñ>", limit=4)[0]
        assert entry.signature_status == "signed"
        assert client.verify_dag_action(entry.hash, key).valid is False
        for change in (
            {"action_hash": key},
            {"public_key": action},
            {"valid": "false"},
        ):
            result.update(valid=True, public_key=key, action_hash=action)
            result.update(change)
            with pytest.raises(AIngleError):
                client.verify_dag_action(action, key)
        row.update(signature_status="unknown", signed=False)
        with pytest.raises(AIngleError):
            client.dag_history("urn:a+&ñ", limit=4)
        with pytest.raises(ValueError):
            client.verify_dag_action("../stats", key)
        with pytest.raises(ValueError):
            client.dag_history("urn:a", limit=0)
