# v0.1.0

- Added a persistent SQLite queue, a CLI, interrupt recovery, and report regeneration.
- Added deterministic mock adapters, Claude Code structured planning, and an
  Aider executor with local OpenAI-compatible inference checks.
- Added per-task worktrees, scoped changes, bounded attempts, subprocess
  timeouts, and optional validated commits.
- Added opt-in live integration smoke tests and a disposable mock demo.

## Verification

- Built and installed the wheel on Linux with Python 3.12.3. The installed CLI
  completed the mock demo in a disposable Git repository.
- The full deterministic suite passed with the standard-library test runner.
  pytest was unavailable in the build environment and package downloads were
  blocked.
- Claude Code 2.1.330 exposed the required options and reported a stored login.
  The live planning request timed out.
- The Aider executable was unavailable, and the environment denied the
  loopback inference probe. Live Aider and LM Studio execution and verification
  on Apple Silicon remain pending.
