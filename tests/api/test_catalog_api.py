"""REST catalog acceptance: AV.3 (apply rules), AV.4 (hot reload) and AV.5 (task-less escalations)."""

from collections.abc import Callable
from typing import Any
from uuid import uuid4

import pytest
import yaml

from tests.api.conftest import ApiEnv

Files = dict[str, str]
Change = Callable[[Files], dict[str, str | None]]


def _catalog(env: ApiEnv) -> dict[str, Any]:
    res = env.client.get("/v1/catalog")
    assert res.status_code == 200, res.text
    body: dict[str, Any] = res.json()
    return body


def _edit(files: Files, name: str, mutate: Callable[[dict[str, Any]], None]) -> dict[str, str | None]:
    data = yaml.safe_load(files[name])
    mutate(data)
    return {name: yaml.safe_dump(data, sort_keys=True)}


def _drop(files: Files, name: str, section: str, key: str) -> dict[str, str | None]:
    return _edit(files, name, lambda data: data[section].pop(key))


def _apply(env: ApiEnv, files: dict[str, str | None], expected_sha256: str, note: str = "") -> Any:
    return env.client.post(
        "/v1/catalog/apply",
        json={"files": files, "expected_sha256": expected_sha256, "note": note},
        headers={"Idempotency-Key": uuid4().hex},
    )


def _scalar(env: ApiEnv, sql: str) -> int:
    with env.store.read() as rx:
        row = rx.fetchone(sql)
    assert row is not None
    return int(row[0])


def _versions(env: ApiEnv) -> int:
    return _scalar(env, "SELECT COUNT(*) FROM catalog_versions")


def _apply_events(env: ApiEnv) -> int:
    return _scalar(env, "SELECT COUNT(*) FROM events WHERE type = 'catalog.applied'")


def _bump_daily_runs(files: Files) -> dict[str, str | None]:
    return _edit(files, "providers.yaml", lambda d: d["providers"]["claude"].__setitem__("daily_runs", 41))


def test_av3_stale_expected_sha256_is_a_version_conflict_and_writes_nothing(api_env: ApiEnv) -> None:
    first = _catalog(api_env)
    assert _apply(api_env, _bump_daily_runs(first["files"]), first["sha256"]).status_code == 200
    versions, events = _versions(api_env), _apply_events(api_env)

    stale = _apply(api_env, _bump_daily_runs(first["files"]), first["sha256"])

    assert stale.status_code == 409
    assert stale.json()["error"] == "version_conflict"
    assert _versions(api_env) == versions
    assert _apply_events(api_env) == events
    assert _catalog(api_env)["version"] == 2


def test_av3_unchanged_body_returns_changed_false_and_writes_no_version(api_env: ApiEnv) -> None:
    live = _catalog(api_env)
    versions, events = _versions(api_env), _apply_events(api_env)

    res = _apply(api_env, live["files"], live["sha256"], note="no-op")

    assert res.status_code == 200
    assert res.json() == {"changed": False, "version": live["version"], "sha256": live["sha256"]}
    assert _versions(api_env) == versions
    assert _apply_events(api_env) == events
    assert _scalar(api_env, "SELECT COUNT(*) FROM escalations") == 0


OWNER_ONLY_CHANGES: list[tuple[str, Change, str]] = [
    ("providers", _bump_daily_runs, "providers.yaml"),
    (
        "review_rules",
        lambda f: _edit(
            f, "routing.yaml", lambda d: d["review_rules"].__setitem__("cross_provider_required", ["tier1"])
        ),
        "routing.yaml review_rules",
    ),
    (
        "approval",
        lambda f: _edit(
            f, "roles.yaml", lambda d: d["roles"]["core-engineer"].__setitem__("approval", "read_only")
        ),
        "roles.core-engineer.approval",
    ),
    (
        "orchestrator_may_manage",
        lambda f: _edit(
            f,
            "roles.yaml",
            lambda d: d["roles"]["core-engineer"].__setitem__("orchestrator_may_manage", True),
        ),
        "roles.core-engineer.orchestrator_may_manage",
    ),
]


@pytest.mark.parametrize(
    ("label", "change", "field"), OWNER_ONLY_CHANGES, ids=[c[0] for c in OWNER_ONLY_CHANGES]
)
def test_av3_non_owner_owner_only_change_is_403_with_one_catalog_change_escalation(
    api_env: ApiEnv, label: str, change: Change, field: str
) -> None:
    controller = api_env.add_node("agent.controller.1", kind="controller", provider="claude", role=None)
    live = _catalog(api_env)
    versions = _versions(api_env)

    denied = _apply(controller, change(live["files"]), live["sha256"])
    assert denied.status_code == 403
    body = denied.json()
    assert body["error"] == "owner_approval_required"
    escalation_id = body["details"]["escalation_id"]
    assert any(field in entry for entry in body["details"]["fields"])
    assert _versions(api_env) == versions

    with api_env.store.read() as rx:
        rows = rx.fetchall("SELECT * FROM escalations WHERE cause = 'catalog_change'")
    assert [r["id"] for r in rows] == [escalation_id]
    assert rows[0]["task_id"] is None and rows[0]["audience"] == "owner"

    owner = _apply(api_env, change(live["files"]), live["sha256"])
    assert owner.status_code == 200
    assert owner.json()["changed"] is True
    assert _versions(api_env) == versions + 1


