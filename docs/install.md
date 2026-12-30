# Install and First Start

Trishul Agent Hub runs on a single machine, bound exclusively to `127.0.0.1`. A single command, `thub`, manages the hub service, client configurations, and background runner.

This guide covers installing the wheel, first-time startup, connecting apps, data layout, and troubleshooting. Commands are written for Windows (PowerShell); on Linux and macOS, paths differ only by convention.

> Developer preview: consult [security policy](../SECURITY.md). Headless execution and client changes are separate opt-ins. Unverified adapters are denied unless expressly enabled for the runner process; full approval modes may grant unrestricted local access.

## 1. Install

Requires Python 3.14 or later and [`uv`](https://docs.astral.sh/uv/).

Install from a checkout with `uv tool install .`, or after the v0.2.0 distribution is available install its wheel into an isolated tool environment:

```powershell
uv tool install .\trishul_agent_hub-0.2.0-py3-none-any.whl   # or `uv tool install .` from a git checkout
thub --help
uv tool list
```

`uv tool install` puts `thub` on your PATH. (Run `uv tool update-shell` if `uv` reports that the tool folder is not yet on PATH).

The wheel bundles the built-in default configuration, runner templates, and connect targets. It requires no external source tree. To upgrade:

```powershell
uv tool install --force .\trishul_agent_hub-0.2.0-py3-none-any.whl
```

**Upgrading from v0.1.x:** run `thub down` using the old installation before upgrading. This stops the old runner, including any process started with legacy unverified settings. The new messenger-only startup does not terminate an already running runner. If you previously set `HUB_HOST=localhost`, change it to the literal `127.0.0.1` or a supported loopback IP; hostnames are not accepted.

## 2. Quick Start

Run these commands from any folder. No project directory, environment variables, or pre-existing configuration paths are required:

```powershell
thub init
thub up
thub status
thub doctor
```

- `thub init` creates the runtime data directory, bootstraps the database (`hub.db`), initializes built-in nodes, generates owner-only token files in `tokens\`, and writes `runner\runner.yaml`. It serves the default project configuration packaged inside the hub; custom project directories are an optional override (`--project-dir <folder>`).
- `thub up` starts only the local hub service. It does not start headless execution or change client settings.
- `thub status` reports process IDs, hub health, catalog version, and runner polling activity.
- `thub doctor` checks local messaging. Use `thub doctor --runner` to explicitly execute optional provider diagnostics, and `thub status --runner` when runner health is required.
- `thub down` stops both background processes gracefully. Foreground execution is available via `thub serve` and `thub runner`.

The hub listens on `http://127.0.0.1:8765`. Always connect using the loopback IP address `127.0.0.1`, never `localhost`. On Windows, `localhost` resolves to `::1` (IPv6) first and fails against the IPv4-only bind.

## 3. Connect Each App

Plain `thub up` leaves client settings unchanged. Back up the intended app configuration, preview the plan, then connect only the apps you want to configure. `thub up --connect-apps` explicitly opts into all packaged targets.

```powershell
thub connect claude-code --dry-run
thub connect claude-code
thub connect codex
thub connect antigravity
```

- `--dry-run` prints planned file modifications without contacting the hub.
- `thub connect` issues a distinct app credential, writes an owner-only token file (`tokens\app-<app>.token`), and registers the hub in the app's user-level MCP configuration.
- **Security:** No bearer token is ever written into an app's configuration file. Claude Code and Codex invoke headers helpers (`thub app-header <app>`), while Antigravity communicates via the stdio bridge (`thub bridge antigravity`).
- `tokens\owner.token` is read automatically by `thub connect` (no environment variable required). `HUB_TOKEN` acts as an optional override when set.

Restart client applications after connecting so they load the new MCP registration. See [Connecting Client Apps](clients.md) for app-specific timeout limits and details.

## 4. Join From Chat Sessions

In each chat session of a connected app:

1. Call `whoami` to check join status and read role instructions.
2. Call `project_register(project_dir, idempotency_key)` to register your repository root.
3. Call `session_join(role, project_dir, idempotency_key, name?, replace?)` to claim a participant address (`<project>/<name>`) and obtain a private `session` handle.
4. Pass `session` on every subsequent MCP tool call.
5. Enter the standby loop (`inbox_wait`).

See [Connecting Client Apps](clients.md) and [Agent Protocol](agent_protocol.md).

## 5. Headless Participants

Headless execution is separate and experimental. Read [the runner guide](headless.md), review a custom catalog and verified adapter, and register a headless participant only when intended. `thub up --runner` starts supervision. An unverified adapter is denied unless you explicitly enable it for that process. Do not run these example commands against an existing workspace without review:

```powershell
$env:HUB_TOKEN = (Get-Content "$env:LOCALAPPDATA\TrishulAgentHub\tokens\owner.token").Trim()
thub participant add --project my-project --name reviewer-cli --role reviewer --profile claude-sonnet-5.5-high --runner runtime --workdir "C:\Projects\my-project" --approval read_only
Remove-Item Env:HUB_TOKEN
```

If the explicitly started runner has an eligible verified adapter (or explicit experimental opt-in), incoming mail for `my-project/reviewer-cli` can trigger a headless run, passes instructions and credentials, and records execution logs.

See [Headless Participants](headless.md) for direct provider/model/effort targets, runner configuration, and session policies (`fresh` vs `resume`).

## Where Things Live

| Component | Default Location |
|---|---|
| **Data Home** | `%LOCALAPPDATA%\TrishulAgentHub` on Windows<br>`~/.local/share/trishul-agent-hub` on Linux/macOS<br>*(Override via `AGENT_HUB_HOME`)* |
| **Hub Database & Config** | `<data>\hub\` (`hub.db`, `hub.toml`, `backups\`) |
| **Hub Process Lock & PID** | `<data>\hub\.hub-process.lock`, `<data>\hub\hub.pid` |
| **Token Files** | `<data>\tokens\` (`owner.token`, `app-*.token`, `runtime.token`, owner-only permissions) |
| **Runner Config & State** | `<data>\runner\` (`runner.yaml`, `last-poll`, `runner.pid`) |
| **Process Logs** | `<data>\hub\logs\hub.log`<br>`<data>\runner\logs\runner.log`<br>`<data>\runner\logs\<run_id>.log` |

Ordinary status/setup commands do not print tokens. The app-header helper emits authentication headers to the client: never invoke it into shared logs. Never commit files from `<data>\`, `*.db`, or token files to version control.

## Troubleshooting & Known Issues

- **`localhost` connection failures:**
  The hub binds strictly to IPv4 `127.0.0.1`. On Windows, `localhost` resolves to `::1` first and times out. Always configure URLs as `http://127.0.0.1:8765/mcp`.

- **Client tool-call timeouts on `inbox_wait`:**
  The default hub wait cap is 900 seconds (`inbox_wait_max_seconds`). However, client applications impose shorter execution deadlines:
  - **Claude Code:** 240 s works; 300 s aborts on Claude's idle limit (`CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT` / `MCP_TOOL_TIMEOUT`). Keep `timeout_seconds <= 240`.
  - **Codex:** `tool_timeout_sec = 960` is configured in `config.toml`, but unexplained host errors can occur at 300 s. Keep `timeout_seconds <= 240`.
  - **Antigravity:** Communicates via stdio bridge (`thub bridge antigravity`). Antigravity's client-side tool timeout is 180 seconds (3 minutes); calls exceeding 180 s cause `context deadline exceeded` and terminate the bridge. Keep `timeout_seconds <= 120`.

- **Owner commands & `HUB_TOKEN`:**
  - `thub up`, `thub connect`, and `thub project list|update|remove` read `tokens\owner.token` automatically from the data home.
  - Commands managing lower-level entities (`thub session`, `thub token`, `thub node`, `thub participant`) require `HUB_TOKEN` in the environment:
    ```powershell
    $env:HUB_TOKEN = (Get-Content "$env:LOCALAPPDATA\TrishulAgentHub\tokens\owner.token").Trim()
    thub session list
    Remove-Item Env:HUB_TOKEN
    ```

- **Separate test installations:**
  Set `AGENT_HUB_HOME` to an alternate folder (e.g. `$env:AGENT_HUB_HOME = "C:\Temp\hub-scratch"`) and set `HUB_PORT=8799` to run an isolated instance without affecting production data.

- **Serving custom catalogs:**
  The hub serves the built-in default catalog unless overridden:
  - Recorded during init: `thub init --project-dir <folder>` (persisted to `hub\hub.toml`).
  - Environment override: `$env:HUB_PROJECT_DIR = "<folder>"`.
  - Command-line flag: `thub serve --project-dir <folder>`.

- **Port in use:**
  Default port is 8765. Set `$env:HUB_PORT = "8790"` before `thub init` and `thub up`. All helper commands and client configurations must use the same port.

- **Hub unreachable:**
  Check `thub status`. Review the tail of `<data>\hub\logs\hub.log`. Run `thub down` followed by `thub up` to restart the messenger; opt in to the runner again only if needed.
