#!/usr/bin/env python3
"""Codex lifecycle hook that blocks proven execution loops.

The hook is intentionally deterministic and stdlib-only. It does not judge task
quality or lower model reasoning. It only enforces four mechanical limits:

1. no identical read-only tool call without an intervening mutation;
2. no endless unchanged polling;
3. a finite supported-tool budget per turn;
4. no huge tool response copied wholesale back into model context.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Iterator, Optional, Tuple


VERSION = 1
CODEX_HOME = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))).expanduser()
DEFAULT_HOME = CODEX_HOME / "runtime/efficiency-guard"
OVERRIDE_MARKER = "codex-efficiency-override:"
MAX_SESSIONS = 40
MAX_TURNS = 12
MAX_CACHE_ENTRIES = 240
MAX_RECENT = 60


def env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


def now() -> float:
    raw = os.environ.get("CODEX_EFFICIENCY_GUARD_NOW")
    if raw is not None:
        try:
            return float(raw)
        except ValueError:
            pass
    return time.time()


def runtime_home() -> Path:
    return Path(os.environ.get("CODEX_EFFICIENCY_GUARD_HOME", DEFAULT_HOME)).expanduser()


def json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8", errors="replace"
    )


def digest(value: Any) -> str:
    return hashlib.sha256(json_bytes(value)).hexdigest()


def safe_id(value: Any) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", str(value or "unknown"))
    return cleaned[:120] or "unknown"


def blank_state() -> Dict[str, Any]:
    return {"version": VERSION, "sessions": {}}


def load_state(path: Path) -> Dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(value, dict) and value.get("version") == VERSION:
            value.setdefault("sessions", {})
            return value
    except (OSError, ValueError, TypeError):
        pass
    return blank_state()


def prune_mapping(mapping: Dict[str, Any], limit: int) -> None:
    if len(mapping) <= limit:
        return
    ordered = sorted(mapping, key=lambda key: mapping[key].get("updated_at", 0))
    for key in ordered[: len(mapping) - limit]:
        mapping.pop(key, None)


def prune_state(state: Dict[str, Any]) -> None:
    sessions = state.setdefault("sessions", {})
    for session in sessions.values():
        turns = session.setdefault("turns", {})
        prune_mapping(turns, MAX_TURNS)
        for turn in turns.values():
            prune_mapping(turn.setdefault("cache", {}), MAX_CACHE_ENTRIES)
            pending = turn.setdefault("pending", {})
            stale = [key for key, item in pending.items() if now() - item.get("updated_at", 0) > 3600]
            for key in stale:
                pending.pop(key, None)
            turn["recent"] = turn.setdefault("recent", [])[-MAX_RECENT:]
    prune_mapping(sessions, MAX_SESSIONS)


def save_state(path: Path, state: Dict[str, Any]) -> None:
    prune_state(state)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix="state.", suffix=".json", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            handle.write("\n")
        os.replace(tmp_name, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp_name)


@contextlib.contextmanager
def locked_state() -> Iterator[Tuple[Dict[str, Any], Path]]:
    home = runtime_home()
    home.mkdir(parents=True, exist_ok=True)
    os.chmod(home, 0o700)
    lock_path = home / "state.lock"
    state_path = home / "state.json"
    with lock_path.open("a+", encoding="utf-8") as lock:
        os.chmod(lock_path, 0o600)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        state = load_state(state_path)
        try:
            yield state, home
        finally:
            save_state(state_path, state)
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def append_event(home: Path, event: Dict[str, Any]) -> None:
    path = home / "events.jsonl"
    if path.exists() and path.stat().st_size > 2_000_000:
        rotated = home / "events.previous.jsonl"
        with contextlib.suppress(OSError):
            os.replace(path, rotated)
    with path.open("a", encoding="utf-8") as handle:
        os.chmod(path, 0o600)
        handle.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")


def session_and_turn(state: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    stamp = now()
    session_id = str(payload.get("session_id") or "unknown-session")
    turn_id = str(payload.get("turn_id") or "session-scope")
    session = state.setdefault("sessions", {}).setdefault(
        session_id,
        {
            "cwd": payload.get("cwd") or "",
            "updated_at": stamp,
            "total_calls": 0,
            "blocked_duplicates": 0,
            "blocked_polls": 0,
            "blocked_budget": 0,
            "oversized_outputs": 0,
            "compactions": 0,
            "turns": {},
        },
    )
    session["cwd"] = payload.get("cwd") or session.get("cwd", "")
    session["updated_at"] = stamp
    turn = session.setdefault("turns", {}).setdefault(
        turn_id,
        {
            "updated_at": stamp,
            "calls": 0,
            "mutation_epoch": 0,
            "cache": {},
            "pending": {},
            "polls": {},
            "recent": [],
        },
    )
    turn["updated_at"] = stamp
    return session, turn


def normalize_input(tool_name: str, tool_input: Any) -> Any:
    if not isinstance(tool_input, dict):
        return tool_input
    normalized = dict(tool_input)
    if tool_name.lower() in {"bash", "shell", "shell_command", "exec_command"}:
        command = normalized.get("command")
        if isinstance(command, str):
            normalized["command"] = "\n".join(line.rstrip() for line in command.strip().splitlines())
    return normalized


def command_has_override(tool_input: Any) -> bool:
    return isinstance(tool_input, dict) and OVERRIDE_MARKER in str(tool_input.get("command", ""))


MUTATING_COMMAND = re.compile(
    r"(?:^|[;&|\n]\s*)"
    r"(?:rm|mv|cp|mkdir|rmdir|touch|chmod|chown|ln|install|kill|pkill|launchctl|"
    r"tee|truncate|dd|patch|apply_patch|npm\s+(?:install|uninstall|update)|"
    r"pnpm\s+(?:install|add|remove|update)|yarn\s+(?:install|add|remove|upgrade)|"
    r"pip(?:3)?\s+(?:install|uninstall)|brew\s+(?:install|uninstall|upgrade)|"
    r"git\s+(?:add|commit|checkout|switch|reset|restore|clean|merge|rebase|pull|push|stash)|"
    r"sed\s+-i|perl\s+-pi|docker\s+(?:run|rm|stop|start|compose\s+up))\b",
    re.IGNORECASE,
)
REDIRECTION = re.compile(r"(^|[^<])(?:>>?|\d>>?)\s*[^&]", re.MULTILINE)
READ_ONLY_COMMAND = re.compile(
    r"^(?:"
    r"ls\b|find\b|rg\b|grep\b|cat\b|head\b|tail\b|wc\b|stat\b|file\b|pwd\b|"
    r"which\b|whereis\b|command\s+-v\b|type\b|jq\b|sed\s+-n\b|awk\b|"
    r"ps\b|pgrep\b|lsof\b|du\b|df\b|env\b|printenv\b|"
    r"git\s+(?:status|diff|log|show|branch|rev-parse|ls-files|remote)\b|"
    r"(?:python(?:3)?\s+-m\s+)?pytest\b|node\s+--test\b|npm\s+(?:test|run\s+test)\b|"
    r"pnpm\s+(?:test|run\s+test)\b|yarn\s+test\b|cargo\s+(?:test|check)\b|go\s+test\b|"
    r"ruff\b|mypy\b|tsc\b|eslint\b|shellcheck\b"
    r")",
    re.IGNORECASE,
)


def shell_is_read_only(command: str) -> bool:
    stripped = command.strip()
    if not stripped or REDIRECTION.search(stripped) or MUTATING_COMMAND.search(stripped):
        return False
    parts = [part.strip() for part in re.split(r"(?:&&|\|\||;|\n)", stripped) if part.strip()]
    parts = [part for part in parts if not re.match(r"^(?:set\s+-[a-z]+|printf\s+['\"]?===)", part)]
    return bool(parts) and all(READ_ONLY_COMMAND.match(part) for part in parts)


def is_poll(tool_name: str, tool_input: Any) -> bool:
    lowered = tool_name.lower()
    if "write_stdin" in lowered or lowered.endswith(".wait") or lowered == "wait":
        return True
    return isinstance(tool_input, dict) and (
        ("cell_id" in tool_input and "yield_time_ms" in tool_input)
        or ("session_id" in tool_input and "chars" in tool_input and "yield_time_ms" in tool_input)
    )


def poll_target(tool_name: str, tool_input: Any) -> str:
    if isinstance(tool_input, dict):
        for key in ("session_id", "cell_id", "process_id", "task_id"):
            if key in tool_input:
                return f"{tool_name}:{key}={tool_input[key]}"
    return f"{tool_name}:{digest(tool_input)[:16]}"


def is_read_only(tool_name: str, tool_input: Any) -> bool:
    lowered = tool_name.lower()
    if is_poll(tool_name, tool_input):
        return True
    if lowered in {"bash", "shell", "shell_command", "exec_command"}:
        command = tool_input.get("command", "") if isinstance(tool_input, dict) else ""
        return shell_is_read_only(str(command))
    if "apply_patch" in lowered or lowered in {"edit", "write"}:
        return False
    read_words = ("read", "get", "list", "search", "find", "view", "open", "status", "screenshot")
    mutate_words = ("create", "update", "delete", "remove", "send", "write", "edit", "set", "install", "imagegen")
    if any(word in lowered for word in mutate_words):
        return False
    return any(word in lowered for word in read_words)


def tool_key(tool_name: str, tool_input: Any) -> str:
    return digest({"tool_name": tool_name, "tool_input": normalize_input(tool_name, tool_input)})


def deny(reason: str) -> Dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def response_fingerprint(response: Any) -> str:
    if isinstance(response, dict):
        if "output" in response:
            stable = {
                "output": response.get("output"),
                "exit_code": response.get("exit_code"),
                "running": response.get("session_id") is not None or response.get("cell_id") is not None,
            }
            return digest(stable)
        stable = {
            key: value
            for key, value in response.items()
            if key not in {"wall_time_seconds", "duration_ms", "elapsed_ms", "chunk_id", "original_token_count"}
        }
        return digest(stable)
    return digest(response)


def input_summary(tool_name: str, tool_input: Any) -> str:
    if isinstance(tool_input, dict) and isinstance(tool_input.get("command"), str):
        text = tool_input["command"]
    else:
        text = json.dumps(tool_input, ensure_ascii=False, sort_keys=True)
    text = re.sub(r"\s+", " ", text).strip()
    return f"{tool_name}: {text[:300]}"


def handle_pre(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    tool_name = str(payload.get("tool_name") or "unknown")
    tool_input = payload.get("tool_input")
    tool_use_id = str(payload.get("tool_use_id") or digest(payload)[:20])
    stamp = now()
    with locked_state() as (state, home):
        session, turn = session_and_turn(state, payload)
        polling = is_poll(tool_name, tool_input)
        override = command_has_override(tool_input)

        if polling:
            target = poll_target(tool_name, tool_input)
            streak = turn.setdefault("polls", {}).get(target, {}).get("streak", 0)
            maximum = env_int("CODEX_EFFICIENCY_GUARD_MAX_UNCHANGED_POLLS", 6)
            if streak >= maximum and not override:
                session["blocked_polls"] = session.get("blocked_polls", 0) + 1
                reason = (
                    f"效率硬门：目标 {target} 已连续 {streak} 次没有新输出，停止盲目轮询。"
                    "先检查进程状态/日志，或等待状态确实变化后再继续。"
                )
                append_event(home, {"ts": stamp, "event": "block_poll", "session": payload.get("session_id"), "reason": reason})
                return deny(reason)
        else:
            limit = env_int("CODEX_EFFICIENCY_GUARD_TOOL_LIMIT", 120)
            if turn.get("calls", 0) >= limit and not override:
                session["blocked_budget"] = session.get("blocked_budget", 0) + 1
                reason = (
                    f"效率硬门：本轮已达到 {limit} 次支持工具调用硬上限。"
                    "停止继续扩展；立即汇总结果与剩余项，独立目标放到新任务。"
                )
                append_event(home, {"ts": stamp, "event": "block_budget", "session": payload.get("session_id"), "reason": reason})
                return deny(reason)

        read_only = is_read_only(tool_name, tool_input)
        key = tool_key(tool_name, tool_input)
        cached = turn.setdefault("cache", {}).get(key)
        window = env_int("CODEX_EFFICIENCY_GUARD_DUP_WINDOW_SEC", 1800)
        if (
            read_only
            and not polling
            and not override
            and cached
            and cached.get("mutation_epoch") == turn.get("mutation_epoch", 0)
            and stamp - cached.get("updated_at", 0) <= window
        ):
            session["blocked_duplicates"] = session.get("blocked_duplicates", 0) + 1
            reason = (
                "效率硬门：检测到工作状态未变化时的重复只读调用："
                f"{input_summary(tool_name, tool_input)}。复用上次结果；若外部状态确已变化，"
                f"在 Bash 命令末尾添加 `# {OVERRIDE_MARKER} <原因>` 后只重试一次。"
            )
            append_event(home, {"ts": stamp, "event": "block_duplicate", "session": payload.get("session_id"), "reason": reason})
            return deny(reason)

        if not polling:
            turn["calls"] = turn.get("calls", 0) + 1
        session["total_calls"] = session.get("total_calls", 0) + 1
        turn.setdefault("pending", {})[tool_use_id] = {
            "key": key,
            "read_only": read_only,
            "polling": polling,
            "poll_target": poll_target(tool_name, tool_input) if polling else None,
            "tool_name": tool_name,
            "summary": input_summary(tool_name, tool_input),
            "updated_at": stamp,
        }
        return None


def spill_response(home: Path, payload: Dict[str, Any], raw: bytes) -> Path:
    session_id = safe_id(payload.get("session_id"))
    tool_use_id = safe_id(payload.get("tool_use_id"))
    folder = home / "spills" / session_id
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    path = folder / f"{tool_use_id}-{digest(payload.get('tool_response'))[:12]}.json"
    path.write_bytes(raw + (b"\n" if not raw.endswith(b"\n") else b""))
    os.chmod(path, 0o600)
    return path


def handle_post(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    tool_name = str(payload.get("tool_name") or "unknown")
    tool_input = payload.get("tool_input")
    tool_use_id = str(payload.get("tool_use_id") or digest(payload)[:20])
    response = payload.get("tool_response")
    stamp = now()
    raw_response = json_bytes(response)
    replacement: Optional[Dict[str, Any]] = None

    with locked_state() as (state, home):
        session, turn = session_and_turn(state, payload)
        pending = turn.setdefault("pending", {}).pop(tool_use_id, None) or {
            "key": tool_key(tool_name, tool_input),
            "read_only": is_read_only(tool_name, tool_input),
            "polling": is_poll(tool_name, tool_input),
            "poll_target": poll_target(tool_name, tool_input),
            "tool_name": tool_name,
            "summary": input_summary(tool_name, tool_input),
        }

        if pending.get("polling"):
            target = pending.get("poll_target") or poll_target(tool_name, tool_input)
            fingerprint = response_fingerprint(response)
            poll = turn.setdefault("polls", {}).setdefault(target, {})
            poll["streak"] = poll.get("streak", 0) + 1 if poll.get("response_hash") == fingerprint else 1
            poll["response_hash"] = fingerprint
            poll["updated_at"] = stamp
        elif pending.get("read_only"):
            turn.setdefault("cache", {})[pending["key"]] = {
                "mutation_epoch": turn.get("mutation_epoch", 0),
                "response_hash": response_fingerprint(response),
                "summary": pending.get("summary", ""),
                "updated_at": stamp,
            }
        else:
            turn["mutation_epoch"] = turn.get("mutation_epoch", 0) + 1

        turn.setdefault("recent", []).append(
            {
                "ts": stamp,
                "tool": tool_name,
                "summary": pending.get("summary", ""),
                "read_only": bool(pending.get("read_only")),
                "response_hash": response_fingerprint(response)[:16],
            }
        )

        threshold = env_int("CODEX_EFFICIENCY_GUARD_MAX_RESPONSE_BYTES", 65536)
        if len(raw_response) > threshold:
            path = spill_response(home, payload, raw_response)
            session["oversized_outputs"] = session.get("oversized_outputs", 0) + 1
            reason = (
                f"效率硬门：工具输出 {len(raw_response)} bytes，已落盘到 {path}。"
                "不要把全文重新读回上下文；使用 rg/head/tail 做定向读取。"
            )
            replacement = {
                "decision": "block",
                "reason": reason,
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUse",
                    "additionalContext": reason,
                },
            }
            append_event(home, {"ts": stamp, "event": "spill_output", "session": payload.get("session_id"), "path": str(path), "bytes": len(raw_response)})
    return replacement


def handle_prompt(payload: Dict[str, Any]) -> None:
    with locked_state() as (state, _home):
        session, turn = session_and_turn(state, payload)
        prompt = str(payload.get("prompt") or "")
        session["last_prompt"] = prompt[:4000]
        turn["last_prompt"] = prompt[:4000]


def write_state_packet(home: Path, payload: Dict[str, Any], session: Dict[str, Any], turn: Dict[str, Any]) -> Path:
    folder = home / "state-packets"
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    path = folder / f"{safe_id(payload.get('session_id'))}.md"
    recent = turn.get("recent", [])[-20:]
    lines = [
        "# Codex Efficiency State Packet",
        "",
        f"- session: `{payload.get('session_id')}`",
        f"- turn: `{payload.get('turn_id')}`",
        f"- cwd: `{payload.get('cwd') or session.get('cwd', '')}`",
        f"- generated_at_unix: `{int(now())}`",
        f"- tool_calls_this_turn: `{turn.get('calls', 0)}`",
        f"- mutation_epoch: `{turn.get('mutation_epoch', 0)}`",
        f"- blocked_duplicates: `{session.get('blocked_duplicates', 0)}`",
        f"- blocked_polls: `{session.get('blocked_polls', 0)}`",
        "",
        "## Current objective",
        "",
        str(turn.get("last_prompt") or session.get("last_prompt") or "(not captured)"),
        "",
        "## Recent completed tool calls",
        "",
    ]
    if recent:
        lines.extend(f"- `{item.get('summary', '')}`" for item in recent)
    else:
        lines.append("- (none captured)")
    lines.extend(
        [
            "",
            "## Resume rule",
            "",
            "Use this packet and the current git diff/status. Do not rescan the full transcript or rerun unchanged evidence.",
            "",
        ]
    )
    path.write_text("\n".join(lines), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def handle_compact(payload: Dict[str, Any]) -> None:
    with locked_state() as (state, home):
        session, turn = session_and_turn(state, payload)
        session["compactions"] = session.get("compactions", 0) + 1
        session["state_packet"] = str(write_state_packet(home, payload, session, turn))
        append_event(home, {"ts": now(), "event": "state_packet", "session": payload.get("session_id"), "path": session["state_packet"]})


def handle_session(payload: Dict[str, Any]) -> Dict[str, Any]:
    with locked_state() as (state, home):
        session, _turn = session_and_turn(state, payload)
        packet = session.get("state_packet")
        if not packet:
            candidate = home / "state-packets" / f"{safe_id(payload.get('session_id'))}.md"
            packet = str(candidate) if candidate.exists() else None
        context = (
            "效率硬门已启用：复用无变化结果；禁止盲目轮询；单轮支持工具调用上限 "
            f"{env_int('CODEX_EFFICIENCY_GUARD_TOOL_LIMIT', 120)}；超大输出自动落盘。"
        )
        if packet:
            context += f" 压缩后只读状态包 {packet} 与当前 diff/status，不重扫整段会话。"
        return {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": context,
            }
        }


def print_status() -> None:
    with locked_state() as (state, home):
        totals = {
            "sessions": len(state.get("sessions", {})),
            "calls": 0,
            "blocked_duplicates": 0,
            "blocked_polls": 0,
            "blocked_budget": 0,
            "oversized_outputs": 0,
        }
        for session in state.get("sessions", {}).values():
            totals["calls"] += session.get("total_calls", 0)
            for key in ("blocked_duplicates", "blocked_polls", "blocked_budget", "oversized_outputs"):
                totals[key] += session.get(key, 0)
        print(json.dumps({"ok": True, "home": str(home), "totals": totals}, ensure_ascii=False, indent=2))


def read_payload() -> Dict[str, Any]:
    raw = sys.stdin.read()
    if not raw.strip():
        return {}
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("hook input must be a JSON object")
    return value


def main(argv: list[str]) -> int:
    os.umask(0o077)
    if len(argv) != 2 or argv[1] not in {"pre", "post", "prompt", "compact", "session", "status", "reset"}:
        print("usage: efficiency_guard.py pre|post|prompt|compact|session|status|reset", file=sys.stderr)
        return 64
    mode = argv[1]
    if mode == "status":
        print_status()
        return 0
    if mode == "reset":
        home = runtime_home()
        with contextlib.suppress(FileNotFoundError):
            (home / "state.json").unlink()
        print(json.dumps({"ok": True, "reset": str(home / "state.json")}))
        return 0

    try:
        payload = read_payload()
        output: Optional[Dict[str, Any]] = None
        if mode == "pre":
            output = handle_pre(payload)
        elif mode == "post":
            output = handle_post(payload)
        elif mode == "prompt":
            handle_prompt(payload)
        elif mode == "compact":
            handle_compact(payload)
        elif mode == "session":
            output = handle_session(payload)
        if output is not None:
            print(json.dumps(output, ensure_ascii=False, separators=(",", ":")))
        return 0
    except Exception as exc:  # Fail open: a guard bug must not brick Codex.
        print(f"efficiency guard failed open: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
