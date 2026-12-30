"""Tests for REST artifacts API endpoints and health check (H1.09)."""

import io

from tests.api.conftest import ApiEnv


def test_post_and_get_artifact(api_env: ApiEnv) -> None:
    content = b"artifact file binary data content"
    files = {"file": ("test.txt", io.BytesIO(content), "text/plain")}
    data = {
        "kind": "evidence",
        "revision": "git:abc123",
        "meta": '{"tool": "pytest"}',
    }

    res = api_env.client.post(
        "/v1/artifacts", headers={"Idempotency-Key": "artifact-test"}, files=files, data=data
    )
    assert res.status_code == 201
    art = res.json()
    assert art["kind"] == "evidence"
    assert art["revision"] == "git:abc123"
    assert art["size"] == len(content)
    assert art["meta"] == {"tool": "pytest"}
    assert art["created_by"] == api_env.owner_id

    # GET /v1/artifacts/{id}
    res_get = api_env.client.get(f"/v1/artifacts/{art['id']}")
    assert res_get.status_code == 200
    assert res_get.json() == art

    # GET /v1/artifacts/{id}/content
    res_content = api_env.client.get(f"/v1/artifacts/{art['id']}/content")
    assert res_content.status_code == 200
    assert res_content.content == content

    # GET /v1/artifacts/{unknown} -> 404
    assert api_env.client.get("/v1/artifacts/nonexistent").status_code == 404


def test_post_artifact_too_large(api_env: ApiEnv) -> None:
    # Service configured with 1 MiB limit, upload 1.5 MiB
    large_content = b"x" * (1024 * 1024 + 100)
    files = {"file": ("large.bin", io.BytesIO(large_content), "application/octet-stream")}
    data = {"kind": "dump"}

    res = api_env.client.post(
        "/v1/artifacts", headers={"Idempotency-Key": "artifact-test"}, files=files, data=data
    )
    assert res.status_code == 413
    assert res.json()["error"] == "artifact_too_large"


def test_get_artifact_content_corrupt(api_env: ApiEnv) -> None:
    content = b"good data"
    files = {"file": ("test.txt", io.BytesIO(content), "text/plain")}
    res = api_env.client.post(
        "/v1/artifacts", headers={"Idempotency-Key": "artifact-test"}, files=files, data={"kind": "log"}
    )
    art = res.json()

    # Corrupt the file on disk
    path = api_env.artifact_service.content_path(art["sha256"])
    path.write_bytes(b"corrupt data!")

    res_corrupt = api_env.client.get(f"/v1/artifacts/{art['id']}/content")
    assert res_corrupt.status_code == 500
    assert res_corrupt.json()["error"] == "artifact_corrupt"


def test_health_with_database(api_env: ApiEnv) -> None:
    res = api_env.client.get("/health")
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "ok"
    assert data["database"] == {"schema_version": 9, "wal": True}


def test_artifact_idempotency_key_required_and_conflicts(api_env: ApiEnv) -> None:
    def post(content: bytes, key: str | None = None) -> object:
        headers = {"Idempotency-Key": key} if key is not None else {}
        return api_env.client.post(
            "/v1/artifacts", headers=headers, files={"file": ("a", content)}, data={"kind": "log"}
        )

    assert post(b"x").status_code == 422  # type: ignore[attr-defined]
    first = post(b"x", "same")
    replay = post(b"x", "same")
    conflict = post(b"y", "same")
    assert first.status_code == replay.status_code == 201  # type: ignore[attr-defined]
    assert first.json() == replay.json()  # type: ignore[attr-defined]
    assert conflict.status_code == 409  # type: ignore[attr-defined]
