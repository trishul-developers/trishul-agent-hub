"""Build and test the actual preview wheel outside its checkout with two synthetic MCP clients."""

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from email.parser import BytesParser
from pathlib import Path
from typing import Any
from uuid import uuid4

PATCHED_OTEL = ">=1.45.2,<2"


def run(*args: str, cwd: Path | None = None, env: dict[str, str] | None = None) -> None:
    subprocess.run(args, check=True, cwd=cwd, env=env, timeout=240)


def verify_wheel_security_floor(metadata: bytes) -> None:
    # This helper is called by the host dev environment, never in --exercise.
    from packaging.requirements import Requirement
    from packaging.specifiers import SpecifierSet
    from packaging.utils import canonicalize_name

    requirements = [
        Requirement(value) for value in BytesParser().parsebytes(metadata).get_all("Requires-Dist", [])
    ]
    otel = [req for req in requirements if canonicalize_name(req.name) == "opentelemetry-api"]
    if (
        len(otel) != 1
        or otel[0].marker is not None
        or otel[0].extras
        or otel[0].url is not None
        or otel[0].specifier != SpecifierSet(PATCHED_OTEL)
    ):
        raise RuntimeError("wheel lacks the unconditional patched OpenTelemetry API floor")


def audit_distributions(wheel: Path, sdist: Path) -> None:
    """Verify packaged source against the reviewed tree without extracting archive members."""
    manifest = set(Path("PUBLIC_FILES.txt").read_text(encoding="utf-8").splitlines())
    expected_wheel = {p.removeprefix("src/") for p in manifest if p.startswith("src/trishul_agent_hub/")}
    wheel_files: set[str] = set()
    metadata_files: set[str] = set()
    with zipfile.ZipFile(wheel) as archive:
        for item in archive.infolist():
            if item.is_dir():
                continue
            path = item.filename
            if path in wheel_files or path in metadata_files:
                raise RuntimeError("duplicate wheel member")
            if path.startswith("trishul_agent_hub/"):
                source = f"src/{path}"
                if path not in expected_wheel or archive.read(item) != Path(source).read_bytes():
                    raise RuntimeError("unexpected or modified wheel source")
                wheel_files.add(path)
            elif path.startswith("trishul_agent_hub-0.2.0.dist-info/"):
                metadata_files.add(path)
            else:
                raise RuntimeError("unexpected wheel member")
        verify_wheel_security_floor(archive.read("trishul_agent_hub-0.2.0.dist-info/METADATA"))
    if wheel_files != expected_wheel:
        raise RuntimeError("wheel is missing reviewed package files")
    required_metadata = {
        f"trishul_agent_hub-0.2.0.dist-info/{name}"
        for name in ("METADATA", "WHEEL", "RECORD", "entry_points.txt")
    }
    if not required_metadata <= metadata_files:
        raise RuntimeError("wheel metadata is incomplete")
    expected_docs = {
        "README.md",
        "LICENSE",
        "THIRD_PARTY_NOTICES.md",
        "CHANGELOG.md",
        "CONTRIBUTING.md",
        "SECURITY.md",
        "CODE_OF_CONDUCT.md",
        "AGENTS.md",
        "PUBLIC_FILES.txt",
        "pyproject.toml",
        "uv.lock",
    }
    expected_sdist = expected_docs | {
        p for p in manifest if p.startswith(("src/", "tests/", "examples/", "docs/", "scripts/"))
    }
    sdist_files: set[str] = set()
    with tarfile.open(sdist, "r:gz") as archive:
        for item in archive.getmembers():
            if item.isdir():
                continue
            if not item.isfile() or "/" not in item.name:
                raise RuntimeError("unexpected non-file source archive member")
            prefix, path = item.name.split("/", 1)
            if prefix != "trishul_agent_hub-0.2.0":
                raise RuntimeError("unexpected sdist root")
            if path in sdist_files:
                raise RuntimeError("duplicate source archive member")
            sdist_files.add(path)
            if path == "PKG-INFO":
                continue
            if path not in manifest:
                raise RuntimeError("unexpected source archive member")
            source = archive.extractfile(item)
            if source is None or source.read() != Path(path).read_bytes():
                raise RuntimeError("modified source archive member")
    if not (expected_sdist | {"PKG-INFO"}) <= sdist_files:
        raise RuntimeError("sdist is missing reviewed source files")
    print("Wheel and sdist source-member checks passed.")


