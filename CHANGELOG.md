# Changelog

## v0.2.0 — developer preview candidate

- Fresh public-preview source, MIT license and reproducible package metadata (pending maintainer release sign-off).
- **Migration:** `thub up` now starts the messenger only. Use `thub up --connect-apps` or individual `thub connect` commands for deliberate client configuration changes.
- `thub up --runner` explicitly starts headless supervision; unverified adapters require the process-local `--allow-unverified-adapters` flag, even if an older generated runner configuration allowed them. `thub status --runner` and `thub doctor --runner` check the optional runtime.
- Only literal loopback IPs are accepted (including in legacy settings); hostnames are rejected. The preview is for trusted local machines, not a hosted service.
- Add sanitized synthetic examples, documentation, build and fresh-wheel local messaging smoke tests.
- Require `opentelemetry-api>=1.45.2,<2` at runtime and in the lockfile to address [GHSA-mf5v-w3w3-f6cg](https://github.com/advisories/GHSA-mf5v-w3w3-f6cg); wheel installs must upgrade older affected dependencies.

## Earlier development (v0.1.x)

The earlier development versions introduced local REST/MCP coordination, durable messaging, task/run supervision, app credentials, package installation and CLI version reporting. The fresh public history does not import old Git refs, issue discussions, release assets or build logs.
