# NightShift AI

NightShift AI queues software development tasks, asks an architect for a bounded plan,
runs an executor in a Git worktree, validates the changes, and writes a morning
report. v0.1 targets Apple Silicon Macs with 16 GB of unified memory and runs
one task at a time. Each run's tasks commit in order to one local overnight
branch, `nightshift/<date>`, ready to review as a single pull request.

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
2. Under **Architects**, select **Add architect**, sign in and test the provider
   in the dialog, then add it to your list. Drag entries to change their order.
3. Start the local server in LM Studio 0.4 or newer and load one chat model.
   Under **Local model**, use **Find & test LM Studio** with the default endpoint
   `http://127.0.0.1:1234/v1`, or LM Studio's private network address (for example
   `http://192.168.1.20:1234/v1`) when it runs on another machine or on Windows
   while NightShift runs in WSL. Public internet addresses are refused. NightShift
   detects the loaded model and runs a short chat test. A fresh profile uses
   **Mock** so the demo runs without a model or account. [LM Studio loaded model API](https://lmstudio.ai/docs/developer/rest/list)
4. In **Tonight's tasks**, type a task and press Enter, or upload or drop a
   UTF-8 `.md`, `.markdown`, or `.txt` note up to 24 KB anywhere on the
   window. Each note creates a task. Top-level bullets, numbered
   items, and unchecked boxes become steps. Checked items stay in the brief
   as context. Prose goes to the architect as a task brief. Select the task to
   see its progress in the live ledger.
5. Name tonight's branch in the footer, or leave it as today's date, and
   click **Start NightShift**. It preflights and works through the list in
   order on that one branch, stopping at the first task that does not
   complete. **Run next task** runs just one. When the run ends, the
   **NightShift over** summary opens the **Handover** tab: what got done, any
   problems, and where the time went. The **Log** tab shows timings, retries,
   architect handovers, and errors.

All tasks in a run share one overnight branch, `nightshift/<YYYY-MM-DD>` by
default or `nightshift/<name>` with `nightshift run --branch-name NAME`. The
first task starts from the branch selected during setup, and each later task
starts from the previous task's commit, so fixes can build on each other. Every
completed task adds one commit titled with the task, which the ledger links to
its attempts and validation results. A failed task adds nothing, and the next
task continues from the last good commit. A second run on the same day
continues the same branch. In the pull request, review the night as a whole or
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
| Codex | Run `codex login` and complete ChatGPT sign-in. `nightshift architect check codex` sends one synthetic planning request. [Codex authentication](https://learn.chatgpt.com/docs/auth) |
| Antigravity | Start `agy` to complete browser sign-in. Configure the planning-only rules below before running `nightshift architect check agy`. [Antigravity headless mode](https://antigravity.google/docs/cli/headless/) |
| Grok Build | Run `GROK_HOME="$HOME/.nightshift/provider-homes/grok" grok login`. Use the matching path if you set `NIGHTSHIFT_HOME` or `--home`. This keeps the NightShift login profile separate from everyday Grok plugins and settings. Then run `nightshift architect check grok`. [Grok CLI settings](https://docs.grok.com/build/settings) |

Merge these Antigravity planning-only denials into `permissions.deny` in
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
own validation, review, and attempt budget. NightShift writes a single commit
after every step succeeds. It updates `~/.nightshift/ledgers/TASK_ID.md`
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
- Authentication, usage limits, and transient service failures block the
  affected task and stop the batch. After resolving a blocker, run
  `nightshift task retry TASK_ID` to requeue the task with its remaining
  attempt budget. Use the same command for interrupted work.
- The next run marks unfinished execution as interrupted and reconciles any
  persisted validated commit checkpoint. Inspect interrupted or failed
  worktrees before continuing. Worktrees are retained for review.
- Each run writes a Markdown morning report and per-task JSON with the
  plan, command outputs, errors, validation status, and bounded diff.
  `nightshift report` regenerates them from SQLite.

See [architecture and operational limits](docs/architecture.md) and
[release notes](docs/release-notes.md).

## Build a Mac app

On an Apple Silicon Mac with Python 3.12 or later:

```sh
python3 -m pip install -e '.[bundle]'
sh packaging/build-macos.sh
```

The build produces `dist/macos/NightShift.app` and a ZIP with Python and
pywebview included; the window uses the Mac's own WebKit. System Git still runs repo operations. Aider, LM Studio, provider CLIs,
and model downloads are separate and used only when you configure those features.
For a distributable release, set `NIGHTSHIFT_CODESIGN_IDENTITY` to your
Developer ID Application identity and `NIGHTSHIFT_NOTARY_PROFILE` to an
existing `notarytool` Keychain profile before building. Verify the packaged app
on a clean Mac before sharing. [PyInstaller macOS signing](https://pyinstaller.org/en/stable/feature-notes.html#macos-binary-code-signing)

## Tests

```sh
python -m pip install -e '.[test]'
python -m pytest -q
NIGHTSHIFT_LIVE=1 python -m pytest -q -m live -k claude
NIGHTSHIFT_LIVE=1 NIGHTSHIFT_TEST_MODEL=YOUR_MODEL_ID python -m pytest -q -m live -k aider
```

The deterministic tests mock external agents and exercise an actual local Git
repository. The live smoke tests require explicit opt-in and skip if their
dependencies or credentials are unavailable. This release's integration
verification is recorded in the release notes.
