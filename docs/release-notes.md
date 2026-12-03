# v0.2.0

- Each reviewed checklist step is committed and, with publishing on, pushed at once; one
  draft pull request per night is kept up to date. Green on the dashboard now means
  GitHub has the work.
- New ready-for-tonight checks prove every sign-in, GitHub push access and the local model
  before the night starts. A signed-out architect is skipped instead of stopping the night,
  and nothing NightShift runs can wait for a password or approval prompt.
- The computer is kept awake while NightShift runs, and Stop ends a night safely.
- Traffic-light dashboard with text labels, per-step lights and live shift figures.
- Benchmarking: shift records with hardware and model details, reliability, timing and
  architect-dependency metrics, achievement badges, morning report summary and
  recommendations, history comparisons, CSV/JSON export, and controlled benchmark suites.
- Share my shift: an anonymous, previewed card to copy, save or post yourself.
- Ollama support, temperature and context window settings.
- Windows 11 support in the engine, a Windows installer script, a macOS DMG, and
  release automation.
- Privacy statement and Delete local history.
- Steps get 5 local attempts by default, then the architect takes over and writes the change
  itself (Claude Code or Codex, file edits only); both numbers are set in Setup.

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
