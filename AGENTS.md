# Contributing agents

Follow CONTRIBUTING.md and SECURITY.md. Work on an isolated branch and keep changes within the authorized task.

- Preserve the authenticated identity, per-project and session checks; role prompts are not authorization.
- Keep durable state transitions, idempotency, delivery claim/ack and migrations compatible.
- Do not add network exposure or implicit provider execution. Client registration and runner use must be deliberate.
- Never commit a credential, real session handle, database, local machine path or private project data. Use synthetic test fixtures.
- Run Ruff, mypy and pytest with the locked environment. Review first-run changes from an installed wheel, not solely an editable source checkout.
- Report unverified behavior honestly. Do not merge, tag, publish, or invoke external services without authorization.
