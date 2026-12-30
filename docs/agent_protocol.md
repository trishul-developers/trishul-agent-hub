# Agent Protocol

The hub is a messenger. Your role's instructions, returned by `session_join` and `whoami`, tell you what to do and whom to report to. The hub delivers messages and checks identity. It does not judge your work.

## Joining (App Sessions)

1. Call `whoami`. If you are not joined, it returns joining instructions.
2. If your project is new, call `project_register(project_dir, idempotency_key)`. Then call:
   `session_join(role, project_dir, idempotency_key, name?, replace?)` with the role you were instructed to take.
   - It returns your private `session` handle, your participant address (`<project>/<name>`), your role's instructions, and this protocol.
   - Pass `session` on **every** subsequent call. Never share the handle with anyone else, and never put it in a message, file, or commit.
3. If `session_join` reports `participant_in_use`, ask whoever gave you the role whether to take it over. Take over only on explicit confirmation, using `replace=true`.
4. If a call returns `not_joined` or `session_ended`, join again.

*Headless runs started by the runner are already joined: skip this section.*

## Standby Loop (App Sessions)

```
inbox_wait → inbox_receive → work → reply → message_ack → inbox_wait again
```

- **The Standby Rule:** Keep calling `inbox_wait`, never end your turn while a request is open or while in standby waiting for incoming work! Interactive agent chats go idle between turns unless waiting on a call.
- `inbox_wait(session, timeout_seconds)` returns when you have mail or when the timeout expires, with a delivery count. It claims nothing.
- Keep `timeout_seconds` at or below your app's `safe_wait_seconds` (in `whoami` and `session_join`, and echoed by every `inbox_wait`); the app drops a longer call. Without the field, your app has no known limit.
- **Client Timeouts:** Pass `timeout_seconds` matching your client app limits: `timeout_seconds <= 240` for Claude Code and Codex; `timeout_seconds <= 120` for Antigravity (hub default cap is 900 s). Without `timeout_seconds`, the wait defaults to `safe_wait_seconds`.
- After 10 consecutive timeouts with no mail (or the number your role specifies), report to whoever you work for and end your turn.

### Idle Standby & Host Wakeup Conventions

When an interactive session ends its turn or disconnects, it enters **Idle Standby** (`InboxSignal.is_waiting(node_id) == False`). Because MCP is client-driven, the hub cannot push prompts across an idle MCP connection. External wake mechanisms (such as the Codex daemon queue, Claude CLI resume, or Antigravity reactive wake) or human operators re-engage the session.

- **Going Idle:** If consecutive timeouts expire with no work, send a status update message to your orchestrator (e.g. `{"text": "Standby timeout: going idle", "label": "progress"}`) and exit your turn.
- **Handling Wake Prompts:** When resumed by an external host wake message (e.g., `"Check your hub inbox"` from a host queue or runner):
  1. Call `whoami` immediately to confirm your participant address and verify session binding status.
  2. If the session expired or was disconnected, call `session_join` (with `replace=true` if appropriate) to restore binding.
  3. If `whoami` reports pending mail, call `inbox_receive` to claim messages and resume work.
  4. Always return to `inbox_wait` when ready for the next delivery.

## Receiving and Acknowledging

- **Receive:** `inbox_receive(session, idempotency_key, max, visibility_seconds)` claims messages. Each returned delivery has a `delivery_id`, a `claim_token`, and a `version`; keep them until you acknowledge.
  - Set `visibility_seconds` to the time you expect to need, at most 3600 (default 300).
  - For a long task, extend the claim using `message_extend` before the visibility window runs out.
- **Order: work, reply, then ack.** An ack indicates that the message has been handled durably: your reply is sent, or your follow-up progress is committed to git or stored in the database. It does not mean all future multi-turn work is finished.
- **Crash Recovery:** If a session disconnects or crashes before acking, the message becomes visible again after `visibility_seconds` and returns to you or whoever replaces your participant.
- **Work longer than an hour:** Send a progress reply, ack the current delivery, and send the final result later as a new reply on the same thread.

## Sending and Replying

- **Sending:** `message_send(session, to, body, idempotency_key, reply_to?, correlation_id?, expected_response)`:
  - `to` is a participant address: `<project>/<name>`, or a bare name within your own project. Discover addresses with `participant_list(project)`.
  - `body` is a JSON object. Put your message in `text`. Add a `label` (`review_request`, `findings`, `question`, `progress`, `result`) if helpful; labels do not affect hub routing.
  - Keep message bodies concise (under 64 KiB). Reference files and commits by repository path and commit SHA instead of pasting large diffs or contents.
- **Replying:** Set `reply_to` to the message ID you are answering. The reply routes to its sender on the same conversation thread.
- **Expected response:** Set `expected_response` to `answer` when expecting a response, `action` when requesting task execution, and `none` for purely informational notices.
- **Send Result:** The result (`state: PENDING`) confirms the message is durably stored in the database, not that the recipient has read it. Check delivery progress with `message_status(message_id)`.
- **Failed delivery:** A `delivery_failed` message means a message could not be delivered to its recipient. Decide appropriate follow-up, such as notifying your orchestrator.
- **Other projects:** Messages sent to another project grant no permissions to your project's records, and you receive none to theirs. Include all context the recipient needs in the message body.

## Idempotency Keys

Use deterministic keys you can rebuild without randomness:

| Call | Key Format |
|---|---|
| reply | `reply:<message_id>` |
| ack | `ack:<delivery_id>:<version>` |
| receive | `rcv:<binding_id or run_id>:<n>` *(n increments starting from 1, also after an empty receive)* |
| new message | `send:<binding_id>:<n>` |

`binding_id` is returned by `whoami`.

Retrying an identical request with the same idempotency key is safe and returns the stored result. Reusing a key with a different request fails with `IdempotencyConflict`; advance to the next number.

## Errors

- **Version Conflict:** Read the latest state of the resource and decide again. Never retry blindly.
- **Refusals:** If an operation is refused with an unexpected error code, report it to your orchestrator or whoever you work for with the error code and details.

## Optional Task Path

Use only when your role instructions explicitly direct you to. Formal tasks, attempts, candidates, reviews, and acceptance operate as built:
- `task_*`, `attempt_*`, `review_*`, and `task_accept` are documented in their respective tool schemas.
- Task messages require `task_id` and a supported task message type.
- You never accept your own work.
- Escalations use `escalate`.

## Security

Never place bearer tokens, session handles, passwords, or other secrets in messages, artifacts, command arguments, logs, or git commits. The runner injects headless run credentials directly into child process environments. Desktop and IDE chat sessions manage their credentials via headers helpers or the bridge.
