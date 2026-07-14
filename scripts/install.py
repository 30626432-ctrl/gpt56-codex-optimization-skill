#!/usr/bin/env python3
"""Install the portable efficiency guard into a user's Codex home.

The installer merges only entries owned by this package and preserves unrelated
hooks. It is dry-run by default; use --apply to write files.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List


PACKAGE_ROOT = Path(__file__).resolve().parents[1]
SOURCE_GUARD = PACKAGE_ROOT / "scripts" / "efficiency_guard.py"
EVENTS = {
    "SessionStart": "session",
    "UserPromptSubmit": "prompt",
    "PreToolUse": "pre",
    "PostToolUse": "post",
    "PreCompact": "compact",
}
MATCHERS = {
    "SessionStart": "startup|resume|clear|compact",
    "PreToolUse": "*",
    "PostToolUse": "*",
    "PreCompact": "manual|auto",
}


def default_codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))).expanduser()


def command_for(target: Path, mode: str, python_executable: str) -> str:
    return f"{shlex.quote(python_executable)} {shlex.quote(str(target))} {mode}"


def desired_entry(event: str, target: Path, python_executable: str) -> Dict[str, Any]:
    mode = EVENTS[event]
    hook: Dict[str, Any] = {
        "type": "command",
        "command": command_for(target, mode, python_executable),
        "timeout": 5,
    }
    if event == "SessionStart":
        hook["statusMessage"] = "Loading efficiency guard"
    elif event == "PreToolUse":
        hook["statusMessage"] = "Checking execution loop"
    elif event == "PreCompact":
        hook["statusMessage"] = "Writing compact state packet"

    entry: Dict[str, Any] = {"hooks": [hook]}
    if event in MATCHERS:
        entry["matcher"] = MATCHERS[event]
    return entry


def iter_commands(entry: Any) -> Iterable[str]:
    if not isinstance(entry, dict):
        return ()
    hooks = entry.get("hooks", [])
    if not isinstance(hooks, list):
        return ()
    return tuple(
        hook.get("command")
        for hook in hooks
        if isinstance(hook, dict) and isinstance(hook.get("command"), str)
    )


def is_owned_entry(entry: Any, target: Path) -> bool:
    target_text = str(target)
    return any(target_text in command and command.endswith((" pre", " post", " prompt", " compact", " session")) for command in iter_commands(entry))


def merged_hooks(existing: Any, target: Path, python_executable: str) -> Dict[str, Any]:
    if not isinstance(existing, dict):
        raise ValueError("hooks.json must contain a JSON object")
    result = dict(existing)
    hooks = result.get("hooks", {})
    if hooks is None:
        hooks = {}
    if not isinstance(hooks, dict):
        raise ValueError("hooks.json field 'hooks' must be an object")
    hooks = {key: list(value) if isinstance(value, list) else value for key, value in hooks.items()}
    for event in EVENTS:
        current = hooks.get(event, [])
        if not isinstance(current, list):
            raise ValueError(f"hooks.json field hooks.{event} must be an array")
        preserved = [entry for entry in current if not is_owned_entry(entry, target)]
        preserved.append(desired_entry(event, target, python_executable))
        hooks[event] = preserved
    result["hooks"] = hooks
    return result


def backup(path: Path) -> Path | None:
    if not path.exists():
        return None
    candidate = path.with_name(f"{path.name}.bak-{int(time.time())}")
    suffix = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.bak-{int(time.time())}-{suffix}")
        suffix += 1
    shutil.copy2(path, candidate)
    return candidate


def load_json(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON: {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"expected a JSON object: {path}")
    return value


def hooks_enabled(config_path: Path) -> bool | None:
    if not config_path.exists():
        return None
    try:
        import tomllib

        data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, ModuleNotFoundError):
        return None
    value = data.get("features", {}).get("hooks") if isinstance(data.get("features"), dict) else None
    return value if isinstance(value, bool) else None


def set_hooks_enabled(config_path: Path) -> None:
    text = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    lines = text.splitlines(keepends=True)
    section_start = None
    section_end = len(lines)
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if stripped == "[features]":
                section_start = index
                continue
            if section_start is not None:
                section_end = index
                break
    if section_start is None:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines.extend(["\n", "[features]\n", "hooks = true\n"])
    else:
        for index in range(section_start + 1, section_end):
            if lines[index].lstrip().startswith("hooks") and "=" in lines[index]:
                indent = lines[index][: len(lines[index]) - len(lines[index].lstrip())]
                newline = "\n" if lines[index].endswith("\n") else ""
                lines[index] = f"{indent}hooks = true{newline}"
                break
        else:
            lines.insert(section_end, "hooks = true\n")
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text("".join(lines), encoding="utf-8")


def apply(args: argparse.Namespace) -> Dict[str, Any]:
    home = args.codex_home.expanduser().resolve()
    hooks_path = home / "hooks.json"
    config_path = home / "config.toml"
    target = home / "hooks" / "efficiency_guard.py"
    python_executable = args.python_executable
    if not python_executable:
        python_executable = shutil.which("python3") or sys.executable
    existing = load_json(hooks_path)
    merged = merged_hooks(existing, target, python_executable)
    changed_hooks = json.dumps(existing, sort_keys=True) != json.dumps(merged, sort_keys=True)
    current_enabled = hooks_enabled(config_path)

    result: Dict[str, Any] = {
        "codexHome": str(home),
        "guard": str(target),
        "hooksJson": str(hooks_path),
        "featuresHooksBefore": current_enabled,
        "changedHooks": changed_hooks,
        "applied": bool(args.apply),
        "backups": [],
    }
    if not args.apply:
        result["featuresHooksAfter"] = True if args.enable_hooks else current_enabled
        return result

    home.mkdir(parents=True, exist_ok=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    if not SOURCE_GUARD.is_file():
        raise FileNotFoundError(f"missing bundled guard: {SOURCE_GUARD}")
    if target.exists() and target.read_bytes() != SOURCE_GUARD.read_bytes():
        saved = backup(target)
        if saved:
            result["backups"].append(str(saved))
    shutil.copy2(SOURCE_GUARD, target)
    target.chmod(0o700)

    if changed_hooks:
        saved = backup(hooks_path)
        if saved:
            result["backups"].append(str(saved))
        hooks_path.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        hooks_path.chmod(0o600)

    if args.enable_hooks and current_enabled is not True:
        saved = backup(config_path)
        if saved:
            result["backups"].append(str(saved))
        set_hooks_enabled(config_path)
        current_enabled = True
    result["featuresHooksAfter"] = current_enabled
    return result


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-home", type=Path, default=default_codex_home())
    parser.add_argument("--python-executable", default="", help="Python executable used in hooks.json")
    parser.add_argument("--apply", action="store_true", help="write the guard and merged hooks.json")
    parser.add_argument("--enable-hooks", action="store_true", help="also set [features] hooks = true in config.toml")
    args = parser.parse_args(argv)
    if args.enable_hooks and not args.apply:
        parser.error("--enable-hooks requires --apply")
    try:
        print(json.dumps(apply(args), ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError) as exc:
        print(f"install failed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
