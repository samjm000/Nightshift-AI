# Roadmap against the 3 December 2026 specification

Status of each section of the development update, after the v0.2.0 work. **Done** means
implemented and covered by automated tests; **Partial** says what is left;
**Not started** is listed with its blocker.

| § | Area | Status | Notes |
|---|---|---|---|
| 3 | Architect hierarchy | Done | Ordered queue; handover with ledger on usage limit, sign-in, timeout or outage; signed-out architects skipped at the start of the night. Real quota percentage readers are still not connected: no provider offers an official one. |
| 4 | Official CLI sign-in | Done | Status from each provider's own command; no credential is read. **Provider terms for unattended use must be checked before a public release** (Phase 3). |
| 5 | Local model | Done | LM Studio, Ollama (native route with a real context window), other OpenAI-compatible servers; temperature, context, retry limit, timeouts configurable. |
| 6 | GitHub | Done | `gh` sign-in, repository suggestions, clone, `nightshift/<date>` branches, a commit per reviewed step, push after each, one draft PR per night updated as it goes, never merged. |
| 7 | Ledger | Done | SQLite plus a Markdown ledger per task; records architect calls and push status. |
| 8 | Traffic-light dashboard | Done | Grey/red/amber/green/flashing red with text labels; green only after a confirmed push; live dashboard strip; Stop button. |
| 9 | Benchmark metrics | Done, with stated gaps | Premium token counts and context-limit detection are reported as unavailable. Energy is measured only for NVIDIA GPUs; otherwise estimated from `machine_watts` if set. |
| 10 | History and controlled benchmarks | Done | Shift records, comparisons by model, quantisation, context, architect, hardware and combination; benchmark suites pinned to a commit. Replaying recorded architect plans, to isolate the local model completely, is not built yet. |
| 11 | Morning report | Done | Summary, benchmark table, badges, decisions, problems, recommendations, branch and PR; Markdown, JSON per shift, CSV history. |
| 12 | Badges | Done | Derived only from recorded metrics. |
| 13 | Share my shift | Done | Field choice, preview, explicit approval, copy, PNG, X/Bluesky/Reddit/LinkedIn compose pages, Discord by attachment. |
| 14 | Privacy | Done | [Privacy statement](privacy.md); delete local history. |
| 15 | Safety | Done | Run window, retries, timeouts, scoped edits, no prompts at night, keep-awake, safe stop, checkpoints, recovery, push failure detection, redaction. Stalled models are caught by the executor timeout, not by watching output. |
| 16 | Cross-platform | Partial | Windows process handling, run lock, sign-in console and PATH added; **not yet run on a Windows machine**. The CI Windows job reports without blocking until the test suite's POSIX shell stand-ins are ported. |
| 17 | Packaging | Partial | macOS DMG and Windows installer scripts and a release workflow exist; **neither installer has been built and tested on real hardware yet**, and signing needs certificates. |
| 18 | Branding and distribution | Partial | Zz icon, "Night Shift AI" bundle name, Doctors that Code credit. Project page, demo video and example reports are still to do. |
| 19 | Hardware programme | Not started | Needs the Mac Mini and RTX 4070 Ti runs (see below). |

## Next steps, in order

1. **First overnight test on the Mac Mini** (§21): Gemma 4 12B in LM Studio, the
   preferred architect, three tasks with acceptance criteria, publishing to a draft PR,
   an 8-hour window. Run **Full check** before bed. Judge NightShift itself: did it
   stay awake, push, recover, and report clearly?
2. Build and smoke-test the DMG on a clean Mac, and the installer on Windows 11.
3. Port the test suite's shell stand-ins to Python so the Windows CI job can block.
4. Verify each provider's terms for unattended subscription use; disable any
   integration that isn't permitted before the public beta.
5. Save a controlled benchmark suite and run it on the Mac Mini and the RTX 4070 Ti
   machine with the same model, then publish the comparison.
6. Replay recorded architect plans in controlled benchmarks, so local models can be
   compared without the architect's run-to-run variation.

## Decisions taken in this round

- **Commit and push per checklist step.** Each step is validated and reviewed before
  its commit, so intermediate commits on the night's branch build and pass; finished
  steps survive a later failure. The draft PR collects them for review.
- **The architect takes over before a step fails.** 5 local attempts (configurable), then
  up to 2 where Claude Code or Codex edits the files itself, under the same scope and
  validation checks. Antigravity takes over in accept-edits mode when its global rules use
  NightShift's editing set (commands, web and MCP denied; outside-workspace files left to
  ask, which headless refuses; 1.5.14+). Grok only plans; when it leads, the next
  architect that can edit writes the takeover. The Codex and Antigravity takeovers are not
  yet verified against the live tools.
- **A failed task still stops the night.** Later tasks build on earlier ones on the
  same branch, so carrying on after a failure would stack work on a broken base.
- **Acceptance tests are your validation commands.** Architects describe acceptance
  criteria in their plans, but only commands you configured are ever run.
- **Architect review happens once per step**, after validation passes. Repair plans
  after a failure count as corrective interventions in the benchmarks.
- **Signed-out architects are skipped, not fatal**, as long as one is ready.
- **Green means GitHub has it.** With publishing off, finished work stays amber.
