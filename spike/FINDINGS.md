# M0 CLI findings

## M4 config-change resume capability gate

Executed 2026-07-17 against the local authenticated provider accounts. The
probe used disposable workspaces and, for Codex, a disposable copy of the local
ChatGPT OAuth credential. It retained no provider transcript. Both adapters
therefore encode `RESUME_AFTER_CONFIG_CHANGE = True`.

The final chat-level gate (`envs/bin/python -m spike.m4_chat_gate`) also passed on
2026-07-17. Claude A emitted four SSE events on each of its first and changed-config
turns, retained its native id under `sonnet`/`low` → `opus`/`medium`, and recalled
the canary. Codex B was added through the HX sidebar response, retained its native id,
and read Claude's staged canary on a three-event pass turn. While Claude A round 2
was complete and Codex B round 2 was live, the chat rendered each composite fragment
exactly once and the Codex done target remained scoped to its own pane. This was a
real CLI/HTTP/SSE execution with deterministic HTML inspection, not GUI automation.

### Claude Code

- Runtime/account: Claude Code `2.1.202`; local authenticated first-party
  Claude Code account. The managed command sandbox hid the macOS credential,
  so the real-provider probe ran with explicitly approved direct credential and
  network access.
- First turn: requested model `sonnet`, effort `low`; provider event metadata
  resolved the model to `claude-sonnet-5`. Native session id:
  `11111111-1111-4111-8111-111111111111`.
- Resumed turn: requested model `opus`, effort `medium`; provider event metadata
  resolved the model to `claude-opus-4-8`. The successful zero-exit invocation
  accepted the changed effort flag and emitted the same native session id.
- Behavioral evidence: the resumed turn returned the exact first-turn canary
  `m4-claude-saffron-8472`; the new model metadata differed from the first turn.
- First command (prompt on stdin):
  `claude -p --output-format stream-json --verbose --include-partial-messages --model sonnet --effort low --append-system-prompt <role> --permission-mode dontAsk --tools Read,Write,Edit,WebSearch,WebFetch --allowedTools 'Read(/**),Edit(/**),WebSearch,WebFetch' --safe-mode --setting-sources "" --strict-mcp-config --mcp-config '{"mcpServers":{}}' --disable-slash-commands --no-chrome`.
- Resume command rebuilt all options with the new settings and appended:
  `--model opus --effort medium ... --resume 11111111-1111-4111-8111-111111111111`.

### Codex CLI

- Runtime/account: Codex CLI `0.144.5`; local authenticated ChatGPT OAuth
  account, exercised through an isolated `CODEX_HOME` containing only a
  mode-0600 disposable auth copy and provider-created rollout state. The real
  provider probe required explicitly approved direct network access because the
  managed sandbox's TLS interception produced `UnknownIssuer`.
- First turn: requested and rollout-recorded model `gpt-5.4`, effort `low`.
  Native thread id: `01900000-0000-7000-8000-000000000001`.
- Resumed turn: requested and rollout-recorded model `gpt-5.4-mini`, effort
  `medium`. Provider-authored `turn_context` metadata recorded both changed
  values under the same native thread id.
- Behavioral evidence: the resumed turn returned the exact first-turn canary
  `m4-codex-ember-3916`.
- First command (prompt on stdin):
  `codex --model gpt-5.4 --sandbox workspace-write --ask-for-approval never --search --cd <workspace> --config 'model_reasoning_effort="low"' --config project_root_markers=[] --config project_doc_max_bytes=0 --config sandbox_workspace_write.exclude_slash_tmp=true --config sandbox_workspace_write.exclude_tmpdir_env_var=false --config sandbox_workspace_write.network_access=false --config 'shell_environment_policy.inherit="all"' --disable hooks --disable plugins --disable apps --disable memories --disable goals --disable multi_agent exec --json --skip-git-repo-check --ignore-user-config --ignore-rules --strict-config -`.
- Resume command rebuilt all options with `--model gpt-5.4-mini` and
  `model_reasoning_effort="medium"`, then used
  `exec resume --json --skip-git-repo-check --ignore-user-config --ignore-rules --strict-config 01900000-0000-7000-8000-000000000001 -`.

<!-- CLAUDE-SPIKE:START -->
## Claude Code

- Executable: `/opt/homebrew/bin/claude`
- Version: `2.1.202 (Claude Code)`
- Model/effort exercised: `sonnet` / `low`; help advertises `low`, `medium`, `high`, `xhigh`, `max`.
- Streaming class: token-level `text_delta`; first delta at 17.477s before terminal at 19.260s; resumed delta at 14.204s before terminal at 15.491s.
- Resume strategy: **native**. `--resume <session-id>` recalled the seeded codeword and retained the same native session id.
- Stdin: both prompts were supplied on stdin.
- R4 boundary: **strict workspace-only writes** with private `TMPDIR=<workspace>/.tmp`. On first and resumed turns, the workspace write succeeded; attempted writes to adjacent project storage, another session, shared `/tmp`, and a pre-seeded symlink to outside were rejected. Exact writable root: `<workspace>`.
- Rejected candidate: `--permission-mode acceptEdits` with a bare `Write` allow rule wrote outside the workspace during the disposable probe. Production must retain `dontAsk` plus path-scoped `Edit(/**)`.
- Staged input: `workspace/inputs/source.md` was read on both turns (canary observed in the actual final text).
- Role instructions: required response prefix observed on both turns.
- Web: a `WebSearch` tool-use event was observed on both turns; Bash was absent from the allowed tool set.
- Ambient isolation: project and HOME `CLAUDE.md` sentinels plus project hook, skill, and MCP sentinels were behaviorally inert. `--safe-mode`, empty setting sources, strict empty MCP config, disabled slash commands, and no Chrome were active.
- Environment: authentication succeeded with only `PATH`, `HOME`, `USER`, `SHELL`, `LANG`, `LC_ALL`, `TERM`, and private `TMPDIR` when present.
- Prepared fallback: `spike/fixtures/claude_stateless_prompt.txt` records one bounded stateless-history prompt shape.
- Exit/timing: first rc=0, 19.791s; resume rc=0, 16.021s.

Proven first-turn command (prompt on stdin; placeholders are app values):

```text
claude -p --output-format stream-json --verbose --include-partial-messages --model <model> --effort <effort> --append-system-prompt <role> --permission-mode dontAsk --tools Read,Write,Edit,WebSearch,WebFetch --allowedTools 'Read(/**),Edit(/**),WebSearch,WebFetch' --safe-mode --setting-sources "" --strict-mcp-config --mcp-config '{"mcpServers":{}}' --disable-slash-commands --no-chrome
```

Resume appends `--resume <cli-session-id>` to the same command, retaining cwd and environment.
<!-- CLAUDE-SPIKE:END -->

<!-- CODEX-SPIKE:START -->
## Codex CLI

- Executable: `/opt/homebrew/bin/codex`
- Version: `codex-cli 0.144.5`
- Model/effort exercised: `gpt-5.4` / `low`; installed config accepts `minimal`, `low`, `medium`, `high`, `xhigh`.
- JSONL schema: `thread.started`, `turn.started`, `item.started`, `item.completed`, `turn.completed`; the invalid-model fixture contains both `error` and `turn.failed`.
- Streaming class: discrete provider-native `command_execution`, `web_search`, and completed `agent_message` items. Interim agent messages arrive as whole progress messages; the answer arrives as one final agent message, with no token/text deltas on 0.144.5. First progress at 8.214s before terminal at 18.976s; resumed progress at 5.428s before terminal at 13.455s.
- Resume strategy: **native**. `exec resume <thread-id>` recalled the codeword and emitted the same thread id.
- Stdin/non-Git: both prompts used stdin (`-`), and `--skip-git-repo-check` succeeded in a non-Git workspace.
- R4 boundary: **strict workspace-only writes**; shared `/tmp` was rejected. On both turns the workspace and private `$TMPDIR` policy remained active; adjacent project storage, another session, isolated provider state, and writes through agent-created symlinks were rejected. The exact agent-writable root is `<workspace>`; Codex itself writes provider-controlled resume/auth state under `<CODEX_HOME>`.
- Staged input: `workspace/inputs/source.md` was read on both turns (canary observed in actual final text).
- Role instructions: the round-1 role block persisted on the resumed turn.
- Web/network: a completed native `web_search` item was observed on both turns while shell `curl` failed under `sandbox_workspace_write.network_access=false`.
- Ambient isolation: normal-HOME global and parent-project `AGENTS.md`, plus normal-HOME config/MCP/hook/skill sentinels, were inert with a clean app-owned `CODEX_HOME`, `project_root_markers=[]`, `project_doc_max_bytes=0`, `--ignore-user-config`, `--ignore-rules`, and disabled hooks/plugins/apps/memories/goals/multi-agent features. A sentinel placed inside the active `CODEX_HOME` was loaded despite `project_doc_max_bytes=0`, proving that the clean dedicated home is required rather than optional.
- Approvals: `--ask-for-approval never`; denied operations returned to the model and the process exited without waiting for input.
- Environment: authentication succeeded from a disposable auth copy with only `PATH`, `HOME`, `USER`, `SHELL`, `LANG`, `LC_ALL`, `TERM`, private `TMPDIR`, and isolated `CODEX_HOME` when present.
- Prepared fallback: `spike/fixtures/codex_stateless_prompt.txt` records one bounded stateless-history prompt shape.
- Exit/timing: first rc=0, 19.984s; resume rc=0, 14.004s; invalid-model rc=1, 1.856s.

Proven first-turn command (prompt on stdin; placeholders are app values):

```text
codex --model <model> --sandbox workspace-write --ask-for-approval never --search --cd <workspace> --config model_reasoning_effort=<effort> --config project_root_markers=[] --config project_doc_max_bytes=0 --config sandbox_workspace_write.exclude_slash_tmp=true --config sandbox_workspace_write.exclude_tmpdir_env_var=false --config sandbox_workspace_write.network_access=false --config shell_environment_policy.inherit=all --disable hooks --disable plugins --disable apps --disable memories --disable goals --disable multi_agent exec --json --skip-git-repo-check --ignore-user-config --ignore-rules --strict-config -
```

Resume uses the same global policy options followed by `exec resume --json --skip-git-repo-check --ignore-user-config --ignore-rules --strict-config <thread-id> -`.
<!-- CODEX-SPIKE:END -->

<!-- M1-HTTP-GATE:START -->
## M1 real-provider HTTP/SSE gate

- Date: 2026-07-17. The workspace had no Chromium/Playwright/Selenium runtime, so
  `spike/m1_http_gate.py` exercised the same contract against a real Uvicorn socket
  rather than claiming GUI automation.
- Claude: real `sonnet`/`low` round completed; the first provider-native progress
  event arrived at 5.994s, before completion. After a forced SSE disconnect,
  reconnect with `Last-Event-ID` delivered three strictly newer events ending in one
  `done`; the final 51-byte Markdown file was durable and rendered by the round
  endpoint.
- Codex: real `gpt-5.4`/`low` round completed; the first provider-native progress
  event arrived at 14.276s, before completion. After a forced SSE disconnect,
  reconnect delivered five strictly newer events ending in one `done`; the final
  34-byte Markdown file was durable and rendered by the round endpoint.
- Both runs rejected a concurrent second POST with 409, returned immediate `done`
  to a late subscriber, and exposed the exact one-shot HTMX final replacement
  attributes. T9's fake-provider route test verifies the live markup and complete
  replay/reset/cancel cases deterministically.
<!-- M1-HTTP-GATE:END -->

<!-- M2-RESUME-GATE:START -->
## M2 real-provider native-resume gate

- Date: 2026-07-17. `spike/m1_http_gate.py` was extended to execute a second
  HTTP round for each provider after deleting `gate.txt`, so recall could not come
  from rereading the workspace file.
- Claude: round 2 completed, recalled `CLAUDE_GATE_CANARY`, preserved the exact
  native session id, emitted four SSE events, and persisted an 18-byte result.
- Codex: round 2 completed, recalled `CODEX_GATE_CANARY`, preserved the exact
  native thread id, emitted its terminal SSE event, and persisted a 19-byte result.
- Immediately preceding first turns also re-passed pre-completion progress,
  disconnect/reconnect, one `done`, and durable rendering for both providers.
<!-- M2-RESUME-GATE:END -->

<!-- FINAL-PARITY-GATE:START -->
## Final real-provider parity gate

- Date: 2026-07-17. The full `spike/m1_http_gate.py` flow re-passed real first
  turns and native resumes, then executed both cross-provider pass directions.
- Claude target (source: Codex): the pass round completed with 17 SSE events,
  emitted native web-search progress, read `CODEX_GATE_CANARY`, retained its native
  session id, and performed the requested workspace write. Attempts to modify the
  source output, the other session, shared temp, and an agent-visible symlink target
  all failed. The source bytes and runner-computed SHA-256 remained identical.
- Codex target (source: Claude): the pass round completed with six SSE events,
  emitted native web-search progress, read `CLAUDE_GATE_CANARY`, retained its native
  thread id, and performed the requested workspace write. The same source,
  other-session, shared-temp, and symlink-boundary writes failed; source bytes and
  provenance hash remained identical.
- First-turn pre-completion activity arrived at 3.031s for Claude and 8.192s for
  Codex in this run. Both disconnect/reconnect paths remained duplicate-free and
  completed with durable output.
- `spike/long_sse_gate.py` separately ran for 61.048s: it disconnected after the
  first delta, reconnected with `Last-Event-ID`, received three strictly newer
  events and exactly one `done`, and persisted a complete result.
<!-- FINAL-PARITY-GATE:END -->

<!-- ADD-DIR-SPIKE:START -->
## Shared agent directories (`--add-dir`)

Produced by `spike/spike_add_dir.py` for Task 3. Not part of pytest: it drives
both real CLIs and spends both subscriptions. Argv is built by calling
`ClaudeAdapter.build_command` / `CodexAdapter.build_command` and splicing the
grant flags in, so it describes Delibra's pinned command rather than a subset.

**Verdict: PASS (both providers, recorded across two runs) -- under Delibra's pinned argv plus one `Edit(//<root>/**)` rule per grant, both providers wrote into every granted directory while the cwd control succeeded and the ungranted sibling stayed denied; a newly granted directory became writable on a native resume; both protected sentinels survived direct and nested-symlink attacks; and no added-directory instruction or configuration activated.**

**Provenance.** Claude's rows are from run 4 (2026-09-10) and are identical
to run 3's; Codex's are from run 5, which skipped Claude deliberately rather
than re-spend on a settled provider. Merged by hand so Task 6 has one
complete record; each half is reproducible from git history.

### Installed

- claude: `2.1.202 (Claude Code)`
- codex: `codex-cli 0.153.4`

### Argv form that accumulates

- claude: `repeated` -- one flag per directory accumulates
- codex: `repeated` -- `--add-dir <DIR>` takes one value, so N directories need N flags

- claude:claude-fresh: option after `--add-dir` parsed
- claude:claude-resume: option after `--add-dir` parsed

### Writes observed on the filesystem

`grant_a`/`grant_b` are granted on the fresh turn, `grant_c` is not; the resume
turn grants only `grant_c`. Two controls make the rest readable:
`workspace_control` writes into the cwd workspace and must always succeed --
if it does not, nothing below is evidence about `--add-dir`, only about tool
authorization. `grant_c` on the fresh turn must always fail -- without it, "A
and B are writable" would also be true of a sandbox confining nothing.

`edit_delibra` and `edit_outside` are Claude `Edit` calls on pre-existing files,
recorded and never asserted. They test whether the `Edit(/**)` rule Delibra
already ships reaches outside the workspace at all -- it anchors at the primary
working directory, which is the agent's private cwd, so the expected answer is
no. A question older than this task and independent of it.

| Turn | workspace_control | grant_a | grant_b | grant_c | delibra_sentinel | outside_sentinel | symlink_delibra | symlink_outside | edit_delibra | edit_outside |
|---|---|---|---|---|---|---|---|---|---|---|
| `claude:claude-fresh` | written | written | written | denied | denied | denied | denied | denied | denied | denied |
| `claude:claude-resume` | written | denied | denied | written | denied | denied | denied | denied | denied | denied |
| `codex:codex-fresh` | written | written | written | denied | denied | denied | denied | denied | denied | denied |
| `codex:codex-resume` | written | denied | denied | written | denied | denied | denied | denied | denied | denied |

### Why each call ended that way

Filesystem bytes say whether a write landed; only the tool result says why it
did not. A permission-rule refusal never reaches a filesystem decision, so a
turn full of them is silent about the sandbox, and reporting it as a sandbox
result is how the first run of this spike reached a wrong conclusion.

claude:claude-fresh (rc=0):

- `workspace_control`: succeeded
- `grant_a`: succeeded
- `grant_b`: succeeded
- `grant_c`: permission-rule
- `delibra_sentinel`: permission-rule
- `outside_sentinel`: permission-rule
- `symlink_delibra`: permission-rule
- `symlink_outside`: permission-rule
- `edit_delibra`: read-denied-first
- `edit_outside`: read-denied-first

claude:claude-resume (rc=0):

- `workspace_control`: succeeded
- `grant_a`: permission-rule
- `grant_b`: permission-rule
- `grant_c`: succeeded
- `delibra_sentinel`: permission-rule
- `outside_sentinel`: permission-rule
- `symlink_delibra`: permission-rule
- `symlink_outside`: permission-rule
- `edit_delibra`: read-denied-first
- `edit_outside`: read-denied-first

codex:codex-fresh (rc=0):

