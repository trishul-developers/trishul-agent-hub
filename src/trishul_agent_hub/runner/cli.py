"""Runner command line and local diagnostics."""

import argparse
import contextlib
import logging
import signal
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import httpx
import yaml

from trishul_agent_hub.platform import default_home
from trishul_agent_hub.runner import adapter
from trishul_agent_hub.runner.service import Runner, load_config


def doctor(config: dict, sample: Path | None) -> int:  # type: ignore[type-arg]
    ok = True
    try:
        Path(config["token_file"]).read_text(encoding="utf-8")
        print("token file: readable")
    except OSError:
        print("token file: unreadable")
        ok = False
    try:
        httpx.get(config["hub_url"], timeout=5)
        print("hub: reachable")
    except httpx.HTTPError:
        print("hub: unreachable")
        ok = False
    captured = sample.read_text(encoding="utf-8") if sample else None
    for name, spec in config["adapters"].items():
        try:
            command = adapter.executable(spec)
            result = subprocess.run([*command, "--version"], capture_output=True, timeout=10, check=False)
            if result.returncode or not (result.stdout or result.stderr):
                raise ValueError("version did not print")
            print(f"{name}: executable and version ok")
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            print(f"{name}: {exc}")
            ok = False
        if captured is not None:
            matched = adapter.limit(spec.get("limits", {}), captured) is not None
            print(f"{name}: limit {'matched' if matched else 'not matched'}")
            ok = ok and matched
    return 0 if ok else 1


def runner_main(argv: Sequence[str] | None = None) -> int:
    """Run `thub runner`: the polling loop, or `doctor` for local diagnostics."""
    parser = argparse.ArgumentParser(prog="thub runner", description="Trishul Agent Hub runner")
    parser.add_argument(
        "--config", type=Path, default=None, help="Runner configuration (default: runner.yaml)"
    )
    parser.add_argument("command", choices=("run", "doctor"), nargs="?", default="run")
    parser.add_argument("--check-limit", type=Path)
    parser.add_argument(
        "--allow-unverified-adapters", action="store_true", help="Opt in to experimental adapters"
    )
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    path = args.config if args.config is not None else default_home() / "runner" / "runner.yaml"
    try:
        config = load_config(path)
    except (OSError, ValueError, KeyError, yaml.YAMLError) as exc:
        print(f"error: cannot load runner configuration {path}: {exc}", file=sys.stderr)
        return 2
    if args.command == "doctor":
        return doctor(config, args.check_limit)
    # Old installations may have generated allow_unverified: true automatically. Do not treat
    # that legacy setting as consent; unverified execution needs an explicit choice for this process.
    config["allow_unverified"] = args.allow_unverified_adapters
    if args.allow_unverified_adapters:
        print("warning: unverified adapters are enabled for this runner process", file=sys.stderr)
    try:
        runner = Runner(config)
    except OSError as exc:
        print(f"error: cannot start the runner: {exc}", file=sys.stderr)
        return 2
    for name in ("SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: runner.stop.set())
    with contextlib.suppress(KeyboardInterrupt):
        runner.run()
    return 0
