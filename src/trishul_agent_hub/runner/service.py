"""Poll the hub, supervise headless turns and reconcile interrupted runs."""

import json
import logging
import os
import secrets
import subprocess
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import psutil  # type: ignore[import-untyped]
import yaml

from trishul_agent_hub.clock import Clock, SystemClock
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.runner import adapter
from trishul_agent_hub.runner.process import Job, kill_tree, private_write, resume_windows

log = logging.getLogger(__name__)
_WINDOWS = os.name == "nt"


def write_state(path: Path, state: dict[str, Any]) -> None:
    """Replace recovery state atomically so an interrupted update preserves the previous state."""
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state), encoding="utf-8")
    os.replace(temporary, path)


def write_last_poll(path: Path, clock: Clock) -> None:
    """Record when the runner last reached the hub, for `thub status`."""
    temporary = path.with_suffix(".tmp")
    temporary.write_text(str(clock.now().timestamp()), encoding="utf-8")
    os.replace(temporary, path)


def load_config(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("runner configuration must be a mapping")
    url = urlparse(data["hub_url"])
    if url.hostname != "127.0.0.1" or url.scheme not in ("http", "https") or url.username:
        raise ValueError("hub_url must address 127.0.0.1")
    if not data.get("workdir_roots"):
        raise ValueError("at least one workdir root is required")
    return data


def validate_workdir(value: str, roots: list[str]) -> Path:
    path = Path(value).resolve(strict=True)
    if not path.is_dir() or not any(path.is_relative_to(Path(root).resolve(strict=True)) for root in roots):
        raise ValueError("workdir must be an existing directory within a configured root")
    return path


def config_file(
    spec: dict[str, Any], workdir: Path, data_dir: Path, run: dict[str, Any], url: str
) -> Path | None:
    mode = spec.get("mode", "args")
    if mode == "args":
        return None
    if mode == "temp_file":
        path = data_dir / "mcp" / f"{run['run_id']}.json"
    elif mode == "workspace_file":
        path = (workdir / spec["path"]).resolve()
        if not path.is_relative_to(workdir):
            raise ValueError("workspace MCP path escapes workdir")
        result = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"], cwd=workdir, capture_output=True, text=True, check=False
        )
        if result.returncode == 0:
            common = Path(result.stdout.strip())
            if not common.is_absolute():
                common = workdir / common
            top = subprocess.run(
                ["git", "rev-parse", "--show-toplevel"],
                cwd=workdir,
                capture_output=True,
                text=True,
                check=True,
            )
            relative = path.relative_to(Path(top.stdout.strip()).resolve())
            exclude = common / "info" / "exclude"
            exclude.parent.mkdir(parents=True, exist_ok=True)
            with exclude.open("a", encoding="utf-8") as stream:
                stream.write(f"\n/{relative.as_posix()}\n")
    else:
        raise ValueError("unknown MCP mode")
    raw = json.dumps(spec["config"])
    # Replace only defined placeholders; JSON braces are literal.
    raw = raw.replace("{hub_url}", url).replace("{token}", run["token"])
    private_write(path, raw)
    return path


