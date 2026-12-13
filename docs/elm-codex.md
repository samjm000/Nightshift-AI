# ELM with the Codex CLI

NightShift can run Codex through an OpenAI-compatible provider that supports the Responses API.
The planner and Codex takeover editor use the same provider settings. NightShift still runs both
with its fixed sandbox and disabled tools.

The quickest way is the app: **Setup → Add an architect → "ELM, University of Edinburgh (through
Codex)"**, pick a model from ELM's chat models, grouped by family (default `gpt-6.2-sol`). The dialog finds
your key in the login Keychain; only if it is missing, step 2 opens a terminal running
`security add-generic-password -U -s elm-api-key -a "$USER" -w` to store it. Then **Test and add**. The list then shows `OpenAI Codex (ELM · <model>)`. From the terminal:

```sh
nightshift architect elm --model gpt-6.2-sol   # route Codex through ELM
nightshift architect elm --off                 # back to your own ChatGPT sign-in
```

Either writes the settings below. To write them by hand, add a Codex provider under `architect.providers` in `~/.nightshift/config.yaml`. Replace the model
ID with the one selected for the study:

```yaml
architect:
  order: [codex]
  providers:
    codex:
      timeout_seconds: 900
      args:
        - --model
        - gpt-6.2-sol
        - --config
        - model_provider="elm"
        - --config
        - model_providers.elm.name="ELM"
        - --config
        - model_providers.elm.base_url="https://elm.edina.ac.uk/api/v1"
        - --config
        - model_providers.elm.wire_api="responses"
        - --config
        - model_providers.elm.auth.command="/usr/bin/security"
        - --config
        - model_providers.elm.auth.args=["find-generic-password", "-s", "elm-api-key", "-w"]
```

Codex CLI 0.177 reads `auth.command` as one program and `auth.args` as its arguments, as in
`~/.codex/config.toml`; it rejects a list in `auth.command`. The Keychain command is deliberately fixed to the `elm-api-key` service (a password item in your login
Keychain). Codex invokes the command when it needs the key. NightShift never places the key in its
config; the app reads it only to fetch ELM's model list for the model picker, holding it in memory for
that one request.
The provider config parser rejects other `auth.command` values and any Codex args that could
override the sandbox, approval policy, or disabled tools.

If the credential is already available in the launching shell instead, replace the `auth.command`
entry with:

```yaml
        - --config
        - model_providers.elm.env_key="ELM_API_KEY"
```

Set `ELM_API_KEY` in the shell that launches NightShift. NightShift passes only that named
credential and `CODEX_HOME` to Codex. The key is not saved in the NightShift config, reports,
ledgers, or logs; known ELM key strings and environment variables named as credentials are
redacted from output.

Run `nightshift doctor` to check the CLI flags and configured credential, then
`nightshift architect check codex` for a small structured ELM request. The readiness check also
uses a small structured request for a custom Codex provider. Custom providers do not have
ChatGPT plan limits, so the Usage screen says `ELM: tokens counted, no plan limits`; it does not
probe usage or apply plan reserves.

The Responses API configuration is required for Codex's structured output. Record the exact ELM
model, reasoning effort, Codex CLI version, and applicable limits and billing before a study run.

## Token categories

NightShift exports uncached input, cached reads, cache writes, output, reasoning, and total tokens.
Reasoning is reported as a subset of output. A high-reasoning Responses API check returned 25 input
tokens, 48 output tokens (41 reasoning), and 73 total; the output count must not add reasoning a
second time. Read cache counts from `input_tokens_details.cached_tokens` and
`input_tokens_details.cache_write_tokens` (or Codex's equivalent top-level fields).

The experiment CSV has run-level fields, plus `--per-task` and `--per-step` exports. Planning and
takeover writing are separate, and readiness requests appear under an overhead bucket. Failed
architect calls and garbled-response retries remain separate entries in the task's call history,
with any usage that the CLI reported before failure.

```sh
nightshift experiment export pathrad-elm --csv
nightshift experiment export pathrad-elm --csv --per-task
nightshift experiment export pathrad-elm --csv --per-step
```
