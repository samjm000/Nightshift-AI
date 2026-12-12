# Privacy

Night Shift AI is a Doctors that Code project. It runs on your computer and has no
account, no server and no backend of its own.

## What stays on your computer

Everything Night Shift records: the task queue, ledgers, logs, morning reports, shift
records, benchmark results and history. It lives in `~/.nightshift` (Windows:
`%USERPROFILE%\.nightshift`), or wherever `--home` points.

Night Shift does not:

- collect credentials, source code, prompts or repository information centrally;
- send telemetry, crash reports or usage statistics;
- upload benchmark results;
- include advertising or tracking code;
- ask for or store provider passwords or tokens. Sign-in normally happens in the
  provider's own official tool (`claude auth login`, `codex login`, `gh auth login` and
  so on). For an API-key Codex provider, NightShift can pass a specifically configured
  environment variable to Codex without saving it; the Keychain `auth.command` option
  lets Codex retrieve the key directly instead.

## What the providers you choose receive

Night Shift orchestrates official, unmodified tools. Each receives what it needs for its
part of the work, under its own terms and data policy:

| Tool | Receives |
|---|---|
| Your architect (Claude Code, OpenAI Codex, Google Antigravity) | The task, its checklist and notes, a bounded list of file names and excerpts, the ledger, validation output and the proposed change for review. Files that look like credentials (`.env*`, keys, `.ssh`, `.aws`) are never offered. A configured API-key Codex provider also receives its credential from the configured environment variable or Keychain command. |
| Your local model (LM Studio, Ollama) | The files it is asked to edit, with the architect's instructions. It runs on your computer or your private network; Night Shift refuses public internet addresses. |
| GitHub, through GitHub CLI and Git | The commits on the `nightshift/` branch and the draft pull request's title and summary, when publishing is on. |

Logs and reports pass through redaction for common secret formats, including ELM key strings,
but project-specific secrets may use other formats: review reports before sharing them.

## Sharing results

**Share my shift** is always manual. You choose the fields, check the preview and approve
it, then copy the text, save a PNG, or open a site's own compose page with the text filled
in to post it yourself. Night Shift sends nothing. Cards never include repository names or
URLs, source code, file paths, task descriptions, prompts, usernames, credentials or
commit identifiers. They show only the model, hardware summary, durations, rates, counts
and badges you select.

## Deleting your data

Setup → Privacy → **Delete local history** (or `nightshift history --delete --yes`) removes
finished tasks, shift records, ledgers, reports and the overnight log. Queued tasks are kept.
Uninstalling the app removes the program but not this data; delete the folder above to
remove everything.
