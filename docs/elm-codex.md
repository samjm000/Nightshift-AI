# ELM with the Codex CLI

NightShift can run Codex through an OpenAI-compatible provider that supports the Responses API.
The planner and Codex takeover editor use the same provider settings. NightShift still runs both
with its fixed sandbox and disabled tools.

Add a Codex provider under `architect.providers` in `~/.nightshift/config.yaml`. Replace the model
ID with the one selected for the study:

```yaml
architect:
  order: [codex]
  providers:
    codex:
      timeout_seconds: 900
      args:
        - --model
        - gpt-6-luna
        - --config
        - model_provider="elm"
        - --config
        - model_providers.elm.name="ELM"
        - --config
        - model_providers.elm.base_url="https://elm.edina.ac.uk/api/v1"
        - --config
        - model_providers.elm.wire_api="responses"
        - --config
        - model_providers.elm.auth.command=["security", "find-generic-password", "-s", "elm-api-key", "-w"]
```

The Keychain command is deliberately fixed to the `elm-api-key` service. NightShift does not read
the key from Keychain or place it in its config; Codex invokes the command when it needs the key.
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
