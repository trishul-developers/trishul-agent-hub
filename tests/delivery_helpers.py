"""Client helpers for delivery behaviour tests."""

import secrets


def receive(service, actor, *args, **kwargs):
    return service.receive(actor, *args, idempotency_key=secrets.token_hex(16), **kwargs)


def ack(service, actor, delivery_id, claim_token):
    with service._store.read() as rx:
        row = rx.fetchone("SELECT version FROM deliveries WHERE id = ?", (delivery_id,))
    return service.ack(actor, delivery_id, claim_token, row["version"] if row else 0, secrets.token_hex(16))


def extend(service, actor, delivery_id, claim_token, seconds):
    with service._store.read() as rx:
        row = rx.fetchone("SELECT version FROM deliveries WHERE id = ?", (delivery_id,))
    return service.extend(
        actor, delivery_id, claim_token, seconds, row["version"] if row else 0, secrets.token_hex(16)
    )


def receive_http(client, **kwargs):
    return client.post(
        "/v1/inbox/receive",
        json=kwargs,
        headers={"Idempotency-Key": secrets.token_hex(16)},
    )


def ack_http(client, claim):
    return client.post(
        f"/v1/deliveries/{claim['delivery_id']}/ack",
        json={"claim_token": claim["claim_token"], "expected_version": claim["version"]},
        headers={"Idempotency-Key": secrets.token_hex(16)},
    )
