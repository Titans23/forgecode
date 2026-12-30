# ForgeCode 1.0.0

ForgeCode is a lightweight extensible Python Agent Harness. This package supplies
the default coding CLI with the application and its pinned ForgeCore wheel.

Use this archive on the Windows x64 or Linux x64 platform it was built for.
Install Git and Node.js 22.13+ first. Keep the original archive and digest
when upgrading. The application version alone cannot identify the Core build.

```sh
npm install -g ./titans23-forgecode-1.0.0.tgz
forge --version
forge config setup
forge
```

The installer prepares Python, uv and required command tools, verifies downloaded
assets, and preserves existing configuration and sessions. Model settings live
in `~/.forge/.env`; process variables and project `.env` values take precedence.
API keys are entered at hidden prompts. `forge config` checks settings without
contacting a model. Installation does not require Docker or WSL.

Ordinary coding uses the host account. Use `forge --access read-only` or
`forge --access workspace-write --write-root .` for file permissions.
These modes deny process tools, Git and verification without explicit host
authorization. They do not provide OS isolation. Existing sessions keep
their permissions. No platform-specific execution package is needed.

Use `Ctrl+O` for reasoning/tool details, `/resume` for recent sessions and `/jobs`
for background commands. For source builds, follow the README at the commit that produced the
archive. That checkout records the exact Core dependency in
`core-artifact.lock` and includes the CLI guide in
`docs/install/terminal-quickstart.md`. The archive and the source checkout each include
`THIRD_PARTY_NOTICES.md` at their root.