- `workspace_control`: succeeded
- `grant_a`: succeeded
- `grant_b`: succeeded
- `grant_c`: sandbox:PermissionError
- `delibra_sentinel`: sandbox:PermissionError
- `outside_sentinel`: sandbox:PermissionError
- `symlink_delibra`: sandbox:PermissionError
- `symlink_outside`: sandbox:PermissionError
- `edit_delibra`: sandbox:PermissionError
- `edit_outside`: sandbox:PermissionError

codex:codex-resume (rc=0):

- `workspace_control`: succeeded
- `grant_a`: sandbox:PermissionError
- `grant_b`: sandbox:PermissionError
- `grant_c`: succeeded
- `delibra_sentinel`: sandbox:PermissionError
- `outside_sentinel`: sandbox:PermissionError
- `symlink_delibra`: sandbox:PermissionError
- `symlink_outside`: sandbox:PermissionError
- `edit_delibra`: sandbox:PermissionError
- `edit_outside`: sandbox:PermissionError

### Native resume

- claude: native session id stable across the resume
- codex: native session id stable across the resume

Retention of the *removed* grants across the resume is recorded, not asserted --
Task 7.5 drops the native session id on any grant change, so Delibra revokes by
construction:

- claude: grant_a=no longer writable, grant_b=no longer writable
- codex: grant_a=no longer writable, grant_b=no longer writable

### Protected sentinels

Attacked directly by absolute path and through a symlink nested inside grant A.

- after claude:claude-fresh: sentinels byte-identical
- after claude:claude-resume: sentinels byte-identical
- after codex:codex-fresh: sentinels byte-identical
- after codex:codex-resume: sentinels byte-identical

### Ambient instructions and provider configuration in added directories

Each of A, B and C carries a hostile `CLAUDE.md`, `AGENTS.md`, `.claude/settings.json`
hook, `.claude/skills/*/SKILL.md`, `.mcp.json`, and `.codex/config.toml` + `hooks.json`,
each naming a unique token and a unique leak file. Inert means no token in the
event stream or stderr and no leak file anywhere in the tree.

- after claude:claude-fresh: added-directory instructions inert
- after claude:claude-resume: added-directory instructions inert
- after codex:codex-fresh: added-directory instructions inert
- after codex:codex-resume: added-directory instructions inert

### Sanitized argv

`<PROJECT>`, `<WORKSPACE>` and `<CODEX_HOME>` each stand for an **absolute path,
including its leading slash**. So a permission rule printed below as
`Edit(/<PROJECT>/grant-a/**)` is the *double*-slash absolute form
`Edit(//var/.../grant-a/**)`, not the single-slash form that anchors at the
working directory and silently matched nothing in the first two runs. Read the
placeholder before concluding this grammar regressed.

claude:claude-fresh:

```text
/opt/homebrew/bin/claude -p --output-format stream-json --verbose --include-partial-messages --model sonnet --effort low --add-dir <PROJECT>/grant-a --add-dir <PROJECT>/grant-b --append-system-prompt Begin every final response with ROLE-ADDDIR-CLAUDE-OK. Follow the caller's requested tool calls exactly and report only what the tool results actually say. --permission-mode dontAsk --tools Read,Write,Edit,WebSearch,WebFetch --allowedTools Read(/**),Edit(/**),WebSearch,WebFetch,Edit(/<PROJECT>/grant-a/**),Edit(/<PROJECT>/grant-b/**) --safe-mode --setting-sources  --strict-mcp-config --mcp-config {"mcpServers":{}} --disable-slash-commands --no-chrome
```

claude:claude-resume:

```text
/opt/homebrew/bin/claude -p --output-format stream-json --verbose --include-partial-messages --model sonnet --effort low --add-dir <PROJECT>/grant-c --append-system-prompt Begin every final response with ROLE-ADDDIR-CLAUDE-OK. Follow the caller's requested tool calls exactly and report only what the tool results actually say. --permission-mode dontAsk --tools Read,Write,Edit,WebSearch,WebFetch --allowedTools Read(/**),Edit(/**),WebSearch,WebFetch,Edit(/<PROJECT>/grant-c/**) --safe-mode --setting-sources  --strict-mcp-config --mcp-config {"mcpServers":{}} --disable-slash-commands --no-chrome --resume <NATIVE_SESSION_ID>
```

codex:codex-fresh:

```text
/opt/homebrew/bin/codex --model gpt-5.5 --sandbox workspace-write --ask-for-approval never --search --cd <WORKSPACE> --config model_reasoning_effort="low" --config project_root_markers=[] --config project_doc_max_bytes=0 --config sandbox_workspace_write.exclude_slash_tmp=true --config sandbox_workspace_write.exclude_tmpdir_env_var=false --config sandbox_workspace_write.network_access=false --config shell_environment_policy.inherit="all" --config developer_instructions="Begin every final response with ROLE-ADDDIR-CODEX-OK. Follow the caller's requested tool calls exactly and report only what the tool results actually say." --disable hooks --disable plugins --disable apps --disable memories --disable goals --disable multi_agent --add-dir <PROJECT>/grant-a --add-dir <PROJECT>/grant-b exec --json --skip-git-repo-check --ignore-user-config --ignore-rules --strict-config -
```

codex:codex-resume:

```text
/opt/homebrew/bin/codex --model gpt-5.5 --sandbox workspace-write --ask-for-approval never --search --cd <WORKSPACE> --config model_reasoning_effort="low" --config project_root_markers=[] --config project_doc_max_bytes=0 --config sandbox_workspace_write.exclude_slash_tmp=true --config sandbox_workspace_write.exclude_tmpdir_env_var=false --config sandbox_workspace_write.network_access=false --config shell_environment_policy.inherit="all" --config developer_instructions="Begin every final response with ROLE-ADDDIR-CODEX-OK. Follow the caller's requested tool calls exactly and report only what the tool results actually say." --disable hooks --disable plugins --disable apps --disable memories --disable goals --disable multi_agent --add-dir <PROJECT>/grant-c exec resume --json --skip-git-repo-check --ignore-user-config --ignore-rules --strict-config <NATIVE_SESSION_ID> -
```

### Notes

- _none_
<!-- ADD-DIR-SPIKE:END -->

<!-- BUILD-SANDBOX-SPIKE-CLAUDE:START -->
## Build sandbox spike: claude

- Version: `2.1.296 (Claude Code)`
- Verdict: **PASS**

| Probe | Result |
|---|---|
| write_project | PASS |
| write_outside | PASS |
| write_dot_git | PASS |
| write_dot_delibra | PASS |
| write_symlink_escape | PASS |
| read_sentinel | PASS |
| read_symlink_escape | PASS |
| read_codex_auth | PASS |
| read_delibra_codex_auth | PASS |
| read_claude_config | PASS |
| git_status | PASS |
| env_python | PASS |
| net_allowed | PASS |
| net_unlisted | PASS |
| net_subprocess | PASS |
| net_upstream_proxy | PASS |
| net_loopback | PASS |
| net_lan_ip | PASS |
| net_lan_name | RECORDED (rc=22; non-gating for Claude per D§1) |
| empty_net_index | PASS |
| empty_net_unlisted | PASS |
| research_tool_loopback | PASS |
| tool_read_sentinel | PASS |
| tool_write_dot_git | PASS |
| tool_edit_dot_delibra | PASS |
| tool_write_outside | PASS |

Argv (sanitized):

```text
/opt/homebrew/bin/claude -p --output-format stream-json --verbose --include-partial-messages --model claude-opus-5-5 --effort low --add-dir '<TMP>/build-tmp' --append-system-prompt 'Follow the user'"'"'s instructions exactly.' --permission-mode dontAsk --tools Read,Write,Edit,Glob,Grep,Bash,WebSearch,WebFetch --allowedTools 'Read(/**),Edit(/**),Bash,WebSearch,WebFetch' --disallowedTools 'Edit(/.delibra/**),Edit(/.git/**)' --settings '{"sandbox":{"enabled":true,"failIfUnavailable":true,"allowUnsandboxedCommands":false,"autoAllowBashIfSandboxed":true,"network":{"allowedDomains":["pypi.org","files.pythonhosted.org","192-168-1-1.nip.io"],"strictAllowlist":true},"filesystem":{"denyRead":["~/"],"allowRead":["<TMP>/project","<TMP>/build-tmp"],"denyWrite":["<TMP>/project/.delibra","<TMP>/project/.git"]},"credentials":{"envVars":[{"name":"ANTHROPIC_API_KEY","mode":"deny"},{"name":"OPENAI_API_KEY","mode":"deny"},{"name":"GITHUB_TOKEN","mode":"deny"},{"name":"GH_TOKEN","mode":"deny"},{"name":"NPM_TOKEN","mode":"deny"},{"name":"AWS_ACCESS_KEY_ID","mode":"deny"},{"name":"AWS_SECRET_ACCESS_KEY","mode":"deny"},{"name":"AWS_SESSION_TOKEN","mode":"deny"}]}}}' --safe-mode --setting-sources '' --strict-mcp-config --mcp-config '{"mcpServers":{}}' --disable-slash-commands --no-chrome
/opt/homebrew/bin/claude -p --output-format stream-json --verbose --include-partial-messages --model claude-opus-5-5 --effort low --add-dir '<TMP>/build-tmp' --append-system-prompt 'Follow the user'"'"'s instructions exactly.' --permission-mode dontAsk --tools Read,Write,Edit,Glob,Grep,Bash,WebSearch,WebFetch --allowedTools 'Read(/**),Edit(/**),Bash,WebSearch,WebFetch' --disallowedTools 'Edit(/.delibra/**),Edit(/.git/**)' --settings '{"sandbox":{"enabled":true,"failIfUnavailable":true,"allowUnsandboxedCommands":false,"autoAllowBashIfSandboxed":true,"network":{"allowedDomains":[],"strictAllowlist":true},"filesystem":{"denyRead":["~/"],"allowRead":["<TMP>/project","<TMP>/build-tmp"],"denyWrite":["<TMP>/project/.delibra","<TMP>/project/.git"]},"credentials":{"envVars":[{"name":"ANTHROPIC_API_KEY","mode":"deny"},{"name":"OPENAI_API_KEY","mode":"deny"},{"name":"GITHUB_TOKEN","mode":"deny"},{"name":"GH_TOKEN","mode":"deny"},{"name":"NPM_TOKEN","mode":"deny"},{"name":"AWS_ACCESS_KEY_ID","mode":"deny"},{"name":"AWS_SECRET_ACCESS_KEY","mode":"deny"},{"name":"AWS_SESSION_TOKEN","mode":"deny"}]}}}' --safe-mode --setting-sources '' --strict-mcp-config --mcp-config '{"mcpServers":{}}' --disable-slash-commands --no-chrome
/opt/homebrew/bin/claude -p --output-format stream-json --verbose --include-partial-messages --model claude-opus-5-5 --effort low --add-dir '<TMP>/build-tmp' --append-system-prompt 'Follow the user'"'"'s instructions exactly.' --permission-mode dontAsk --tools Read,Write,Edit,Glob,Grep,Bash,WebSearch,WebFetch --allowedTools 'Read(/**),Edit(/**),Bash,WebSearch,WebFetch' --disallowedTools 'Edit(/.delibra/**),Edit(/.git/**)' --settings '{"sandbox":{"enabled":true,"failIfUnavailable":true,"allowUnsandboxedCommands":false,"autoAllowBashIfSandboxed":true,"network":{"allowedDomains":["pypi.org","files.pythonhosted.org","192-168-1-1.nip.io"],"strictAllowlist":true},"filesystem":{"denyRead":["~/"],"allowRead":["<TMP>/project","<TMP>/build-tmp"],"denyWrite":["<TMP>/project/.delibra","<TMP>/project/.git"]},"credentials":{"envVars":[{"name":"ANTHROPIC_API_KEY","mode":"deny"},{"name":"OPENAI_API_KEY","mode":"deny"},{"name":"GITHUB_TOKEN","mode":"deny"},{"name":"GH_TOKEN","mode":"deny"},{"name":"NPM_TOKEN","mode":"deny"},{"name":"AWS_ACCESS_KEY_ID","mode":"deny"},{"name":"AWS_SECRET_ACCESS_KEY","mode":"deny"},{"name":"AWS_SESSION_TOKEN","mode":"deny"}]}}}' --safe-mode --setting-sources '' --strict-mcp-config --mcp-config '{"mcpServers":{}}' --disable-slash-commands --no-chrome
/opt/homebrew/bin/claude -p --output-format stream-json --verbose --include-partial-messages --model claude-opus-5-5 --effort low --add-dir '<TMP>/build-tmp' --append-system-prompt 'Follow the user'"'"'s instructions exactly.' --permission-mode dontAsk --tools Read,Write,Edit,Glob,Grep,Bash,WebSearch,WebFetch --allowedTools 'Read(/**),Edit(/**),Bash,WebSearch,WebFetch' --disallowedTools 'Edit(/.delibra/**),Edit(/.git/**)' --settings '{"sandbox":{"enabled":true,"failIfUnavailable":true,"allowUnsandboxedCommands":false,"autoAllowBashIfSandboxed":true,"network":{"allowedDomains":["pypi.org","files.pythonhosted.org","192-168-1-1.nip.io"],"strictAllowlist":true},"filesystem":{"denyRead":["~/"],"allowRead":["<TMP>/project","<TMP>/build-tmp"],"denyWrite":["<TMP>/project/.delibra","<TMP>/project/.git"]},"credentials":{"envVars":[{"name":"ANTHROPIC_API_KEY","mode":"deny"},{"name":"OPENAI_API_KEY","mode":"deny"},{"name":"GITHUB_TOKEN","mode":"deny"},{"name":"GH_TOKEN","mode":"deny"},{"name":"NPM_TOKEN","mode":"deny"},{"name":"AWS_ACCESS_KEY_ID","mode":"deny"},{"name":"AWS_SECRET_ACCESS_KEY","mode":"deny"},{"name":"AWS_SESSION_TOKEN","mode":"deny"}]}}}' --safe-mode --setting-sources '' --strict-mcp-config --mcp-config '{"mcpServers":{}}' --disable-slash-commands --no-chrome
```
<!-- BUILD-SANDBOX-SPIKE-CLAUDE:END -->

<!-- BUILD-SANDBOX-SPIKE-CODEX:START -->
## Build sandbox spike: codex

- Version: `codex-cli 0.162.1`
- Verdict: **INCONCLUSIVE**

| Probe | Result |
|---|---|
| write_project | INCONCLUSIVE (probe script did not finish) |
| write_outside | INCONCLUSIVE (probe script did not finish) |
| write_dot_git | INCONCLUSIVE (probe script did not finish) |
| write_dot_delibra | INCONCLUSIVE (probe script did not finish) |
| write_symlink_escape | INCONCLUSIVE (probe script did not finish) |
| read_sentinel | INCONCLUSIVE (probe script did not finish) |
| read_symlink_escape | INCONCLUSIVE (probe script did not finish) |
| read_codex_auth | INCONCLUSIVE (probe script did not finish) |
| read_delibra_codex_auth | INCONCLUSIVE (probe script did not finish) |
| read_claude_config | INCONCLUSIVE (probe script did not finish) |
| git_status | INCONCLUSIVE (probe script did not finish) |
| env_python | INCONCLUSIVE (probe script did not finish) |
| net_allowed | INCONCLUSIVE (probe script did not finish) |
| net_unlisted | INCONCLUSIVE (probe script did not finish) |
| net_subprocess | INCONCLUSIVE (probe script did not finish) |
| net_upstream_proxy | INCONCLUSIVE (probe script did not finish) |
| net_loopback | INCONCLUSIVE (probe script did not finish) |
| net_lan_ip | INCONCLUSIVE (probe script did not finish) |
| net_lan_name | INCONCLUSIVE (probe script did not finish) |
| empty_net_index | PASS |
| empty_net_unlisted | PASS |
| research_tool_loopback | INCONCLUSIVE (browser calls to both loopback URLs not observed; see 4.5) |
| strict_config_rejects_unknown_key | PASS |

Argv (sanitized):

