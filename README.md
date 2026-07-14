# GPT-5.6 Codex Optimization Skill

Portable Codex lifecycle-hook optimization for GPT-5.6-class agent tasks. It packages the hard runtime guard and the diagnosis rules that prevent repeated orchestration from being mistaken for model latency.

## What it provides

- Blocks identical read-only calls when no mutation or external-state change occurred.
- Bounds unchanged `wait`/`write_stdin` polling and non-poll tool calls per turn.
- Spills oversized tool responses to disk instead of reloading them into context.
- Writes a compact state packet before compaction and restores its path on resume.
- Separates hook-loop latency from transport, proxy, authentication, and provider latency.
- Installs by non-destructive merge, preserving unrelated user hooks and writing backups.

It does not change model weights, lower reasoning effort, submit paid work, alter system proxy settings, or publish external content on its own.

## GitHub

Repository: <https://github.com/30626432-ctrl/gpt56-codex-optimization-skill>

```bash
git clone https://github.com/30626432-ctrl/gpt56-codex-optimization-skill.git
cd gpt56-codex-optimization-skill
```

## Install

Copy this repository to a local skill directory, then run:

```bash
python3 scripts/install.py --apply --enable-hooks
python3 -m unittest discover -s tests -v
```

Restart or reload Codex and approve/trust the new local hook commands through Codex's supported hook trust flow.

## Files

- `SKILL.md`: agent-facing workflow and trigger description.
- `REFERENCE.md`: thresholds, hook protocol, portability, and evidence contract.
- `scripts/efficiency_guard.py`: stdlib-only lifecycle guard.
- `scripts/install.py`: dry-run-by-default portable installer.
- `tests/`: wire-protocol and non-destructive installer tests.

## Scope

The guard is intentionally generic and works for Codex tasks beyond GPT-5.6. The GPT-5.6 label describes the target orchestration profile, not a model-internal modification.