def _held_core_engineer(api_env: ApiEnv) -> None:
    api_env.add_node("agent.core-engineer.held", kind="specialist", provider="codex", role="core-engineer")


def test_av3_removing_a_held_role_is_catalog_in_use(api_env: ApiEnv) -> None:
    _held_core_engineer(api_env)
    live = _catalog(api_env)

    res = _apply(api_env, _drop(live["files"], "roles.yaml", "roles", "core-engineer"), live["sha256"])

    assert res.status_code == 409
    assert res.json()["error"] == "catalog_in_use"
    assert "core-engineer" in res.json()["details"]["reason"]
    assert _versions(api_env) == 1


def test_av3_removing_an_in_use_pool_or_profile_is_catalog_in_use(api_env: ApiEnv) -> None:
    _held_core_engineer(api_env)
    live = _catalog(api_env)
    for change in (
        _drop(live["files"], "pools.yaml", "pools", "core-engineer"),
        _drop(live["files"], "profiles.yaml", "profiles", "codex-sol-6.1-high"),
    ):
        res = _apply(api_env, change, live["sha256"])
        assert res.status_code == 409
        assert res.json()["error"] == "catalog_in_use"
    assert _versions(api_env) == 1


def test_av3_removing_an_unheld_role_and_its_pool_applies(api_env: ApiEnv) -> None:
    live = _catalog(api_env)
    change = {
        **_drop(live["files"], "roles.yaml", "roles", "performance"),
        **_drop(live["files"], "pools.yaml", "pools", "performance"),
        "cards/performance.md": None,
    }

    res = _apply(api_env, change, live["sha256"])

    assert res.status_code == 200
    assert res.json()["changed"] is True
    assert _versions(api_env) == 2


def test_av3_oversized_replacement_is_rejected_before_validation(api_env: ApiEnv) -> None:
    live = _catalog(api_env)
    oversized = {"cards/big.md": "x" * (1024 * 1024 + 1)}

    res = _apply(api_env, oversized, live["sha256"])

    assert res.status_code == 422
    assert res.json()["error"] == "catalog_too_large"
    assert _versions(api_env) == 1


def test_av2_dangling_reference_from_an_unheld_role_is_a_located_validation_error(api_env: ApiEnv) -> None:
    live = _catalog(api_env)

    res = _apply(api_env, _drop(live["files"], "pools.yaml", "pools", "performance"), live["sha256"])

    assert res.status_code == 422
    assert res.json()["error"] == "validation_error"
    locations = [(e["file"], e["location"]) for e in res.json()["details"]["errors"]]
    assert ("roles.yaml", "roles.performance.pool") in locations
    assert _versions(api_env) == 1


def test_av4_next_rest_request_sees_the_new_version_without_restart(api_env: ApiEnv) -> None:
    live = _catalog(api_env)
    applied = _apply(api_env, _bump_daily_runs(live["files"]), live["sha256"]).json()

    assert _catalog(api_env)["version"] == 2
    assert api_env.client.get("/health").json()["config_hash"] == applied["sha256"]


def test_av5_task_less_escalation_is_listed_by_owner_and_controller_only(api_env: ApiEnv) -> None:
    controller = api_env.add_node("agent.controller.1", kind="controller", provider="claude", role=None)
    specialist = api_env.add_node("agent.core-engineer.1")
    live = _catalog(api_env)
    denied = _apply(controller, _bump_daily_runs(live["files"]), live["sha256"])
    escalation_id = denied.json()["details"]["escalation_id"]

    owner_view = api_env.client.get("/v1/escalations?state=open").json()
    assert [e["id"] for e in owner_view] == [escalation_id]
    assert owner_view[0]["task_id"] is None
    assert owner_view[0]["cause"] == "catalog_change"

    assert [e["id"] for e in controller.client.get("/v1/escalations").json()] == [escalation_id]
    assert specialist.client.get("/v1/escalations").status_code == 403


def test_av5_specialist_cannot_resolve_a_task_less_escalation_and_owner_can(api_env: ApiEnv) -> None:
    controller = api_env.add_node("agent.controller.1", kind="controller", provider="claude", role=None)
    specialist = api_env.add_node("agent.core-engineer.1")
    live = _catalog(api_env)
    escalation_id = _apply(controller, _bump_daily_runs(live["files"]), live["sha256"]).json()["details"][
        "escalation_id"
    ]

    refused = specialist.client.post(
        f"/v1/escalations/{escalation_id}/resolve",
        json={"resolution": "approved", "expected_version": 1},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert refused.status_code == 403

    resolved = api_env.client.post(
        f"/v1/escalations/{escalation_id}/resolve",
        json={"resolution": "approved", "expected_version": 1},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert resolved.status_code == 200
    assert resolved.json()["state"] == "resolved"
    # R-P6a-2 (PLAN_V2 section 8.0): raising delivers one notice to the owner's inbox; resolving a
    # task-less escalation sends nothing more. (Was: no message at all, the P6a state.)
    assert _scalar(api_env, "SELECT COUNT(*) FROM messages") == 1
    with api_env.store.read() as rx:
        recipients = [
            r["identity"]
            for r in rx.fetchall(
                "SELECT n.identity AS identity FROM deliveries d JOIN nodes n ON n.id = d.recipient_node"
            )
        ]
    assert recipients == ["owner"]
