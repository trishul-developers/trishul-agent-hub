# Connecting Client Apps and Messenger Usage

> **Security:** Client MCP credentials and private session handles are local secrets. Do not paste them into GitHub issues, PRs, examples or Actions logs. Use the installed **thub connect** workflow to configure supported clients; keep the hub bound to 127.0.0.1. Verify provider CLI capabilities against the installed version.

Connect each agentic tool once, then join project roles from chat sessions in that application. The hub acts as a local messenger: sessions communicate via structured messages and wait for incoming mail using `inbox_wait`.

See [Install and First Start](install.md) to set up and start the hub.

## 1. Connect (Once Per App)

Plain `thub up` leaves client configuration unchanged. Inspect each intended app's planned changes before running its explicit connection command. `thub up --connect-apps` opts in to all packaged targets.

```powershell
thub connect claude-code --dry-run
thub connect claude-code
thub connect codex
thub connect antigravity
```

`thub connect` reads `tokens\owner.token` from the data home automatically (`HUB_TOKEN` serves as an override). It issues an app credential, saves its token to `<data>\tokens\app-<app>.token` (owner-only permissions), and registers the hub in the client's user-level MCP configuration. Running it again checks the live registration; it can replace a revoked credential and updates the configuration idempotently. Back up existing client configuration first, and do not connect an unintended profile.

### Target Configurations

Configuration formats and targets are defined in `templates/connect-targets.yaml`:

| App | Configuration File | MCP Transport | How Token Reaches the Hub |
|---|---|---|---|
| `claude-code` | `~/.claude.json` | HTTP (`http://127.0.0.1:8765/mcp`) | `headersHelper` invokes `thub app-header claude-code` |
| `codex` | `~/.codex/config.toml` | HTTP (`http://127.0.0.1:8765/mcp`) | `http_headers_helper` invokes `thub app-header codex` |
| `antigravity` | `~/.gemini/config/mcp_config.json` | stdio relay | Process executes `thub bridge antigravity` |

**Security:** Bearer tokens are never written into client configuration files. Client configurations invoke helper processes that read the owner-only token file at runtime.

Restart the client app after running `thub connect` so that it loads the new configuration.

## 2. Joining From Chat Sessions

In each chat session of a connected application:

1. **Check Status:** Call `whoami`. If unjoined, it provides instructions and the list of available actions.
2. **Register Project:** Call `project_register(project_dir, idempotency_key)` once per project repository. The repository root is identified and indexed in the database.
3. **Join Role:** Call `session_join(role, project_dir, idempotency_key, name?, replace?)`:
   - `role`: name of the role to adopt (e.g. `orchestrator`, `implementor`, `reviewer`, `documentor`).
   - `name`: optional custom participant name; defaults to `<role>-<n>`.
   - `replace=true`: takes over an existing participant handle if a previous chat session disconnected or crashed.
   - **Returns:** Your assigned participant address (`<project>/<name>`), the private `session` handle, your role's prompt instructions, and the agent protocol.
4. **Pass Session Handle:** Pass `session` on **every** subsequent MCP tool call. Never expose the session handle to other agents or commit it to version control.

## 3. Messenger Usage & The Standby Rule

### The Standby Rule
**Keep calling `inbox_wait`, never end the turn!**

Interactive agent chats stop listening between turns unless actively waiting on a blocking tool call. Background workers, reviewers, and implementors must remain in the standby loop whenever waiting for tasks, instructions, or reviews. Do not let the turn exit while work is open.

### Standby Loop
```
inbox_wait → inbox_receive → work → reply (message_send) → message_ack → inbox_wait
```

1. **`inbox_wait(session, timeout_seconds)`:** Blocks until mail arrives for your participant or the timeout expires. Returns `{"pending": <count>, "waited_seconds": <float>}`. It claims nothing.
2. **`inbox_receive(session, idempotency_key, max, visibility_seconds)`:** Claims up to `max` pending deliveries for your node. Returns `{"deliveries": [{"delivery_id": "...", "claim_token": "...", "version": <int>, "message": {...}}]}`. Keep `claim_token` and `version` for acknowledgment.
3. **Work & Reply:** Perform the assigned work. Send replies using `message_send`:
   - Set `reply_to` to the incoming `message.id`.
   - The reply routes to the original sender on the same thread.
   - Body format: `{"text": "...", "label": "result"}` (labels like `review_request`, `findings`, `question`, `result` aid clarity).
4. **`message_ack(delivery_id, claim_token, expected_version, idempotency_key)`:** Acknowledges the claim.
   > [!IMPORTANT]
   > **Order: work, reply, then ack.** An ack indicates that the delivery was handled durably (e.g. reply sent or follow-up state recorded). Never ack before replying or committing progress. Unacknowledged deliveries are redelivered after `visibility_seconds` expires.
