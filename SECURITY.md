# Security policy

Report vulnerabilities by email to **redevops@redevops.io** (listed on the ReDevOps GitHub organization); please do not file public issues for undisclosed vulnerabilities.

## Things to know before running sidekick
- Agents run auto-approved: edits are accepted and `Bash` is limited to an allowlist (`--approval bypass` removes that limit). Run it only on repositories and machines where that is acceptable.
- `sidekick gateway` triggers auto-approved runs from chat messages; it is closed unless `SIDEKICK_GATEWAY_ALLOW` is set, and `SIDEKICK_GATEWAY_OPEN=1` accepts anyone. It binds `0.0.0.0:8787` by default for webhooks.
- Child processes (Claude Code sessions, the planner, `run_bash`, acceptance checks) get an allowlisted environment, not sidekick's own; model-run commands never receive provider keys or channel tokens. Claude Code children load no MCP servers and no user-level settings or plugins. Children still run as your user and can read your files: see "What the child processes receive" in the README.
- API keys are never accepted on the command line (`--api-key` is refused); use `--api-key-env`, `--api-key-file` (mode 0600) or the provider's key variable.
