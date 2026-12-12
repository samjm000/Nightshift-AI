# NightShift AI

**Your computer works while you sleep.** A Doctors that Code project, free and open source.

> **Beta (v0.2.0).** Built and tested on a 16 GB Apple M6 Mac. Feedback and issue reports are
> very welcome.

NightShift AI queues software development tasks, asks a premium architect (Claude Code,
OpenAI Codex or Google Antigravity, through your own subscription) for a bounded plan,
has a local model in LM Studio or Ollama write the code in a Git worktree, validates
every change, and writes a morning report with benchmark results. It runs on Apple
Silicon Macs, one task at a time; Windows 11 builds are included but this beta hasn't been
tested on Windows yet. Each reviewed step is committed to one
overnight branch, `nightshift/<date>`, pushed to GitHub straight away, and collected in
one draft pull request. Nothing is ever merged automatically.

It answers three questions: what did my computer accomplish while I slept, how reliably
did it accomplish it, and which model and hardware combination works best for my work?

It adapts as it goes. Before a night, the architect fits each task to your local model; after
it, NightShift reviews what kept going wrong and suggests what would stop it.

## Built for a 16 GB Apple M6 Mac

NightShift was developed overnight, night after night, on a 16 GB Apple M6 Mac, building a
Godot 4 game. This is the setup that works there:

