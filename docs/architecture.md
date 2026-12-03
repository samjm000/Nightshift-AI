# Architecture and operations

The CLI configures the repository allowlist and opens the SQLite queue.
A filesystem lock serializes changes made by NightShift commands in one data
directory. The supervisor guards each state transition and owns the shared
monotonic deadline. It records the plan before executor dispatch and stores
the executor and validation results after each phase.
When Claude becomes unavailable during review, a retry resumes review of the
stored validated tree without spending another executor attempt.

The desktop window is an HTML page in the system web view (pywebview). Its
Python bridge, `nightshift.webapp.api`, submits the same CLI commands as the
terminal in a separate process, so a run continues if the window closes, and
reads the live queue, selected ledger, and latest handover from SQLite and the
report directory. A task can name a local or remote-tracking
source branch. The source resolves to a commit on first execution, while the
registered protected branch continues to govern the checkout safety policy.
GitHub connection uses local Git credentials and keeps its managed clones
under the NightShift data directory. Each run names one overnight branch in
the reserved `nightshift/` namespace, from the local date or a normalized
`--branch-name`. A task records that branch when it starts and takes the
branch tip as its base, or the source branch when the overnight branch does
not exist yet. Each task works in its own worktree, detached at its base.
Task activity timestamps and durations live in SQLite. The desktop combines
that activity with the local overnight batch start, finish, and preflight log.

## Adapter contract

Implement `Architect.decide(ArchitectRequest) -> Decision` and register the
provider with the configuration loader and supervisor. The request contains a
task, attempt number, bounded file inventory/excerpts, an optional preceding
plan, and execution feedback. Return `implement` with a plan containing
instructions and 1–24 relative file paths, or return `completed`, `blocked`,
or `failed` with a summary. `completed` is accepted at review after successful
validation. Repair plans retain the earlier file scope and can add files within
the same limit.

Implement `Executor.implement(Plan, Path) -> Result` to add an executor. The
path is the designated worktree. The executor accepts only the plan's file
scope and returns exit status, stdout, stderr, timeout state, and elapsed time.
Categorized dependency or provider failures can raise `NightShiftError`.
The supervisor dispatches every invocation. Model output is data throughout,
and the user's validation configuration supplies the only test commands.

The CLI accepts an ordered list of installed architect adapters. Tests use
simulated connections. A connection may supply the remaining percentage of
its tightest applicable quota window. A reading below 5% or an explicit
rate-limit error triggers a handover before the next planning or review
response. Login, missing dependency, timeout, and transient failures also
try the next explicitly queued architect. Missing readings are unknown.
Real provider quota readers have yet to be connected.

The SQLite task record is the source of truth. The supervisor refreshes a
per-task Markdown ledger outside the repository after each recorded update.
It sends the same rendered text to the next architect along with structured
execution feedback and the prior plan. A checklist shares one branch and
worktree. Each reviewed step records the accepted staged tree and is skipped
on retry. The supervisor scopes subsequent edits relative to that accepted
tree and commits only after the full checklist passes.

Claude's extra arguments accept pairs for `--model`, `--fallback-model`,
`--effort` and `--max-budget-usd`. Aider's accept pairs for `--edit-format`
and `--encoding`. NightShift checks flag support in installed help before
use. The CLI itself validates provider-specific values and entitlements.
Inference checks use the OpenAI-compatible model list and validate the exact
model ID. They do not load a model or test chat completion.

## Isolation and recovery

Worktrees isolate checkout files and indexes and share Git objects, refs and
repository configuration. Validation runs trusted project code using direct
argv and can run subprocesses. Timeouts kill the child process group. A
program that deliberately starts its own session can escape that group. Use
trusted repositories, installed tool binaries, and validation commands. For
stronger filesystem and network isolation, run the workflow in a dedicated
macOS VM or separate restricted OS account with access to the required
provider login, inference port, repository, and data directory.

