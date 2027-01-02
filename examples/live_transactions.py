"""Run against a disposable transaction-enabled node with an enrolled editor."""

import os
import uuid

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aingle_sdk.transactions import TransactionClient, verify_receipt


def main():
    signer = os.environ["AINGLE_TX_SIGNER"]
    editor = Ed25519PrivateKey.from_private_bytes(
        bytes.fromhex(os.environ["AINGLE_TX_SEED"])
    )
    client = TransactionClient(
        os.environ["AINGLE_TX_URL"], token=os.environ["AINGLE_TX_TOKEN"], signer=signer
    )
    account = os.environ["AINGLE_TX_ACCOUNT"]
    subject = "urn:project:python-" + uuid.uuid4().hex
    original = {"subject": subject, "predicate": "urn:example:owner", "object": "José"}
    create = client.prepare(
        base=client.head()["base"],
        account=account,
        private_key=editor,
        insert=[original],
    )
    first = client.submit(create)
    initial = verify_receipt(first, create, signer=signer)
    replace = client.prepare_replace(
        original,
        {"node": "urn:person:Ana"},
        base=initial,
        account=account,
        private_key=editor,
    )
    second = client.submit(replace)
    tip = verify_receipt(second, replace, signer=signer)
    if first["replayed"] or second["replayed"] or initial == tip:
        raise RuntimeError("Expected two distinct, fresh receipts")
    for body, expected in [(create, initial), (replace, tip)]:
        replay = client.submit(body)
        if (
            not replay["replayed"]
            or verify_receipt(replay, body, signer=signer) != expected
        ):
            raise RuntimeError("Expected the original signed action on replay")
    if client.head()["base"] != tip:
        raise RuntimeError("Head changed during replay")
    print("Verified insert, mixed replacement and both replays", initial, tip)


if __name__ == "__main__":
    main()
