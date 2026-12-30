"""Exercise a real hub and a fake headless process end to end."""

import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from tests.agent_helpers import new_agent, new_runner
from tests.api.conftest import ApiEnv, api_env  # noqa: F401
from tests.api.test_runs import _assigned_message
from tests.mcp.conftest import LiveServer
from trishul_agent_hub.runner.service import Runner


def test_runner_wakes_fake_agent_to_ack_inbox(api_env: ApiEnv, tmp_path: Path) -> None:  # noqa: F811
    api_env.clock.set(datetime.now(UTC))
    runtime = new_runner(api_env, flavor="windows" if os.name == "nt" else "posix", roots=[str(tmp_path)])
    name = "agent.core-engineer.1"
    new_agent(api_env, "runner.a", name, workdir=str(tmp_path))
    _assigned_message(api_env, name)
    server = LiveServer(api_env.app).start()
    runner = None
    try:
        token_file = tmp_path / "runtime-token"
        token_file.write_text(runtime.token)
        script = tmp_path / "fake.py"
        script.write_text(
            "import httpx,os,secrets,sys\n"
            "auth={'Authorization':'Bearer '+os.environ['AGENT_HUB_TOKEN']}\n"
            "client=httpx.Client(base_url=sys.argv[1],headers=auth)\n"
            "def key(): return {'Idempotency-Key':secrets.token_hex(16)}\n"
            "r=client.post('/v1/inbox/receive',json={'claim_seed':secrets.token_hex(32)},headers=key())\n"
            "r.raise_for_status()\n"
            "d=r.json()['deliveries'][0]\n"
            "r=client.post('/v1/deliveries/'+d['delivery_id']+'/ack',"
            "json={'claim_token':d['claim_token'],'expected_version':d['version']},headers=key())\n"
            "r.raise_for_status()\n"
        )
        runner = Runner(
            {
                "hub_url": server.url,
                "token_file": str(token_file),
                "data_dir": str(tmp_path / "runner"),
                "workdir_roots": [str(tmp_path)],
                "adapters": {
                    "codex_cli": {
                        "command": sys.executable,
                        "run": [str(script), "{hub_url}"],
                        "activation": "stdin",
                        "approval_args": {"workspace": []},
                        "verified": True,
                    }
                },
            }
        )
        runner.reconcile()
        runner.poll()
        for thread in runner.threads:
            thread.join(timeout=20)
            assert not thread.is_alive()
        runs = runner.request("GET", "runs")
        assert len(runs) == 1 and runs[0]["state"] == "succeeded"
        assert runner.request("GET", "runner/work")["agents"] == []
    finally:
        if runner:
            runner.shutdown()
        server.stop()
