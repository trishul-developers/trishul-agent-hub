# Headless Participants and the Runner

> **Developer preview:** The runner is opt-in, and all shipped provider adapters are unverified and denied by default. Only a deliberate `--allow-unverified-adapters` process flag permits them, including on installations with an old generated configuration. Never treat workdir checks or provider approval modes as a sandbox guarantee. Full approval can authorize unrestricted local shell/file access. Prefer read-only, verified configurations and disposable trusted projects.

Headless participants allow agent CLI tools (Claude Code, Codex, Antigravity) to act as background workers without requiring an open interactive chat session. The runner process monitors the hub for mail and launches autonomous agent runs when messages arrive.

## 1. Overview

- **Interactive sessions** join dynamically via `session_join` and maintain active standby using `inbox_wait`.
- **Headless participants** are registered ahead of time. Whenever mail is addressed to a headless participant (with or without a formal task), the runner spawns a supervised child process, injects run-scoped MCP credentials, delivers the activation prompt, and captures execution logs.

## 2. Adding a Headless Participant

Headless participants are registered using the CLI (owner) or via MCP (manage participants). These examples require a custom catalog with the chosen providers, profiles and roles, and a reviewed runner configuration with verified adapters. The minimal bundled catalog is not a live provider integration.

### CLI Command (Owner)
`thub participant add` requires `HUB_TOKEN` set to the owner token:

#### Option A: Using a Named Profile
```powershell
$env:HUB_TOKEN = (Get-Content "$env:LOCALAPPDATA\TrishulAgentHub\tokens\owner.token").Trim()

thub participant add `
  --project my-project `
  --name reviewer-cli `
  --role reviewer `
  --profile claude-sonnet-5.5-high `
  --runner runtime `
  --workdir "C:\Projects\my-project" `
  --approval read_only `
  --max-turn-minutes 30 `
  --session-policy resume

Remove-Item Env:HUB_TOKEN
```

#### Option B: Direct Target (Provider, Model, Effort)
Name the provider, model, and effort directly without needing a catalog profile preset:

```powershell
$env:HUB_TOKEN = (Get-Content "$env:LOCALAPPDATA\TrishulAgentHub\tokens\owner.token").Trim()

thub participant add `
  --project my-project `
  --name worker-cli `
  --role dev `
  --provider claude `
  --model sonnet-5.5 `
  --effort medium `
  --runner runtime `
  --workdir "C:\Projects\my-project" `
  --approval workspace

Remove-Item Env:HUB_TOKEN
```

`--provider` must be a catalog provider from `providers.yaml`, `--model` one of its models (by catalog key or id), and `--effort` one that model lists in `providers.yaml`; the runner adapter maps them to provider-specific CLI flags.
Provide either `--profile NAME` or all three of `--provider`, `--model`, and `--effort`, never both or a partial set. The `participant_add` MCP tool and `POST /v1/participants/headless` accept the same fields and refuse unknown arguments (422).

### Parameters

| Argument | Description | Required / Default |
|---|---|---|
| `--project` | Name of the registered project | Required |
| `--name` | Name of the participant; address is `<project>/<name>` | Required |
| `--role` | Role defined in the project configuration | Required |
| `--profile` | Profile name from catalog (mutually exclusive with direct target flags) | Required unless direct target used |
| `--provider` | Catalog provider name (`providers.yaml`), required for direct targets | Optional (with `--model` & `--effort`) |
| `--model` | Catalog model key or id for the provider, required for direct targets | Optional (with `--provider` & `--effort`) |
| `--effort` | Reasoning effort level listed for the model, required for direct targets | Optional (with `--provider` & `--model`) |
| `--runner` | Identity of the runtime node supervising execution | Required (typically `runtime`) |
| `--workdir` | Working directory where the agent runs | Required |
| `--approval` | Permission level: `read_only`, `workspace`, or `full` | Default: `read_only` |
| `--max-turn-minutes` | Maximum execution time before runner cancels the run | Default: `30` |
| `--session-policy` | `fresh`: new provider session per run<br>`resume`: continue the latest task-free session | Default: `fresh` |

> [!IMPORTANT]
> **Approval Permissions:** `approval=full` grants unrestricted shell and file modifications and is strictly **owner-only**. Participants whose role has `manage: 1` can register headless participants via the `participant_add` MCP tool, but may only assign `approval=read_only` or `approval=workspace`.

## 3. Session Policy: `fresh` vs `resume`

- **`session_policy: fresh`**:
  Each time mail arrives, the runner starts a completely new provider session. Use this for stateless reviews, validation checks, or isolated tasks.
- **`session_policy: resume`**:
  The runner captures the provider's native session reference (e.g. Claude session ID or Codex thread ID) and resumes that session on the next turn. Use this for conversational iterative work across multiple message turns.

## 4. Runner Configuration & Supervision

The runner configuration is initialized by `thub init` at `<data>\runner\runner.yaml` (template: [`examples/runner/runner.yaml`](../examples/runner/runner.yaml)).

- **Supervision:** `thub up --runner` starts the optional runner; `thub down` stops it. `thub up` alone does not start it. Use `thub runner` for a deliberate foreground run. For a separately approved experimental adapter evaluation, `thub up --runner --allow-unverified-adapters` or `thub runner --allow-unverified-adapters` permits unverified adapters for that process only. Stop and restart to change runner trust settings.
  ```powershell
  thub runner
  ```
- **Poll Loop:** The runner polls `GET /v1/runner/work` using its runtime token (`tokens\runtime.token`).
- **Adapter Execution:** When work is eligible, the runner creates a run token, writes an isolated MCP server configuration, and executes the configured adapter command line (`claude`, `codex`, or `agy`).

### MCP Isolation

To prevent conflicts between user-level MCP registrations (`thub connect`) and the runner's per-run credentials, adapters enforce isolation:
- **Claude Code:** Invoked with `--strict-mcp-config` so only the runner's temporary MCP configuration is loaded.
- **Codex:** Invoked with `-c mcp_servers.hub.*` CLI overrides.
- **Antigravity:** Invoked with workspace-scoped `.agents/mcp_config.json`.

## 5. Execution Lifecycle

1. A sender calls `message_send` with `to: "my-project/reviewer-cli"`.
2. The delivery is queued in state `PENDING`.
3. The runner's poll detects the pending delivery and claims it under a new run ID (`01a1...`).
4. The runner launches the agent process with the role's instructions and an activation brief:
   ```
   You are my-project/reviewer-cli (reviewer) on project my-project.
   Follow the agent protocol. Start with whoami and inbox_receive.
   ```
5. The agent starts, authenticates via its run token, calls `inbox_receive`, handles the task, sends its reply via `message_send` (with `reply_to`), and calls `message_ack`.
6. Once the inbox is empty and work is complete, the process exits. The runner marks the run complete and logs execution output to `<data>\runner\logs\<run_id>.log`.
