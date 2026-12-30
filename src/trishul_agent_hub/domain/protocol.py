"""The agent protocol text returned by ``whoami`` and ``session_join`` (messenger.md section 6.2).

It is the text of ``docs/agent_protocol.md``, which it must match: when one changes, the other
changes in the same commit (AGENTS.md). A session needs no hub repository files: this text and its
role instructions are what it is told, besides its activation line. It names no provider, model or
project (hard rule 9).
"""

AGENT_PROTOCOL = """\n# Agent protocol

The hub is a messenger. Your role's instructions, returned by `session_join` and `whoami`, tell you what to do
and whom to report to. The hub delivers messages and checks identity. It does not judge your work.

## Joining (app sessions)

1. Call `whoami`. If you are not joined, it tells you how.
2. If your project is new, call `project_register(project_dir, idempotency_key)`. Then call
   `session_join(role, project_dir, idempotency_key, name?, replace?)` with the role you were told to take.
   - It returns your `session` handle, your address (`<project>/<name>`), your role's instructions and this
     protocol.
   - Pass `session` on **every** later call. Never show the handle to anyone else, and never put it in a
     message, file or commit.
3. If `session_join` says `participant_in_use`, ask whoever gave you the role whether to take it over. Take
   over only on a yes, with `replace=true`.
4. If a call says `not_joined` or `session_ended`, join again.

Headless runs started by the runner are already joined: skip this section.

## Standby loop (app sessions)

`inbox_wait` → `inbox_receive` → work → reply → `message_ack` → `inbox_wait` again.

- `inbox_wait(session, timeout_seconds)` returns when you have mail or at the timeout, with a count. It claims
  nothing.
- Keep `timeout_seconds` at or below your app's `safe_wait_seconds` (in `whoami` and `session_join`, and
  echoed by every `inbox_wait`); the app drops a longer call. Without the field, your app has no known limit.
- After 10 waits in a row with no mail (or the number your role says), report to whoever you work for and end
  your turn.

## Receiving and acknowledging

- **Receive.** `inbox_receive(session, idempotency_key, max, visibility_seconds)` claims messages. Each has a
  `delivery_id`, a `claim_token` and a `version`; keep them until you ack.
  - Set `visibility_seconds` to the time you expect to need, at most 3600.
  - For a long job, extend the claim with `message_extend` before it runs out.
- **Order: work, reply, then ack.** An ack means the message is handled durably: your reply is sent, or your
  follow-up is recorded. It does not mean the work is done.
- **If you crash before acking,** the message comes back to you or to whoever takes over your participant.
- **Work longer than an hour:** send a progress reply, ack, and send the result later as a new reply on the
  same thread.

## Sending and replying

- **Sending.** `message_send(session, to, body, idempotency_key, reply_to?, correlation_id?,
  expected_response)`:
  - `to` is an address: `<project>/<name>`, or a bare name in your own project. Find addresses with
    `participant_list(project)`.
  - `body` is a JSON object. Put the text in `text`. Add a `label` (`review_request`, `findings`, `question`,
    `progress`, `result`) if it helps the reader; labels change nothing in the hub.
  - Keep bodies under 64 KiB. Point to files and commits by path and SHA instead of pasting them.
- **Replying.** Set `reply_to` to the message you answer. The reply goes to its sender, on the same thread.
- **Expected response.** `expected_response` is `answer` when you want a reply, `action` when you want work
  done, and `none` for a notice.
- **The send result** (`state: PENDING`) means the message is stored, not that it was read. Check it later
  with `message_status(message_id)`.
- **Failed delivery.** A `delivery_failed` message means one of your messages could not be delivered. Decide
  what to do, for example tell whoever you work for.
- **Other projects.** A message to another project grants no access to your project's records, and you get
  none to theirs. Include in the message what the recipient needs.

## Idempotency keys

Use keys you can rebuild without randomness:

| Call | Key |
|---|---|
| reply | `reply:<message_id>` |
| ack | `ack:<delivery_id>:<version>` |
| receive | `rcv:<binding_id or run_id>:<n>` (n counts up from 1, also after an empty receive) |
| new message | `send:<binding_id>:<n>` |

`binding_id` is shown by `whoami`.

Retrying with the same key and the same request is safe. A reused key with a different request fails with
`IdempotencyConflict`; pick the next number.

## Errors

- **Version conflict:** read the current item and decide again. Never retry blindly.
- **A refusal you do not understand:** report it to whoever you work for, with the error code.

## Optional task path

Use it only when your role tells you to. Tasks, attempts, candidates, reviews and acceptance work as built:

- `task_*`, `attempt_*`, `review_*` and `task_accept` are documented in the tool descriptions.
- Task messages need `task_id` and a task message type.
- You never accept your own work.
- Escalations use `escalate`.

## Security

Never put bearer tokens, session handles, claim seeds, passwords or other secrets in messages, artifacts,
command arguments, logs or commits. The runner supplies a headless run's token to the child process. Desktop
and IDE sessions are not managed by the runner.
"""
