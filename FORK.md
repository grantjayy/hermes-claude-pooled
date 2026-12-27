# How this fork differs from upstream

This repository forks the `claude-subscription-directsdk` directory in [NousResearch/hermes-official-plugins](https://github.com/NousResearch/hermes-official-plugins/tree/main/claude-subscription-directsdk). It keeps the plugin and provider ID `claude-subscription-directsdk-experimental` so existing Hermes configurations keep working.

## Runtime differences

- **Subscription proxy.** When the dedicated URL and key are set, the relay sends the proxy bearer to a loopback CLIProxyAPI endpoint. CLIProxyAPI owns upstream authentication and account selection. The relay does not forward the local OAuth token or `x-api-key` to that endpoint.
- **Account checks.** Proxy mode skips local and pooled logins, `/usage` probes, and extra-usage checks because those checks cannot describe the selected account. It bypasses organization gateway and CONNECT proxy settings. Setup and the picker do not verify account entitlement. Model pickers treat the proxy key as the profile's login, and a login the proxy refuses points at the proxy configuration, not a Claude sign-in.
- **Native process diagnostics.** The plugin drains bounded Claude Code stderr during requests and summarizes native exit details on failures. It also logs response shape for empty completions without logging the completion text. This helps distinguish a stalled, incomplete, or failed native turn from an upstream API error.
- **Notes between tool calls.** When the profile hides reasoning, the plugin asks for Claude's progress updates instead of the reasoning summary and shows them as message text.
- **Script results.** The plugin sends an `execute_code` result as the printed text, plus one status line when it has something to report, instead of the stored JSON object.
- **Thinking after compaction.** When Hermes rewrites history, adaptive-thinking requests ask the API to drop thinking blocks bound to the old history. The plugin sends the required beta and records the reported drops.

Direct mode remains the default when neither proxy variable is set. Model routing, replay, and single-request admission follow upstream except where noted above. See [the reference](docs/reference.md) for the boundaries of each mode.

## Take upstream changes

Start on a clean maintenance branch based on this fork's `main`. Fetch the official repository and split the plugin directory into root-level history:

```sh
git fetch https://github.com/NousResearch/hermes-official-plugins.git main
git subtree split --prefix=claude-subscription-directsdk FETCH_HEAD
```

Merge the split commit SHA that the command prints, not the monorepo commit:

```sh
git merge --no-ff <split-sha>
```

Keep the existing subtree ancestry. Review conflicts against the runtime differences above. Run the [test suite](README.md#tests), including the proxy, admission, stderr, and thinking-binding tests, before opening the sync pull request.