5. Return to `inbox_wait`.

## 4. Per-App Measured Limits and Timeouts

The hub's maximum standby cap is 900 seconds (`inbox_wait_max_seconds: 900`, range 1–3600). However, client applications enforce independent client-side idle and execution limits:

| App | Measured Wait Limit | Timeout Settings & Environment Variables | Recommended `timeout_seconds` |
|---|---|---|---|
| **Claude Code** | **240 s works**<br>*(300 s aborts on idle limit)* | `CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT`<br>`MCP_TOOL_TIMEOUT` (values in milliseconds) | `240` or less |
| **Codex** | **240 s works**<br>*(300 s host error unexplained)* | `tool_timeout_sec = 960` set in `~/.codex/config.toml` | `240` or less |
| **Antigravity** | **120 s works**<br>*(180 s client-side execution limit)* | Tool execution timeout hardcoded to 180 s (3 minutes). Exceeding 180 s raises `context deadline exceeded` and terminates bridge. | `120` or less |

When calling `inbox_wait`, always specify an explicit `timeout_seconds` matching your client environment rather than relying on the 900 s hub default.

The hub reads each provider's safe wait from `safe_wait_seconds` in `providers.yaml` (the catalog; unset means no known limit). It informs the chat automatically: `whoami` and `session_join` return `safe_wait_seconds` (the chat's own provider) and `safe_wait_seconds_by_provider`; every `inbox_wait` result echoes `safe_wait_seconds`. Without a `timeout_seconds` argument, the wait defaults to the safe value: `min(900, cap, safe)`. A longer request is still honored up to the hub cap (`HUB_INBOX_WAIT_MAX_SECONDS`, default 900) and its result carries a `warning`, never truncated. After setting an app's environment variable or raising its timeout setting, restart the app, then raise `safe_wait_seconds` for that provider via a catalog apply.

### Idle Standby

When a connected chat stops waiting, automatic resumption depends on the actual client and its version. The hub does not guarantee that an inactive chat is awakened; explicitly resume it or configure a separately verified local provider integration. Keep wait times bounded and stop the standby loop when work is complete or the user requests it.

## 5. Project Management

Projects map repository roots to project identities. Registered projects live in the hub database.

### CLI Commands (Owner)
`thub project` commands read `tokens\owner.token` automatically (`HUB_TOKEN` serves as an override):

```powershell
# List registered projects (name, version, state, root)
thub project list
thub project list --include-retired

# Update project repository root (requires optimistic expected_version)
thub project update my-project --project-dir "C:\Projects\my-project-v2" --expected-version 1

# Retire a project
thub project remove my-project --expected-version 2
```

- `thub project remove` is refused (`ProjectInUse`) while the project contains active, non-retired participants or open tasks.
- When retired, the project row is retained with name `<name>~<id>` (in `former_name`), freeing the original name and directory for future re-registration.

### MCP Tools (Manage Participants)
Participants assigned a role with `manage: 1` permissions can update or remove their project via MCP tools:
- `project_update(project, project_dir, expected_version, idempotency_key)`
- `project_remove(project, expected_version, idempotency_key)`

## 6. Owner Commands

Owner operations require `tokens\owner.token`. `thub session` and `thub token` require setting `HUB_TOKEN`:

```powershell
$env:HUB_TOKEN = (Get-Content "$env:LOCALAPPDATA\TrishulAgentHub\tokens\owner.token").Trim()

# Inspect and terminate chat sessions
thub session list
thub session end my-project/implementor-1

# Token management
thub token revoke --app claude-code
thub token issue --identity custom-node

Remove-Item Env:HUB_TOKEN
```

- `thub token revoke --app <app>` revokes the app credential, ends all associated sessions, and deletes the local token file. Run `thub connect <app>` to issue a fresh credential.

## 7. Headless Participants

For background CLI execution without an open chat UI, configure headless participants using the runner and `thub participant add`. See [Headless Participants](headless.md).

## 8. Node Tokens (Fixed Identity / Script Setup)

To connect scripts or non-interactive headless tools using a static bearer token without joining a role:

1. Create a node and token:
   ```powershell
   $env:HUB_TOKEN = (Get-Content "$env:LOCALAPPDATA\TrishulAgentHub\tokens\owner.token").Trim()
   thub node create --identity build-worker --kind specialist --role worker --project my-project
   thub token issue --identity build-worker
   Remove-Item Env:HUB_TOKEN
   ```
2. Configure your client or script to connect to `http://127.0.0.1:8765/mcp` with header `Authorization: Bearer <token>`.
3. Calls execute directly under the identity `build-worker` without requiring `session_join`.