def installed_version(python: Path, name: str) -> str:
    """Query installed metadata using stdlib only; the affected package is never imported."""
    result = subprocess.run(
        [
            str(python),
            "-I",
            "-c",
            "from importlib.metadata import version; import sys; print(version(sys.argv[1]))",
            name,
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return result.stdout.strip()


def verify_dependency_upgrade(wheel: Path, requirements: Path, venv: Path) -> None:
    """Prove a normal wheel install upgrades the affected API in a separate isolated venv."""
    # packaging is dev-only; child interpreter uses stdlib importlib.metadata.
    from packaging.specifiers import SpecifierSet
    from packaging.version import Version

    run("uv", "venv", "--python", sys.executable, str(venv))
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    run("uv", "pip", "install", "--python", str(python), "--require-hashes", "-r", str(requirements))
    # Seed the previous affected *universal wheel* with its prior lockfile digest.
    # Do not allow an sdist build or import/execute the affected package.
    affected = venv.parent / "affected-otel.txt"
    affected.write_text(
        "opentelemetry-api==1.45.1 "
        "--hash=sha256:b31553efa588ae44bc306f863c785c5333a9ecc091248c6ee68b4b6c87fdedfb\n",
        encoding="utf-8",
    )
    run(
        "uv",
        "pip",
        "install",
        "--python",
        str(python),
        "--no-deps",
        "--only-binary",
        ":all:",
        "--require-hashes",
        "-r",
        str(affected),
    )
    if Version(installed_version(python, "opentelemetry-api")) != Version("1.45.1"):
        raise RuntimeError("failed to seed the affected dependency")
    # Deliberately allow ordinary dependency resolution, not the frozen graph or --no-deps.
    run("uv", "pip", "install", "--python", str(python), str(wheel))
    run("uv", "pip", "check", "--python", str(python))
    if Version(installed_version(python, "trishul-agent-hub")) != Version("0.2.0"):
        raise RuntimeError("unexpected installed Hub version")
    resolved = Version(installed_version(python, "opentelemetry-api"))
    if resolved not in SpecifierSet(PATCHED_OTEL):
        raise RuntimeError("wheel install retained an affected OpenTelemetry API version")
    print(f"Wheel dependency upgrade passed: {resolved}")


def build_and_exercise() -> None:
    """Use the exact locked runtime graph, then install the local wheel without re-resolving it."""
    with tempfile.TemporaryDirectory(prefix="thub-wheel-") as temp:
        root = Path(temp)
        dist, venv = root / "dist", root / "venv"
        requirements = root / "requirements.txt"
        run("uv", "build", "--out-dir", str(dist))
        wheels = list(dist.glob("*.whl"))
        sdists = list(dist.glob("*.tar.gz"))
        if len(wheels) != 1 or len(sdists) != 1:
            raise RuntimeError("expected exactly one wheel and one sdist")
        audit_distributions(wheels[0], sdists[0])
        run(
            "uv",
            "export",
            "--frozen",
            "--no-dev",
            "--no-emit-project",
            "--format",
            "requirements-txt",
            "--output-file",
            str(requirements),
        )
        run("uv", "venv", "--python", sys.executable, str(venv))
        python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        run("uv", "pip", "install", "--python", str(python), "--require-hashes", "-r", str(requirements))
        run("uv", "pip", "install", "--python", str(python), "--no-deps", str(wheels[0]))
        run("uv", "pip", "check", "--python", str(python))
        copied = root / "verify_installed_preview.py"
        shutil.copyfile(Path(__file__), copied)
        isolated = root / "profile"
        isolated.mkdir()
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("HUB_") and key not in {"PYTHONPATH", "VIRTUAL_ENV"}
        }
        env.update(
            {
                "AGENT_HUB_HOME": str(isolated / "hub-home"),
                "HOME": str(isolated),
                "USERPROFILE": str(isolated),
                "LOCALAPPDATA": str(isolated),
                "NO_PROXY": "127.0.0.1",
            }
        )
        run(str(python), str(copied), "--exercise", cwd=isolated, env=env)
        verify_dependency_upgrade(wheels[0], requirements, root / "upgrade-venv")


async def call(url: str, token: str, name: str, /, **args: Any) -> dict[str, Any]:
    """Independent HTTP MCP SDK call; never print session handles or credential values."""
    import httpx2
    from mcp.client import Client
    from mcp.client.streamable_http import streamable_http_client

    http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=15, trust_env=False)
    async with http, Client(streamable_http_client(f"{url}/mcp", http_client=http)) as client:
        result = await client.call_tool(name, args)
    if result.is_error:
        raise RuntimeError(f"synthetic MCP tool failed: {name}")
    text = "".join(c.text for c in result.content if getattr(c, "type", "") == "text")
    return json.loads(text)


