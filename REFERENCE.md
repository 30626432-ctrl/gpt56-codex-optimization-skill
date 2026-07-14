# Reference

## Managed lifecycle events

The installer adds one command hook for each event and preserves unrelated entries:

| Event | Purpose |
|---|---|
| `SessionStart` | Re-inject the efficiency rule and the latest compact state-packet path. |
| `UserPromptSubmit` | Capture the current objective for recovery. |
| `PreToolUse` | Block proven duplicate read-only calls, unchanged polling, and the per-turn budget overflow. |
| `PostToolUse` | Update fingerprints, detect changed poll output, and spill oversized responses. |
| `PreCompact` | Write a short deterministic state packet before context compaction. |

The guard is stdlib-only, uses a locked `0600` state file, rotates event logs above 2 MiB, and fails open if its own code errors. Fail-open behavior prevents a guard bug from bricking Codex; it also means the guard is not a security boundary.

## Defaults and overrides

- Duplicate read-only window: `1800` seconds.
- Unchanged poll limit: `6` results for one target.
- Non-poll tool-call limit: `120` calls per turn.
- Oversized response threshold: `65536` UTF-8 JSON bytes.
- State directory: `${CODEX_EFFICIENCY_GUARD_HOME:-${CODEX_HOME:-$HOME/.codex}/runtime/efficiency-guard}`.

For deterministic tests or a deliberately different local policy, use:

```text
CODEX_EFFICIENCY_GUARD_HOME
CODEX_EFFICIENCY_GUARD_NOW
CODEX_EFFICIENCY_GUARD_TOOL_LIMIT
CODEX_EFFICIENCY_GUARD_MAX_UNCHANGED_POLLS
CODEX_EFFICIENCY_GUARD_MAX_RESPONSE_BYTES
CODEX_EFFICIENCY_GUARD_DUP_WINDOW_SEC
```

The override marker is `codex-efficiency-override:`. It bypasses only the current pre-call deny decision; it does not disable state accounting or the post-call spill logic.

## Portable installation contract

`scripts/install.py` is dry-run by default. `--apply`:

1. copies the bundled guard to `${CODEX_HOME:-$HOME/.codex}/hooks/efficiency_guard.py` with mode `0700`;
2. creates or merges `hooks.json` without replacing unrelated hook entries;
3. writes timestamped backups before changing an existing guard, hook file, or config;
4. sets `[features] hooks = true` only when explicitly passed `--enable-hooks`.

The hook command contains the target machine's Python executable and absolute path because Codex executes the JSON command outside the skill directory. Copy the complete skill directory to another user; never copy this user's runtime state, config, session files, or reports.

This package targets macOS/Linux Codex installations with Python 3 and `fcntl`. Windows users need a lock implementation adapted to their platform before installation.

## Trust and reload

The file existing on disk does not prove the runtime will execute it. After installation:

1. confirm `features.hooks` is enabled;
2. restart or reload Codex so it rereads `hooks.json`;
3. approve/trust each new hook in Codex's hook trust UI;
4. run the wire tests and one bounded live probe;
5. inspect the guard's `events.jsonl` for `block_duplicate`, `block_poll`, `block_budget`, or `spill_output`.

Do not edit Codex's trusted-hash state by hand. Re-trust through the supported UI or runtime flow.

## Latency classification

| Observation | Likely layer | Next action |
|---|---|---|
| No tool call and repeated WebSocket/HTTPS reconnects | Transport/provider/auth | Capture current audit/network evidence; do not rerun the same model probe. |
| Tool calls execute repeatedly with unchanged inputs | Orchestration | Reuse cached output; let `PreToolUse` block the duplicate. |
| `write_stdin`/`wait` returns identical output repeatedly | Polling | Inspect process and state; stop after the bounded streak. |
| Output is replaced by a spill path | Context/data handling | Read only the relevant range from the spill file. |
| Guard entry exists but no event appears | Activation/trust | Reload Codex and inspect hook trust/config, not the guard algorithm first. |

`respect_system_proxy` belongs to the transport layer. The installer deliberately does not toggle it. A working local proxy and an intended system-proxy policy must be verified before changing that setting.

## Evidence contract

Use these three current-run checks before saying the optimization is complete:

- **controlPlane**: `features.hooks=true`, hook config loaded/trusted, tests exit `0`;
- **dataPlane**: guard `events.jsonl` or state/spill packet exists and contains the expected event;
- **businessOutcome**: a repeated call is prevented before execution, or the measured first-tool latency failure is reproduced and materially reduced.

If the third layer is absent, report `PASS_CONTROL_PLANE_ONLY`, not `PASS_REAL_OUTCOME`.