Claude runs from an empty temporary directory with built-in tools disabled,
an empty MCP configuration, and supported login still available. Aider runs
with a temporary home and disables Git, automatic lint and test execution,
shell suggestions, URL detection, and analytics. It blocks worktrees with
local configuration files that Aider would load implicitly. The model-visible
paths exclude symlinks and common credential filenames. Redaction covers
common key patterns and sensitive values in the parent environment. Review
reports before sharing them, since project-specific secrets may use other
formats. The local SQLite database stores user-entered task descriptions.

Codex uses a temporary working directory and runtime, a read-only sandbox,
and disables shell tools, hooks, apps, plugins, and web search. Antigravity
uses headless planning mode and checks the documented CLI deny rules before
submitting any context. Grok uses a separate login profile, a read-only sandbox,
a restricted tool list, and explicit deny rules. These adapters may retain run
metadata in their provider-managed stores, and the providers receive the
approved planning context.

NightShift checks that the worktree stays detached at its base revision,
stages only scoped changes, and verifies that tests left the staged tree
unchanged. Each reviewed checklist step (or the whole task, without a checklist)
is committed from its validated tree with the task's current base as parent; the
commit advances the overnight branch only if it still points at that base, or
creates it if it does not exist yet, and becomes the base for the next step.
If anything else moved the branch, the task stops rather than overwriting it.
A checkpoint is stored before each commit, and recovery recognizes an
already-written commit by its parent, tree and step message, then carries on
with the next step.

With publishing on, every new commit is pushed at once (fast-forward only,
never forced) and the night's single draft pull request is created or updated
through GitHub CLI. The task records the last commit GitHub confirmed, which is
what turns its light green. A refused push is recorded on the task and in the
morning report and retried at the next commit and at the end of the night; the
work stays on the local branch. NightShift never merges. With `auto_commit: false`, validated changes remain staged.
Ignored files, host processes, and repository-defined external Git filters
remain outside these file change checks. Git hooks are disabled for NightShift
Git commands.

The configuration example lists all supported keys. Defaults select mock
adapters, a three-attempt budget, five tasks per run, a six-hour run window,
15-minute adapter timeouts, five minutes per validation command, local
commits enabled, publishing off, and an empty validation list. Real adapters
require explicit validation commands. NightShift never merges.

## Unattended operation

`run --overnight` first runs the readiness checks (`nightshift/readiness.py`):
project, Git identity, validation command, GitHub sign-in and a dry-run push,
each architect's sign-in status, the local model's chat reply, keep-awake
support and free space. Failures stop the night before it starts; a signed-out
architect is removed from tonight's queue as long as another is ready. Git, ssh
and GitHub CLI run with prompts disabled (`GIT_TERMINAL_PROMPT=0`,
`GCM_INTERACTIVE=never`, ssh `BatchMode`, `GH_PROMPT_DISABLED`), and every child
process has an empty stdin, so nothing can wait for input. Claude runs with
tools disabled in plan mode and Codex with `approval_policy="never"`, so neither
can ask for approval. `keepawake.py` holds off idle sleep for the run's
lifetime, tied to the NightShift process so a crash releases it.

The window's Stop sends SIGINT (Ctrl+Break on Windows) to the worker's process
group. The worker records the active task as interrupted, writes the reports and
finishes the shift record as stopped.

## Shifts and benchmarks

Each run writes a `shifts` row: kind (shift or benchmark), branch, settings
snapshot (architects, model, quantisation and context as LM Studio or Ollama
report them, attempt and time limits, starting commit, task definitions),
hardware (`hardware.py`), and at the end the metrics from `metrics.py`, which
reads only what the task records contain. The supervisor records each architect
call with its duration; a repair plan after a failed attempt counts as a
corrective intervention. Failures are classified as model-related (code
generation errors, failed acceptance tests, invalid responses, out-of-scope
edits) or environmental (inference, timeouts, rate limits, sign-in, Git,
GitHub). A background sampler records peak memory in use and, with
`nvidia-smi`, GPU power, integrated into energy. Unmeasured values are null and
reported as unavailable. `benchmarks.py` saves the queued tasks with the
starting commit and validation commands as a suite; each run queues fresh copies
pinned to that commit on their own branch and refuses if the project or
validation command differs.
