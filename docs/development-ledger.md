# Development ledger

The record of what was built, decided and verified, newest first. Add an entry for each
working session.

## 2026-12-03 · Lists, finish screen, packaged builds

**Built**: paste a list to queue one task per line in order; a finish screen ("Tada!" when
everything is done) with tasks, commits pushed, time worked, badges, pull request and
share; it also appears on the next morning's launch. Antigravity takeover with an editing
rule set. Release workflow builds and smoke-tests both apps on every push to main or a
`nightshift-*` branch (`packaging/smoke_test.py` runs a mock night through the packaged
app's own engine, the way the window does).

**Verified**: both apps built on GitHub's runners and passed the smoke test (a mock night
through the packaged app's own engine): the Windows installer and portable zip, and the
macOS app and DMG on Apple Silicon after re-signing ad hoc once Info.plist is edited
(release run 47262456579). 93 tests pass on Linux. **Not verified**: the unit tests on macOS (the GitHub macOS test job failed on 8aee247; logs need sign-in), the Windows
unit-test job (still uses POSIX stand-ins), a real GUI session on either machine, unsigned
first-launch prompts (Gatekeeper, SmartScreen).

## 2026-12-03 · Architect takeover

**Built**: 5 local attempts per step by default, then up to 2 architect takeover attempts
(`executors/architect.py`): Claude Code with `--tools Read,Edit,Write` and
`--permission-mode acceptEdits` in the worktree, or Codex with a workspace-write sandbox and
its shell tool disabled. Takeovers are recorded per attempt (`by`), shown in the ledger,
counted in metrics (`architect_takeovers`, `rescued_by_architect`) and the morning report,
and set from Setup or `nightshift retries`. Readiness warns when no architect can take over.

Antigravity and Grok leads hand the takeover to the next architect that can edit files;
Antigravity's own editing was left out because its permission rules are global (see roadmap).

**Verified**: 89 tests pass, including a step rescued by the architect after the local
model's attempts, a refusal when the architect can't edit files, and the Claude editor's
command contract. **Not verified**: a live Claude or Codex takeover.

## 2026-12-03 · v0.2.0: reliable unattended nights and benchmarking

**Built**
- Commit and push after every reviewed checklist step; one draft pull request per night,
  updated as work lands; crash recovery between a step's commit and its database record.
- Ready-for-tonight checks (`nightshift ready`, **Start**, **Ready check**, Setup → Full
  check); signed-out architects skipped; prompts disabled for Git, ssh and GitHub CLI.
- Keep-awake on macOS, Windows, WSL and Linux.
- Stop button with safe interruption; Windows process-tree handling, run lock and sign-in
  console.
- Ollama detection and native route with a 16k context window; temperature and context
  settings; model quantisation and context recorded from LM Studio and Ollama.
- Shift records, hardware capture, memory and NVIDIA power sampling, metrics with
  model/environment failure classification, badges, morning report summary, decisions and
  recommendations, JSON/CSV exports, history comparisons, delete history.
- Controlled benchmark suites pinned to a starting commit.
- Desktop: traffic lights with labels, per-step lights, dashboard strip, readiness
  checklist with fixes, History tab, Share my shift card, privacy section, GitHub
  repository suggestions, automatic sign-in for private repositories, publishing choice
  on connect, commit identity from GitHub.
- Packaging: Zz app icon, macOS DMG, Windows installer (Inno Setup) and portable zip,
  CI and release workflows.

**Verified**
- 84 automated tests pass on Ubuntu under WSL 2 (2 live tests skipped), including a real
  Stop during validation, per-step pushes to a local bare remote, benchmark replays and
  readiness push checks.
- Desktop views rendered in headless Chromium against real state from a demo shift.

**Not yet verified**
- Any run on Windows; the DMG and Windows installer builds; live provider sign-in checks
  on a Mac (keychain behaviour); Ollama with a real model; NVIDIA power sampling over a
  full night.

**Decisions**: see [roadmap](roadmap.md#decisions-taken-in-this-round).
