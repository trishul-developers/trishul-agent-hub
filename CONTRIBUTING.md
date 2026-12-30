# Contributing to Trishul Agent Hub

Thank you for considering a contribution. The repository is early-stage; small, independently reviewed improvements are especially helpful.

## Before opening a PR

1. Search existing issues and pull requests to avoid duplicates.
2. For new features or changes to public API, protocol, authentication, or process supervision, open an issue first so the scope can be discussed.
3. For a bug, include a minimal reproduction and expected versus observed behavior. **Remove credentials, session handles, personal paths, and message content** from reports and logs.
4. Never submit a public issue containing a vulnerability exploit or a live secret. Follow [SECURITY.md](SECURITY.md).

## Local development

Requires Python 3.14+ and uv.

~~~sh
uv sync --frozen
uv run ruff check .
uv run ruff format --check .
uv run mypy src
uv run pytest -q
~~~

Development commands must pass on both Windows and Linux where the change affects both. CI exercises Python 3.14 and 3.15. If a check cannot run in your environment, say which one and why.

## Submission guidelines

- Target the **main** branch using a focused PR and explain why the change is needed.
- Include a test or an explanation of why the change is documentation-only.
- Update user-facing documentation whenever configuration, protocol, or CLI behavior changes.
- Preserve access control, idempotency, durable state transitions, and runner permissions. See [AGENTS.md](AGENTS.md) for project invariants.
- Keep generated files, local databases, provider login files, bearer credentials, and machine-specific configuration outside the repository.
- Do not add dependencies without explaining their licenses and maintenance costs.
- Be clear about whether an adapter, platform, and CLI version are **actually verified** rather than merely configured.
- Avoid unrelated refactoring in a security or reliability fix.

## Reviews and contribution rights

Maintainers review every change. CI green is necessary but not sufficient to merge. By contributing, you confirm that you have the right to submit your changes under the project's **MIT License**; do not submit copied proprietary code or material you are not authorized to redistribute.

Read our [Code of Conduct](CODE_OF_CONDUCT.md) when participating.
