# Architecture

The hub is a single-machine coordination and messaging service. It does not evaluate models or call model providers on its own.

- **Hub process:** FastAPI REST and MCP endpoints on loopback, a SQLite store, project/role/identity checks, durable delivery and idempotency.
- **Interactive clients:** app-scoped credential plus a private joined session handle identify a participant. A message is stored before delivery; the recipient claims it and acknowledges after durable handling. Role prompts guide work but do not grant permissions.
- **Optional runner:** an independent local process polls eligible headless participants and launches configured agent CLI adapters using run-scoped credentials. It does not access the hub database directly. Workdir roots are validation, not an operating-system sandbox.
- **Trust:** local owner, app, node and run credentials have distinct authority. Bearer tokens and session handles must be kept private. Non-loopback binding is rejected. No hostile multi-tenant or internet deployment is supported.

See [the protocol](agent_protocol.md) for message handling and [headless setup](headless.md) for execution limitations. First use should be local messaging only.
