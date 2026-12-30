"""H2.03: artifact.put / artifact.read follow task access."""

from pathlib import Path

import pytest

from tests.auth.conftest import AuthEnv
from trishul_agent_hub.domain.artifacts import ArtifactService
from trishul_agent_hub.errors import Forbidden


def test_artifact_permissions(auth_env: AuthEnv, tmp_path: Path) -> None:
    eng = auth_env.node("agent.core-engineer.1")
    rev = auth_env.node("agent.cross-reviewer.1", provider="claude", role="architect")
    svc = ArtifactService(auth_env.store, tmp_path / "data", auth_env.clock, auth_env.ids)
    task = auth_env.assigned(eng)
    snap = auth_env.count("artifacts"), auth_env.count("events")
    with pytest.raises(Forbidden):
        svc.put(rev, b"x", "log", task_id=task.id, idempotency_key="existing-1")
    with pytest.raises(Forbidden):
        svc.put(
            eng, b"x", "log", idempotency_key="existing-2"
        )  # task-less artifacts: owner and controller only
    assert (auth_env.count("artifacts"), auth_env.count("events")) == snap
    art = svc.put(eng, b"hello", "log", task_id=task.id, idempotency_key="existing-3")
    assert svc.get_for(eng, art.id).id == art.id
    assert svc.open_for(eng, art.id).read() == b"hello"
    with pytest.raises(Forbidden):
        svc.get_for(rev, art.id)
    with pytest.raises(Forbidden):
        svc.open_for(rev, art.id)
    free = svc.put(auth_env.owner, b"free", "log", idempotency_key="existing-4")
    assert svc.get_for(auth_env.owner, free.id).id == free.id
    with pytest.raises(Forbidden):
        svc.get_for(eng, free.id)
