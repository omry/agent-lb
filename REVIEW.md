# Review

Lead with any reproducible release blocker, its location and the smallest correction. Check the public CLI, ports, headers and wire formats against [the keep list](docs/KEEP-LIST.md).

Run `./check` for current changes and `./check --all` before pushing. Full lint includes the proxy architecture check. Use `./check --full` for the additional test floor. Keep the existing CI and migration requirements.

Verify that one failed probe cannot change durable account state. Preserve provider isolation, redaction, quota enforcement and failover. Never include a live key or a private hostname in evidence.
