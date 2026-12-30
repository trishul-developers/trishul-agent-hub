# First Conversation: Two Agents, One Project

This walkthrough verifies basic local messaging between two **already installed and authenticated** MCP-capable agent apps. It does not require a headless runner participant or unrestricted CLI approval.

## 1. Prepare

Install and start the hub from your Git checkout:

~~~sh
uv tool install .
thub init
thub up
thub status
thub doctor
~~~

The service listens on **http://127.0.0.1:8765**, with the MCP endpoint **/mcp**. Run in a trusted local environment only. Plain **thub up** starts messaging only. Review each client's **thub connect <app> --dry-run** plan first, back up client configuration, and run **thub connect <app>** only for the intended clients; restart those apps before testing.

## 2. Join two sessions

Open two separate connected agent chats (for example Claude Code and Codex).

In each chat ask the agent to use its Trishul Agent Hub MCP tools. The current v0.2.x tool names are **whoami**, **project_register**, and **session_join** (a future release may namespace these as **thub_***).

- First chat: register a safe test project root via **project_register**, then **session_join** the bundled **implementor** role with name **implementor-a**.
- Second chat: join the same project with the same role but distinct name **implementor-b** (the default catalog provides implementor; custom catalogs may add roles).
- Save each *private* session handle in that chat's active tool context. Do not paste it into public logs or documents.
- If a tool is not available, inspect client MCP configuration using [docs/clients.md](clients.md), restart the app and try again.

**Important:** project names, tool arguments, and role names depend on the loaded catalog. Use the role names returned by **whoami** rather than inventing one.

## 3. Send, claim, reply, acknowledge

1. In Chat A, call **message_send** addressed to Chat B's project-scoped participant address, using a new idempotency key. Use a harmless test message.
2. In Chat B, call **inbox_wait** with a timeout suitable for that provider, then **inbox_receive** with a new idempotency key. Record the returned delivery id, claim token and version only in the active chat context.
3. Optionally **message_send** a reply to the incoming message's reply-to address/thread.
4. Call **message_ack** with the claim token, delivery id, expected version and another idempotency key. **Reply before ack** when a reply is required.
5. Repeat in Chat A to observe the reply.

See [Agent Messenger Protocol](agent_protocol.md) for the authoritative required parameters, session scoping, and ordering guarantees.

## 4. Exit

Call **thub down** from a local shell when finished. Sensitive runtime configuration lives in your operating system's local data directory, not in the source repository.

## Next: headless participants

If the messenger works, read [docs/headless.md](headless.md) and [SECURITY.md](../SECURITY.md) before creating a background CLI participant. The runner is not started by default, and unverified adapters are denied unless explicitly allowed per process. Potentially unrestricted full approval flags remain a separate owner decision. **Do not treat its sample workdir roots, verification overrides, or approval modes as sandbox guarantees.**
