# NightShift AI handover for Claude Code

NightShift AI is a local desktop app and CLI for running bounded development
tasks overnight. The desktop uses a dark green interface with a GitHub branch
picker, an ordered architect list, LM Studio autodetection, note uploads, a live
ledger, and an overnight log. The current source in this workspace is the
handoff baseline.

## What is working

- GitHub onboarding accepts an HTTPS repository URL and an existing branch.
  NightShift creates an isolated task branch from the selected revision and
  commits validated work there.
- Markdown and plain-text notes become tasks. Explicit checklist items run in
  order with bounded attempts. The SQLite queue and accepted Git trees support
  crash recovery and replay of unfinished work.
- Claude Code, Codex, Antigravity, Grok Build, and Mock are wired into the
  architect queue. Handover passes the ledger and validation evidence to the
  next configured architect. Real percentage-based quota readers are pending.
- The demo needs system Git and runs locally without provider accounts or a
  model. Private GitHub sign-in can reuse GitHub CLI or install a pinned,
  checksum-verified copy into NightShift's data directory when requested.
- The Apple Silicon build script packages Python and Tkinter. Git, Aider, LM
  Studio, cloud CLIs, and model files are separate.

## v0.2.0 (3 December 2026)

Per-step commits and pushes with one draft PR per night, ready-for-tonight checks,
keep-awake, Stop, traffic-light dashboard, shift records and benchmarks, controlled
benchmark suites, Share my shift, Ollama, Windows support in the engine, DMG and Windows
installer scripts, CI and release workflows. See the [roadmap](docs/roadmap.md) for
status against the specification and the [development ledger](docs/development-ledger.md)
for what was verified. 84 tests pass on Ubuntu under WSL 2.

## Verification and open items (v0.1)

The most recent deterministic run on Ubuntu under WSL 2 finished with 50
passes and 2 opt-in live tests skipped.

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python3.12 -m unittest discover -s tests -v
```

The mock demo produced a validated commit. GitHub connection was exercised
against a local test mirror, and automated tests simulated the device-code
flow, helper download, checksums, and provider handover. The workspace blocked
the live GitHub helper download and denied access to the WSL graphical display.
Codex reported a stored login, but its live smoke request hit a read-only
filesystem error. Antigravity, Grok, and Aider were unavailable in the workspace.

## Suggested next milestone

Run the packaged or source app on the user's desktop. Start with the demo,
then connect a small GitHub repository, check the installed provider accounts,
detect a loaded LM Studio model, and run one real checklist task. Force one
architect handover and inspect the commit, elapsed time, and ledger. Build and
sign the Apple Silicon app on a Mac, then smoke-test the archive from Finder on
a clean Mac before distributing it.

## Entry points

- [Install, desktop use, provider setup, and packaging](README.md)
- [Architecture and operating limits](docs/architecture.md)
- [CLI](src/nightshift/cli.py) and [desktop](src/nightshift/desktop.py)
- [Supervisor and handover](src/nightshift/supervisor.py)
- [Apple Silicon build script](packaging/build-macos.sh)

The original workspace's `.git` directory is read-only. The baseline commit is
exported as `dist/NightShift-AI.git.bundle` and can be cloned into a writable
checkout. The public GitHub repository was empty when this baseline was prepared.
