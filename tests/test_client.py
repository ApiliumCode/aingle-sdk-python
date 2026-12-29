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
