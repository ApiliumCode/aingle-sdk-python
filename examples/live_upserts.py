"""Exercise single-value signed edits against a disposable, idle test writer."""

import os
import uuid

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aingle_sdk.transactions import (
    ConditionError,
    TransactionClient,
    TransactionConflictError,
    verify_receipt,
)


def main():
    signer = os.environ["AINGLE_TX_SIGNER"]
    client = TransactionClient(
        os.environ["AINGLE_TX_URL"], token=os.environ["AINGLE_TX_TOKEN"], signer=signer
    )
    editor = {
        "account": os.environ["AINGLE_TX_ACCOUNT"],
        "private_key": Ed25519PrivateKey.from_private_bytes(
            bytes.fromhex(os.environ["AINGLE_TX_SEED"])
        ),
    }
    subject = "urn:sdk:upsert:python:" + uuid.uuid4().hex
    predicate = "urn:status"
    literal = dict(subject=subject, predicate=predicate, object="urn:done")
    node = dict(literal, object={"node": "urn:done"})

    def commit(plan, kind):
        if plan.kind != kind:
            raise RuntimeError("Unexpected mutation")
        receipt = client.submit(plan.transaction)
        if receipt["replayed"]:
            raise RuntimeError("Expected a fresh transaction")
        return verify_receipt(receipt, plan.transaction, signer=signer)

    first = commit(client.prepare_upsert(literal, **editor), "insert")
    unchanged = client.prepare_upsert(literal, **editor)
    if (unchanged.kind, unchanged.base, unchanged.transaction) != (
        "unchanged",
        first,
        None,
    ):
        raise RuntimeError("Expected an unchanged value")
    stale = client.prepare_upsert(dict(literal, object="late"), **editor)
    replace = client.prepare_compare_and_set(node, literal["object"], **editor)
    second = commit(replace, "replace")
    replay = client.submit(replace.transaction)
    if not replay["replayed"] or replay["action"]["hash"] != second:
        raise RuntimeError("Unexpected replay")
    try:
        client.submit(stale.transaction)
    except TransactionConflictError as err:
        if err.code != "conflict" or err.base != second:
            raise
    else:
        raise RuntimeError("Stale upsert committed")
    try:
        client.prepare_compare_and_set(literal, None, **editor)
    except ConditionError as err:
        if err.code != "expected_mismatch" or err.base != second:
            raise
    else:
        raise RuntimeError("Expected an occupied predicate")
    final = commit(
        client.prepare_delete_if(subject, predicate, node["object"], **editor), "delete"
    )
    result = client.lookup(subject, predicate)
    if result["base"] != final or result["values"]:
        raise RuntimeError("Unexpected state after conditional deletion")
    print("Verified signed upsert, conditions, replay and stale rejection", final)


if __name__ == "__main__":
    main()
