"""Optional live test. Each run owns a new process and an empty database."""

import os
import socket
import subprocess
import time
from pathlib import Path

import httpx
import pytest

from aingle_sdk import AIngleClient, AIngleError, CreateTriple, node_ref


@pytest.fixture
def cortex(tmp_path):
    binary = os.environ.get("AINGLE_CORTEX_BIN")
    if not binary:
        pytest.skip("Set AINGLE_CORTEX_BIN to run the Cortex 0.15 contract")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with subprocess.Popen(
        [
            str(Path(binary).resolve(strict=True)),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--db",
            str(tmp_path / "test.sled"),
        ],
        cwd=tmp_path,
    ) as proc:
        try:
            with AIngleClient(f"http://127.0.0.1:{port}") as client:
                for _ in range(100):
                    if proc.poll() is not None:
                        pytest.fail(f"Cortex exited with code {proc.returncode}")
                    try:
                        client.health()
                        break
                    except AIngleError as exc:
                        if exc.status:
                            raise
                        time.sleep(0.1)
                else:
                    pytest.fail("Cortex did not start")
                yield client
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()


def test_real_cortex(cortex):
    assert cortex.health().status
    assert cortex.stats().graph.triple_count == 0
    values = [
        "true",
        True,
        "42",
        42,
        "4.5",
        4.5,
        "null",
        '"quoted"',
        '{"node":"urn:x"}',
        node_ref("urn:x"),
        "東京 · á & +",
    ]
    batch = cortex.create_triples(
        [CreateTriple("urn:sample", "urn:field", value) for value in values]
    )
    assert batch.total == len(values)
    assert batch.duplicates == 0
    assert len(batch.inserted) == len(values)
    rows = {row.id: row for row in batch.inserted}
    for value in values:
        page = cortex.list_triples(object=value)
        assert page.total == 1, (value, page)
        row = page.triples[0]
        assert row.id in rows
        assert cortex.query(object=value).matches[0].id == row.id
        assert (
            cortex.list_triples(
                subject=row.subject, predicate=row.predicate, object=row.object
            ).total
            == 1
        )
        assert (
            cortex.query(
                subject=row.subject, predicate=row.predicate, object=row.object
            ).total
            == 1
        )
    assert cortex.list_triples(limit=1, offset=1).total == len(values)
    link = cortex.create_triple("urn:another", "urn:link", node_ref("urn:sample"))
    history = cortex.dag_history(link.subject, limit=1)
    assert len(history) == 1 and history[0].signature_status == "signed"
    # This fixture owns the process. Production clients pin the key independently.
    key = httpx.get(cortex.base_url + "/api/v1/dag/stats").json()["signing_public_key"]
    assert cortex.verify_dag_action(history[0].hash, key).valid
    assert cortex.get_triple(link.id).object == link.object
    assert cortex.subjects(predicate=link.predicate).subjects == [link.subject]
    assert cortex.predicates(subject=link.subject).predicates == [link.predicate]
    cortex.delete_triple(link.id)
    with pytest.raises(AIngleError) as err:
        cortex.get_triple(link.id)
    assert err.value.status == 404
    saved = cortex.remember("fact", {"text": "test"}, tags=["sample"], importance=0.8)
    assert saved.id in {entry.id for entry in cortex.recall(tags=["sample"])}
    assert cortex.memory_stats().stm_count >= 1
    assert isinstance(cortex.search(embedding=[1.0, 0.0], k=1), list)
    cortex.forget(saved.id)
    assert saved.id not in {entry.id for entry in cortex.recall()}