class Runner:
    def __init__(
        self,
        config: dict[str, Any],
        clock: Clock | None = None,
        ids: IdFactory | None = None,
    ) -> None:
        self.config = config
        self.clock: Clock = clock or SystemClock()
        self.ids: IdFactory = ids or IdFactory(self.clock)
        self.data = Path(config["data_dir"])
        self.data.mkdir(parents=True, exist_ok=True)
        token = Path(config["token_file"]).read_text(encoding="utf-8").strip()
        self.client = httpx.Client(
            base_url=config["hub_url"].rstrip("/") + "/v1/",
            headers={"Authorization": f"Bearer {token}"},
            timeout=30,
        )
        self.stop = threading.Event()
        self.active: dict[str, Job] = {}
        self.lock = threading.Lock()
        self.schedule_locks: dict[str, threading.Lock] = {}
        self.schedule_locks_lock = threading.Lock()
        self.backoff: dict[str, tuple[int, float]] = {}
        self.threads: list[threading.Thread] = []

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        if method == "POST" and path != "runner/hello":
            kwargs["headers"] = {"Idempotency-Key": self.ids.new()}
        response = self.client.request(method, path, **kwargs)
        response.raise_for_status()
        return response.json()

    def finish(self, run_id: str, state: str, **kwargs: Any) -> Any:
        return self.request("POST", f"runs/{run_id}/finish", json={"state": state, **kwargs})

    def schedule_lock(self, agent: str) -> threading.Lock:
        with self.schedule_locks_lock:
            return self.schedule_locks.setdefault(agent, threading.Lock())

    def finish_turn(self, agent: str, run_id: str, state: str, **kwargs: Any) -> None:
        # Serialize admission with finishing so a poll cannot race the new delay.
        with self.schedule_lock(agent):
            if state in ("failed", "timed_out", "succeeded"):
                count = self.backoff.get(agent, (0, 0))[0] + 1
                self.backoff[agent] = (count, time.monotonic() + min(2 ** min(count - 1, 5), 30) * 60)
            result = self.finish(run_id, state, **kwargs)
            if state == "succeeded" and isinstance(result, dict) and result.get("hub_mutations", 0) > 0:
                self.backoff.pop(agent, None)

    def reconcile(self) -> None:
        self.request(
            "POST",
            "runner/hello",
            json={
                "path_flavor": "windows" if os.name == "nt" else "posix",
                "workdir_roots": self.config["workdir_roots"],
            },
        )
        for state_path in (self.data / "state").glob("*.json"):
            try:
                state = json.loads(state_path.read_text(encoding="utf-8"))
                if not isinstance(state, dict):
                    raise ValueError("state is not an object")
                pid, created, mcp_path = state.get("pid"), state.get("created"), state.get("mcp_path")
                if (pid is None) != (created is None) or (
                    pid is not None
                    and (type(pid) is not int or pid <= 0 or type(created) not in (int, float))
                ):
                    raise ValueError("invalid process identity")
                if mcp_path is not None and not isinstance(mcp_path, str):
                    raise ValueError("invalid MCP path")
            except OSError, UnicodeError, ValueError:
                log.error("invalid recovery state for run %s; manual cleanup required", state_path.stem)
                continue
            if pid is not None:
                kill_tree(pid, created)
            if mcp_path:
                Path(mcp_path).unlink(missing_ok=True)
            state_path.unlink(missing_ok=True)
        for mcp_path in (self.data / "mcp").glob("*.json"):
            mcp_path.unlink(missing_ok=True)
        runs = self.request("GET", "runs", params={"state": "starting,running"})
        for run in runs:
            self.finish(run["id"], "abandoned")

    def turn(self, agent: dict[str, Any], run: dict[str, Any], spec: dict[str, Any]) -> None:
        run_id = run["run_id"]
        token = run["token"]
        mcp_path: Path | None = None
        job: Job | None = None
        state_path = self.data / "state" / f"{run_id}.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state = "spawn_failed"
        kwargs: dict[str, Any] = {}
        try:
            workdir = validate_workdir(agent["workdir"], self.config["workdir_roots"])
            # Record the planned workspace path before creating a secret file, for crash recovery.
            mcp = spec.get("mcp", {"mode": "args"})
            if mcp.get("mode") == "workspace_file":
                planned = (workdir / mcp["path"]).resolve()
                if not planned.is_relative_to(workdir) or planned.exists():
                    raise ValueError("workspace MCP file already exists or escapes workdir")
                write_state(state_path, {"mcp_path": str(planned)})
            mcp_path = config_file(mcp, workdir, self.data, run, self.config["hub_url"])
            args = adapter.argv(spec, run, self.config["hub_url"], str(mcp_path or ""))
            if any(token in arg for arg in args):
                raise ValueError("token in argv")
            env = {
                key: value for key, value in os.environ.items() if not key.upper().startswith("AGENT_HUB_")
            }
            env["AGENT_HUB_TOKEN"] = token
            with self.lock:
                if self.stop.is_set():
                    state = "abandoned"
                    return
                process = subprocess.Popen(
                    args,
                    cwd=workdir,
                    env=env,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    creationflags=0x00000004 if _WINDOWS else 0,  # CREATE_SUSPENDED
                )
                try:
                    job = Job(process)
                    if _WINDOWS:
                        resume_windows(process)
                except BaseException:
                    if job is not None:
                        job.close()
                    else:
                        kill_tree(process.pid)
                    raise
                self.active[run_id] = job
            write_state(
                state_path,
                {
                    "pid": process.pid,
                    "created": psutil.Process(process.pid).create_time(),
                    "mcp_path": str(mcp_path) if mcp_path else None,
                },
            )
            self.request("POST", f"runs/{run_id}/started", json={"pid": process.pid})
            deadline = datetime.fromisoformat(run["expires_at"].replace("Z", "+00:00")) - timedelta(minutes=5)
            timeout = max(0.0, (deadline - self.clock.now()).total_seconds())
            try:
                output, errors = process.communicate(
                    input=run["activation"].encode() if spec["activation"] == "stdin" else None,
                    timeout=timeout,
                )
                state = "abandoned" if self.stop.is_set() else "succeeded"
            except subprocess.TimeoutExpired:
                with self.lock:
                    job.close()
                output, errors = process.communicate()
                state = "abandoned" if self.stop.is_set() else "timed_out"
            stdout = output.decode("utf-8", errors="replace").replace(token, "[REDACTED]")
            combined = (
                (output + b"\n" + errors).decode("utf-8", errors="replace").replace(token, "[REDACTED]")
            )
            log_dir = self.data / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            (log_dir / f"{run_id}.log").write_text(combined, encoding="utf-8")
            found = adapter.limit(spec.get("limits", {}), combined)
            if state == "succeeded":
                if found:
                    state = "limited"
                    kwargs["limit"] = found
                elif process.returncode != 0 or (spec.get("empty_output_is_failure") and not stdout.strip()):
                    state = "failed"
            kwargs.update(
                exit_code=process.returncode,
                provider_session_ref=adapter.session_ref(spec.get("session_ref", {}), stdout),
            )
        except Exception as exc:
            if self.stop.is_set():
                state = "abandoned"
            log.error("run %s failed to start: %s", run_id, str(exc).replace(token, "[REDACTED]"))
        finally:
            with self.lock:
                if job is not None:
                    job.close()
                self.active.pop(run_id, None)
            if mcp_path is not None:
                mcp_path.unlink(missing_ok=True)
            try:
                self.finish_turn(agent["agent"], run_id, state, **kwargs)
                state_path.unlink(missing_ok=True)
            except Exception:
                log.exception("could not finish run %s; reconcile on restart", run_id)

    def poll(self) -> None:
        catalog = self.request("GET", "catalog", params={"file": "providers.yaml"})
        providers = yaml.safe_load(catalog["files"]["providers.yaml"])["providers"]
        for agent in self.request("GET", "runner/work")["agents"]:
            lock = self.schedule_lock(agent["agent"])
            if not lock.acquire(blocking=False):
                continue
            try:
                try:
                    if self.stop.is_set() or time.monotonic() < self.backoff.get(agent["agent"], (0, 0))[1]:
                        continue
                    run = self.request(
                        "POST", "runs", json={"agent": agent["agent"], "token_seed": secrets.token_hex(32)}
                    )
                finally:
                    lock.release()
            except httpx.HTTPStatusError as exc:
                try:
                    code = exc.response.json().get("error", "unknown")
                except ValueError:
                    code = "unknown"
                log.warning("run refused for %s: %s", agent["agent"], code)
                continue
            name = providers.get(run["provider"], {}).get("adapter", "")
            spec = dict(self.config["adapters"].get(name, {}))
            spec["allow_unverified"] = self.config.get("allow_unverified", False)
            thread = threading.Thread(target=self.turn, args=(agent, run, spec))
            self.threads.append(thread)
            thread.start()
        self.threads = [thread for thread in self.threads if thread.is_alive()]

    def shutdown(self) -> None:
        with self.lock:
            self.stop.set()
            for job in list(self.active.values()):
                job.close()
        for thread in self.threads:
            thread.join()
        self.client.close()

    def run(self) -> None:
        try:
            self.reconcile()
            while not self.stop.is_set():
                self.poll()
                write_last_poll(self.data / "last-poll", self.clock)
                self.stop.wait(self.config.get("poll_seconds", 20))
        finally:
            self.shutdown()
