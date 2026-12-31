# hermes-claude-pooled

This Hermes Agent plugin runs Claude Code on a Claude subscription. Hermes still manages tools, approvals, conversation history, and compaction.

## Why use this fork?

- Use this fork only if you run [CLIProxyAPI](https://github.com/router-for-me/CLIProxyAPI) in front of a pool of Claude subscription accounts and send requests at high volume.
- CLIProxyAPI selects the account. The plugin uses a proxy access key instead of a local login and skips `/usage` probes that would describe the wrong account.
- For all other setups, use [upstream Claude Subscription DirectSDK](https://github.com/NousResearch/hermes-official-plugins/tree/main/claude-subscription-directsdk). It supports direct logins and Hermes-managed credential pools.

## Requirements

- Hermes Agent 0.21.4 or newer. This plugin does not require Hermes Agent Oren. Use a current Hermes release for credential-pool support in direct mode.
- Python 3.10 or newer for the plugin. Hermes core dependencies in the test workflow require Python 3.14.
- The official Claude Code executable. Minimum versions: Opus 5.6 and Sonnet 5.6 need 2.1.354, Opus 5.5 needs 2.1.280, Sonnet 5.5 needs 2.1.284, Haiku 5.5 needs 2.1.293, and Fable 5.2 needs 2.1.321. See [Claude Code model configuration](https://code.claude.com/docs/en/model-config) for model access and newer routes. An older CLI answers `400 Claude Code … does not support this model`; run `claude update`.
- For proxy mode, a running CLIProxyAPI instance on loopback and a proxy access key. The plugin does not install or configure CLIProxyAPI.

## Claude Code updates and new models

- The installed Claude Code decides the `opus`, `sonnet`, `haiku`, and `fable` aliases, effort levels, and thinking support for models the plugin does not pin. In direct mode, the plugin reads this from Claude Code's `initialize` handshake, which sends no message. It stores the answer per binary in `<HERMES_HOME>/plugin-data/claude-subscription-directsdk/claude-code-models.json`. Each Hermes process reads it once at startup and keeps it, so a new model works after `claude update` and a Hermes restart.
- Proxy mode never runs that handshake, because it needs a local login. A proxy-mode profile uses the pinned model table unless its Hermes home already holds an answer from direct mode.
- A model the plugin has not pinned runs at 1M as `<id>[1m]` and at 200K as the plain id when its family's newest pinned model has a 1M window and it is at least that new. The direct-mode picker lists both rows. If the API refuses the 1M window, use the plain id. Other unpinned models stay at 200K.
- The first time a Hermes process uses a new plugin version, the plugin runs `claude update` once in the background. Failed updates retry after a backoff. Export `DISABLE_AUTOUPDATER=1` in Hermes' environment to skip it.

## Install

1. Install Claude Code with its native installer, `curl -fsSL https://claude.ai/install.sh | bash` (Windows PowerShell: `irm https://claude.ai/install.ps1 | iex`).
2. Install the fork with `hermes plugins install grantjayy/hermes-claude-pooled`. The plugin and provider ID both remain `claude-subscription-directsdk-experimental`.
3. Set `CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_URL` and `CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_KEY` in the environment that launches Hermes. See [Configuration](#configuration).
4. Run `hermes model` and select **Claude Code (subscription)**, or choose the provider in your YAML configuration.

## Configuration

This example selects the provider and shows every plugin setting at its shipped default. Set `model.default` to the model you want to use.

```yaml
model:
  provider: claude-subscription-directsdk-experimental
  default: sonnet
plugins:
  entries:
    claude-subscription-directsdk-experimental:
      settings:
        claude_config_dir: ""
        isolate_profile_logins: false
        claude_code_telemetry: false
        max_concurrent: 4
        extra_usage: notify
        extra_usage_allowed_until: ""
        extra_usage_reserve_percent: ""
        plan_history_days: 0
        upstream_url: ""
        gateway_handles_login: false
        upstream_proxy: ""
        upstream_ca_file: ""
```

- `claude_config_dir`: Select a Claude login directory in direct mode. Empty uses the environment or CLI default.
- `isolate_profile_logins`: Require separate logins for profiles that Hermes serves on behalf of other users in direct mode.
- `claude_code_telemetry`: Enable Claude Code telemetry and error reporting.
- `max_concurrent`: Limit concurrent turn processes per Hermes process. Additional turns wait for a slot within their own request deadline.
- `extra_usage`: Set direct-mode behavior for paid extra usage: `allow`, `notify`, `ask`, or `stop`.
- `extra_usage_allowed_until`: Set an ISO 8601 expiry for allowing extra usage in `ask` mode.
- `extra_usage_reserve_percent`: Refuse a direct-mode request at this plan usage percentage in `ask` or `stop` mode when extra usage is on.
- `plan_history_days`: Keep this many days of plan-limit history in the profile's Hermes home. `0` turns it off. In proxy mode the recorded windows describe whichever account the proxy selected.
- `upstream_url`: Send direct-mode Messages requests to an organization gateway. Empty uses Anthropic.
- `gateway_handles_login`: Keep Claude's models in the Desktop picker in direct mode when the `upstream_url` gateway supplies the Claude credential. It changes only what is listed.
- `upstream_proxy`: Use an HTTP CONNECT proxy in direct mode. Put its credentials in `CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_AUTH` if required.
- `upstream_ca_file`: Add a PEM certificate authority bundle for direct-mode upstream connections.

Set both environment variables to enable proxy mode:

- `CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_URL`: Use an HTTP or HTTPS URL with an explicit port on `localhost` or a literal loopback IP. Use only the root path, with no credentials, query, or fragment. For a remote instance, set up an authenticated local tunnel first.
- `CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_KEY`: Supply the proxy access key through your secret source. Do not use an Anthropic API key here.

Leave inherited Anthropic auth and backend overrides unset in proxy mode. A blank, partial, or invalid pair fails without switching to direct mode. If neither variable is set, direct mode uses a Claude Code login. Set `CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND` if the official executable is not in a standard location.

## How it works

Hermes runs an unmodified Claude Code process and sends its Messages request through a loopback relay. Hermes owns the conversation and executes the tools.

In proxy mode, the relay replaces native authorization with the proxy key. It skips local logins, the Hermes credential pool, `/usage` probes, extra-usage checks, and the organization gateway settings. The concurrency limit still applies. Setup checks local CLI readiness, not proxy health or account access.

Review the [Anthropic Consumer Terms](https://www.anthropic.com/legal/consumer-terms) and [Usage Policy](https://www.anthropic.com/legal/aup) before using a pool. A successful request does not prove account entitlement or show whether extra usage was billed.

See [FORK.md](FORK.md) for upstream differences and [the reference](docs/reference.md) for operational details.

## Tests

Install Hermes core and `pytest` in your test environment. Use Python 3.14, as the test workflow does. From the plugin root, run:

```sh
HERMES_AGENT_REPO=~/.hermes/hermes-agent python -m pytest -q
```

Set `HERMES_AGENT_REPO` to your Hermes Agent source checkout if it lives elsewhere. The test suite does not require a live Claude account or proxy.

## License

[MIT](LICENSE). This plugin forks [Claude Subscription DirectSDK](https://github.com/NousResearch/hermes-official-plugins/tree/main/claude-subscription-directsdk) from Nous Research and contributors. Teknium and unsupportedpastels introduced the original provider in [Hermes Agent PR 105863](https://github.com/NousResearch/hermes-agent/pull/105863).
