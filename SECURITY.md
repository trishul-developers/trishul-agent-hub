# Security Policy

## Supported status

Trishul Agent Hub v0.2.x is an **early release**; security fixes are prioritized on the latest main branch and latest released version. No production-grade security certification or hosted/multi-tenant isolation claim is made.

## Report a vulnerability privately

**Do not open a public GitHub issue or pull request containing a vulnerability, credentials, or exploit details.**

Preferred: use **Private vulnerability reporting / Report a vulnerability** under the repository's GitHub **Security** tab, when enabled. If it is not available, contact a repository maintainer privately through their GitHub profile and request a secure reporting channel. Please do not paste the exploit into a public discussion while arranging contact.

Include affected version/commit, a concise impact description, a minimal reproduction with synthetic data, and whether credentials may have been exposed. Avoid transmitting live keys, tokens, private prompts or internal customer data.

Maintainers will acknowledge and triage privately; no fixed response-time SLA is promised.

## Trust model

- **Single-machine / trusted-local:** the hub listens on IPv4 loopback by default. Do not expose it directly on the internet or shared LAN.
- **Credentials:** owner, app, node and run credentials have different responsibilities. Never place actual bearer tokens in Git, issues, PRs, Actions logs, or shared configuration files.
- **Runner:** headless agents execute separate provider CLIs. Workdir checks are **not** a guarantee of sandbox isolation across all providers.
- **Unverified adapters:** the shipped runner template permits unverified adapter execution when its override is set. Review the template and permissions before registering headless participants. In particular, unrestricted CLI approval flags can execute arbitrary commands with your operating-system account's rights.
- **Dependencies and models:** the hub itself does not provide model inference; third-party provider CLIs and Python packages have their own security and data-handling properties.

