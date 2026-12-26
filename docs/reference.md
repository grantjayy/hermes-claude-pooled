# Provider reference

## Login and routing

### Proxy mode

The proxy account pool owns account selection and upstream credentials. Use subscription credentials only if you intend to keep requests on subscriptions. A proxy key does not tell Hermes whether the proxy can use metered credentials or paid fallback routes.

The relay connects directly to the configured loopback proxy. It does not use `HTTPS_PROXY`, `HTTP_PROXY`, or `NO_PROXY` for that hop. It replaces native authorization with the proxy bearer and strips `x-api-key`. A proxy failure does not trigger direct Anthropic routing or an API-key fallback inside this plugin. Hermes still owns its own auxiliary and fallback routing.

Proxy mode does not use `CLAUDE_CODE_OAUTH_TOKEN`, a profile's Claude login directory, or the Hermes credential pool for this provider. It also skips `extra_usage` checks and ignores `upstream_url`, `upstream_proxy`, and `upstream_ca_file`. `/usage` reports that it cannot show the selected account's limits and sends no usage request. A malformed proxy configuration reports the same configuration error as a turn.

The picker lists the pinned catalog, not models verified for a specific pooled account. Proxy mode skips the CLI handshake that lists an account's models and records Claude Code's model facts. Setup reports CLI readiness, not a proxy health check. The plugin limits what native sends to the relay, but does not control how many upstream retries the proxy makes.

### Direct mode

Run `claude auth login` to sign in locally. The plugin lets Claude Code manage its login and never reads its credential files. It removes only a stale, empty refresh lock using the CLI's own stale window. A supported binary can be selected with `CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND`.

For a separate login directory, sign in with `CLAUDE_CONFIG_DIR` set to that directory. The plugin selects the directory from the first nonempty value below:

1. The profile's `claude_config_dir` setting.
2. `CLAUDE_SUBSCRIPTION_DIRECTSDK_CONFIG_DIR`.
3. Inherited `CLAUDE_CONFIG_DIR`.
4. The CLI's default directory.

An active profile's own OAuth token takes precedence over its selected directory. A nonempty `claude_config_dir` prevents the process's inherited token from overriding that profile's directory. The plugin avoids exporting the default directory as `CLAUDE_CONFIG_DIR` because that changes the Keychain lookup on macOS.

A served profile without its own login normally shares the launch profile's login. Turn on `isolate_profile_logins` to require a separate login for served profiles. The install owner controls this setting, not the served profile. A login that cannot be resolved safely is refused before Claude Code starts.

Hermes' [credential pool](https://hermes-agent.nousresearch.com/docs/user-guide/features/credential-pools) can hold Claude config directories or tokens from `claude setup-token`. A nonempty pool overrides the default login and keeps a turn on the selected login. After a login hits its plan limit, the next request can use another login. The in-flight turn never switches accounts. The default `fill_first` strategy avoids rotating away from each account's warm prompt cache on every request.

`/usage` asks Claude Code for account usage without sending a Messages request. It follows the active login and reports the limits native sends. The default `extra_usage: notify` warns after paid extra usage begins. `ask` and `stop` can refuse earlier if you set `extra_usage_reserve_percent`.

The relay uses HTTPS to Anthropic by default. An explicitly configured organization gateway receives the Claude login bearer, so only configure a host you trust. Invalid explicit upstream settings fail closed. The default route uses standard HTTP CONNECT environment settings where supported. Use `upstream_proxy` when bypassing that proxy is not acceptable.

## Native request lifecycle

Hermes starts a fresh Claude Code process for each turn after it acquires a concurrency slot. The slot spans foreground processing and any bounded background cleanup. Cancellation stops the native process tree. A waiter that expires or is cancelled cannot take a later slot.

The plugin replays Hermes history over native stream JSON. It disables native tools, skills, and memory. A local Model Context Protocol helper advertises Hermes tools to native without executing them. Calls without tools do not start the helper. Hermes runs approved tools and feeds their results into the next turn.

An `execute_code` result reaches Claude as the text the script printed. If the script failed, its output was cut, its kernel state was lost or Hermes added a warning, one last line says so: `[execute_code {"status": "error", "exit_code": 1, ...}]`. Hermes' own history keeps the JSON object. A result whose output already contains `[execute_code {` is sent as that JSON, so a printed line cannot pass for the status line.

A request-scoped loopback relay admits the first Messages request. It blocks duplicate generations but permits specific recovery attempts before a usable response. A complete upstream response remains usable if native attempts another generation. Incomplete streams and upstream errors remain failures.

Newer Claude models write most of their notes to the user between tool calls as thinking blocks. The API returns those notes alone or mixed into a summary of the reasoning. When the profile hides reasoning (`display.show_reasoning: false`, with no platform override that shows it) and `display.show_commentary` is on, the provider asks for the notes alone and hands them to Hermes as message text. No reasoning text is stored for those turns. Otherwise it asks for the summary, and the notes stay in the reasoning. `/reasoning show` for one chat does not change the request.

Signed thinking is bound to the history that came before it. If compaction changes that history, the provider asks the API to drop affected thinking blocks instead of failing the turn. It sends the required API beta with adaptive-thinking requests.

For routes pinned to one million tokens, the plugin appends `[1m]` when spawning Claude Code. An unpinned model of a family whose newest pinned model is 1M, and at least as new, runs at 1M as `<id>[1m]` and at 200,000 tokens as the plain id. Other unpinned routes stay at 200,000 tokens. The model picker includes the account's available models without revealing access-gated entries to other accounts.

Claude Code places the prompt cache markers. Delegated turns use the short cache tier unless the operator overrides it. The plugin forwards the cache tier counters Anthropic actually reports. Native list-price estimates do not establish subscription charges.

## Verification

Run the [full suite](../README.md#tests) from the repository root. The test workflow uses Linux, macOS, and Windows. The suite uses local subprocess fixtures and simulated upstreams instead of live subscription calls.

For changes to CLI lifecycle or provider routing, check the admission, proxy, stderr, replay, thinking binding, model route, and cancellation tests. For model changes, check that the advertised window matches the argument the native CLI receives. Run `evals/ci.sh` for the additional local qualification scripts and read their individual requirements before running them.