| | |
|---|---|
| Local model | **Gemma 4 12B** in LM Studio, 5-bit (about 8.3 GB loaded) |
| Context window | **64K**. 128K leaves too little memory on 16 GB and makes long prompts slow; set it when loading (`lms load google/gemma-4-12b --context-length 65536`), as LM Studio can reload a model at its default |
| Speed | about 8 to 10 tokens a second, so a night does a handful of tasks, each split into small steps |
| Architects | Claude Code first, then Codex, then Antigravity; set reserves on the **Usage** tab so a night never uses up your plan |
| Window | optional: start nights with `nightshift run --overnight --detach` and close the window to free about 300 MB |
| Also tried | Qwen 3.5 9B (MLX 4-bit; the 8-bit version doesn't fit). On the same project it wrote 29% of the accepted code in a night, against Gemma's 57% to 84% |

**What a night did, December 2026** (same Mac, Gemma 4 12B, a Godot game of about 500 files):

- **Overnight 9 to 10 December, 12 hours:** 29 of 30 planned steps done: story scenes, two
  companion arcs, a combat move set, walk-in doors, a dodge roll with perfect parry, and a
  distinct look for each area of the game. The local model wrote **57%** of the accepted code;
  every change passed the game's own tests.
- **The next night: 84%** (about 5,950 lines by the local model, 1,150 by the architects;
  6 of 10 tasks, 29 of 42 steps). Reviewing the earlier nights showed the model kept breaking one 85 KB script, so it was
  split into focused files, and NightShift now tells the model how each file is indented and
  repairs indentation it gets wrong. Same laptop, same model.

The share is measured on accepted code only: lines changed by attempts that passed the
project's checks, credited to whoever wrote them. Everything else the model tried and threw
away doesn't count.

## Install

Use Python 3.12 or later and Git. Configure a Git author identity for repositories
where NightShift will commit.

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
nightshift init
```

## Desktop

Launch the desktop app with `nightshift gui`. The window is a small HTML page
shown by [pywebview](https://pywebview.flowrl.com/) in the system web view:
WebKit on macOS, so the app ships no browser engine of its own.

On a fresh workspace, click **Try the demo** to get a disposable Git project
with a two-step task queued. Click **Start NightShift** to watch the live
ledger, the commit, and the **NightShift over** handover at the end. The demo
uses system Git and mock agents, so it needs no network, provider account,
model, or project to import. **Leave the demo** returns to your own workspace.

On Windows, run the current Linux build inside WSL 2. WSLg displays the
window on your Windows desktop. Linux has no built-in web view for pywebview,
so in Ubuntu 24.04 under WSL install the prerequisites with
`sudo apt install git python3.12-venv libnss3 libasound2t64` and install
NightShift with `pip install -e '.[linux-desktop]'`, which adds Qt's web view. Use
`sh examples/mock-demo.sh --gui` from the source directory to open a
disposable project with two checklist items queued for the mock adapters.
[Install WSL](https://learn.microsoft.com/en-us/windows/wsl/install) ·
[WSL GUI prerequisites](https://learn.microsoft.com/en-us/windows/wsl/tutorials/gui-apps)

1. Click **Connect GitHub**, enter a repository, and choose an existing branch.
   For a private repository, use **Sign in** in the dialog or your existing Git
   credentials. NightShift can use GitHub CLI from your PATH. If it is missing,
   **Install GitHub sign-in** downloads the official helper on supported Macs
   or Linux/WSL. The one-time download is about 13–15 MB. NightShift verifies the
   pinned checksum, keeps only the executable in its data folder, and uses
   it for GitHub operations without changing your global Git configuration.
   Copy the code shown in the dialog, select **Open GitHub**, and enter it
   in your browser. Once NightShift confirms the account,
   select **Find branches**. You can also choose a local clone. Set the trusted validation
   command for real runs in the same dialog. [Pinned GitHub CLI release](https://github.com/cli/cli/releases/tag/v2.106.0)
2. Under **Architect**, select **Add architect**. If your provider CLI is
   already signed in, select **Test connection**, then **Add architect**.
   Drag entries to change their order.
3. Start the local server in LM Studio 0.4 or newer, or Ollama, and load one chat model.
   Under **Coder**, use **Find automatically**, or **Test address** with the default endpoint
   `http://127.0.0.1:1234/v1`, or LM Studio's private network address (for example
   `http://192.168.1.20:1234/v1`) when it runs on another machine or on Windows
   while NightShift runs in WSL. Public internet addresses are refused. NightShift
   detects the loaded model and runs a short chat test. **Try the demo** uses
   simulated agents and needs no model or account. [LM Studio loaded model API](https://lmstudio.ai/docs/developer/rest/list)
4. In **Tonight's tasks**, type a task and press Enter, or upload or drop a
   UTF-8 `.md`, `.markdown`, or `.txt` note up to 24 KB anywhere on the
   window. Each note creates a task. Top-level bullets, numbered
   items, and unchecked boxes become steps. Checked items stay in the brief
   as context. Prose goes to the architect as a task brief. Select the task to
   see its progress in the live ledger.
5. Edit tonight's branch name in the footer or use the prefilled local date, and
   click **Start NightShift**. It preflights and works through the list in
   order on that one branch, stopping at the first task that does not
   complete. **Run next task** runs just one. When the run ends, the
   **NightShift over** summary opens the **Handover** tab: what got done, any
   problems, and where the time went. The **Log** tab shows timings, retries,
   architect handovers, and errors.

All tasks in a run share one overnight branch, `nightshift/<DD-MM-YYYY>` by
default or `nightshift/<name>` with `nightshift run --branch-name NAME`. The
first task starts from the branch selected during setup, and each later task
starts from the previous task's commit, so fixes can build on each other. Every
completed task adds one commit titled with the task, which the ledger links to
its attempts and validation results. A failed task adds nothing, and the next
task continues from the last good commit. A second run on the same day
continues the same branch. Each night first fetches the latest from GitHub. A task sent back to the
queue continues its own night's branch, unless that branch's pull request has been merged: then
it joins tonight's branch, which already has its finished steps. In the pull request, review the night as a whole or
revert individual task commits.

By default the branch stays on your computer. To have it waiting on GitHub
in the morning, choose **Setup → After the night**, or run
`nightshift project publishing push` (push the branch) or
`nightshift project publishing pull-request` (push it and open a draft pull
request whose description is the handover). A later run on the same branch
updates that pull request. The push never forces: if the branch on GitHub has
commits NightShift does not, it reports the problem in the handover and leaves
both copies alone. Opening pull requests uses GitHub CLI and your sign-in. The protected branch remains the safety
boundary. GitHub clones managed by the app live under `~/.nightshift/projects`.
Desktop and terminal commands use the same queue, preferences, and reports.
The run continues if you close the desktop window. `nightshift log` shows
recent execution activity, and `overnight.log` is saved with the reports.

## First run

Register a trusted Git repository with an initial commit on `main`. Pass
`--protected-branch NAME` to select another local base branch.

```sh
nightshift project add /path/to/repository
nightshift task add "Demonstrate the NightShift queue"
nightshift run --once
nightshift task list
nightshift status
nightshift report
```

The default mock adapters write the task description to `nightshift-demo.txt`
as a demonstration. Review the commit and worktree location with
`nightshift task show TASK_ID`. See [the disposable demo](examples/mock-demo.sh)
to exercise the same flow without using an existing project.

NightShift stores configuration, the SQLite queue, worktrees, and reports in
`~/.nightshift`. Set `NIGHTSHIFT_HOME` or pass `--home PATH` before the
subcommand to use a different directory. Each data directory registers one
active repository. Existing tasks remain associated with the repository and
protected branch selected at enqueue time. A task joins the overnight branch
and captures its base revision when a run first starts it.

## Connect architects and Aider

1. Install Claude Code and sign in with `claude auth login` using an eligible
   account. NightShift invokes the CLI with its normal stored login. Account
   entitlements, approval settings, and usage limits still apply.
2. Install `aider-chat` in its own environment and put its executable on `PATH`
   or set `executor.executable` to its absolute path.
3. Start LM Studio's local server and select a coding model that fits available
   memory. Use the exact model ID returned by `GET /v1/models` in
   `executor.model`. If the server requires a token, export
   `NIGHTSHIFT_INFERENCE_API_KEY` in the launching shell.
4. Use [the configuration example](config.example.yaml) to set the adapter
   providers and the project's validation argv in `~/.nightshift/config.yaml`.
   Preserve the registered project fields when editing an existing configuration.
5. Run `nightshift doctor` to check Python dependencies, Git, the installed CLI
   flags, Claude login, and model availability. It returns nonzero if any check
   fails, including optional real dependencies when using mock mode.

Use the official CLI sign-in for each additional architect you want in your queue.

| Architect | Setup |
| --- | --- |
| Codex | Run `codex login` for ChatGPT sign-in, or configure an API-compatible provider. `nightshift architect check codex` sends one synthetic planning request. See [ELM with Codex](docs/elm-codex.md). [Codex authentication](https://learn.chatgpt.com/docs/auth) |
| Antigravity | Start `agy` to complete browser sign-in. Configure the planning-only rules below before running `nightshift architect check agy`. [Antigravity headless mode](https://antigravity.google/docs/cli/headless/) |
| Grok Build | Run `GROK_HOME="$HOME/.nightshift/provider-homes/grok" grok login`. Use the matching path if you set `NIGHTSHIFT_HOME` or `--home`. This keeps the NightShift login profile separate from everyday Grok plugins and settings. Then run `nightshift architect check grok`. [Grok CLI settings](https://docs.grok.com/build/settings) |

To let Antigravity also **take over** a step the local model couldn't finish (like Claude
Code and Codex), use this rule set instead. Commands, the web, MCP and unsandboxed actions
stay denied. Files are left to Antigravity's own default: the project folder is allowed,
and anything outside it asks, which an unattended run refuses. NightShift always pins the
mode (plan for planning in an empty folder, accept-edits for a takeover in the task's
worktree). It also requires Antigravity 1.5.14 or later and refuses a takeover in a
repository that carries its own `.agents` hooks, MCP servers or plugins. Leave
`allowNonWorkspaceAccess` off and don't add file, command or web allow rules.

```json
{
  "permissions": {
    "deny": ["command(*)", "unsandboxed(*)", "mcp(*)", "read_url(*)", "execute_url(*)"]
  }
}
```

Antigravity accepts `unsandboxed` rules only for business and enterprise accounts. On other
accounts it warns that they are ignored; that's expected and harmless, because
`command(*)` already denies commands inside and outside its sandbox. Keep the rule:
NightShift checks for it so the same settings are safe on business accounts too.

For planning only, merge these Antigravity denials into `permissions.deny` in
`~/.gemini/antigravity-cli/settings.json` for the account running NightShift.
They also affect interactive Antigravity sessions under that account. NightShift
checks these rules at dispatch and rejects a configured global lifecycle hook
file. Use a CLI profile without custom plugin hooks for unattended operation.
[Antigravity permissions](https://antigravity.google/docs/agent-permissions) ·
[Antigravity lifecycle hooks](https://antigravity.google/docs/hooks)

```json
{
  "permissions": {
    "deny": ["command(*)", "unsandboxed(*)", "read_file(*)", "write_file(*)", "mcp(*)", "read_url(*)", "execute_url(*)"]
  }
}
```

Set your checked providers in preference order, for example
`nightshift architect queue codex agy grok claude`. Put provider-specific executable,
argument, and timeout overrides under `architect.providers` in the YAML file.
Checks send synthetic prompts and may consume a small amount of provider usage.

NightShift sends bounded excerpts from tracked files, the task description,
and repair/review context to the selected architect. Use an approved repository and keep secrets
out of source files and task descriptions. The architect has CLI tools disabled
and delegates through a structured response. Aider receives explicit file paths
and talks to the configured loopback endpoint. [Claude CLI documentation](https://code.claude.com/docs/en/cli-reference),
[Aider options](https://aider.chat/docs/config/options.html),
[LM Studio endpoint documentation](https://lmstudio.ai/docs/developer/openai-compat).

## Tonight's list

Type a feature or bug fix and press Enter, or paste a whole list (numbered, bulleted,
checkboxes or one per line) and each line becomes its own task, in order. Headings such
as "Bugs:" are skipped. Before each step the architect sees the repository's file list
and the most relevant files (the README first), plans the change, and the local model
makes it. Tasks run one after another on the night's branch, each building on the last.
A task that can't be finished commits nothing, so the night carries on with the next one;
it only stops early for a problem every task would hit (signed out, the model server down,
a missing tool) or after three failed tasks in a row.

The list shows tonight's tasks and the ones waiting. When a new night starts, tasks that
finished on earlier nights move to **History**, where each night lists its tasks with their
results; nothing is deleted. Unfinished tasks stay on the list until you send them to the
next night, the backlog, or write them off. **Clear finished** under the list (or
`nightshift task clear`) tidies it straight away. `nightshift task list --all` shows
everything, and `nightshift history --tasks` lists each night's tasks.

### The architect plans the night first

Before the first task, the architect reviews the whole list for your local model: its limits,
its speed and how it has done on earlier nights in this project. For each task it may keep it,
reword it more precisely (exact files and functions, same goal and scope, nothing added or
dropped), split it into steps, give it to the architect from the start when no split would let
the model do it, or move it to the backlog with a note when it builds on work that won't be on
tonight's branch or is too unclear to guess. It also sets the order, so work runs after what it
builds on. Your wording stays in each task's record, the handover lists every change, and a task
is never dropped. Tasks it has already set up aren't reviewed again.

If no architect can plan (signed out, or every plan at its reserve), the night runs the list as
you wrote it. Turn the plan off in **Setup → Plan the night first** or with
`nightshift plan --set off`; benchmarks and experiments never use it, so their tasks stay as
written. To see the plan while you're awake:

```sh
nightshift plan            # show what the architect would change; nothing changes
nightshift plan --apply    # make those changes now
```

### It learns from its own failures

NightShift adapts to your project as it goes. When a night ends, it sorts every failed attempt
by its cause: a file that stops parsing, a test that keeps failing, a model that runs out of
time. It remembers those causes from night to night. When something cost several attempts, or
comes back from an earlier night, the architect works out why and suggests what would stop it:

- **Fix in the project**: for example, split a file too big for the local model to edit
  reliably. Add it as a task with one click (`nightshift review --add N`).
- **Change a setting**: for example, give the steps that touch one file to the architect.
- **For NightShift**: something NightShift itself should handle for every project. Copy a
  ready-made report for its developers (`nightshift review --report N`); it includes the error
  message and file names but no code, and nothing is sent unless you send it.

The findings open the morning handover under **What kept going wrong**. Nothing changes until
you choose. `nightshift review` shows the latest review, `--again` reviews the last night now,
and **Setup → Review the night afterwards** (or `nightshift review --set off`) turns it off.

Some lessons are already built in. Small models often write spaces into files indented with
tabs, which stops GDScript, Python or Makefiles from parsing, so NightShift tells the model
which files use tabs and repairs any space indents before the checks run.

### Unclear tasks get a best guess

Nobody can answer questions at 3am, so the architect doesn't stop to ask. Where a task is
unclear, or mentions something it can't see (a video, a picture, an earlier conversation), it
picks the most reasonable reading that fits the project, carries on, and writes down each
guess. If it blocks anyway, it's asked once more for its best guess. It still stops for things
a guess can't settle safely: secrets, credentials, payments, deleting data, or anything
outside the project. Every guess is listed under **Assumptions to check** in the morning
handover, in the task's ledger and in the pull request.

### Working with a small local model

NightShift plans around what the local model can handle. Each plan request tells the
architect how much file text the model can take in one attempt (from its loaded context and
how fast it reads and writes) and the sizes of the larger files, so plans stay small. On a
task's first plan the architect may split it into 2 to 8 steps, each tested and committed on
its own. A plan that still won't fit goes back to the architect once; after that, or after
two attempts that change nothing, the architect writes that step itself.

Aider is asked for search-and-replace edits unless your configuration says otherwise.
Rewriting whole files is far slower: a 12B model at about 15 tokens a second can't rewrite a
30 KB file within an attempt, but edited one correctly in 20 seconds this way.

When a connected project has files too big for the local model to work on alongside others,
the window suggests a first task that splits them, one step per file (`nightshift task
suggest --add` from the command line). It runs before the rest of the queue, and from then
on the local model can take on much more of the work.
When the night ends the window shows what got done, with the pull request and any badges;
when everything on the list is done, it says so with a little celebration.

## How each change is checked

Leave the validation command empty when you connect a project (or press **Detect** in
Setup, or run `nightshift project detect-validation --save`) and NightShift finds one: it
reads the files your tools leave at the top of the project, tries each likely command on
an untouched copy, and keeps the first that passes. Test suites come first: `npm`/`pnpm`/
`yarn test`, pytest or unittest (with the project's own `.venv`), `cargo test`, `go test`,
`swift test`, `dotnet test`, Gradle, Maven, RSpec, PHPUnit, `make test`, and Godot test
scripts (GUT, or `tests/test_*.gd` scripts that extend `SceneTree` and quit non-zero on
failure). Where a project has no tests, it falls back to a build or syntax check, such as
`npm run build`, a TypeScript type check, a Python syntax check or Godot's script check.
That catches broken code but not wrong behaviour, and the window says so.

Checks named `nightshift:…` are built into NightShift and work the same on every computer.
Task worktrees borrow the project's installed `node_modules`, so JavaScript tests run
without reinstalling; the link is never part of a commit.

## Ready for tonight

Nothing NightShift runs may stop and wait for a person in the middle of the night. Before
a night starts, **Start NightShift** (or `nightshift ready`) checks, while you are awake:

- the project, its Git name and email, and that the validation command passes on the
  untouched project (a command that already fails there would fail every task);
- GitHub sign-in, and push access, proved with a dry-run push that changes nothing;
- each architect's sign-in, from the provider's own status command (`nightshift ready
  --live` or **Full check** also sends each one a tiny test request, which surfaces any
  one-time macOS keychain prompt now rather than at 3am);
- that the local model answers a chat message, and has enough context for the project's
  biggest source file (a plan that won't fit goes straight to the architect instead);
- that the computer can be kept awake, free disk space and memory.

A signed-out architect is skipped for the night and the next one in your order leads;
only when none is ready does the night refuse to start. Git, ssh and GitHub CLI run
with every interactive prompt disabled, so a missing credential fails at once and is
reported instead of hanging. While a night runs NightShift holds off idle sleep
(`caffeinate` on macOS, the Windows power API, `systemd-inhibit` on Linux) and lets the
computer sleep again afterwards. NightShift never asks for, reads or stores a password
or token: every sign-in happens in the provider's own tool.

Connecting a GitHub repository suggests your repositories once you're signed in, starts
GitHub sign-in by itself when a private repository can't be read, and, if the clone has
no Git name and email, uses your GitHub name with GitHub's private noreply address.

## The dashboard

| Light | Meaning |
|---|---|
| Grey | Queued |
| Red | Being worked on |
| Amber | Completed: done and committed (not yet on GitHub, or publishing is off) |
| Green | Verified, committed and confirmed pushed to GitHub |
| Flashing purple | Failed or blocked (a steady ring when the system asks for reduced motion) |

Every light has a text label. Green comes only from a successful push, never from a model
saying it is finished. Above the task list: the current architect, local model, active
task, shift time, done and outstanding work, retries, the latest commit (linked to the
draft pull request) and architect handovers. **Stop** ends the night safely: the current
step is saved as interrupted and **Retry** carries on from it.

## Run from the terminal

Everything the window does has a command, and the window is optional: closing it frees
about 300 MB, which helps on a 16 GB Mac running a local model. A night started from the
terminal also shows up in the window, which can stop it.

```sh
nightshift ready                       # check everything a night needs
nightshift run --overnight --detach    # start in the background and return
nightshift status --watch              # what it's doing now; Ctrl+C leaves, the night keeps going
nightshift stop --wait                 # stop safely; the current step can be retried
```

`--detach` writes the night's output to `~/.nightshift/logs/night-<date>.log`. Without it
the run stays attached to the terminal, and Ctrl+C stops it the same safe way as
`nightshift stop`.

## Plan usage and reserves

The **Usage** tab shows how much of each reported AI plan's 5-hour and weekly limits is used, as a dial
per window, with when each resets. API-key providers such as ELM show that tokens are counted but
have no plan limits. Set a **reserve** to keep part of a plan for yourself: once
only the reserve is left, NightShift hands that architect's work to the next one in the queue,
and if every architect is at its reserve the night stops and says why. Unset reserves are 5%.

Claude Code reports its limits on every call, so a night keeps the reading fresh at no cost.
Codex signed in through ChatGPT only saves them in a session, so NightShift asks it with a tiny
prompt at most every half hour (and on **Refresh**), then removes that session. API-key Codex
providers don't use these plan readings. Antigravity doesn't report its limits.

```sh
nightshift usage                                   # the latest readings and reserves
nightshift usage --refresh                         # refresh the available plan readings
nightshift usage reserve codex --weekly 20         # keep 20% of Codex's week for yourself
nightshift usage reserve claude --five-hour 10 --weekly 25
```

Plan reserves apply to ChatGPT-plan Codex sign-in. An API-key Codex provider such as ELM has no
plan reserve; its reported tokens are still counted. See [ELM with Codex](docs/elm-codex.md).

## Run and recover

Use a checklist to work through several related changes on one branch.

```sh
nightshift task add "Update the guide" \
  --step "Add an installation example" \
  --step "Document recovery"
nightshift run --once
nightshift task ledger TASK_ID
```

Replace `TASK_ID` with the ID printed by `task add`. Each step gets its
own validation, review, and attempt budget. NightShift commits each step as soon as it
passes validation and review and, with publishing on, pushes it and updates the night's
draft pull request, so finished steps are safe on GitHub even if a later one fails. It updates `~/.nightshift/ledgers/TASK_ID.md`
throughout the run and sends the same ledger text to the active architect.
SQLite holds the execution state, and `nightshift report` can regenerate
the local Markdown files.

Set the architect preference order with `nightshift architect queue PROVIDER ...`
or `architect.order` in the YAML configuration. Run `nightshift architect queue`
to see the current order. The mock architect can participate in drills with the
mock executor.

- Use `nightshift run --max-tasks 3` for a bounded batch. The configured
  task count and runtime remain upper bounds. Validation runs in order and
  stops on the first failure. The retry budget counts the initial executor
  attempt and all repairs.
- **Steps don't give up easily.** The local model gets 5 attempts per step (each after the
  architect's repair plan). If it still can't pass validation, the architect takes over
  for up to 2 attempts and writes the change itself: Claude Code with only its Read, Edit
  and Write tools, or Codex in its workspace-write sandbox with the shell disabled, in the
  task's worktree. Antigravity takes over too with its editing rules (below). Grok only
  plans, so when it leads, the next architect in your list that can edit files writes the
  takeover. NightShift's scope and
  validation checks apply to its work exactly as
  to the local model's. Set both numbers under Setup → Project, or with
  `nightshift retries --attempts 5 --takeover 2` (0 turns takeover off). Takeovers use more
  of your subscription and are counted in the morning report.
- Authentication, usage limits, timeouts and transient service failures hand the
  task, with its ledger, to the next architect in your order. When none is left the
  task is blocked and the batch stops. After resolving a blocker, run
  `nightshift task retry TASK_ID` (or **Retry** in the app) to requeue the task.
  The stopped run, with its error, moves to the task's **Previous runs**, and the
  retry starts with a full attempt budget; the architect still sees the earlier
  attempts in its handover. Use the same command for interrupted work.
- The next run marks unfinished execution as interrupted and reconciles any
  persisted validated commit checkpoint. Inspect interrupted or failed
  worktrees before continuing. Worktrees are retained for review.
- Each run writes a Markdown morning report and per-task JSON with the
  plan, command outputs, errors, validation status, and bounded diff.
  `nightshift report` regenerates them from SQLite.

See [architecture and operational limits](docs/architecture.md),
[privacy](docs/privacy.md), the [roadmap](docs/roadmap.md) and
[release notes](docs/release-notes.md).

## Local coder for interactive coding agents

Codex, Claude Code, and Antigravity can call the same Python helper from a
terminal. The helper uses LM Studio's native chat endpoint and sets reasoning
to off on each request. It returns code or a suggested patch for the architect
to review, apply, and test.

Edit `examples/local-coder.json` to use your LM Studio base URL and model ID.
From the repository root, pass a short coding brief containing the relevant
code and acceptance criteria:

```sh
python3 examples/local-coder.py < /path/to/brief.txt
```

On Windows PowerShell, use `Get-Content -Raw .\brief.txt | python .\examples\local-coder.py`.
Copy the Python and JSON files together to use them in another checkout, or
pass `--config /path/to/local-coder.json`. In your agent's project instructions,
you can ask it to delegate small code edits to this command, then review the
output and run the project's checks. Under WSL the helper uses Windows
`curl.exe` when available so the request can follow the Windows LAN route.

## Benchmarks and history

Every run is recorded as a shift on this computer: the architects, local model,
quantisation and context window (as LM Studio or Ollama report them), settings, starting
commit, hardware, and the results. The morning report opens with a summary such as:

```
NIGHT SHIFT COMPLETE
- Duration: 7 hours 42 minutes
- Architect: Claude Code
- Local model: gemma-4-12b · Q4_K_M
- Tasks completed: 8/10
- First-pass success: 75%
- Successful GitHub commits: 8 of 8 pushed
```

followed by reliability, timing and architect-dependency measures, achievement badges,
the architects' decisions, and recommendations for the next shift. Anything that wasn't
measured says "unavailable"; nothing is estimated by a model. Badges follow only from
the recorded numbers. Energy uses the measured NVIDIA GPU draw where `nvidia-smi` is
available, or `benchmarking.machine_watts` if you set it; set
`benchmarking.tariff_per_kwh` for a cost estimate.

```sh
nightshift history                     # past shifts
nightshift history --compare model     # or quantization, context, architect, hardware, combination
nightshift history --csv > shifts.csv  # also --json
nightshift history --delete --yes      # forget finished work, shifts, reports and ledgers
```

A **controlled benchmark** runs identical tasks from the same commit on a fresh branch each
time, so results compare fairly across models, quantisations, architects and machines:

```sh
nightshift task add "Add input validation" --step "Validate the form" --step "Add tests"
nightshift benchmark save forms        # the queued tasks become the suite, pinned to today's commit
nightshift benchmark run forms         # repeat after switching model or architect
nightshift history --kind benchmark --compare model
```

The History tab shows the same comparisons. **Share** turns any shift into an anonymous
card (model, hardware, duration, completion, retries, badges; never repository names,
paths, tasks, prompts, usernames or commits). You choose the fields, check the preview,
and then copy the text, save a PNG, or open X, Bluesky, Reddit or LinkedIn with the text
filled in to post it yourself.

## Local models

Click **Find automatically** to look for LM Studio (port 1234) and Ollama (port 11434),
or enter a server's `/v1` address. Load one chat model first. Ollama runs through Aider's
native Ollama route with a 16k context window by default (`executor.context_window`),
because its OpenAI-compatible route silently truncates to Ollama's small default.
`executor.temperature` sets the sampling temperature.

## Build the apps

Model weights, Git, GitHub CLI, Aider, LM Studio or Ollama and the provider CLIs are never
bundled; NightShift uses them where they're installed.

**macOS (Apple Silicon)**

```sh
python3 -m pip install -e '.[bundle]'
sh packaging/build-macos.sh
```

This makes `dist/macos/Night Shift AI.app`, a drag-to-Applications DMG and a ZIP. Set
`NIGHTSHIFT_CODESIGN_IDENTITY` to a Developer ID Application identity and
`NIGHTSHIFT_NOTARY_PROFILE` to a `notarytool` Keychain profile to sign and notarise.
Verify the DMG on a clean Mac before sharing.

**Windows 11**

```powershell
py -3.12 -m pip install -e .[bundle]
winget install JRSoftware.InnoSetup
./packaging/build-windows.ps1
```

This makes `dist/windows/Night Shift AI/`, a portable ZIP and a setup installer with Start
menu shortcuts and an uninstaller. It installs per user, with no administrator prompt.
Set `NIGHTSHIFT_SIGN_CERT` and `NIGHTSHIFT_SIGN_PASSWORD` to sign with a code-signing
certificate. The window uses Microsoft Edge WebView2, which is part of Windows 11.

**Releases**: pushing a tag such as `v0.2.0` runs `.github/workflows/release.yml`, which
builds both and attaches them to a draft GitHub Release for you to check and publish.
Signing runs when the repository has the signing secrets listed in that file.

## Privacy

No account, no server, no telemetry, no automatic uploads. Everything NightShift records
stays on your computer. The providers you choose receive what they need for their part of
the work, under their own policies. See [docs/privacy.md](docs/privacy.md).

## Tests

```sh
python -m pip install -e '.[test]'
python -m pytest -q   # or: PYTHONPATH=src python -m unittest discover -s tests
NIGHTSHIFT_LIVE=1 python -m pytest -q -m live -k claude
NIGHTSHIFT_LIVE=1 NIGHTSHIFT_TEST_MODEL=YOUR_MODEL_ID python -m pytest -q -m live -k aider
```

The deterministic tests mock external agents and exercise an actual local Git
repository. The live smoke tests require explicit opt-in and skip if their
dependencies or credentials are unavailable. This release's integration
verification is recorded in the release notes.