def exercise_installed() -> None:
    import httpx

    from trishul_agent_hub import __version__
    from trishul_agent_hub.auth.tokens import generate_token, hash_token
    from trishul_agent_hub.lifecycle import Layout
    from trishul_agent_hub.platform import default_home

    assert __version__ == "0.2.0"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    os.environ["HUB_PORT"] = str(port)
    path = Path(sys.executable).parent / ("thub.exe" if os.name == "nt" else "thub")
    root = Path.cwd()
    layout = Layout.from_home(default_home())
    project = root / "synthetic-project"
    project.mkdir()
    url = f"http://127.0.0.1:{port}"

    def cli(*args: str) -> None:
        run(str(path), *args)

    def key() -> dict[str, str]:
        return {"Idempotency-Key": uuid4().hex}

    cli("--version")
    cli("init", "--workdir-root", str(project))
    try:
        cli("up")
        cli("status")
        cli("doctor")
        assert not layout.runner_pid.exists()
        assert not list(layout.tokens.glob("app-*.token"))
        for file in (".claude.json", ".codex/config.toml", ".gemini/config/mcp_config.json"):
            assert not (root / file).exists()
        owner = (layout.tokens / "owner.token").read_text().strip()
        with httpx.Client(
            base_url=url, headers={"Authorization": f"Bearer {owner}"}, timeout=10, trust_env=False
        ) as admin:
            response = admin.post(
                "/v1/projects", json={"name": "preview", "project_dir": str(project)}, headers=key()
            )
            assert response.status_code in (200, 201)
            response = admin.put(
                "/v1/projects/preview/roles/dev",
                json={"instructions": "Synthetic local message", "manage": False},
                headers=key(),
            )
            assert response.status_code == 200
            tokens = [generate_token(), generate_token()]
            for name, token in zip(("preview-a", "preview-b"), tokens, strict=True):
                response = admin.post(
                    "/v1/app-credentials",
                    json={"app": name, "provider": "local", "verifier": hash_token(token)},
                    headers=key(),
                )
                assert response.status_code == 201

            def tool(index: int, name: str, /, **args: Any) -> dict[str, Any]:
                return asyncio.run(call(url, tokens[index], name, **args))

            handles = []
            for index, name in enumerate(("sender", "receiver")):
                joined = tool(
                    index,
                    "session_join",
                    role="dev",
                    project_dir=str(project),
                    name=name,
                    idempotency_key=uuid4().hex,
                )
                handles.append(joined["session"])
                assert joined["address"] == f"preview/{name}"
            sent = tool(
                0,
                "message_send",
                session=handles[0],
                to="preview/receiver",
                body={"text": "hello from installed wheel"},
                idempotency_key=uuid4().hex,
            )
            assert sent["state"] == "PENDING"
            (delivery,) = tool(1, "inbox_receive", session=handles[1], idempotency_key=uuid4().hex)[
                "deliveries"
            ]
            assert delivery["message"]["body"] == {"text": "hello from installed wheel"}
            ack = tool(
                1,
                "message_ack",
                session=handles[1],
                delivery_id=delivery["delivery_id"],
                expected_version=delivery["version"],
                claim_token=delivery["claim_token"],
                idempotency_key=uuid4().hex,
            )
            assert ack["state"] == "ACKNOWLEDGED"
            for name, token in zip(("preview-a", "preview-b"), tokens, strict=True):
                response = admin.post(f"/v1/app-credentials/{name}/revoke", headers=key())
                assert response.status_code == 200
                identity = httpx.get(
                    f"{url}/v1/app-credentials/self",
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=10,
                    trust_env=False,
                )
                assert identity.status_code == 401
    finally:
        cli("down")
    assert not layout.hub_pid.exists() and not layout.runner_pid.exists()
    try:
        httpx.get(f"{url}/health", timeout=2, trust_env=False)
    except httpx.HTTPError:
        pass
    else:
        raise RuntimeError("hub should be stopped")
    print("Installed-wheel loopback messaging, two MCP sessions, ack, revoke and shutdown passed.")


if __name__ == "__main__":
    if sys.argv[1:] == ["--exercise"]:
        exercise_installed()
    else:
        build_and_exercise()