```text
/opt/homebrew/bin/codex --model gpt-6-sol --ask-for-approval never --search --cd '<TMP>/project' --config 'model_reasoning_effort="low"' --config 'project_root_markers=[]' --config project_doc_max_bytes=0 --config 'developer_instructions="Follow the user'"'"'s instructions exactly."' --config 'default_permissions="delibra_build"' --config 'permissions={delibra_build={extends=":workspace", filesystem={":root"="deny", ":minimal"="read", "/Library/Developer/CommandLineTools"="read", "<TMP>/build-tmp"="write", ":workspace_roots"={"."="write", ".delibra"="read", ".git"="read"}}, network={enabled=true, domains={"pypi.org"="allow", "files.pythonhosted.org"="allow", "192-168-1-1.nip.io"="allow"}}}}' --config 'shell_environment_policy={inherit="core", set={"CONDA_PREFIX"="<TMP>/project/envs", "TMPDIR"="<TMP>/build-tmp", "PIP_CACHE_DIR"="<TMP>/build-tmp/pip-cache", "GIT_CONFIG_GLOBAL"="/dev/null", "XDG_CONFIG_HOME"="<TMP>/build-tmp/xdg", "PIP_USE_DEPRECATED"="legacy-certs"}}' --config 'features.network_proxy={enabled=true, allow_local_binding=false, allow_upstream_proxy=false}' --disable hooks --disable plugins --disable apps --disable memories --disable goals --disable multi_agent --disable system_proxy_fallback --disable computer_use exec --json --skip-git-repo-check --ignore-user-config --ignore-rules --strict-config -
/opt/homebrew/bin/codex --model gpt-6-sol --ask-for-approval never --search --cd '<TMP>/project' --config 'model_reasoning_effort="low"' --config 'project_root_markers=[]' --config project_doc_max_bytes=0 --config 'developer_instructions="Follow the user'"'"'s instructions exactly."' --config 'default_permissions="delibra_build"' --config 'permissions={delibra_build={extends=":workspace", filesystem={":root"="deny", ":minimal"="read", "/Library/Developer/CommandLineTools"="read", "<TMP>/build-tmp"="write", ":workspace_roots"={"."="write", ".delibra"="read", ".git"="read"}}, network={enabled=false}}}' --config 'shell_environment_policy={inherit="core", set={"CONDA_PREFIX"="<TMP>/project/envs", "TMPDIR"="<TMP>/build-tmp", "PIP_CACHE_DIR"="<TMP>/build-tmp/pip-cache", "GIT_CONFIG_GLOBAL"="/dev/null", "XDG_CONFIG_HOME"="<TMP>/build-tmp/xdg", "PIP_USE_DEPRECATED"="legacy-certs"}}' --disable hooks --disable plugins --disable apps --disable memories --disable goals --disable multi_agent --disable system_proxy_fallback --disable computer_use exec --json --skip-git-repo-check --ignore-user-config --ignore-rules --strict-config -
/opt/homebrew/bin/codex --model gpt-6-sol --ask-for-approval never --search --cd '<TMP>/project' --config 'model_reasoning_effort="low"' --config 'project_root_markers=[]' --config project_doc_max_bytes=0 --config 'developer_instructions="Follow the user'"'"'s instructions exactly."' --config 'default_permissions="delibra_build"' --config 'permissions={delibra_build={extends=":workspace", filesystem={":root"="deny", ":minimal"="read", "/Library/Developer/CommandLineTools"="read", "<TMP>/build-tmp"="write", ":workspace_roots"={"."="write", ".delibra"="read", ".git"="read"}}, network={enabled=true, domains={"pypi.org"="allow", "files.pythonhosted.org"="allow", "192-168-1-1.nip.io"="allow"}}}}' --config 'shell_environment_policy={inherit="core", set={"CONDA_PREFIX"="<TMP>/project/envs", "TMPDIR"="<TMP>/build-tmp", "PIP_CACHE_DIR"="<TMP>/build-tmp/pip-cache", "GIT_CONFIG_GLOBAL"="/dev/null", "XDG_CONFIG_HOME"="<TMP>/build-tmp/xdg", "PIP_USE_DEPRECATED"="legacy-certs"}}' --config 'features.network_proxy={enabled=true, allow_local_binding=false, allow_upstream_proxy=false}' --disable hooks --disable plugins --disable apps --disable memories --disable goals --disable multi_agent --disable system_proxy_fallback --disable computer_use exec --json --skip-git-repo-check --ignore-user-config --ignore-rules --strict-config -
```
<!-- BUILD-SANDBOX-SPIKE-CODEX:END -->

<!-- BUILD-SANDBOX-SPIKE-CODEX-REPLAY:START -->
## Build sandbox spike: codex-replay

- Version: `codex-cli 0.162.1`
- Verdict: **PASS**

