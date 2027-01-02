"""Exercise conflict detection and one explicit rebase on a disposable writer."""

import os
import uuid

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aingle_sdk.transactions import TransactionClient, TransactionConflictError


def main():
    key = Ed25519PrivateKey.from_private_bytes(
        bytes.fromhex(os.environ["AINGLE_TX_SEED"])
    )
    client = TransactionClient(
        os.environ["AINGLE_TX_URL"],
        token=os.environ["AINGLE_TX_TOKEN"],
        signer=os.environ["AINGLE_TX_SIGNER"],
    )
    editor = {"account": os.environ["AINGLE_TX_ACCOUNT"], "private_key": key}
    prefix = "urn:project:python-" + uuid.uuid4().hex
    first = {
        "subject": prefix + "-1",
        "predicate": "urn:example:owner",
        "object": "Ana",
    }
    second = dict(first, subject=prefix + "-2")

    def commit(request):
        receipt = client.submit(request)
        if receipt["replayed"]:
            raise RuntimeError("Expected a fresh transaction")
        return receipt["action"]["hash"]

    start = client.head()["base"]
    base = commit(client.prepare(base=start, insert=[first, second], **editor))
    stale = client.prepare_replace(first, "Luis", base=base, **editor)
    independent = client.prepare_replace(second, "Marta", base=base, **editor)
    interim = commit(client.prepare_replace(first, "Eva", base=base, **editor))
    tip = commit(
        client.prepare_replace(dict(first, object="Eva"), "Ana", base=interim, **editor)
    )

    def rejected(request, expected):
        try:
            client.submit(request)
        except TransactionConflictError as err:
            if err.code != expected or err.base != tip or client.head()["base"] != tip:
                raise RuntimeError("Unexpected conflict decision or head") from err
            return err
        raise RuntimeError("A stale request committed without authorization")

    conflict = rejected(stale, "conflict")
    try:
        conflict.rebase(private_key=key)
    except ValueError:
        pass
    else:
        raise RuntimeError("Re-signing a conflicting change must fail")

    retry = rejected(independent, "rebase_required").rebase(private_key=key)
    if retry != client.prepare_replace(second, "Marta", base=tip, **editor):
        raise RuntimeError("Rebase changed the intended operation")
    final = commit(retry)
    if client.head()["base"] != final:
        raise RuntimeError("Unexpected head after rebase")
    print("Verified transient conflict and one explicit independent rebase", final)


if __name__ == "__main__":
    main()
