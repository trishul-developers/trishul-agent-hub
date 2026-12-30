# Trishul Agent Hub

**A local-first coordination layer for AI coding agents.** Connect Claude Code, Codex, Antigravity, and other MCP-capable clients to a shared messenger, keep participant identities and messages organized across projects, and optionally supervise headless CLI participants.

Trishul Agent Hub is **not** an LLM, model proxy, or agent reasoning engine. The agents and their prompts decide what to do; the hub provides local identity, authorization, durable message delivery, and execution supervision.

> **Status:** developer preview (v0.2.0). This is actively developed and not audited for hostile multi-tenant or internet-facing deployments. The service is designed for loopback use on a trusted machine.

## What it provides

- **One CLI:** install the Python package and use the **thub** command to initialize, start, inspect, and stop the hub.
- **Cross-tool messenger:** agents join project-scoped participant sessions and exchange messages using MCP tools.
- **Durable delivery:** claim/ack workflow, explicit delivery state, idempotency, and redelivery of unacknowledged messages.
- **Optional headless runner:** supervised local CLI participants with workdir checks and configurable approval levels.
- **REST + MCP:** integrations can use the REST API or the MCP interface.
- **Multi-project support:** register multiple project roots; role and provider catalogs are configuration driven.
- **Local-first defaults:** service listens on IPv4 loopback, 127.0.0.1:8765, by default.

## Requirements

- **Python 3.14 or later** (CI covers Python 3.14 and 3.15)
- **uv** package manager: https://docs.astral.sh/uv/
- Windows or Linux; macOS is intended but not part of the current CI matrix
- Optional: installed and authenticated provider CLIs for each tool you want to connect

## Install and start

Upgrading from v0.1.x? Stop both old processes with `thub down` before installing the new version. Use a literal loopback IP, not a hostname.

From a Git checkout, in PowerShell or a Unix shell:

~~~sh
uv tool install .
thub --version
thub init
thub up
thub status
thub doctor
~~~

Alternatively, install a matching wheel from [GitHub Releases](https://github.com/trishul-developers/trishul-agent-hub/releases). Use the v0.2.0 wheel when that version has actually been released. A source checkout is the preview's starting point. PyPI installation is only advertised once its publication and package provenance have been verified.

The hub runs on **http://127.0.0.1:8765**. For its MCP endpoint use **http://127.0.0.1:8765/mcp**. To connect an app, first review `thub connect claude-code --dry-run`, then run `thub connect claude-code` (or the corresponding supported target) if you approve its configuration change. Restart that app.

- **thub init** creates a local data home and owner-controlled credentials.
- **thub up** starts only the local messenger. It does not launch the headless runner or modify client configuration.
- **thub up --connect-apps** explicitly opts in to updating packaged client registrations; use per-app dry-run and connection commands for finer control.
- **thub up --runner** opts in to headless supervision. Unverified adapters are refused unless explicitly enabled for that process.
- **thub down** stops the local services.
- **thub doctor** checks local messaging; add `--runner` only when you want executable provider diagnostics.

Tokens are generated on your machine. **Never commit runtime token files, client credentials, session handles, local hub databases, or local MCP configuration containing bearer tokens.**

## First two-agent conversation

1. Start the hub, then open two connected agent sessions.
2. In each session, ask the agent to call **whoami** and **project_register** for the project root if not already registered.
3. Join two distinct participant addresses with **session_join**, e.g. two distinct implementor names using the bundled minimal catalog. Each session receives its own session handle.
4. Send a message from one participant with **message_send** to the other's address.
5. The receiving participant checks **inbox_wait**, claims via **inbox_receive**, replies if needed, and acknowledges with **message_ack**.

See the [guided messenger walkthrough](docs/quickstart.md) and [protocol reference](docs/agent_protocol.md). This is a coordination demonstration, not a claim that autonomous development is safe without human review.

## Documentation

| Guide | Purpose |
| --- | --- |
| [Install and first start](docs/install.md) | Package installation, Windows/Linux paths, diagnosis |
| [Two-agent quickstart](docs/quickstart.md) | First conversation with two connected clients |
| [Client connection guide](docs/clients.md) | MCP client setup, per-client timeout constraints |
| [Agent messenger protocol](docs/agent_protocol.md) | Session handles, claim/reply/ack, standby |
| [Headless runner](docs/headless.md) | CLI participant setup and approval levels |
| [Architecture](docs/architecture.md) | Messenger design and security boundaries |

## Safety and limitations

- **Local trust boundary:** keep 127.0.0.1 binding; non-loopback binds are rejected, including legacy opt-in settings. No LAN/internet service is supported.
- **Headless execution:** a participant allowed to run a local CLI can modify files or execute commands according to the provider CLI's effective permissions. **Full/unrestricted approval modes are dangerous.** Review configuration before enabling them.
- **Adapter verification:** shipped runner templates contain unverified adapters that are denied by default. The explicit process flag `--allow-unverified-adapters` is an experimental opt-in, not a sandbox guarantee. Do not register headless participants until you have read [the headless safety guide](docs/headless.md).
- **Provider limitations:** MCP and CLI behavior can vary between versions; support depends on the locally installed provider tools and their authentication state.
- **No hosted control plane:** this project does not access your model subscription or send prompts to external APIs itself; your agent CLIs may do so under their own terms.

Security issues should be reported privately: see [SECURITY.md](SECURITY.md).

## Contributing and license

Contributions are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md), [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md), and the [MIT License](LICENSE). Third-party dependencies remain under their own licenses. See [third-party notices](THIRD_PARTY_NOTICES.md).
