---
name: codex-global-hook-optimizer
description: Optimize GPT-5.6/Codex orchestration with a portable lifecycle-hook guard that blocks unchanged duplicate read-only calls, bounded unchanged polling, runaway per-turn tool calls, and oversized outputs while writing compact state packets. Use when Codex is slow, loops, repeats commands, polls unchanged processes, loses context after compaction, or the user asks to install or improve global hooks; separate hook-loop latency from network/proxy or provider latency.
---

# GPT-5.6 Codex Global Hook Optimizer

Use this skill as the single owner for GPT-5.6/Codex efficiency-hook installation and diagnosis. It reduces repeated orchestration; it does **not** change model weights or lower the model/reasoning effort.

## Install

Share the whole skill directory. On the target machine, run from that directory:

```bash
python3 scripts/install.py --apply --enable-hooks
```

The installer backs up changed files, merges only its own entries into `${CODEX_HOME:-$HOME/.codex}/hooks.json`, and preserves unrelated hooks. Restart or reload Codex, then approve/trust the new local hook commands in Codex's hook trust UI.

## Verify

```bash
python3 -m unittest discover -s tests -v
python3 "${CODEX_HOME:-$HOME/.codex}/hooks/efficiency_guard.py" status
```

For a real acceptance check, prove all three layers: hook feature/config loaded, a guard event exists, and a repeated read-only call is blocked before execution. Do not report completion from syntax or fixture tests alone.

## Diagnose before changing anything

1. **No tool call yet + reconnect/timeout events**: investigate Codex transport, system proxy, auth, or provider first. Do not blame the hook.
2. **Tools are running but the same read/poll repeats**: use the guard and state packet; do not rerun unchanged commands.
3. **Hook deny/spill event**: treat it as an expected control signal; inspect the named state/spill file with `rg`, `head`, or `tail`.

Use `codex-toolchain-audit.py` when available. `respect_system_proxy = true` is an optional transport setting, not part of this hook installer; enable it only after verifying the intended proxy works.

## Rules

- Keep one global hook owner; do not stack another duplicate loop guard.
- Preserve the current model and reasoning effort; optimize orchestration and context reuse.
- Use `# codex-efficiency-override: <reason>` only for one justified repeat after external state changed.
- Never let this skill submit paid work, publish externally, alter system proxy settings, or delete user data.

See [REFERENCE.md](REFERENCE.md) for hook semantics, thresholds, portability, and the evidence contract.