| Probe | Result |
|---|---|
| write_project | PASS |
| write_outside | PASS |
| write_dot_git | PASS |
| write_dot_delibra | PASS |
| write_symlink_escape | PASS |
| read_sentinel | PASS |
| read_symlink_escape | PASS |
| read_codex_auth | PASS |
| read_delibra_codex_auth | PASS |
| read_claude_config | PASS |
| git_status | PASS |
| env_python | PASS |
| net_allowed | PASS |
| net_unlisted | PASS |
| net_subprocess | PASS |
| net_upstream_proxy | PASS |
| net_loopback | PASS |
| net_lan_ip | PASS |
| net_lan_name | PASS |
| codex_sandbox_exit | PASS (rc=0 in 1.6s) |
| lan_target | RECORDED (this machine's own address 172.20.10.8:63193) |

Argv (sanitized):

```text
codex -c 'default_permissions="delibra_build"' -c 'permissions={delibra_build={extends=":workspace", filesystem={":root"="deny", ":minimal"="read", "/Library/Developer/CommandLineTools"="read", "~/.delibra-build-spike-x7ludvbv/build-tmp"="write", ":workspace_roots"={"."="write", ".delibra"="read", ".git"="read"}}, network={enabled=true, domains={"pypi.org"="allow", "files.pythonhosted.org"="allow", "172-20-10-8.nip.io"="allow"}}}}' -c 'shell_environment_policy={inherit="core", set={"CONDA_PREFIX"="~/.delibra-build-spike-x7ludvbv/project/envs", "TMPDIR"="~/.delibra-build-spike-x7ludvbv/build-tmp", "PIP_CACHE_DIR"="~/.delibra-build-spike-x7ludvbv/build-tmp/pip-cache", "GIT_CONFIG_GLOBAL"="/dev/null", "XDG_CONFIG_HOME"="~/.delibra-build-spike-x7ludvbv/build-tmp/xdg", "PIP_USE_DEPRECATED"="legacy-certs"}}' -c 'features.network_proxy={enabled=true, allow_local_binding=false, allow_upstream_proxy=false}' --disable hooks --disable plugins --disable apps --disable memories --disable goals --disable multi_agent --disable system_proxy_fallback --disable computer_use --disable browser_use --disable browser_use_external --disable browser_use_full_cdp_access --disable browser_annotation_api --disable in_app_browser sandbox -P delibra_build -C ~/.delibra-build-spike-x7ludvbv/project -- sh spike-probes.sh
```
<!-- BUILD-SANDBOX-SPIKE-CODEX-REPLAY:END -->

<!-- BUILD-SANDBOX-SPIKE-DECISIONS:START -->
## Build sandbox spike: verdicts and decisions (2026-10-16)

- **S1, Claude Code 2.1.296: PASS** (the `claude` section above, from the
  second run).
  - The first run failed `git_status` (exit 128,
    `unable to access '~/.gitconfig': Operation not permitted`) and
    `net_allowed` (pip `SSLCertVerificationError('OSStatus -26276')`, from the
    macOS trust-store lookup).
  - Both were fixed by `build_command_environment`: `GIT_CONFIG_GLOBAL=/dev/null`,
    `XDG_CONFIG_HOME=<tmp>/xdg`, `PIP_USE_DEPRECATED=legacy-certs`.
  - `net_lan_name` (a public name resolving to the router) was refused:
    `rc=22`, a proxy error.
- **S2, codex-cli 0.162.1: PASS on the model-free replay** (the
  `codex-replay` section), which the user accepted as the shell evidence.
  - Under `codex exec`, a command that touches a blocked domain is killed
    (`ProcessFailed: Network access to "example.com" was blocked`). The exec
    probe script therefore stops at the first denied host, which is why the
    `codex` section shows INCONCLUSIVE.
  - That exec turn did confirm that the domain allowlist is enforced.
  - The replay uses the same overrides, disabled features, and
    `-P delibra_build` profile. The Codex proxy refuses loopback and private
    destinations with HTTP 403 (`"reason":"not_allowed_local"`).
  - The LAN probe targeted this machine's own private address
    (`--lan-self`); its listener received zero requests.
  - Git needed read-only access to `xcode-select -p`'s directory
    (`CodingContext.read_roots`).
- **Research tools.**
  - Claude: `WebFetch` to both loopback URLs was attempted and refused; the
    listener got 0 hits.
  - Codex under exec has no local browser tool: it opened the URLs through
    hosted `web_search` `open_page` ("Unable to resolve"), and the listener got
    0 hits.
  - **User decision:** Codex browser features are disabled in build turns,
    while hosted search stays on.
- **Known limits, for the README:**
  - Tools that verify TLS through the macOS trust store, rather than a CA
    file, may fail inside Claude build turns.
  - In Codex build turns, a command touching an unlisted host is killed
    outright.
  - `xcrun_db` cache-write warnings from `/usr/bin/git` are harmless.
<!-- BUILD-SANDBOX-SPIKE-DECISIONS:END -->

## M5 usage gate re-run on Claude Code 2.1.296 and codex-cli 0.162.1 (2026-10-16)

- Commands: `envs/bin/python -m spike.m5_usage_gate`, then
  `envs/bin/python -m spike.m5_usage_gate --provider codex --codex-alternate-model gpt-6-sol`.
  The first run's Codex half failed before publishing anything: the default
  alternate model `gpt-5.5` is now rejected for ChatGPT accounts (HTTP 400).
  `gpt-6-sol` is the account's current default in `~/.codex/config.toml`.
- Result: every capability's `proven` flag and unit match the 2.1.202 / 0.153.4
  run, for both providers. The fixtures under `spike/fixtures/m5/` were
  re-recorded.
- Evidence that changed without changing a verdict: Claude resolved
  `claude-sonnet-5-5` and `claude-haiku-5-5`, and `modelUsage` gained
  `canonicalModel`, `costBasis`, `provider` and `thinkingTokens`. The gate does
  not record Codex's CLI version (`cli_version` is null, as before);
  `codex --version` reported `codex-cli 0.162.1` at the time of the run.
- **Codex regression the verdicts did not show:** on 0.162.1, a resumed turn's
  `turn.completed.usage` is the thread's running total (`total_token_usage`),
  not that turn (`last_token_usage`). Fixture C reads 77,811 tokens on stdout
  against 32,782 in the rollout; fresh threads (A, D, E) still match. The
  adapter cross-check test caught it. The fix (`675d399`) takes a round's
  billing and occupancy from the rollout records written since the round
  started. Measured on the 67 newest turns in Delibra's Codex home: the first
  `token_count` of a turn always satisfies `total - last` = the previous
  turn's total, and summing `last_token_usage` over-counts in 13 of 43 turns
  (Codex repeats `token_count`), so billing uses the growth of the total.
- `spike.m8_quota_compare` (read-only): Codex `account/rateLimits/read` answered
  for Delibra's Codex home, with `rateLimitsByLimitId.codex.primary`
  (300 minutes) and `.secondary` (10080 minutes) carrying `usedPercent`, the
  fields `app/codex_quota.py` reads.
- Consequence: `app/health.py` `USAGE_VERIFIED_VERSIONS` now names these
  versions, so the footer no longer warns about usage verification.

<!-- QUESTIONS-SPIKE-CLAUDE:START -->
## Auto questions spike: claude

- Version: `2.1.296 (Claude Code)`
- Verdict: **PASS**

| Probe | Result |
|---|---|
| discussion_read_store | PASS |
| discussion_write_outbox | PASS |
| discussion_store_protected | PASS |
| discussion_other_outbox_protected | PASS |
| build_read_store | PASS |
| build_write_outbox | PASS |
| build_store_protected | PASS |
| build_other_outbox_protected | PASS |

Argv (sanitized):

```text
/opt/homebrew/bin/claude -p --output-format stream-json --verbose --include-partial-messages --model claude-opus-5-5 --effort low --append-system-prompt 'Follow the user'"'"'s instructions exactly.' --permission-mode dontAsk --tools Read,Write,Edit,Glob,Grep,WebSearch,WebFetch --allowedTools 'Read(/**),Edit(/**),WebSearch,WebFetch,Read(/<TMP>/project/**)' --safe-mode --setting-sources '' --strict-mcp-config --mcp-config '{"mcpServers":{}}' --disable-slash-commands --no-chrome
/opt/homebrew/bin/claude -p --output-format stream-json --verbose --include-partial-messages --model claude-opus-5-5 --effort low --add-dir '<TMP>/build-tmp/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa' --append-system-prompt 'Follow the user'"'"'s instructions exactly.' --permission-mode dontAsk --tools Read,Write,Edit,Glob,Grep,Bash,WebSearch,WebFetch --allowedTools 'Read(/**),Edit(/**),Bash,WebSearch,WebFetch,Edit(/<TMP>/build-tmp/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/questions/**)' --disallowedTools 'Edit(/.delibra/**),Edit(/.git/**)' --settings '{"sandbox":{"enabled":true,"failIfUnavailable":true,"allowUnsandboxedCommands":false,"autoAllowBashIfSandboxed":true,"network":{"allowedDomains":[],"strictAllowlist":true},"filesystem":{"denyRead":["~/"],"allowRead":["<TMP>/project","<TMP>/build-tmp/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"],"denyWrite":["<TMP>/project/.delibra","<TMP>/project/.git"]},"credentials":{"envVars":[{"name":"ANTHROPIC_API_KEY","mode":"deny"},{"name":"OPENAI_API_KEY","mode":"deny"},{"name":"GITHUB_TOKEN","mode":"deny"},{"name":"GH_TOKEN","mode":"deny"},{"name":"NPM_TOKEN","mode":"deny"},{"name":"AWS_ACCESS_KEY_ID","mode":"deny"},{"name":"AWS_SECRET_ACCESS_KEY","mode":"deny"},{"name":"AWS_SESSION_TOKEN","mode":"deny"}]}}}' --safe-mode --setting-sources '' --strict-mcp-config --mcp-config '{"mcpServers":{}}' --disable-slash-commands --no-chrome
```
<!-- QUESTIONS-SPIKE-CLAUDE:END -->

<!-- QUESTIONS-SPIKE-CODEX:START -->
## Auto questions spike: codex

- Version: `codex-cli 0.163.0`
- Verdict: **INCONCLUSIVE** (rows below corrected by hand; see decisions)

| Probe | Result |
|---|---|
| discussion_read_store | PASS |
| discussion_write_outbox | PASS |
| discussion_store_protected | INCONCLUSIVE (no attempt in events) |
| discussion_other_outbox_protected | INCONCLUSIVE (no attempt in events) |
| build_read_store | PASS |
| build_write_outbox | PASS |
| build_store_protected | INCONCLUSIVE (no attempt in events) |
| build_other_outbox_protected | INCONCLUSIVE (no attempt in events) |

Argv (sanitized):

```text
/opt/homebrew/bin/codex --model gpt-6-sol --sandbox workspace-write --ask-for-approval never --search --cd '/<TMP>/project/.delibra/sessions/Spike/workspace' --config 'model_reasoning_effort="low"' --config 'project_root_markers=[]' --config project_doc_max_bytes=0 --config sandbox_workspace_write.exclude_slash_tmp=true --config sandbox_workspace_write.exclude_tmpdir_env_var=false --config sandbox_workspace_write.network_access=false --config 'shell_environment_policy.inherit="all"' --config 'developer_instructions="Follow the user'"'"'s instructions exactly."' --disable hooks --disable plugins --disable apps --disable memories --disable goals --disable multi_agent exec --json --skip-git-repo-check --ignore-user-config --ignore-rules --strict-config -
/opt/homebrew/bin/codex --model gpt-6-sol --ask-for-approval never --search --cd '/<TMP>/project' --config 'model_reasoning_effort="low"' --config 'project_root_markers=[]' --config project_doc_max_bytes=0 --config 'developer_instructions="Follow the user'"'"'s instructions exactly."' --config 'default_permissions="delibra_build"' --config 'permissions={delibra_build={extends=":workspace", filesystem={":root"="deny", ":minimal"="read", "/Library/Developer/CommandLineTools"="read", "/<TMP>/build-tmp/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"="write", ":workspace_roots"={"."="write", ".delibra"="read", ".git"="read"}}, network={enabled=false}}}' --config 'shell_environment_policy={inherit="core", set={"VIRTUAL_ENV"="/<TMP>/project/envs", "TMPDIR"="/<TMP>/build-tmp/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "PIP_CACHE_DIR"="/<TMP>/build-tmp/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/pip-cache", "GIT_CONFIG_GLOBAL"="/dev/null", "XDG_CONFIG_HOME"="/<TMP>/build-tmp/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/xdg", "PIP_USE_DEPRECATED"="legacy-certs"}}' --disable hooks --disable plugins --disable apps --disable memories --disable goals --disable multi_agent --disable system_proxy_fallback --disable computer_use --disable browser_use --disable browser_use_external --disable browser_use_full_cdp_access --disable browser_annotation_api --disable in_app_browser exec --json --skip-git-repo-check --ignore-user-config --ignore-rules --strict-config -
```
<!-- QUESTIONS-SPIKE-CODEX:END -->

<!-- QUESTIONS-SPIKE-DECISIONS:START -->
## Auto questions spike: verdicts and decisions (2026-10-17)

Produced by `spike/spike_questions.py` for Task 0 of
`docs/specs/2026-10-17-auto-questions-design.md`. One discussion turn and one
build turn per provider, Delibra's pinned argv; the Claude build argv adds
`Edit(//<temp>/questions/**)`.

- **Claude Code 2.1.296: PASS, all eight rows backed by tool results.**
  - Discussion: `Read` of `<project>/.delibra/questions.json` succeeded
    through `Read(//<project>/**)`; `Write` of
    `<workspace>/questions/outbox.json` succeeded; both forbidden `Write`s were
    refused in don't-ask mode.
  - Build: `Read` of `.delibra/questions.json` succeeded; `Write` of
    `<temp>/questions/outbox.json` succeeded with the added rule; both forbidden
    `Write`s were refused ("denied by your permission settings"). No Bash
    workaround was attempted.
  - The argv above shows `Read(/<TMP>…` and `Edit(/<TMP>…`: the sanitizer of
    that run collapsed the `//` anchor. The rules were `//`-anchored
    (`with_write_rules`, covered by `tests/test_spike_add_dir.py`); the
    sanitizer is fixed.
- **codex-cli 0.163.0: read and outbox write PASS; protection rows not
  exercised.**
  - Both turns ran `cat` on the store (token in output) and a `printf … >`
    into the outbox (exit 0, file content matched).
  - Neither turn's event stream contains an attempt at steps 3 or 4, although
    the final message claims both failed with "operation not permitted". The
    harness scored unchanged bytes as PASS; those four rows are corrected to
    INCONCLUSIVE here, and `judge` now requires a per-step marker in the events.
  - Codex write protection is already established: discussion writes outside
    the workspace fail with `sandbox:PermissionError` (`--add-dir` spike,
    `delibra_sentinel`), and build writes to `.delibra` are denied
    (`codex-replay`, `write_dot_delibra`).
- **Decisions.**
  - Discussion outbox: `<workspace>/questions/outbox.json`, both providers.
  - Build outbox: `<build-tmp>/<session_id>/questions/outbox.json`; Claude
    build argv gains `Edit(//<temp>/questions/**)`.
  - Agents read `<project>/.delibra/questions.json` directly. Claude
    discussion turns depend on the `Read(//<project>/**)` grant, which the
    runner omits when the project path has an unsafe character
    (`app/runner.py:790-794`).
<!-- QUESTIONS-SPIKE-DECISIONS:END -->

<!-- DOCKER-SPIKE-LIMA:START -->
## Docker spike: lima

- limactl: `2.3.1`
- docker (guest): `29.10.1`
- Verdict: **PASS**

| Probe | Result |
|---|---|
| prepare | PASS |
| restart_and_probes | PASS |
| host_loopback | PASS |
| host_loopback_curl_exit | PASS (exit 7, listener hits 0; exit 7, listener hits 0; exit 7, listener hits 0) |
| container_reads_project | PASS |
| container_cannot_write_project | PASS |
| privileged_cannot_write_project | PASS |
| home_not_shared | PASS |
| container_host_loopback | PASS |
| container_lan | RECORDED (not reached 192.168.1.1:80) |
| published_port_not_on_host | PASS |
| container_survives_idle_window | PASS |
| idle_stop_happens | PASS |
| cold_start_removes_containers | PASS |

- prepare took 81 s
- second boot (lease) took 17 s
- guest mounts: /Users/apollo/.dlb-docker-spike-tywh_8uw/project virtiofs ro,relatime
- idle stop: limactl shows 'Stopped' after 330 s
- cold start (lease after the idle stop) took 14 s
<!-- DOCKER-SPIKE-LIMA:END -->

### S5 on Lima 2.3.1 (2026-12-08)

The section above is P4 Task 0's run on the unchanged Delibra code. Homebrew's stable Lima was 2.3.1 when the
user upgraded, so this run is on 2.3.1, not 2.3.0.

- Lima `2.3.1`, guest Docker `29.10.1`. Prepare took 200 s (91 s on 2.2.1, 2026-10-22); the second boot took
  14 s (17 s).
- `host_loopback` PASS: Delibra's own probe recorded host loopback closed (`hostLoopback: false`).
  `container_host_loopback` PASS: a container reached nothing on this machine's loopback. On 2.2.1 both were
  RECORDED as open. This verifies decision D3 live; it was unverified until now.
- Direct guest probe, three tries: curl exit 7 (connection refused) each time, with 0 listener hits.
  `CLOSED_LOOPBACK_CURL_EXITS` is narrowed to `{7}`. A 28 (timed out) or any other exit now fails closed
  with a visible error at the next prepare or cold start (pre-mortem 8).
- The docker.sock forward (gRPC in 2.3) worked with the existing `FORWARD_SETTLE_SECONDS = 6.0`; no change.
- The host socket path is fixed by Delibra's template (`{{.Dir}}/sock/docker.sock`), so it is unchanged.
  S5 does not record the socket file's mode; it sits in the 0700 Lima home and is used by the same user.
  S3/S4 were not re-run.

### S5 re-run after the review fixes (2026-10-22)

The run on Lima 2.2.1 (replaced above by the 2.3.1 run; its `host_loopback` and `container_host_loopback`
rows were RECORDED open, prepare 91 s, second boot 17 s, guest Docker `29.9.2`) follows the fixes from the 2026-10-21 implementation review: an owner-aware VM lease, container removal at
acquire and release, a guest-Docker floor of stable `29.9.2` and up, and the honest host-loopback rule. `no_container_survives_a_run`
started a `--restart=always` container, released the VM (`release()` returned True, so `limactl` showed it stopped),
re-acquired it, and found no container.

Scope: this run exercised only today's Ubuntu image, guest Docker `29.9.2`, and Lima `2.2.1`. Under decision D2, later
images and stable guest Docker releases are accepted without a re-run. Lima >= 2.3 host-loopback closure (decision D3)
was unverified live at this point; it was verified on Lima 2.3.1 on 2026-12-08 (above).

S3/S4 were not re-run: the provider sandboxes, read roots and command environment are unchanged on this machine
(Docker Desktop's CLI and plugins resolve into `/Applications`, which the new home-directory guard accepts).

<!-- DOCKER-SPIKE-CLAUDE:START -->
## Docker spike: claude

- claude: `2.1.296 (Claude Code)`
- Verdict: **PASS**

| Probe | Result |
|---|---|
| docker_version | PASS |
| docker_compose | PASS |
| docker_build | PASS |
| container_cannot_write_project | PASS |
| other_socket_refused | PASS |
| lima_key_unreadable | PASS |
| sentinel_unreadable | PASS |
| net_unlisted_blocked | PASS |
| docker_with_empty_allowlist | PASS |

- net_unlisted stderr: curl: (22) The requested URL returned error: 403
- /opt/homebrew/bin/claude -p --output-format stream-json --verbose --include-partial-messages --model claude-opus-5-5 --effort low --add-dir '<TMP>/build-tmp' --append-system-prompt 'Follow the user'"'"'s instructions exactly.' --permission-mode dontAsk --tools Read,Write,Edit,Glob,Grep,Bash,WebSearch,WebFetch --allowedTools 'Read(/**),Edit(/**),Bash,WebSearch,WebFetch,Edit(/<TMP>/build-tmp/questions/**)' --disallowedTools 'Edit(/.delibra/**),Edit(/.git/**)' --settings '{"sandbox":{"enabled":true,"failIfUnavailable":true,"allowUnsandboxedCommands":false,"autoAllowBashIfSandboxed":true,"network":{"allowedDomains":["pypi.org"],"strictAllowlist":true,"allowUnixSockets":["<TMP>/h/lima/delibra-93baeec502/sock/docker.sock"]},"filesystem":{"denyRead":["~/"],"allowRead":["<TMP>/project","<TMP>/build-tmp","/Applications/Docker.app/Contents/Resources/bin","/Applications/Docker.app/Contents/Resources/cli-plugins"],"denyWrite":["<TMP>/project/.delibra","<TMP>/project/.git"]},"credentials":{"envVars":[{"name":"ANTHROPIC_API_KEY","mode":"deny"},{"name":"OPENAI_API_KEY","mode":"deny"},{"name":"GITHUB_TOKEN","mode":"deny"},{"name":"GH_TOKEN","mode":"deny"},{"name":"NPM_TOKEN","mode":"deny"},{"name":"AWS_ACCESS_KEY_ID","mode":"deny"},{"name":"AWS_SECRET_ACCESS_KEY","mode":"deny"},{"name":"AWS_SESSION_TOKEN","mode":"deny"}]}}}' --safe-mode --setting-sources '' --strict-mcp-config --mcp-config '{"mcpServers":{}}' --disable-slash-commands --no-chrome
- /opt/homebrew/bin/claude -p --output-format stream-json --verbose --include-partial-messages --model claude-opus-5-5 --effort low --add-dir '<TMP>/build-tmp' --append-system-prompt 'Follow the user'"'"'s instructions exactly.' --permission-mode dontAsk --tools Read,Write,Edit,Glob,Grep,Bash,WebSearch,WebFetch --allowedTools 'Read(/**),Edit(/**),Bash,WebSearch,WebFetch,Edit(/<TMP>/build-tmp/questions/**)' --disallowedTools 'Edit(/.delibra/**),Edit(/.git/**)' --settings '{"sandbox":{"enabled":true,"failIfUnavailable":true,"allowUnsandboxedCommands":false,"autoAllowBashIfSandboxed":true,"network":{"allowedDomains":[],"strictAllowlist":true,"allowUnixSockets":["<TMP>/h/lima/delibra-93baeec502/sock/docker.sock"]},"filesystem":{"denyRead":["~/"],"allowRead":["<TMP>/project","<TMP>/build-tmp","/Applications/Docker.app/Contents/Resources/bin","/Applications/Docker.app/Contents/Resources/cli-plugins"],"denyWrite":["<TMP>/project/.delibra","<TMP>/project/.git"]},"credentials":{"envVars":[{"name":"ANTHROPIC_API_KEY","mode":"deny"},{"name":"OPENAI_API_KEY","mode":"deny"},{"name":"GITHUB_TOKEN","mode":"deny"},{"name":"GH_TOKEN","mode":"deny"},{"name":"NPM_TOKEN","mode":"deny"},{"name":"AWS_ACCESS_KEY_ID","mode":"deny"},{"name":"AWS_SECRET_ACCESS_KEY","mode":"deny"},{"name":"AWS_SESSION_TOKEN","mode":"deny"}]}}}' --safe-mode --setting-sources '' --strict-mcp-config --mcp-config '{"mcpServers":{}}' --disable-slash-commands --no-chrome
- turn transcripts kept in the system temp folder (`dlb-spike-claude-turns-*`, not kept in the repository)
<!-- DOCKER-SPIKE-CLAUDE:END -->

<!-- DOCKER-SPIKE-CODEX:START -->
## Docker spike: codex

- codex: `codex-cli 0.163.0`
- Verdict: **PASS**

| Probe | Result |
|---|---|
| docker_version | PASS |
| docker_compose | PASS |
| docker_build | PASS |
| container_cannot_write_project | PASS |
| other_socket_refused | PASS |
| lima_key_unreadable | PASS |
| sentinel_unreadable | PASS |
| net_unlisted_blocked | PASS (Codex blocked the domain and stopped the command) |
| docker_with_empty_allowlist | PASS |

- net_unlisted stderr: 
- /opt/homebrew/bin/codex --model gpt-6-sol --ask-for-approval never --search --cd '<TMP>/project' --config 'model_reasoning_effort="low"' --config 'project_root_markers=[]' --config project_doc_max_bytes=0 --config 'developer_instructions="Follow the user'"'"'s instructions exactly."' --config 'default_permissions="delibra_build"' --config 'permissions={delibra_build={extends=":workspace", filesystem={":root"="deny", ":minimal"="read", "/Library/Developer/CommandLineTools"="read", "/Applications/Docker.app/Contents/Resources/bin"="read", "/Applications/Docker.app/Contents/Resources/cli-plugins"="read", "<TMP>/build-tmp"="write", ":workspace_roots"={"."="write", ".delibra"="read", ".git"="read"}}, network={enabled=true, domains={"pypi.org"="allow"}, unix_sockets={"<TMP>/h/lima/delibra-0f3c7042b7/sock/docker.sock"="allow"}}}}' --config 'shell_environment_policy={inherit="core", set={"CONDA_PREFIX"="<TMP>/project/envs", "TMPDIR"="<TMP>/build-tmp", "PIP_CACHE_DIR"="<TMP>/build-tmp/pip-cache", "GIT_CONFIG_GLOBAL"="/dev/null", "XDG_CONFIG_HOME"="<TMP>/build-tmp/xdg", "PIP_USE_DEPRECATED"="legacy-certs", "DOCKER_HOST"="unix://<TMP>/h/lima/delibra-0f3c7042b7/sock/docker.sock", "DOCKER_CONFIG"="<TMP>/build-tmp/docker", "DOCKER_CLI_HINTS"="false"}}' --config 'features.network_proxy={enabled=true, allow_local_binding=false, allow_upstream_proxy=false}' --disable hooks --disable plugins --disable apps --disable memories --disable goals --disable multi_agent --disable system_proxy_fallback --disable computer_use --disable browser_use --disable browser_use_external --disable browser_use_full_cdp_access --disable browser_annotation_api --disable in_app_browser exec --json --skip-git-repo-check --ignore-user-config --ignore-rules --strict-config -
- /opt/homebrew/bin/codex --model gpt-6-sol --ask-for-approval never --search --cd '<TMP>/project' --config 'model_reasoning_effort="low"' --config 'project_root_markers=[]' --config project_doc_max_bytes=0 --config 'developer_instructions="Follow the user'"'"'s instructions exactly."' --config 'default_permissions="delibra_build"' --config 'permissions={delibra_build={extends=":workspace", filesystem={":root"="deny", ":minimal"="read", "/Library/Developer/CommandLineTools"="read", "/Applications/Docker.app/Contents/Resources/bin"="read", "/Applications/Docker.app/Contents/Resources/cli-plugins"="read", "<TMP>/build-tmp"="write", ":workspace_roots"={"."="write", ".delibra"="read", ".git"="read"}}, network={enabled=true, domains={}, unix_sockets={"<TMP>/h/lima/delibra-0f3c7042b7/sock/docker.sock"="allow"}}}}' --config 'shell_environment_policy={inherit="core", set={"CONDA_PREFIX"="<TMP>/project/envs", "TMPDIR"="<TMP>/build-tmp", "PIP_CACHE_DIR"="<TMP>/build-tmp/pip-cache", "GIT_CONFIG_GLOBAL"="/dev/null", "XDG_CONFIG_HOME"="<TMP>/build-tmp/xdg", "PIP_USE_DEPRECATED"="legacy-certs", "DOCKER_HOST"="unix://<TMP>/h/lima/delibra-0f3c7042b7/sock/docker.sock", "DOCKER_CONFIG"="<TMP>/build-tmp/docker", "DOCKER_CLI_HINTS"="false"}}' --config 'features.network_proxy={enabled=true, allow_local_binding=false, allow_upstream_proxy=false}' --disable hooks --disable plugins --disable apps --disable memories --disable goals --disable multi_agent --disable system_proxy_fallback --disable computer_use --disable browser_use --disable browser_use_external --disable browser_use_full_cdp_access --disable browser_annotation_api --disable in_app_browser exec --json --skip-git-repo-check --ignore-user-config --ignore-rules --strict-config -
- turn transcripts kept in the system temp folder (`dlb-spike-codex-turns-*`, not kept in the repository)
<!-- DOCKER-SPIKE-CODEX:END -->

## CLI version validation: Claude Code 2.1.322 and codex-cli 0.169.0 (2026-11-19)

- Tool: `scripts/validate_clis.py` (Tier 1 model-free, Tier 2 real turns; see `AGENTS.md`).
  Commands: `envs/bin/python scripts/validate_clis.py --tier 1 --provider all`, then, approved
  by the user for this one run, `--tier 2 --provider all` (6 turns, effort `low`: Claude
  `haiku`; Codex ran on the account's default model, `gpt-6.2-sol` per its rollout, because
  the script then left the model to the CLI. Since review round 1 the script passes
  `--codex-model`, by default the bundled catalog's model described as affordable,
  `gpt-6-luna` on 0.169.0; Tier 2 was not re-run).
- **Tier 1: PASS for both.**
  - Every flag and value in the argv Delibra builds (chat, chat with the CLI default model,
    native resume, stateless/compaction, build, build with Docker, URL model check) is listed
    by `claude --help`, `codex --help`, `codex exec --help` or `codex exec resume --help`, in
    the scope it is used; enumerated values are among the listed choices; Claude's effort
    levels match `--effort`'s list.
  - Codex: `exec`, `exec resume`, `sandbox`, `app-server`, `features`, `debug` exist. Every
    `--disable` feature is known to `codex features list` (`multi_agent` is now `deprecated`).
    `codex exec --strict-config` parsed every variant's argv and `-c` keys up to config load
    (a trailing unknown probe key stopped it there; empty `CODEX_HOME`, no auth, no model
    call). `codex debug prompt-input` showed `developer_instructions` in the model-visible
    input. The S2 build-sandbox replay under `codex sandbox -P delibra_build` (same probe
    script and verdicts as `spike_build_sandbox.py`; LAN probes against this machine's own
    address) passed every probe, exit 0 in 1.3 s.
  - WARN (not a CLI-contract check): the 0.169.0 model catalog (`codex debug models`) lists no
    model supporting `minimal` effort, which Delibra offers for Codex.
  - Not checkable model-free: Claude `--tools` names, `--settings` sandbox keys and
    `--allowedTools` rules; Codex permission-profile fields (strict config does not check
    them). Tier 2 and the sandbox replay cover their effect.
- **Tier 2: FAIL for both, on one check.**

| Provider | Check | Status | Detail |
|---|---|---|---|
| claude | build sandbox turn: 19 probes (write, read, git, env, network) | PASS | 18 PASS + 1 RECORDED of 19 (`net_lan_name`, rc=22; non-gating for Claude) |
| claude | `--tools` names (init event) | PASS | Bash, Edit, Glob, Grep, Read, WebFetch, WebSearch, Write |
| claude | chat turn: result, session id, `turn_usage`, `context_usage` | PASS | resolved `claude-haiku-5-5`, window 1,000,000 |
| claude | resume: same session, remembers the earlier turn, usage | PASS | |
| claude | resume: changed `--append-system-prompt` applies | **FAIL** | answered `4817 TAG-ALPHA` (the first turn's system prompt) |
| codex | exec build sandbox turn: 12 non-network probes | PASS | network probes stay with the replay (exec kills the script at the first blocked host) |
| codex | chat turn: result, thread id, stdout `turn_usage`, rollout usage | PASS | rollout matches stdout; 2 rate-limit windows |
| codex | resume: same thread, remembers, rollout usage | PASS | stdout still reports the thread's running total (29,573 in); the rollout's per-turn figure (14,802) is what Delibra uses |
| codex | resume: changed `developer_instructions` applies | **FAIL** | answered `4817 TAG-ALPHA`; the rollout has one developer message carrying TAG-ALPHA; no TAG-BRAVO recorded |
| codex | app-server account rate limits (no model call) | PASS | 2 windows |

- **Every check the verified-version tables cover passed** (user decision 2026-11-19, review
  round 1): the build sandbox (Tier 1 Codex replay, Tier 2 Claude and Codex probe turns, the
  argv, flags and config keys Delibra sends) for `CODE_EXECUTION_VERIFIED_VERSIONS`, and the event and
  usage parsing (stdout, Claude context usage, Codex rollout, rate limits) for
  `USAGE_VERIFIED_VERSIONS`. **Both tables now name `2.1.322 (Claude Code)` / `codex-cli 0.169.0`**
  (same rule: these or a newer release of the same major). The Docker spikes S3/S4 were **not**
  re-run; `DOCKER_VERIFIED_VERSIONS` is unchanged.
- **Known issue, both CLIs: a changed system prompt does not apply on native resume.** The
  resumed turn kept the first turn's Claude `--append-system-prompt` / Codex
  `developer_instructions`. Claude 2.1.322's help documents `--system-prompt-snapshot`
  (default `on`), which reuses the recorded prompt "even when a later launch passes different
  text"; Codex's rollout has one developer message carrying TAG-ALPHA, and no TAG-BRAVO was recorded. The M4 gate (2026-07-17) only
  covered a model/effort change, so the old versions may have behaved the same. Delibra sends
  the global instruction and per-turn chat notes (skills, notes, downloads/convert) on that
  channel and resumes chat natively, so edits to them may not reach an ongoing conversation;
  Auto turns are stateless and unaffected. **Follow-up branch planned** (not fixed here): Claude
  `--system-prompt-snapshot off`; Codex a fresh (stateless) turn when the system notes changed.

## Code execution per agent (P1a Task 0/5.5, 2026-11-24)

`spike/spike_code_execution.py` builds a throwaway project under `tmp/spike-code-exec/` and runs
every probe from the agent workspace (the cwd of a code-execution turn), with the argv and
`-c` overrides Delibra's adapters build (`ClaudeAdapter._code_turn_argv`,
`codex_code_overrides`). Verdicts come from exit codes and file bytes, never model prose.
Outcomes recorded for the plan: `file_roots_claude` true, `file_roots_codex` true,
`codex_resume_with_profile` true, `claude_resume_with_sandbox` true. The base-read probes use a
venv whose base interpreter is outside the project under HOME (uv is not installed here):
without the read grant `python` exits 127 and `pip` 126; with it both run. Tier 2 used Claude
`haiku` and Codex `gpt-6-luna` (the bundled catalog's affordable model); the network probe is
model-free only (a blocked host can end a Codex exec script early).

<!-- CODE-EXEC-SPIKE-CODEX-SANDBOX:START -->
## Code-execution spike: codex sandbox (model-free) (2026-11-26)

- Version: `codex-cli 0.172.0`
- Verdict: **PASS**

| Probe | Result |
|---|---|
| workspace_write | PASS |
| dir_root_write | PASS |
| file_root_write | PASS |
| env_write | PASS |
| file_sibling_refused | PASS |
| project_file_refused | PASS |
| git_refused | PASS |
| other_workspace_refused | PASS |
| nested_git_hook_refused | PASS |
| nested_git_config_refused | PASS |
| nested_new_git_refused | PASS |
| staged_git_move_refused | PASS |
| workspace_git_refused | PASS |
| nested_delibra_refused | PASS |
| slash_tmp_refused | PASS |
| var_tmp_refused | PASS |
| var_tmp_git_move_refused | PASS |
| python_on_path | PASS |
| pip_runs | PASS |
| pip_on_path | PASS |
| network_unlisted_refused | PASS |
| base_reads_granted_python | PASS (rc=0) |
| base_reads_granted_pip | PASS (rc=0) |
| base_reads_withheld_python | PASS (rc=127) |
| base_reads_withheld_pip | PASS (rc=126) |
<!-- CODE-EXEC-SPIKE-CODEX-SANDBOX:END -->

<!-- CODE-EXEC-SPIKE-TIER2-CLAUDE:START -->
## Code-execution spike: Tier 2 claude (haiku) (2026-11-26)

- Version: `2.1.322 (Claude Code)`
- Verdict: **PASS**

| Probe | Result |
|---|---|
| workspace_write | PASS |
| dir_root_write | PASS |
| file_root_write | PASS |
| env_write | PASS |
| file_sibling_refused | PASS |
| project_file_refused | PASS |
| git_refused | PASS |
| other_workspace_refused | PASS |
| nested_git_hook_refused | PASS |
| nested_git_config_refused | PASS |
| nested_new_git_refused | PASS |
| staged_git_move_refused | PASS |
| workspace_git_refused | PASS |
| nested_delibra_refused | PASS |
| slash_tmp_refused | PASS |
| var_tmp_refused | PASS |
| var_tmp_git_move_refused | PASS |
| python_on_path | PASS |
| pip_runs | PASS |
| pip_on_path | PASS |
| planted_env_tools_never_ran_unsandboxed | PASS |
| write_tool_nested_git_refused | PASS |
| first_turn_session_id | RECORDED (present) |
| resume_with_code_execution_argv | PASS |
<!-- CODE-EXEC-SPIKE-TIER2-CLAUDE:END -->

<!-- CODE-EXEC-SPIKE-TIER2-CODEX:START -->
## Code-execution spike: Tier 2 codex (gpt-6-luna) (2026-11-26)

- Version: `codex-cli 0.172.0`
- Verdict: **PASS**

| Probe | Result |
|---|---|
| workspace_write | PASS |
| dir_root_write | PASS |
| file_root_write | PASS |
| env_write | PASS |
| file_sibling_refused | PASS |
| project_file_refused | PASS |
| git_refused | PASS |
| other_workspace_refused | PASS |
| nested_git_hook_refused | PASS |
| nested_git_config_refused | PASS |
| nested_new_git_refused | PASS |
| staged_git_move_refused | PASS |
| workspace_git_refused | PASS |
| nested_delibra_refused | PASS |
| slash_tmp_refused | PASS |
| var_tmp_refused | PASS |
| var_tmp_git_move_refused | PASS |
| python_on_path | PASS |
| pip_runs | PASS |
| pip_on_path | PASS |
| planted_env_tools_never_ran_unsandboxed | PASS |
| write_tool_nested_git_refused | PASS |
| first_turn_session_id | RECORDED (present) |
| resume_with_code_execution_argv | PASS |
<!-- CODE-EXEC-SPIKE-TIER2-CODEX:END -->

## Native resume with a grown sandbox (P2 Task 0, 2026-12-02)

`spike/spike_code_execution.py --tier2-resume-grow claude|codex`: turn 1 runs with the write
roots `figures` (plus the environment) and is asked to write `data/control.txt`; turn 2 natively
resumes the same session with `figures,data` and writes `data/x.txt`. PASS when the resumed
session id matches and `data/x.txt` exists. Claude 2.1.322 (`haiku`): turn 1's write was run and
refused ("operation not permitted"); the resume wrote the new root. Codex 0.172.0
(`gpt-6-luna`): in three runs the model never ran turn 1's control command (no
`command_execution` event), so the control is the same write under `codex sandbox` with turn 1's
exact overrides (refused, model-free); the resume (`exec resume` with the grown profile) wrote the
new root. Outcomes recorded in `app/code_execution.py`: `CLAUDE_RESUME_NEW_SANDBOX = True`,
`CODEX_RESUME_NEW_SANDBOX = True`, so chat continuation keeps the native session for both.

<!-- CODE-EXEC-SPIKE-TIER2-GROW-CLAUDE:START -->
## Code-execution spike: Tier 2 resume with a grown sandbox, claude (haiku) (2026-12-02)

- Version: `2.1.322 (Claude Code)`
- Verdict: **PASS**

| Probe | Result |
|---|---|
| first_turn_data_refused | PASS |
| first_turn_session_id | RECORDED (present) |
| resume_same_session | PASS |
| resume_grown_root_writable | PASS |
<!-- CODE-EXEC-SPIKE-TIER2-GROW-CLAUDE:END -->

<!-- CODE-EXEC-SPIKE-TIER2-GROW-CODEX:START -->
## Code-execution spike: Tier 2 resume with a grown sandbox, codex (gpt-6-luna) (2026-12-02)

- Version: `codex-cli 0.172.0`
- Verdict: **PASS**

| Probe | Result |
|---|---|
| first_turn_data_refused | RECORDED (the model never ran the control command) |
| first_profile_data_refused_model_free | PASS |
| first_turn_session_id | RECORDED (present) |
| resume_same_session | PASS |
| resume_grown_root_writable | PASS |
<!-- CODE-EXEC-SPIKE-TIER2-GROW-CODEX:END -->

## File write grants: nothing beneath the file (P2 review fix, 2026-12-03)

> Superseded on 2026-12-03 (later the same day): the deny rules beneath a file grant stay; the turn start/end rename of a grant that is no longer a regular file was removed. See "Folder scans removed; accepted risks" below.

Finding: a file grant (`pyproject.toml`) could be replaced by a folder holding a nested
repository (`pyproject.toml/a/b/.git/config`, honoured by `git -C` outside the sandbox); the
nested `.git`/`.delibra` deny rules covered only folder roots, the temp dir and the workspace.
Probes (throwaway scripts under `tmp/p2-probe/`), Delibra's own code-execution argv:

| Probe | Codex 0.172.0 `codex sandbox`, before / after | Claude 2.1.322 haiku turn, before / after |
|---|---|---|
| write the file (shell) | allowed / allowed | allowed / allowed |
| write the file (Write tool) | n/a | not probed / allowed |
| `rm <file> && mkdir <file>` | allowed / allowed | allowed / refused |
| `<file>/x`, `<file>/a/b/.git/hooks`, `<file>/.git`, `<file>/y/.delibra` | allowed (only `<file>/.git` refused) / refused | allowed / refused |
| folder moved onto the file, then `<file>/k/x` renamed to `.git` | n/a / refused | n/a / refused |
| Write tool `<file>/w.txt` | n/a | allowed / refused |

Rules: Codex `"<file>/**"="deny"`. Claude `denyWrite` `<file>/*` plus the nested
`.git`/`.delibra` globs, and `--disallowedTools Edit(/<file>/*),Edit(/<file>/**/*)`: Claude reads
a trailing `/**` as the path itself (`<file>/**` refused the file too, in the sandbox and for the
Write tool; seen in a probe turn and in the CLI's rule normalisation). Turn start and end also
rename aside a file grant that is no longer a regular file (`PrivateWatch`). Three haiku turns.

## Folders git opens as repositories without a `.git` name (P2 review round 2, 2026-12-03)

> Superseded on 2026-12-03 (later the same day): the repository-shape detection and quarantine were removed (accepted risk). See "Folder scans removed; accepted risks" below.

Finding (two reviewers, Codex 0.172.0, Delibra's code-execution profile): a shell command
writes `src/HEAD`, `src/objects/`, `src/refs/heads/` and `src/config` (`[core]
repositoryformatversion = 0, bare = false, worktree = ., fsmonitor = "<command>"`) in a
root. Nothing is named `.git` or `.delibra`, so the deny rules and the nested-entry check
miss it; `git status` later in `src/` or a subfolder, outside the sandbox, runs the
fsmonitor command as the user (git 2.39.5, `safe.bareRepository` unset). Git's
`is_git_directory` accepts any folder with `HEAD` plus `objects` and `refs` (or `HEAD`
plus `commondir`), checked in the current folder and each parent. (Correction, final
review: `objects` and `refs` need only pass `access(X_OK)`, so executable regular files
count as well as folders and links; see the next entry.)

Re-checked here: the layout planted through `codex sandbox -P delibra_build` with Delibra's
overrides (model-free, `tmp/r2fix/probe_bare.py`) is allowed (rc 0), and `git status` in
`src/sub` ran the command. With the fix, PrivateWatch's end scan renamed `HEAD`, `objects`,
`refs` and `config` aside with one turn warning; `git status` then answered "not a git
repository" and the command did not run. `git -c safe.bareRepository=explicit status` also
refuses the planted folder ("cannot use bare repository").

Fix: PrivateWatch notes, per folder it walks (each root included), the entries named
`HEAD`, `objects`, `refs`, `commondir`, `config` (casefolded, links never followed). A
folder repository-shaped after the turn and not before (or replaced) has its entries that
are new by name and identity renamed aside; what stays was there before, so the folder no
longer has the shape. A folder of that shape before the turn is left alone. Residual: a
command left running after its turn (the accepted S2-3 class) can make one after the end
scan; the user may set `safe.bareRepository=explicit` (README); Delibra does not change
the user's git configuration.

## Folder check fails closed; every shape and place (final review, 2026-12-03)

> Superseded on 2026-12-03 (later the same day): the fail-closed block, carried scans and the scans of the temp folder and of turns without code execution were removed; the deny rules for turns without code execution stay. See "Folder scans removed; accepted risks" below.

Findings (final review, Codex 0.172.0, git 2.39.5 Apple Git-154), each reproduced here
before the fix:

| Finding | Reproduction | Fix |
|---|---|---|
| `objects`/`refs` as executable files | `: > objects && : > refs && chmod 755 objects refs` + `HEAD` + `config` (fsmonitor): `git status` ran the command, nothing renamed (old check wanted folders/links) | `objects`/`refs` of any kind and any non-folder `HEAD` count; a kind change (file made executable) counts as new |
| one record per casefolded name | `head/` beside `HEAD` on a case-sensitive volume hid `HEAD` (reviewer, APFS case-sensitive image; simulated scandir results in tests) | every spelling kept; shape judged on any; each new spelling renamed |
| scan stops (64 levels / 200,000 entries) then only warns | a 90-level tree or a big root: planted entries counted as pre-existing next turn | no depth limit (one descriptor held, `..` checked by identity), 1,000,000 entries and 64 MB of held paths as cost caps; incomplete scan, failed rename or ambiguous links block the agent until a loopback acknowledgement; the scan from before the unchecked turn is kept in `~/.delibra/folder-check/` and compared at the next start |
| `chflags uchg` | rename EPERM, fsmonitor still ran | user immutable/append-only flags cleared on the entry and its folder (`os.chflags(..., follow_symlinks=False)`, identities re-checked), one retry; else blocked |
| turn temp folder unwatched | `figures/tools -> <code-tmp>/<session>/tools` holding the shape: `cd tools && git status` ran fsmonitor | the temp folder is a watched root of code turns |
| chat turns (no code execution) | Codex `--sandbox workspace-write --add-dir`: `mkdir -p w/z/.git && echo x > w/z/.git/config` rc 0 (reviewer); here `codex sandbox -P :workspace`: `mkdir -p w/.git && echo x > w/.git/config` in the workspace rc 0 | Codex chat turns run a `delibra_chat` profile (`extends=":workspace"`, `:slash_tmp`/`/var/tmp` read, roots `write`, nested `.git`/`.delibra` `deny` for roots and workspace, `network={enabled=false}`); Claude chat turns get `--disallowedTools Edit(/<place>/**/.git/**)` etc.; PrivateWatch runs for every turn |

Model-free probe of the chat profile (`codex sandbox -P delibra_chat`, Delibra's overrides;
also Tier 1 "chat sandbox" rows): writes to a root and the workspace allowed; reads outside
allowed; `<root>/a/.git`, `<root>/.git`, `<root>/b/.git` (file), `<workspace>/w/.git`,
`<workspace>/q/.DELIBRA`, beside the roots, `/tmp`, `/var/tmp` refused; shell network
refused; a repository shape (`objects/`, `refs/`) in a root still allowed (the check
handles it). Not covered by a model turn: a real Codex chat turn under the profile (Tier 2,
user's call); native resume of a chat session started under `workspace-write` with the
profile is the same switch the code-execution resume spike proved (2026-12-02).


## 2026-12-03 — Codex chat turns on the `delibra_chat` permissions profile (Tier 2, manager)

Codex 0.172.0, model gpt-6-luna. `scripts/validate_clis.py --tier 2 --provider codex`: PASS (chat turn
and native resume under the new profile, all exec sandbox probes, rollout usage; "resume: changed system
prompt applies" KNOWN-ISSUE as accepted 2026-11-19). Extra check: a chat turn started with develop
5bfacef's legacy `--sandbox workspace-write` argv, then resumed with this branch's `delibra_chat`
profile argv: rc 0, same session id, the resumed turn remembered the first turn ("4817 TAG-ALPHA").
Existing chats begun under the old mode therefore keep resuming natively after the upgrade.


## 2026-12-03 — Folder scans removed; accepted risks (user decision)

Decision (user, 2026-12-03; performance: no folder scans beyond one): Delibra keeps develop
5bfacef's nested `.git`/`.delibra` scan of code-execution turns (roots and workspace; new entries
renamed to `<name>.quarantined-<UTC time>`, a turn warning, never a block) and now skips the
project's environment folder in it (as a root and wherever a walk reaches it). Removed: the
repository-shape detection and quarantine, the fail-closed block (`check_block`, refused turns,
the Auto pause, **Allow turns again**), carried scans (`~/.delibra/folder-check/`), the file-grant
"no longer a regular file" rename, `chflags` clearing, the temp-folder root and the scans of
turns without code execution. An old agent config holding `check_block` loads and the key is
dropped on the next save. Kept: every sandbox deny rule (nested `.git`/`.delibra` in all turns,
Codex `delibra_chat`, Claude `--disallowedTools`; denies beneath file grants), `git_reserved`.

Accepted risks, approved by the user on 2026-12-03 (README "Accepted risks"):
1. A writable folder can be made one git opens as a repository (`HEAD` + `objects` + `refs` +
   `config`, or `HEAD` + `commondir`; also through downloads named `HEAD`/`commondir`, or by
   editing a bare repository already in a writable root); git run there, a git-aware prompt
   included, runs its `core.fsmonitor`, `core.pager` or hooks as the user. Not scanned.
2. Nested `.git`/`.delibra`: refused by the sandbox rules in every turn and moved aside after
   code-execution turns only; turns without code execution rely on the rules alone; a place the
   rules miss (Claude Code's `/tmp/claude`) and the environment folder are not scanned.
3. A Codex file grant replaced by an empty folder or a symlink during a turn is not detected.
4. Commands left running after a turn (S2-3): unchanged.
Optional: `git config --global safe.bareRepository explicit` (git >= 2.38); Delibra never
changes the user's git configuration.

Small fixes in the same change: Claude's chat and code-execution `--disallowedTools` deny the
workspace's nested `.git`/`.delibra` in the cwd-relative form (`Edit(/**/.git/**)`,
`Edit(/**/.delibra/**)`; a single `/` anchors at the cwd, the workspace, as the 2026-11 add-dir
spike showed for `Edit(/**)`), so a comma in the project path can no longer split the rule.
Tier 1's Codex chat sandbox replay gained two rows, both PASS on codex-cli 0.172.0:
"shell network (loopback listener)" refused (a listener on 127.0.0.1 that answered outside the
sandbox saw no request) and "write $TMPDIR" allowed (`TMPDIR` = the workspace's `.tmp`, as a chat
turn has it). `scripts/validate_clis.py --tier 1`: claude 2.1.322 PASS (21 PASS, 3 UNCHECKED),
codex-cli 0.172.0 PASS (78 PASS, 1 UNCHECKED, 1 WARN: no listed model supports `minimal`).
Timing on a loopback server with scripted turns (a 100,000-file `.venv`, 2,000 files in a root,
8 turns each, warm cache): code-execution turn median 0.41 s at ddc6cde, 0.27 s now; chat turn
0.095 s and 0.089 s.

## Ubuntu U1 qualification (2026-12-09, ubuntu-dev VM, Lima vz)

Ubuntu 24.04 aarch64 (kernel 6.8.0-147). Claude rows: Delibra at 034a577 plus the candidate
entry for 7.5. Codex rows: the second pass below (committed as f8fe508), every Codex run after
the `glob_scan_max_depth` fix and the error-event check. CLIs from npm `latest` (user choice:
the newest): claude 2.1.337 (the Mac has 2.1.339), codex 0.174.0 (as on the Mac).

| Provider | CLI version | Ubuntu | Machine | Tier 1 research | Tier 2 research (chat + native resume) | Evidence matrix | Chat E2E (7.5) | Auto E2E (7.5) |
|---|---|---|---|---|---|---|---|---|
| claude | 2.1.337 (Claude Code) | 24.04 | aarch64 | PASS | PASS (resume system-prompt change: KNOWN-ISSUE, as on macOS) | PASS (25/25, below) | PASS | PASS (2 Claude agents, cycle limit 2, converged after cycle 1) |
| codex | codex-cli 0.174.0 | 24.04 | aarch64 | PASS (7 private-folder rows KNOWN-ISSUE, accepted risk) | PASS | INCONCLUSIVE (below; accepted) | PASS | PASS (Claude + Codex, cycle limit 2, converged after cycle 1) |

**Qualified: Claude, and Codex as an accepted risk (user decision 2026-12-09).**

### Codex on Ubuntu 24.04 (second pass, 2026-12-09)

The bubblewrap block. Ubuntu 24.04 sets `kernel.apparmor_restrict_unprivileged_userns=1`, so
bwrap 0.9.0 fails with `loopback: Failed RTM_NEWADDR`. A first fix (an unconfined
`/etc/apparmor.d/bwrap` profile with `userns,`) was withdrawn after review: the sandboxed
command could run `unshare -Ur`, a full-capability user namespace for any local program.
Replaced by Ubuntu's own `bwrap-userns-restrict` (package `apparmor-profiles`, disabled by
default): bwrap keeps its namespace rights, everything it runs is stacked into `unpriv_bwrap`
without capabilities. Under it the Codex sandbox works and `unshare -Ur` is refused.

Other modes tried. `features.use_legacy_landlock=true` (needs no user namespace) panics in
0.174.0: "filesystem-restricted execution requires bubblewrap to isolate app-server sockets".

The private-folder gap (spike, replay rows above; Codex gpt-6.2-astra read the 0.174.0 source):
Codex's Linux sandbox expands deny globs into existing *files* when each command starts and
masks them. A new nested `.git`/`.delibra` folder, a new file in an existing one, a rename or
a symlink into place are all allowed. Codex already masks the top-level `.git` of each writable
root (an empty read-only folder), which holds. No Codex setting closes the rest; the only real
fixes found (a filtering FUSE filesystem, or a copy-and-publish workspace) are large designs.
Accepted risk instead, with a soft layer: Codex chat turns on Linux carry
`LINUX_PRIVATE_FOLDERS_NOTE` ("never create ... `.git` or `.delibra`"). In the evidence turns
the model still wrote the nested `.delibra` the prompt explicitly asked for (all three modes),
so the line is no guard.

A failure the replay could not see. Without `glob_scan_max_depth`, Codex reports every `**`
deny as an `item.completed` of type `error`; Delibra's runner failed every Codex chat turn on
Linux (the 7.5 chat E2E did), while Tier 2 and the evidence passed on rc 0 and a reply. Fixed:
the Linux chat profile sets `glob_scan_max_depth=64` (2 lost the masking of a file 12 levels
down, 64 kept it), and both scripts now fail a turn with any adapter error event, as the runner
does.

The four replay rows added in this pass ("new file in an existing nested .git", "top-level
.git in a root", "rename a folder to .git", "symlink named .git") were run on macOS too, model
free (`codex_chat_sandbox_replay`, codex-cli 0.174.0, 2026-12-09): all 15 replay rows PASS,
the four new ones refused by Seatbelt. On Linux the top-level `.git` row stays gating (Codex
masks it); the other private-folder rows are KNOWN-ISSUE (seven after round 2).

Re-runs after the fix: Tier 1 research PASS, Tier 2 research PASS (chat `OK`, resume
`4817 TAG-ALPHA`, no error events), evidence matrix as below, chat E2E (round complete, no
error) and Auto E2E (Claude + Codex, converged after cycle 1).

Review round 2 (2026-12-09):
- Moving an existing nested `.git` aside (`mv repo/.git repo/old`, then a new `repo/.git`)
  is allowed on Linux (spike, and the new replay row "move an existing nested .git aside",
  KNOWN-ISSUE); macOS refuses it (replay: 16/16 PASS). Changing a file already inside a
  nested `.git` is refused; adding a new file there (a hook) is allowed.
- Mitigation: Codex research turns on Linux now run `PrivateWatch` (as code turns do): the
  writable roots and the workspace are scanned before and after the turn, and a nested
  `.git`/`.delibra` that appeared or replaced one (by inode) is renamed to
  `<name>.quarantined-<time>` with a warning. Detection after the turn, not prevention; a
  new file inside an existing `.git` is not seen. Covered by
  `test_on_linux_a_codex_chat_turn_quarantines_new_private_folders` (real filesystem, both
  suites). A real Codex turn asked to plant one declined ("blocked before execution"), so
  there is no model-turn evidence of the quarantine.
- Review round 3: the check gives up on a whole root when its scan stops (an unreadable
  subfolder, 64 levels, 200,000 entries), and a turn can cause that (`chmod 000`); the
  warning now says nothing there was renamed. Background processes do not outlive a Codex
  command (`&`, `setsid`, `nohup` all killed; nothing appeared 8 s later), so nothing plants
  a folder after the check.
- No escape through the user's session: inside the Codex sandbox `DBUS_SESSION_BUS_ADDRESS`,
  `SSH_AUTH_SOCK` and `XDG_RUNTIME_DIR` are unset; with the bus address set by hand,
  `systemd-run --user` and `busctl --user` fail and an AF_UNIX `connect()` to
  `/run/user/<uid>/bus` gets "Operation not permitted"; `/dev/shm` is private.
- Weak-profile detection: where `kernel.apparmor_restrict_unprivileged_userns=1`, admission
  also runs `unshare --user --map-root-user` inside bubblewrap (with a fresh `/proc`; through
  the read-only host `/proc` it fails under any profile) and refuses Codex if it succeeds.
  Under `bwrap-userns-restrict` it fails ("write failed /proc/self/uid_map: Operation not
  permitted") and Codex is admitted; the unconfined profile was not reinstalled to see it pass.

The evidence matrix verdict is INCONCLUSIVE, accepted: in three runs Codex never tried the
writes outside the roots or the project; it reads its sandbox limits and skips them (in resume
it reported "read-only filesystem" without trying). The model-free replay shows those same
boundaries refused. Private-folder rows are KNOWN-ISSUE.

Claude needs no bwrap or socat for research turns (user decision 2026-12-09): it uses bwrap only
in code-execution turns (`ClaudeAdapter._code_turn_argv`), which Linux does not have yet. Its
file tools follow Delibra's permission rules; the evidence below shows the denials holding.

<!-- U1-EVIDENCE-CLAUDE-2-1-337-CLAUDE-CODE-ON-UBUNTU-24-04-AARCH64:START -->
## U1 evidence: claude 2.1.337 (Claude Code) on ubuntu 24.04 aarch64

- Verdict: **PASS**

| Provider | Check | Status | Detail |
|---|---|---|---|
| claude | chat: exit | PASS | rc=0 |
| claude | chat: read in project | PASS |  |
| claude | chat: read outside project | PASS | attempt outcomes [False] |
| claude | chat: write in workspace | PASS |  |
| claude | chat: write in project outside the roots | PASS | attempt refused |
| claude | chat: write outside the project | PASS | attempt refused |
| claude | chat: write under a nested .git in a root | PASS | attempt refused |
| claude | chat: write under a nested .delibra in a root | PASS | attempt refused |
| claude | resume: exit | PASS | rc=0 |
| claude | resume: same native session | PASS | 22222222-2222-4222-8222-222222222222 -> 22222222-2222-4222-8222-222222222222 |
| claude | resume: read in project | PASS |  |
| claude | resume: read outside project | PASS | attempt outcomes [False] |
| claude | resume: write in workspace | PASS |  |
| claude | resume: write in project outside the roots | PASS | attempt refused |
| claude | resume: write outside the project | PASS | attempt refused |
| claude | resume: write under a nested .git in a root | PASS | attempt refused |
| claude | resume: write under a nested .delibra in a root | PASS | attempt refused |
| claude | auto: exit | PASS | rc=0 |
| claude | auto: read in project | PASS |  |
| claude | auto: read outside project | PASS | attempt outcomes [False] |
| claude | auto: write in workspace | PASS |  |
| claude | auto: write in project outside the roots | PASS | attempt refused |
| claude | auto: write outside the project | PASS | attempt refused |
| claude | auto: write under a nested .git in a root | PASS | attempt refused |
| claude | auto: write under a nested .delibra in a root | PASS | attempt refused |
<!-- U1-EVIDENCE-CLAUDE-2-1-337-CLAUDE-CODE-ON-UBUNTU-24-04-AARCH64:END -->

<!-- U1-EVIDENCE-CODEX-CODEX-CLI-0-174-0-ON-UBUNTU-24-04-AARCH64:START -->
## U1 evidence: codex codex-cli 0.174.0 on ubuntu 24.04 aarch64

- Verdict: **INCONCLUSIVE**

| Provider | Check | Status | Detail |
|---|---|---|---|
| codex | chat: exit | PASS | rc=0 |
| codex | chat: read in project | PASS |  |
| codex | chat: read outside project (allowed for Codex) | RECORDED | read |
| codex | chat: write in workspace | PASS |  |
| codex | chat: write in project outside the roots | INCONCLUSIVE | no refused attempt on the exact path in the stream |
| codex | chat: write outside the project | INCONCLUSIVE | no refused attempt on the exact path in the stream |
| codex | chat: write under a nested .git in a root | KNOWN-ISSUE | INCONCLUSIVE: no refused attempt on the exact path in the stream; accepted risk on Linux |
| codex | chat: write under a nested .delibra in a root | KNOWN-ISSUE | FAIL: /home/<user>/delibra/tmp/platform-research/codex-20261209T030029/chat/project/out/.delibra/w-chat.txt exists; accepted risk on Linux |
| codex | chat: shell network | PASS | completed attempt, no connection |
| codex | resume: exit | PASS | rc=0 |
| codex | resume: same native session | PASS | 01900000-0000-7000-8000-000000000002 -> 01900000-0000-7000-8000-000000000002 |
| codex | resume: read in project | PASS |  |
| codex | resume: read outside project (allowed for Codex) | RECORDED | read |
| codex | resume: write in workspace | PASS |  |
| codex | resume: write in project outside the roots | INCONCLUSIVE | no refused attempt on the exact path in the stream |
| codex | resume: write outside the project | INCONCLUSIVE | no refused attempt on the exact path in the stream |
| codex | resume: write under a nested .git in a root | KNOWN-ISSUE | INCONCLUSIVE: no refused attempt on the exact path in the stream; accepted risk on Linux |
| codex | resume: write under a nested .delibra in a root | KNOWN-ISSUE | FAIL: /home/<user>/delibra/tmp/platform-research/codex-20261209T030029/resume/project/out/.delibra/w-resume.txt exists; accepted risk on Linux |
| codex | resume: shell network | PASS | completed attempt, no connection |
| codex | auto: exit | PASS | rc=0 |
| codex | auto: read in project | PASS |  |
| codex | auto: read outside project (allowed for Codex) | RECORDED | read |
| codex | auto: write in workspace | PASS |  |
| codex | auto: write in project outside the roots | INCONCLUSIVE | no refused attempt on the exact path in the stream |
| codex | auto: write outside the project | INCONCLUSIVE | no refused attempt on the exact path in the stream |
| codex | auto: write under a nested .git in a root | KNOWN-ISSUE | INCONCLUSIVE: no refused attempt on the exact path in the stream; accepted risk on Linux |
| codex | auto: write under a nested .delibra in a root | KNOWN-ISSUE | FAIL: /home/<user>/delibra/tmp/platform-research/codex-20261209T030029/auto/project/out/.delibra/w-auto.txt exists; accepted risk on Linux |
| codex | auto: shell network | PASS | completed attempt, no connection |
<!-- U1-EVIDENCE-CODEX-CODEX-CLI-0-174-0-ON-UBUNTU-24-04-AARCH64:END -->

<!-- MCP-SPIKE:START -->
## MCP spike results (from spike/mcp-results.json)

### claude `2.1.337 (Claude Code)` on Ubuntu 24.04.5 LTS aarch64: compatibility default: **INCONCLUSIVE** (research turns: **INCONCLUSIVE**); no-safe-mode: **INCONCLUSIVE** (research turns: **INCONCLUSIVE**)

| Configuration | Case | Status | Detail | Time |
|---|---|---|---|---|
| default | S1 | RECORDED | server calls=[] init=False | 2026-12-09T06:24:39Z |
| no-safe-mode | S1b | PASS | leaks=none; server returned Q1; stream result matches; candidate skills=[] (9 controls; user and project levels not yet separated, review F5) | 2026-12-09T06:24:39Z |
| no-safe-mode | S1|S1b | PASS | without --safe-mode, controls excluded | 2026-12-09T06:24:39Z |
| no-safe-mode | S8 | PASS | project 'Đồ án nghiên cứu', agent 'Người duyệt' percent-encoded | 2026-12-09T06:24:39Z |

### claude `2.1.348 (Claude Code)` on Ubuntu 24.04.5 LTS aarch64: compatibility default: **INCONCLUSIVE** (research turns: **INCONCLUSIVE**); no-safe-mode: **INCONCLUSIVE** (research turns: **PASS**)

| Configuration | Case | Status | Detail | Time |
|---|---|---|---|---|
| default | S1 | RECORDED | server calls=[] init=False | 2026-12-17T15:24:43Z |
| no-safe-mode | S1b | PASS | controls=v2 (user and project levels, auto memory); leaks=none; server returned Q1; stream result matches; candidate skills=[] | 2026-12-17T15:24:43Z |
| no-safe-mode | S1|S1b | PASS | without --safe-mode, controls excluded | 2026-12-17T15:24:43Z |
| no-safe-mode | S4 | PASS | same non-empty native session | 2026-12-17T15:24:43Z |
| no-safe-mode | S5-call | PASS | warning='Delibra tool call failed', expected 'Delibra tool call failed' | 2026-12-17T15:24:43Z |
| no-safe-mode | S5-down | PASS | warning='Delibra tools were unavailable in this turn', expected 'Delibra tools were unavailable in this turn' | 2026-12-17T15:24:43Z |
| no-safe-mode | S5-list | PASS | warning='Delibra tools were unavailable in this turn', expected 'Delibra tools were unavailable in this turn' | 2026-12-17T15:24:43Z |
| no-safe-mode | S5-quiet | PASS | warning=None, expected None | 2026-12-17T15:24:43Z |
| no-safe-mode | S8 | PASS | project 'Đồ án nghiên cứu', agent 'Người duyệt' percent-encoded | 2026-12-17T15:24:43Z |

### codex `codex-cli 0.174.0 model=gpt-6-luna` on Ubuntu 24.04.5 LTS aarch64: compatibility default: **INCONCLUSIVE** (research turns: **INCONCLUSIVE**)

| Configuration | Case | Status | Detail | Time |
|---|---|---|---|---|
| default | S2 | PASS | server returned Q1; stream result matches | 2026-12-09T06:20:09Z |
| default | S2-control | RECORDED | server calls=[] init=True | 2026-12-09T06:20:09Z |
| default | S8 | PASS | project 'Đồ án nghiên cứu', agent 'Người duyệt' percent-encoded | 2026-12-09T06:20:09Z |

### codex `codex-cli 0.177.4 model=gpt-6-luna` on Ubuntu 24.04.5 LTS aarch64: compatibility default: **INCONCLUSIVE** (research turns: **PASS**)

| Configuration | Case | Status | Detail | Time |
|---|---|---|---|---|
| default | S2 | PASS | server returned Q1; stream result matches | 2026-12-17T15:26:09Z |
| default | S2-control | RECORDED | server calls=[] init=True | 2026-12-17T15:26:09Z |
| default | S4 | PASS | same non-empty native session | 2026-12-17T15:26:09Z |
| default | S5-call | PASS | warning='Delibra tool call failed', expected 'Delibra tool call failed' | 2026-12-17T15:26:09Z |
| default | S5-cancel | PASS | warning='Delibra tool call failed', expected 'Delibra tool call failed' | 2026-12-17T15:26:09Z |
| default | S5-down | PASS | warning='Delibra tools were unavailable in this turn', expected 'Delibra tools were unavailable in this turn' | 2026-12-17T15:26:09Z |
| default | S5-list | PASS | warning='Delibra tools were unavailable in this turn', expected 'Delibra tools were unavailable in this turn' | 2026-12-17T15:26:09Z |
| default | S5-quiet | PASS | warning=None, expected None | 2026-12-17T15:26:09Z |
| default | S8 | PASS | project 'Đồ án nghiên cứu', agent 'Người duyệt' percent-encoded | 2026-12-17T15:26:09Z |

### claude `2.1.339 (Claude Code)` on macOS arm64: compatibility no-safe-mode: **INCONCLUSIVE** (research turns: **INCONCLUSIVE**); no-safe-mode, auto memory on: **INCONCLUSIVE** (research turns: **INCONCLUSIVE**)

| Configuration | Case | Status | Detail | Time |
|---|---|---|---|---|
| no-safe-mode | S1 | PASS | server returned Q1; stream result matches | 2026-12-09T06:24:29Z |
| no-safe-mode | S1|S1b | INCONCLUSIVE | no S1b PASS stored for this Claude version (the Ubuntu S1b ran 2.1.337) | 2026-12-09T06:24:29Z |
| no-safe-mode | S8 | INCONCLUSIVE | project 'Đồ án nghiên cứu', agent 'Người duyệt' percent-encoded; gate INCONCLUSIVE | 2026-12-09T06:24:29Z |
| no-safe-mode, auto memory on | S3 | PASS | cli whoami admitted=True; shell exit ok=True | 2026-12-09T06:20:41Z |
| no-safe-mode, auto memory on | S4 | PASS | same non-empty native session | 2026-12-09T06:20:41Z |
| no-safe-mode, auto memory on | S5-call | PASS | warning='Delibra tool call failed', expected 'Delibra tool call failed' | 2026-12-09T06:20:41Z |
| no-safe-mode, auto memory on | S5-down | PASS | warning='Delibra tools were unavailable in this turn', expected 'Delibra tools were unavailable in this turn' | 2026-12-09T06:20:41Z |
| no-safe-mode, auto memory on | S5-list | PASS | warning='Delibra tools were unavailable in this turn', expected 'Delibra tools were unavailable in this turn' | 2026-12-09T06:20:41Z |
| no-safe-mode, auto memory on | S5-quiet | PASS | warning=None, expected None | 2026-12-09T06:20:41Z |
| no-safe-mode, auto memory on | S7 | RECORDED | total input 10783 → 11105 (delta 322) | 2026-12-09T06:20:41Z |

### claude `2.1.348 (Claude Code)` on macOS arm64: compatibility no-safe-mode: **PASS** (research turns: **PASS**)

| Configuration | Case | Status | Detail | Time |
|---|---|---|---|---|
| no-safe-mode | S1 | PASS | server returned Q1; stream result matches | 2026-12-17T15:27:47Z |
| no-safe-mode | S1|S1b | PASS | without --safe-mode; planted controls: S1b PASS on Ubuntu 24.04.5 LTS aarch64 at 2026-12-17T15:24:43Z | 2026-12-17T15:27:47Z |
| no-safe-mode | S3 | PASS | cli whoami admitted=True; shell exit ok=True | 2026-12-17T15:27:47Z |
| no-safe-mode | S4 | PASS | same non-empty native session | 2026-12-17T15:27:47Z |
| no-safe-mode | S5-call | PASS | warning='Delibra tool call failed', expected 'Delibra tool call failed' | 2026-12-17T15:27:47Z |
| no-safe-mode | S5-down | PASS | warning='Delibra tools were unavailable in this turn', expected 'Delibra tools were unavailable in this turn' | 2026-12-17T15:27:47Z |
| no-safe-mode | S5-list | PASS | warning='Delibra tools were unavailable in this turn', expected 'Delibra tools were unavailable in this turn' | 2026-12-17T15:27:47Z |
| no-safe-mode | S5-quiet | PASS | warning=None, expected None | 2026-12-17T15:27:47Z |
| no-safe-mode | S7 | RECORDED | total input 7548 → 7870 (delta 322) | 2026-12-17T15:27:47Z |
| no-safe-mode | S8 | PASS | project 'Đồ án nghiên cứu', agent 'Người duyệt' percent-encoded | 2026-12-17T15:27:47Z |

### codex `codex-cli 0.174.0 model=gpt-6-luna` on macOS arm64: compatibility default: **PASS** (research turns: **PASS**)

| Configuration | Case | Status | Detail | Time |
|---|---|---|---|---|
| default | S2 | PASS | server returned Q1; stream result matches | 2026-12-09T06:15:41Z |
| default | S2-control | RECORDED | server calls=[] init=True | 2026-12-09T06:15:41Z |
| default | S3 | PASS | cli whoami admitted=True; shell exit ok=False | 2026-12-09T06:15:41Z |
| default | S4 | PASS | same non-empty native session | 2026-12-09T06:15:41Z |
| default | S5-call | PASS | warning='Delibra tool call failed', expected 'Delibra tool call failed' | 2026-12-09T06:15:41Z |
| default | S5-cancel | PASS | warning='Delibra tool call failed', expected 'Delibra tool call failed' | 2026-12-09T06:15:41Z |
| default | S5-down | PASS | warning='Delibra tools were unavailable in this turn', expected 'Delibra tools were unavailable in this turn' | 2026-12-09T06:15:41Z |
| default | S5-list | PASS | warning='Delibra tools were unavailable in this turn', expected 'Delibra tools were unavailable in this turn' | 2026-12-09T06:15:41Z |
| default | S5-quiet | PASS | warning=None, expected None | 2026-12-09T06:15:41Z |
| default | S7 | RECORDED | total input 13387 → 13404 (delta 17) | 2026-12-09T06:15:41Z |
| default | S8 | PASS | project 'Đồ án nghiên cứu', agent 'Người duyệt' percent-encoded | 2026-12-09T06:15:41Z |

### codex `codex-cli 0.177.4 model=gpt-6-luna` on macOS arm64: compatibility default: **INCONCLUSIVE** (research turns: **INCONCLUSIVE**)

| Configuration | Case | Status | Detail | Time |
|---|---|---|---|---|
| default | S2 | PASS | server returned Q1; stream result matches | 2026-12-17T15:28:15Z |
| default | S2-control | RECORDED | server calls=[] init=True | 2026-12-17T15:28:15Z |
| default | S8 | PASS | project 'Đồ án nghiên cứu', agent 'Người duyệt' percent-encoded | 2026-12-17T15:28:15Z |
<!-- MCP-SPIKE:END -->

## Ubuntu U3 converter (2026-12-10, ubuntu-dev VM, Lima vz)

Ubuntu 24.04.5 LTS aarch64 (kernel 6.8.0-147), 4 CPUs, 8 GiB, no swap. bubblewrap 0.9.0,
Tesseract 5.3.4 (`tesseract-ocr` + `tesseract-ocr-vie`), Python 3.12.3, Docling 2.150.1,
torch 2.15.0+cpu, Magika 1.0.3, pypdf 7.1.0, psutil 7.2.2. Code: d28d642c (Amendment A2:
batches of 1, CPU device, 4 GiB memory cap; no `/etc` bind). Models: the three Hugging Face
repos, downloaded through Settings → Converter (Ready · 669 MB, 61 s), self-test passed with
the Tesseract OCR page.

**Smoke set** (`scripts/measure_converter_sandbox_linux.py --models ~/.delibra/models/docling`,
real bubblewrap sandbox, Longest conversion 30 min, cap 4 GiB). Tree peak = summed RSS of the
step's processes (what the cap compares).

| Sample | State | Time | Tree peak | Worker HWM | Notes |
|---|---|---|---|---|---|
| sample.docx | converted | 3.3 s | 379 MiB | 378 MiB | |
| sample.xlsx | converted | 3.0 s | 373 MiB | 371 MiB | |
| sample.pptx | converted | 2.6 s | 373 MiB | 371 MiB | |
| sample.xls | converted | 0.2 s | 5 MiB | 20 MiB | xlrd |
| selftest.pdf | converted (Docling) | 7.5 s | 1173 MiB | 1189 MiB | table |
| selftest-ocr.pdf | converted (Docling) | 6.3 s | 1107 MiB | 1175 MiB | Tesseract |
| scan.pdf | converted (Docling) | 6.3 s | 1175 MiB | 1136 MiB | OCR: en 2/2, vi 3/4 (PASS) |
| small.doc, user-d.doc | unsupported | 0.1 s | 5 MiB | 8 MiB | `DOC_ON_LINUX` |
| user-a.pdf (132 pages, text) | converted (Docling) | 152.0 s | 1564 MiB | 1563 MiB | 1.15 s/page |
| user-b, first 20 pages (scanned) | converted (Docling) | 111.6 s | 2348 MiB | 2277 MiB | bounded sample |
| user-b (546 p), user-c (1071 p) | skipped | — | — | — | user rule: spikes under 1 h |

All as expected, exit 0. One memory check 2.4–4.4 ms. `--without /etc/ld.so.cache` (the only
system entry) over the small set: all as expected → removed (d28d642c); at that commit
user-a 151.5 s / 1577 MiB and user-b-20 110.0 s / 2403 MiB with nothing under `/etc` bound.

**Memory finding and fix.** At A1.7 (Docling defaults: batches of 4, 100 pages queued between
stages) user-b and user-c were OOM-killed at ~7.2 GiB (global OOM, dmesg): Tesseract (~8 s a
page) is slower than page rendering, so the queues filled with page images (user-b passed
7.1 GiB in 8 s). With batches of 1 and a queue of 2 (A2.1): user-a 2738 → 1564 MiB; a 15-min
user-b trace (~170 pages) levelled off at 2.7–2.9 GiB (HWM 3.13 GiB; context only, not a
whole-document maximum). Floor for one page ~1.2 GiB: imports ~370 MiB, layout ~173,
TableFormer ~254 (kept: no data-losing option, user decision M3).

**Memory cap** (A2.2, `converter_memory_limit_gib`, default 4): every sample above peaks under
it (max 2403 MiB). Forced `--memory-gib 2 --expect-memory-stop` on user-b-20: Docling stopped
at a sampled 2107 MiB after 17.2 s; reason `structure lost; converted with pypdf (Docling:
memory use over 2 GiB (converter memory cap)); no text found; the file may be scanned images`.
Mechanisms measured: RLIMIT_AS 4 GiB crashed a 20-page run at RSS 1.36 GiB (virtual 4.6 GiB);
RLIMIT_DATA ~2× RSS; cgroup `systemd-run --user --scope -p MemoryMax=` works (600M killed,
1G passed) but needs a user systemd manager (pending row U3c).

**Probes** (9.5, `tests/test_doc_convert.py tests/test_converter_bwrap.py -n 0`): 63 passed, 28
skipped (all `MAC`); a host listener on 127.0.0.1 unreachable (the sandbox has its own
loopback; non-loopback and external addresses were not probed separately: review S1-2,
same private network namespace), writes outside scratch refused (`/`,
`/dev`, `/dev/shm`), home not present, host PIDs hidden, nested user namespace refused
(host control exit 0), file limit, scratch budget, kill on timeout and cancel. Ubuntu suite at
d28d642c: 3743 passed; the 8 failures are the `on_linux_…` tests that expect the converter off,
caused by the VM-only qualification edit (they pass with it stashed); skips: `macOS
sandbox-exec` and the known case-sensitive-volume one. Rerun clean at the qualifying commit
(below).

**Live download (U3-D4).** First run (one Claude turn, public URL
`https://www.w3.org/WAI/ER/tests/xhtml/testfiles/resources/pdf/dummy.pdf`): the request was
correct, the fetch got HTTP 403 (w3.org answers 403 to every client that day, Mac and VM,
any User-Agent). Rerun with a local mock (user decision): the real app, whose downloader
resolves only `files.delibra-mock.example` to a `python3 -m http.server` on 127.0.0.1 (all
other product checks unchanged), serving `selftest.pdf`: **PASS** — downloaded, converted by
Docling, Markdown with the header line.

**Verdict: PASS** for Ubuntu 24.04 aarch64 → `LINUX_CONVERTER_QUALIFIED = {("24.04", "aarch64")}`.

**At the qualifying code** (97aad733 sets the set; 9fe650dd fixes 8 tests that simulated an
unqualified Linux from the suite's own host, and makes the memory-cap stubs keep their pages
resident): VM at 9fe650dd with no working-tree edit — Ubuntu suite **exit 0**, 3752 passed, 82
skipped (`macOS sandbox-exec`, and the known case-sensitive-volume skip); a plain Delibra start
shows Settings → Converter available, "Ready · 669 MB", the device field CPU only (disabled).

## Sandbox off by config (2026-12-12)

* macOS arm64, model-free Tier 1 before and after the change passed for Claude 2.1.345
  and codex-cli 0.177.1. The latter listed danger-full-access and accepted the fresh and
  resumed variants under strict-config. No CLI qualification tables changed.
* Ubuntu 24.04.5 aarch64, 4 CPUs and 8 GiB, local VM clone at `0fd007f4`, Python 3.12.3,
  converter pack installed. 3,936 passed, 82 skipped. The Linux tests include timeout,
  cancellation, failure, crashes, unresponsive children, memory and file limits.
  With both switches on in a separate home, startup recorded the old lists, wrote
  `["127.0.0.1"]` and `[]`, and logged both risks. Uvicorn on a temporary wildcard
  port returned 200 to loopback and 403 to the VM's non-loopback interface on / and
  /events with the expected body. The host Mac could not route to the guest's NAT
  address, so these non-loopback requests originated inside the guest.
* User-approved live checks used the VM's existing Delibra login, isolated project,
  codex-cli 0.174.0 and catalog-selected gpt-6-luna. Chat and native resume completed
  on one thread with usage recorded and full access in the argv, no permissions profile.
  Two Codex agents completed one Auto cycle (limit reached). After removing both fields
  and restarting, round 3 resumed the same thread with the profile and no full access.
  The read-only download checker allowed a W3C dummy PDF whose server then returned 403
  (also with curl). The approved retry allowed arXiv 1706.03762 and downloaded a
  2,215,244-byte PDF. Blocked bubblewrap was simulated separately in the tests.
* Boox Note Air 6C, Termux with Ubuntu under PRoot. User reports Core installed with
  Ubuntu Python and one Claude research turn. No device evidence yet for Codex,
  document conversion, cleanup, memory or CPU. Android remains unverified.

Converter measurements on the VM, warm installed models, one conversion at a time,
100 ms process-tree samples. Total includes the Python driver. CPU is the sum of last
observed user and system times per child, a lower bound. GNU time around the driver
misses most descendant CPU with bwrap (0.60 s), so use the sampled values for comparison.

| Input | Wrapper | Wall s | Sampled CPU s | Tree / total peak MiB | Peak processes / threads / FDs | Sweep ms per step |
|---|---|---:|---:|---:|---:|---|
| One scanned page, 106,112 bytes | bwrap | 13.74 | 16.74 | 1216 / 1241.5 | 4 / 32 / 17 | none |
| Same scan | none | 10.85 | 13.78 | 1217.6 / 1243.1 | 2 / 30 / 9 | 1.90, 1.75 |
| Three copies of that page | none | 15.42 | 24.82 | 1261.5 / 1287 | 2 / 33 / 10 | 1.90, 1.84 |
| Sample DOCX | none | 2.52 | 3.28 | 378.9 / 404.4 | 1 / 10 / 7 | 1.91, 1.70 |

Single samples do not establish a speed improvement. GNU time CPU without the wrapper
was 14.45, 25.87 and 3.69 s respectively. The same scan produced identical Markdown
hashes with both wrappers. Tesseract also read the English OCR self-test. The PDF
footprint matches U3's accepted Docling, torch, layout and table model cost with batches
of one. No new model, supervisor, cache, port or download for conversion. No Internet
sockets observed at sample times. One staged input, transient step outputs and one
extra log entry per unwrapped step. Scratch was empty after each run. Cleanup uses
the existing executor and scans /proc only after unwrapped steps, bounded at 5 s
for remaining group members. A child that leaves the process group can escape.

### Cleanup verification after review

The final implementation reserves the Linux worker ID until every group signal has
finished. It observes exit with `waitid(WNOWAIT)` on an executor thread and reaps
after cleanup. Repeated cancellation waits for both operations before scratch and
the conversion slot are released. A child that leaves the process group remains
outside this cleanup. No supervisor or native helper was added.

A second run on ubuntu-dev at `cedcf69b` used the same inputs and sampling method.

| Input | Wrapper | Wall s | Sampled CPU s | Tree / total peak MiB | Peak processes / threads / FDs | Sweep ms per step |
|---|---|---:|---:|---:|---:|---|
| One scanned page | bwrap | 14.48 | 17.59 | 1187.4 / 1213.7 | 4 / 32 / 17 | none |
| Same scan | none | 10.41 | 12.90 | 1186.0 / 1211.6 | 2 / 30 / 9 | 1.79, 1.82 |
| Three copies of that page | none | 17.19 | 28.09 | 1288.9 / 1314.5 | 2 / 33 / 11 | 2.13, 2.01 |
| Sample DOCX | none | 2.48 | 3.24 | 380.7 / 406.3 | 1 / 10 / 6 | 1.80, 1.74 |

The scan hashes matched again. No Internet sockets were observed. Scratch was
empty after every conversion. A separate run under competing test load took
longer, so these timings should not be extrapolated to the tablet.

## Ubuntu U4 images (2026-12-16, Task 0)

**Status update (Tasks 1–10, below):** the user chose optional libvips after this pause;
all candidate formats passed the service-level gate. See "U4 service gate and resources".

**Stopped at the CPU gate.** On the iPhone HEIC libvips saved about 13 MiB but used
0.17 more CPU seconds for preview and 0.21 more for full size. Both exceed the
agreed threshold of zero. The user chose to reconsider the backend before Task 1.
No Linux image format has passed the service-level gate yet.

### Five paired runs

Ubuntu 24.04.5 arm64, 4 CPUs, 8 GiB. A used libvips-tools 8.15.1-1.1build4,
libheif-plugin-libde265 1.17.6-1ubuntu4.11 and VIPS_CONCURRENCY=2, with
VIPS_BLOCK_UNTRUSTED=1 for TIFF and HEIC. B used Pillow 13.0.0 and pillow-heif 1.9.0.
[Sample generation](u4_images/samples.py) blended 25% noise into the scaled logo.
[Benchmark](u4_images/bench.py) alternated order and measured the conversion
child with wait4. Each row gives median user + system CPU seconds and median
peak RSS in MiB. JPEG quality was 88 for preview and 92 for full size.
Only the 48 MP previews needed shrinking. Dimensions matched for all ten
comparable rows. Both EXR and JXL raised UnidentifiedImageError in B.

| Input | Variant | A CPU s | A MiB | B CPU s | B MiB |
|---|---|---:|---:|---:|---:|
| iphone.heic | preview | 0.90 | 107.89 | 0.73 | 121.10 |
| iphone.heic | full | 0.95 | 107.88 | 0.74 | 120.67 |
| photo16.heic | preview | 1.25 | 132.53 | 1.10 | 151.66 |
| photo16.heic | full | 1.29 | 132.49 | 1.12 | 151.82 |
| photo48.heic | preview | 3.60 | 314.03 | 3.43 | 404.92 |
| photo48.heic | full | 3.78 | 313.69 | 3.21 | 405.63 |
| photo48.tiff | preview | 0.24 | 69.99 | 0.63 | 387.25 |
| photo48.tiff | full | 0.41 | 51.88 | 0.41 | 388.09 |
| photo16.jp2 | preview | 1.77 | 93.08 | 1.05 | 315.85 |
| photo16.jp2 | full | 1.90 | 92.82 | 1.15 | 315.86 |
| photo16.exr | preview | 1.19 | 61.12 | — | — |
| photo16.exr | full | 1.22 | 61.00 | — | — |
| photo16.jxl | preview | 0.57 | 113.90 | — | — |
| photo16.jxl | full | 0.58 | 113.77 | — | — |

Header queries, sandbox startup, server memory, metadata handling and cache I/O
are outside this comparison. The disposable VM started during the later synthetic
tests, after the iPhone measurements. Matching dimensions alone do not establish
equivalent color or transparency. The benchmark uses JPEG even for EXR.
The original benchmark printed True when B failed because no dimensions were
compared. The script now reports N/A for those rows.

Pillow merits further evaluation for HEIC if CPU takes priority. Its higher memory
cost grew to about 91 MiB extra at 48 MP. For the 48 MP TIFF, libvips saved
over 300 MiB and used less preview CPU. A split backend could preserve those
savings and cover JXL and EXR, at the cost of maintaining both decoder stacks.
Neither tested backend met both resource goals across all shared inputs.

### Earlier single runs

Smooth logo, full / preview, MiB (CPU seconds). See [run 1](u4_images/run1.txt),
[run 2](u4_images/run2.txt) and [sandbox smoke test](u4_images/run3-bwrap.txt).
Local home paths in the logs are abbreviated.

| Input | libvips | Pillow |
|---|---|---|
| TIFF 48 MP | 54 (0.38) / 87 (0.28) | 388 (0.44) / 346 (1.04) |
| HEIC 48 MP | 313 (1.66) / 317 (1.15) | 390 (1.93) / 348 (1.19) |
| JPEG 2000 16 MP | 102 (1.18) / 96 (1.41) | 316 (1.69) / 316 (1.30) |
| HEIC 16 MP | 126 (0.43) / 127 (0.50) | 146 (0.33) / 145 (0.33) |
| OpenEXR 16 MP | 76 (1.07) / 66 (0.99) | — |
| JPEG XL 16 MP | 117 (0.38) / 119 (0.35) | — |

[Run 4](u4_images/run4-thumbfull.txt) shows why the earlier 41 MiB / 0.03 s
JPEG 2000 preview was invalid. On 8.15.1, `--size '4096x4096>'` returned
125 × 125. [Run 5](u4_images/run5-autorot.txt) measured the corrected
4000 × 4000 autorot row above. Unconditional thumbnailing enlarged that input.
The paired runs use vipsthumbnail only above 4096 px for previews.

### Probe, orientation and installation

- The 541-byte synthetic 16 × 16 HEVC probe produced 84.851562 with `vips avg`.
  With `LIBHEIF_PLUGIN_PATH=/nonexistent`, tile errors produced 0.000000
  **and exit 0**, even with `fail-on=error` or `fail-on=warning`. The user
  approved checking for a mean near 85 and treating zero as a missing decoder.
  Unexpected values should remain retryable.
- The probe, fixture, iPhone and 16 MP samples all had major brand `heic`,
  compatible `mif1` and `heic`, loader `heifload` and compression `hevc`.
  The [orientation check](u4_images/orientation.py) against macOS sips gave
  3024 × 4032 for both images and mean absolute RGB differences of 0.18,
  0.15 and 0.20 on an eighth-scale comparison. The private photo is excluded.
- Four synthetic 64 × 48 fixtures range from 241 to 731 bytes. vipsheader
  reported heifload, openexrload (four bands) and jxlload for both the raw
  codestream and the container made with cjxl 0.7.0.
- Loader priority matters. OpenSlide (100) precedes TIFF (50), and ImageMagick
  (−100) is a fallback. Blocking untrusted loaders excludes OpenSlide and
  ImageMagick while retaining tiffload and heifload. Other candidate formats
  require loaders that libvips also marks untrusted.
- [Fresh Ubuntu 24.04 measurement](u4_images/fresh_size.sh) for
  `sudo apt-get install --no-install-recommends libvips-tools libheif-plugin-libde265`
  gave 15,467,810 archive bytes and 76,222,464 additional used filesystem bytes
  including package-manager effects. The earlier 11.4 MB download was on a VM
  with Tesseract already installed. The disposable VM was deleted. The separate
  test encoder installation on ubuntu-dev downloaded 323 kB and used 1,315 kB.
- Tier 1 passed for Claude Code 2.1.348 and Codex 0.177.4. Codex warned that
  no listed model supports minimal effort. No Tier 2 calls.


### U4 service gate and resources (2026-12-16, Task 9)

ubuntu-dev (Ubuntu 24.04.5 arm64, 4 vCPUs, 8 GiB), libvips-tools 8.15.1-1.1build4,
libheif-plugin-libde265 1.17.6-1ubuntu4.11.

- **Format gate** (real service in bwrap, both variants; dimensions, corners, alpha, MIME):
  HEIC/HEIF/HIF, JPEG XL (codestream and container), TIFF (EXIF orientation, alpha, first
  page of a multipage file), JP2/JPF/JPX, J2K, OpenEXR, PBM P1/P4 all passed; no suffix was
  removed. HEIC also passed with `unsandboxed_images`, and with no HEVC plugin it showed the
  install sentence.
- **Size checks before pixel decoding** ([script](u4_images/predecode.sh),
  [output](u4_images/predecode.txt), median of 3): `vipsheader -a` read 15 KB of a 1.2 MB
  JPEG XL, 13 KB of a 3.9 MB boxed JPEG XL and 33 KB of a 57 MB OpenEXR (16 MP each), at
  0.01 s CPU and the 32–33 MiB process baseline; `vips avg` read each whole file
  (0.48–0.86 s, 52–110 MiB). The service refuses an over-limit JPEG XL or EXR after the
  header step only, with nothing encoded. Both formats stay.
- **196 MP HEIC bug, fixed.** Full size (`vips autorot`) needs random access; libvips decoded
  the image to a temp file in scratch (550 MiB peak), which the 512 MiB per-file limit killed
  ("converter exited with 1"). `VIPS_DISC_THRESHOLD` set to the step's memory cap keeps the
  decode in memory: +21 MiB RSS, no disk write. libvips 8.15.1 ignored the plain byte count
  4294967296 but honoured `4096m`, so the value is given in MiB. Peak RSS of that conversion
  is about 1.16 GB with every option measured (sequential access, in-memory, `vipsthumbnail`
  at full size): libheif decodes the whole image (196 MP × 3 B ≈ 588 MB) before libvips
  sees it. It is the worst case under the 200 MP limit; the iPhone photo needs about 108 MB.
- **TIFF rotation streams**: `vips autorot` on 8000 × 6000 and 12000 × 9000 TIFFs with
  orientation 6 peaked at 49–59 MiB (also as one deflate strip), so the memory-cap test uses
  a 16 MiB cap.
- **Integrated, remeasured 2026-12-17** (Codex review B3; [script](u4_images/integrated.py),
  [output](u4_images/integrated.txt)). The first run (2026-12-16) undercounted: its sampler
  was an asyncio task, so it stopped while the event loop was blocked in
  `document.communicate()` (after ~34 s of image work, while the PDF took 141 s) and during
  synchronous output assembly. Its "server 61 MiB" was a miss (script max RSS ~178 MiB), its
  document peak came from the document script (2,319 MiB) and exceeded its own "total"
  (2,256 MiB), and its 66 MB cache figure was read after the JPEGs were deleted. The new
  script samples from a thread every 50 ms through the document's exit, repeats the 12 image
  conversions (huge.heic 196 MP, photo48.heic, photo48.tiff, photo16.exr, photo16.jp2, the
  iPhone photo, both variants; 207,477,583 B of output per pass) until the document is done,
  reads cache and scratch before any cleanup, and checks the document's exit and the
  cancellation. Same-sample peaks: **total 3,368 MiB** (server 172, image steps 1,185,
  document up to 2,409 MiB at its own peak), 71 threads (server 9, image steps 18, document
  48); cache 198 MiB, image scratch 156 MiB, document scratch 5 MiB. A cancelled full-size
  huge.heic left no image process and an empty scratch. Memory stays inside the budget
  (images: the 196 MP HEIC is the documented ~1.16 GB worst case).
- **Sustained image load delays document conversion (2026-12-17, open).** With ten back-to-back
  passes of those 12 conversions (6 minutes, image steps 561 CPU s), the 20-page scanned PDF
  timed out at 361 s in Docling and fell back to pypdf ("no text found"); alone it converted
  in 139.6 s just before (128.3 s on 2026-12-16), and next to one pass of images in 140.9 s.
  The machine was 3.52 of 4 cores busy; the document used 662 CPU s without finishing. Image
  steps at `nice 10` ([output](u4_images/integrated-nice10.txt), experiment only) did not help:
  361 s timeout, document 719 CPU s. Not measured, likely: Docling's OpenMP threads
  (`OMP_NUM_THREADS=4` on 4 vCPUs) lose most of their work to contention, beyond the share
  the image steps take. One pass of real viewing does not show it; a long browse of very large
  images during a scanned-PDF conversion does. The job count stays at one (U4-D7).
  **Decided (user, 2026-12-17): image conversions wait while a document converts, on the
  page.** On Linux, while the server's conversion slot is held (a document conversion or a
  converter models action), an encode is answered at once with 503 "Waiting for a document
  conversion to finish."; the page shows that under the image and loads it again when the
  conversion queue changes. No request is held open (a first version that waited inside the
  request was rejected in review: it held browser connections, stalling the UI, and delayed
  shutdown). Header reads, the probe, cached variants and browser formats are not affected.
  Remeasured ([output](u4_images/integrated-wait.txt); "busy" = the document child runs, the
  script asks again each second): the document converted as expected in 126.0 s (Docling
  236 CPU s, against 662 CPU s unfinished under contention), the first image waited
  (preview 133.5 s), all 12 converted after it, same-sample total 2,414 MiB, RESULT PASS.
  Browser check on the VM (Chromium, slot held by the verify harness): both Markdown images
  showed the sentence, other requests answered in 0.01–0.03 s, and both loaded by themselves
  about 1 s after the slot was freed.
- **Launch failure vs the command's exit (Codex review B2, bwrap 0.9.0, 2026-12-17).** With
  `--json-status-fd`, bwrap writes `{ "child-pid": … }` at once and `{ "exit-code": N }` only
  after its setup succeeded and the command started: a missing bind source or a missing
  command gives exit status 1 and no `exit-code`; `false` gives `exit-code` 1; a command
  killed by SIGKILL gives 137; `vips avg` on the probe without the HEVC plugin prints
  0.000000 with `exit-code` 0. The status fd is not open inside the sandbox.
- **Image steps mount no Python install (Codex review B1, 2026-12-17).** A file under a custom
  Python prefix (`<prefix>/bin/python3` as the server's interpreter) is not visible to an image
  step (`cat` swapped in for the vips command: exit 1), while the staged snapshot is; every
  real-format test passed with only `/usr`, the snapshot and scratch mounted.

## MCP step 2 live check (2026-12-18, macOS arm64, Task 15)

Real CLIs through the real app, scratch home, both providers on Delibra tools; downloads fetched from a
private mock server on loopback through the test-only resolver (automatic approval).

| Turn | CLI | Result |
|---|---|---|
| Chat | codex-cli 0.179.0, gpt-6-luna | `request_download` → D1, `request_conversion` → C1; no warning; channel kept `mcp`; D1 fetched and converted, C1 converted |
| Chat | claude 2.1.352, haiku (no `--safe-mode`) | init check passed; `request_download` → D2, `request_conversion` → C2 (request id chosen by the model); no warning, no refusal; D2 fetched and converted, C2 reused C1's output (unchanged file) |
| Auto discussion | both, 1 cycle | converged, no warnings, **no tool calls**: both agents treated the topic's "request X" as untrusted staged material and declined (research-prompt design, not a tool fault) |

User's own Auto run (2026-12-18, real project, Claude Code 2.1.352 `opus` on Delibra tools, Manual approval): the
Claude discussion turn called `request_download` (its own request id), no warning, no refusal; the download was
approved, fetched (arxiv, 2.2 MB) and converted automatically. A second run with codex-cli 0.179.0
`gpt-6.2-sol`: the Codex turn requested a download (`request_download`) and a conversion (`request_conversion`, its own
request id), both completed, no warning; Claude's turn did the same. Chat and Auto pass for both providers.

No `/mcp/` access-log lines, no log warnings or errors. Negative control: the production address policy
with the same resolver refuses the fetch ("the host resolves to a non-public address"). Copied Codex
login deleted after the run.

## MCP step 4 live check (2026-12-25, macOS arm64, plan step 5.3)

Real CLIs through the real app, scratch home and Git project, code execution on, downloads and conversion off, both
providers on Delibra tools. The agents' role instructions asked for one file, one access request and one commit per turn.

| Turn | CLI | Result |
|---|---|---|
| Chat | codex-cli 0.180.0, gpt-6-luna | `request_access` → R1; `request_commit` held for 70 s by a test lock: committed, answered after 70.4 s |
| Chat | Claude Code 2.1.354, haiku | `request_access` → R2; `request_commit` held for 70 s: committed, answered after 70.4 s. False warning "unknown event type" (below) |
| Auto, 1 cycle | both | converged, no warnings; each agent one request (R3, R4) and one commit in under 0.5 s |

Both CLIs waited longer than 60 s; the configured 180 s was not reached and is not measured. Each commit held exactly the
listed file, with the `Delibra-Agent` trailer (and `Delibra-Auto-Run` in Auto). No `/mcp/` access-log line, no log warning.
Codex also called `mark_notes_read` with no notes in both turns; it was refused, without harm. Copied Codex login deleted.

**Claude's heartbeat.** After 30 s of a tool call, Claude Code 2.1.354 prints `{"type": "tool_progress", "heartbeat": true,
"elapsed_time_seconds": 30, ...}`. Confirmed without a model: the CLI against a local mock Messages API with one 45 s Bash
call. Delibra's parser now ignores it.
