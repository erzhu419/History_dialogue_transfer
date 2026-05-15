#!/usr/bin/env python3
"""Migrate Claude/VS Code history into Codex App projects.

The script is intentionally conservative:
- dry-run by default
- backs up Codex state before writes
- uses Codex-style generated thread ids
- can rewrite Claude tool calls into Codex function_call records
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import shlex
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path, PureWindowsPath
from typing import Any

IMPORT_KIND = "claude_wsl_project_title_latest_v1"
TOOL_FORMAT = "codex_function_call_v1"
LOCAL_TZ = timezone(timedelta(hours=8))


@dataclass
class ClaudeSession:
    path: Path
    source_id: str
    custom: str
    ai: str
    start_ms: int
    end_ms: int
    events: int
    cwds: list[str]


def parse_iso_ms(value: str | None) -> int | None:
    if not value:
        return None
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    return int(datetime.fromisoformat(value).timestamp() * 1000)


def iso_from_ms(ms: int) -> str:
    return (
        datetime.fromtimestamp(ms / 1000, timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def local_parts_from_ms(ms: int) -> tuple[str, str, str, str]:
    dt = datetime.fromtimestamp(ms / 1000, LOCAL_TZ)
    return dt.strftime("%Y"), dt.strftime("%m"), dt.strftime("%d"), dt.strftime("%Y-%m-%dT%H-%M-%S")


def uuid7_deterministic(ms: int, seed: bytes) -> str:
    digest = hashlib.sha256(seed).digest()
    rand_a = int.from_bytes(digest[:2], "big") & 0x0FFF
    rand_b = int.from_bytes(digest[2:10], "big") & ((1 << 62) - 1)
    value = ((ms & ((1 << 48) - 1)) << 80) | (0x7 << 76) | (rand_a << 64) | (0b10 << 62) | rand_b
    hx = f"{value:032x}"
    return f"{hx[:8]}-{hx[8:12]}-{hx[12:16]}-{hx[16:20]}-{hx[20:]}"


def call_id_from_tool(tool_id: str) -> str:
    raw = hashlib.sha256(str(tool_id).encode("utf-8")).digest()[:18]
    return "call_" + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def normalize_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def default_codex_home() -> Path:
    env = os.environ.get("CODEX_HOME")
    if env:
        return Path(env)
    home_candidate = Path.home() / ".codex"
    if home_candidate.exists():
        return home_candidate
    if os.name != "nt":
        users = sorted(Path("/mnt/c/Users").glob("*/.codex")) if Path("/mnt/c/Users").exists() else []
        if users:
            return users[0]
    return home_candidate


def default_claude_roots() -> list[Path]:
    roots: list[Path] = []
    local = Path.home() / ".claude" / "projects"
    if local.exists():
        roots.append(local)
    if os.name != "nt" and Path("/mnt/c/Users").exists():
        roots.extend(p for p in sorted(Path("/mnt/c/Users").glob("*/.claude/projects")) if p.exists())
    if os.name == "nt":
        win = Path.home() / ".claude" / "projects"
        if win.exists() and win not in roots:
            roots.append(win)
        roots.extend(discover_wsl_claude_roots_from_windows())
    seen: set[str] = set()
    unique: list[Path] = []
    for root in roots:
        key = str(root).lower()
        if key not in seen:
            seen.add(key)
            unique.append(root)
    return unique


def decode_wsl_output(raw: bytes) -> str:
    if not raw:
        return ""
    if b"\x00" in raw[:80]:
        return raw.decode("utf-16le", errors="ignore").replace("\x00", "")
    return raw.decode(errors="ignore").replace("\x00", "")


def wsl_path_to_unc(distro: str, linux_path: str) -> Path:
    linux_path = linux_path.strip()
    if not linux_path.startswith("/"):
        linux_path = "/" + linux_path
    return Path("\\\\wsl.localhost\\" + distro + linux_path.replace("/", "\\"))


def discover_wsl_claude_roots_from_windows() -> list[Path]:
    """Discover WSL Claude project roots when this script runs under Windows."""
    if os.name != "nt":
        return []
    try:
        proc = subprocess.run(["wsl.exe", "-l", "-q"], capture_output=True, timeout=8)
    except Exception:
        return []
    distros = [line.strip() for line in decode_wsl_output(proc.stdout).splitlines() if line.strip()]
    roots: list[Path] = []
    probe = (
        'for d in "$HOME/.claude/projects" /home/*/.claude/projects; do '
        '[ -d "$d" ] && printf "%s\\n" "$d"; '
        "done"
    )
    for distro in distros:
        try:
            proc = subprocess.run(["wsl.exe", "-d", distro, "--exec", "sh", "-c", probe], capture_output=True, timeout=10)
        except Exception:
            continue
        if proc.returncode != 0:
            continue
        for line in decode_wsl_output(proc.stdout).splitlines():
            line = line.strip()
            if not line:
                continue
            unc = wsl_path_to_unc(distro, line)
            if unc.exists():
                roots.append(unc)
    return roots


def load_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def project_name_from_root(root: str) -> str:
    return str(PureWindowsPath(root).name)


def unc_to_wsl_cwd(root: str) -> str | None:
    match = re.match(r"^\\\\(?:wsl\.localhost|wsl\$)\\([^\\]+)\\(.+)$", root, flags=re.I)
    if not match:
        return None
    return "/" + match.group(2).replace("\\", "/")


def scan_projects(codex_home: Path) -> dict[str, dict[str, Any]]:
    state = load_json(codex_home / ".codex-global-state.json", {})
    roots: list[str] = []
    for key in ("project-order", "electron-saved-workspace-roots"):
        for root in state.get(key, []) or []:
            if root not in roots:
                roots.append(root)
    projects: dict[str, dict[str, Any]] = {}
    for root in roots:
        name = project_name_from_root(root)
        cwd = unc_to_wsl_cwd(root) or root
        projects[name] = {"name": name, "root": root, "cwd": cwd}
    return projects


def scan_claude_session(path: Path) -> ClaudeSession | None:
    custom = ""
    ai = ""
    start_ms: int | None = None
    end_ms: int | None = None
    events = 0
    cwds: set[str] = set()
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return None
    for line in lines:
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        typ = obj.get("type")
        if typ == "custom-title":
            custom = obj.get("customTitle") or custom
        elif typ == "ai-title":
            ai = obj.get("aiTitle") or ai
        if obj.get("cwd"):
            cwds.add(obj["cwd"])
        ts = obj.get("timestamp")
        ms = parse_iso_ms(ts) if ts else None
        if ms is not None:
            start_ms = ms if start_ms is None else min(start_ms, ms)
            end_ms = ms if end_ms is None else max(end_ms, ms)
        if typ in ("user", "assistant") and obj.get("isSidechain") is False:
            events += 1
    if not (custom or ai) or not events:
        return None
    start_ms = start_ms or int(datetime.now(timezone.utc).timestamp() * 1000)
    end_ms = end_ms or start_ms
    return ClaudeSession(path, path.stem, custom, ai, start_ms, end_ms, events, sorted(cwds))


def scan_claude_roots(roots: list[Path]) -> list[ClaudeSession]:
    sessions: list[ClaudeSession] = []
    for root in roots:
        if not root.exists():
            continue
        for path in root.glob("**/*.jsonl"):
            item = scan_claude_session(path)
            if item:
                sessions.append(item)
    return sessions


def parse_maps(values: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for value in values:
        if "=" not in value:
            raise SystemExit(f"--map must be 'source title=target project': {value}")
        src, dst = value.split("=", 1)
        out[src.strip()] = dst.strip()
    return out


def choose_latest(
    projects: dict[str, dict[str, Any]], sessions: list[ClaudeSession], explicit_maps: dict[str, str]
) -> dict[str, ClaudeSession]:
    project_by_norm = {normalize_name(name): name for name in projects}
    selected: dict[str, ClaudeSession] = {}
    for item in sessions:
        if not item.custom:
            continue
        target = explicit_maps.get(item.custom)
        if not target:
            target = project_by_norm.get(normalize_name(item.custom))
        if not target or target not in projects:
            continue
        prev = selected.get(target)
        if prev is None or item.end_ms > prev.end_ms:
            selected[target] = item
    return selected


def trim(value: Any, limit: int = 1200) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, indent=2)
    return value if len(value) <= limit else value[:limit] + f"\n...[truncated {len(value) - limit} chars]"


def shell_quote(path: Any) -> str:
    return shlex.quote(str(path))


def to_int(value: Any) -> int | None:
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        match = re.search(r"-?\d+", value)
        if match:
            return int(match.group(0))
    return None


def strip_cd(command: Any, fallback_workdir: str) -> tuple[str, str]:
    if not isinstance(command, str):
        return str(command), fallback_workdir
    match = re.match(r"^\s*cd\s+((?:\"[^\"]+\"|'[^']+'|/[^&;]+?))\s*&&\s*(.*)$", command, flags=re.S)
    if not match:
        return command, fallback_workdir
    raw = match.group(1).strip()
    if (raw.startswith('"') and raw.endswith('"')) or (raw.startswith("'") and raw.endswith("'")):
        raw = raw[1:-1]
    return match.group(2), raw or fallback_workdir


TASK_NOTIFICATION_RE = re.compile(r"<task-notification>(?:(?:\s|\\[nrt])*)(.*?)(?:(?:\s|\\[nrt])*)</task-notification>", re.S)


def extract_tag(text: str, tag: str) -> str:
    match = re.search(rf"<{tag}>\s*(.*?)\s*</{tag}>", text, flags=re.S)
    return match.group(1).strip() if match else ""


def extract_task_notifications(text: str) -> tuple[str, list[dict[str, str]]]:
    notifications: list[dict[str, str]] = []

    def replace(match: re.Match[str]) -> str:
        raw = match.group(0)
        body = match.group(1).replace("\\n", "\n").replace("\\r", "\r").replace("\\t", "\t")
        notifications.append(
            {
                "task_id": extract_tag(body, "task-id"),
                "summary": extract_tag(body, "summary"),
                "event": extract_tag(body, "event"),
                "source": "task-notification",
            }
        )
        return "\n"

    cleaned = TASK_NOTIFICATION_RE.sub(replace, text)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, notifications


def emit(ts: str, typ: str, payload: dict[str, Any]) -> dict[str, Any]:
    return {"timestamp": ts, "type": typ, "payload": payload}


def emit_notifications(events: list[dict[str, Any]], ts: str, notifications: list[dict[str, str]]) -> None:
    for note in notifications:
        events.append(emit(ts, "event_msg", {"type": "monitor_notification", **note}))


def emit_message(events: list[dict[str, Any]], ts: str, role: str, text: str) -> None:
    text, notifications = extract_task_notifications(text)
    emit_notifications(events, ts, notifications)
    if not text:
        return
    content_type = "input_text" if role == "user" else "output_text"
    events.append(
        emit(ts, "response_item", {"type": "message", "role": role, "content": [{"type": content_type, "text": text}]})
    )
    if role == "user":
        events.append(emit(ts, "event_msg", {"type": "user_message", "message": text, "kind": "plain"}))
    elif role == "assistant":
        events.append(emit(ts, "event_msg", {"type": "agent_message", "message": text, "phase": None, "memory_citation": None}))


def content_to_text(item: Any) -> str:
    if isinstance(item, str):
        return item
    if not isinstance(item, dict):
        return str(item)
    typ = item.get("type")
    if typ == "text":
        return item.get("text", "")
    if typ == "document":
        return f"[document: {item.get('title') or item.get('name') or 'document'}]"
    if typ == "image":
        return "[image attachment]"
    if typ in ("thinking", "redacted_thinking"):
        return ""
    clean = {k: v for k, v in item.items() if k not in ("thinking", "signature")}
    return "[claude_content]\n" + json.dumps(clean, ensure_ascii=False, indent=2)


def read_command(inp: dict[str, Any]) -> str:
    path = inp.get("file_path") or inp.get("path") or ""
    offset = to_int(inp.get("offset"))
    limit = to_int(inp.get("limit"))
    if offset is not None or limit is not None:
        start = max(1, (offset or 0) + 1)
        end = start + limit - 1 if limit and limit > 0 else start + 239
        return f"sed -n '{start},{end}p' {shell_quote(path)}"
    return f"cat {shell_quote(path)}"


def grep_command(inp: dict[str, Any]) -> str:
    pattern = inp.get("pattern") or inp.get("query") or ""
    path = inp.get("path") or inp.get("glob") or "."
    cmd = f"rg -n {shlex.quote(str(pattern))} {shell_quote(path)}"
    if inp.get("include"):
        cmd += f" -g {shlex.quote(str(inp['include']))}"
    return cmd


def tool_call_payload(name: str, inp: dict[str, Any], cwd: str) -> tuple[str, dict[str, Any]]:
    if name == "Bash":
        command, workdir = strip_cd(inp.get("command", ""), cwd)
        args: dict[str, Any] = {"command": command, "workdir": workdir, "timeout_ms": 10000}
        if inp.get("description"):
            args["description"] = inp["description"]
        return "shell_command", args
    if name == "Read":
        return "shell_command", {"command": read_command(inp), "workdir": cwd, "timeout_ms": 10000, "description": "Read file"}
    if name == "Grep":
        return "shell_command", {"command": grep_command(inp), "workdir": cwd, "timeout_ms": 10000, "description": "Search files"}
    if name == "Write":
        content = inp.get("content", "")
        return "write_file", {
            "path": inp.get("file_path") or inp.get("path"),
            "operation": "write file",
            "content_preview": trim(content, 1000),
            "content_chars": len(content or ""),
        }
    if name in ("Edit", "MultiEdit"):
        edits = inp.get("edits") or []
        if name == "MultiEdit":
            return "edit_file", {
                "path": inp.get("file_path") or inp.get("path"),
                "operation": "multiple replacements",
                "edit_count": len(edits),
                "edits_preview": [
                    {"old_preview": trim(e.get("old_string", ""), 300), "new_preview": trim(e.get("new_string", ""), 300)}
                    for e in edits[:5]
                ],
            }
        return "edit_file", {
            "path": inp.get("file_path") or inp.get("path"),
            "operation": "replace text",
            "old_preview": trim(inp.get("old_string", ""), 800),
            "new_preview": trim(inp.get("new_string", ""), 800),
            "replace_all": inp.get("replace_all", False),
        }
    if name == "TodoWrite":
        status_map = {"in_progress": "in_progress", "completed": "completed", "pending": "pending"}
        return "update_plan", {
            "plan": [
                {"step": t.get("content") or t.get("title") or str(t), "status": status_map.get(t.get("status"), "pending")}
                for t in inp.get("todos", []) or []
            ]
        }
    if name == "Agent":
        return "spawn_agent", {
            "agent_type": (inp.get("subagent_type") or "default").lower(),
            "message": inp.get("prompt") or inp.get("description") or "",
            "task_description": inp.get("description"),
        }
    if name == "ToolSearch":
        return "tool_search", inp
    if name == "Monitor":
        return "claude_monitor", {"operation": "wait/read task output", **inp}
    if name == "ScheduleWakeup":
        return "automation_update", {
            "kind": "heartbeat",
            "destination": "thread",
            "prompt": inp.get("message") or inp.get("prompt") or "Continue imported Claude task",
            "schedule": inp,
        }
    if name == "TaskStop":
        return "close_agent", inp
    if name == "Skill":
        return "skill", inp
    return "claude_tool", {"tool": name, **inp}


def clean_output(content: Any, is_error: bool = False) -> str:
    if not isinstance(content, str):
        content = json.dumps(content, ensure_ascii=False, indent=2)
    if is_error and not content.startswith(("Exit code", "Error")):
        return "Exit code: 1\nOutput:\n" + content
    return content


def build_rollout(
    source: Path,
    thread_id: str,
    target_project: str,
    target_cwd: str,
    row: dict[str, Any] | None = None,
    convert_tools: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    raw = source.read_bytes()
    source_sha = hashlib.sha256(raw).hexdigest()
    objects: list[dict[str, Any]] = []
    custom = ""
    ai = ""
    first_ms: int | None = None
    last_ms: int | None = None
    first_user = ""
    preview = ""
    version = (row or {}).get("cli_version") or "2.1.92"
    tokens = 0
    cwds: set[str] = set()

    for line in raw.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        ts = obj.get("timestamp")
        ms = parse_iso_ms(ts) if ts else None
        if ms is not None:
            first_ms = ms if first_ms is None else min(first_ms, ms)
            last_ms = ms if last_ms is None else max(last_ms, ms)
        if obj.get("cwd"):
            cwds.add(obj["cwd"])
        if obj.get("version"):
            version = obj.get("version") or version
        typ = obj.get("type")
        if typ == "custom-title":
            custom = obj.get("customTitle") or custom
        elif typ == "ai-title":
            ai = obj.get("aiTitle") or ai
        if typ in ("user", "assistant", "system"):
            objects.append(obj)

    first_ms = first_ms or int(datetime.now(timezone.utc).timestamp() * 1000)
    last_ms = last_ms or first_ms
    start_iso = iso_from_ms(first_ms)
    title = custom or ai or target_project

    meta: dict[str, Any] = {
        "id": thread_id,
        "timestamp": start_iso,
        "cwd": target_cwd,
        "originator": "codex_vscode",
        "cli_version": version,
        "instructions": None,
        "source": "vscode",
        "external_import": {
            "agent": "claude_code",
            "source_session_id": source.stem,
            "source_path": str(source),
            "source_sha256": source_sha,
            "original_cwds": sorted(cwds),
            "custom_title": custom,
            "ai_title": ai,
            "target_project": target_project,
            "tool_format": TOOL_FORMAT if convert_tools else "text_markers",
        },
    }
    if row and (row.get("git_sha") or row.get("git_branch") or row.get("git_origin_url")):
        meta["git"] = {
            "commit_hash": row.get("git_sha"),
            "branch": row.get("git_branch"),
            "repository_url": row.get("git_origin_url"),
        }

    events = [emit(start_iso, "session_meta", meta)]
    env_text = (
        "<environment_context>\n"
        f"  <cwd>{target_cwd}</cwd>\n"
        "  <approval_policy>on-request</approval_policy>\n"
        "  <sandbox_mode>read-only</sandbox_mode>\n"
        "  <network_access>restricted</network_access>\n"
        "  <shell>bash</shell>\n"
        "</environment_context>"
    )
    events.append(emit(start_iso, "response_item", {"type": "message", "role": "user", "content": [{"type": "input_text", "text": env_text}]}))

    call_ids: dict[str, str] = {}
    turn_context_written = False
    for obj in objects:
        typ = obj.get("type")
        if typ not in ("user", "assistant", "system") or obj.get("isSidechain") is True:
            continue
        ts = obj.get("timestamp") or start_iso
        cwd = obj.get("cwd") or target_cwd
        msg = obj.get("message")
        if typ == "system":
            text = obj.get("content") or (msg if isinstance(msg, str) else "")
            text, notifications = extract_task_notifications(text)
            emit_notifications(events, ts, notifications)
            if text:
                events.append(emit(ts, "event_msg", {"type": "system_message", "message": text}))
            continue
        role = "assistant" if typ == "assistant" else "user"
        content = msg.get("content") if isinstance(msg, dict) else msg
        if isinstance(msg, dict) and typ == "assistant":
            usage = msg.get("usage")
            if isinstance(usage, dict):
                tokens += sum(v for k, v in usage.items() if isinstance(v, int) and k.endswith("tokens"))

        if isinstance(content, str):
            if role == "user" and not first_user:
                cleaned, _ = extract_task_notifications(content)
                if cleaned and "<local-command-caveat>" not in cleaned:
                    first_user = cleaned
                    preview = cleaned
            emit_message(events, ts, role, content)
        elif isinstance(content, list):
            buffer: list[str] = []

            def flush() -> None:
                text = "\n".join(x for x in buffer if x)
                buffer.clear()
                if text:
                    nonlocal first_user, preview
                    if role == "user" and not first_user:
                        cleaned, _ = extract_task_notifications(text)
                        if cleaned and "<local-command-caveat>" not in cleaned:
                            first_user = cleaned
                            preview = cleaned
                    emit_message(events, ts, role, text)

            for item in content:
                if not isinstance(item, dict):
                    buffer.append(str(item))
                    continue
                ctype = item.get("type")
                if convert_tools and ctype == "tool_use":
                    flush()
                    tool_id = item.get("id") or hashlib.sha1(json.dumps(item, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
                    call_id = call_id_from_tool(tool_id)
                    call_ids[tool_id] = call_id
                    name, args = tool_call_payload(item.get("name") or "claude_tool", item.get("input") or {}, cwd)
                    events.append(
                        emit(
                            ts,
                            "response_item",
                            {
                                "type": "function_call",
                                "name": name,
                                "arguments": json.dumps(args, ensure_ascii=False, separators=(",", ":")),
                                "call_id": call_id,
                            },
                        )
                    )
                elif convert_tools and ctype == "tool_result":
                    flush()
                    tool_id = item.get("tool_use_id") or item.get("id") or "unknown_tool"
                    call_id = call_ids.get(tool_id) or call_id_from_tool(tool_id)
                    output, notifications = extract_task_notifications(clean_output(item.get("content", ""), item.get("is_error", False)))
                    emit_notifications(events, ts, notifications)
                    events.append(
                        emit(
                            ts,
                            "response_item",
                            {"type": "function_call_output", "call_id": call_id, "output": output},
                        )
                    )
                elif ctype in ("thinking", "redacted_thinking"):
                    continue
                else:
                    buffer.append(content_to_text(item))
            flush()
        else:
            emit_message(events, ts, role, content_to_text(content))

        if role == "user" and not turn_context_written:
            events.append(
                emit(
                    ts,
                    "turn_context",
                    {
                        "cwd": target_cwd,
                        "approval_policy": "on-request",
                        "sandbox_policy": {"mode": "read-only"},
                        "model": "claude-import",
                        "summary": "external",
                    },
                )
            )
            turn_context_written = True

    info = {
        "title": title,
        "custom": custom,
        "ai": ai,
        "first_user": first_user or preview or title,
        "preview": preview or first_user or title,
        "version": version,
        "start_ms": first_ms,
        "end_ms": last_ms,
        "tokens": tokens,
        "source_sha": source_sha,
    }
    return events, info


def backup_codex_state(codex_home: Path, label: str) -> Path:
    backup = codex_home / "import_backups" / f"{label}-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    backup.mkdir(parents=True, exist_ok=True)
    for name in ("state_5.sqlite", "session_index.jsonl", "external_agent_session_imports.json", ".codex-global-state.json"):
        path = codex_home / name
        if path.exists():
            if name.endswith(".sqlite"):
                src = sqlite3.connect(path)
                dst = sqlite3.connect(backup / name)
                src.backup(dst)
                dst.close()
                src.close()
            else:
                shutil.copy2(path, backup / name)
    return backup


def load_index(path: Path) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if rec.get("id"):
            out[rec["id"]] = rec
    return out


def write_index(path: Path, records: dict[str, dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as f:
        for rec in sorted(records.values(), key=lambda r: (r.get("updated_at", ""), r.get("id", ""))):
            f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")


def write_rollout(path: Path, events: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as f:
        for ev in events:
            f.write(json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n")


def cmd_discover(args: argparse.Namespace) -> None:
    codex_home = Path(args.codex_home).expanduser()
    roots = [Path(p).expanduser() for p in args.claude_root] if args.claude_root else default_claude_roots()
    projects = scan_projects(codex_home)
    sessions = scan_claude_roots(roots)
    payload = {
        "codex_home": str(codex_home),
        "claude_roots": [str(p) for p in roots],
        "projects": list(projects.values()),
        "sessions": [
            {
                "custom": s.custom,
                "ai": s.ai,
                "source_id": s.source_id,
                "start": iso_from_ms(s.start_ms),
                "updated": iso_from_ms(s.end_ms),
                "events": s.events,
                "path": str(s.path),
            }
            for s in sorted(sessions, key=lambda x: x.end_ms, reverse=True)
        ],
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def cmd_import_latest(args: argparse.Namespace) -> None:
    codex_home = Path(args.codex_home).expanduser()
    projects = scan_projects(codex_home)
    roots = [Path(p).expanduser() for p in args.claude_root] if args.claude_root else default_claude_roots()
    sessions = scan_claude_roots(roots)
    selected = choose_latest(projects, sessions, parse_maps(args.map or []))
    if args.include_project:
        selected = {k: v for k, v in selected.items() if k in set(args.include_project)}
    plan = [
        {"project": p, "cwd": projects[p]["cwd"], "source_title": s.custom, "source_id": s.source_id, "updated": iso_from_ms(s.end_ms), "path": str(s.path)}
        for p, s in sorted(selected.items())
    ]
    if not args.execute:
        print(json.dumps({"dry_run": True, "would_import": plan}, ensure_ascii=False, indent=2))
        return

    backup = backup_codex_state(codex_home, "history-migrator-before")
    conn = sqlite3.connect(codex_home / "state_5.sqlite", timeout=30)
    conn.row_factory = sqlite3.Row
    cols = [r[1] for r in conn.execute("PRAGMA table_info(threads)")]
    insert_sql = f"INSERT OR REPLACE INTO threads ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})"
    index = load_index(codex_home / "session_index.jsonl")
    external = load_json(codex_home / "external_agent_session_imports.json", {"records": []})
    records = [r for r in external.get("records", []) if isinstance(r, dict)]
    imported = []

    for project, source in sorted(selected.items()):
        cwd = projects[project]["cwd"]
        seed = (str(source.path) + "\n" + project + "\n" + IMPORT_KIND).encode("utf-8")
        thread_id = uuid7_deterministic(source.start_ms, seed)
        y, m, d, stamp = local_parts_from_ms(source.start_ms)
        rollout_path = codex_home / "sessions" / y / m / d / f"rollout-{stamp}-{thread_id}.jsonl"
        existing_row = conn.execute("SELECT * FROM threads WHERE cwd=? ORDER BY updated_at DESC LIMIT 1", (cwd,)).fetchone()
        row_dict = dict(existing_row) if existing_row else {}
        events, info = build_rollout(source.path, thread_id, project, cwd, row=row_dict, convert_tools=not args.no_convert_tools)
        if rollout_path.exists():
            dest = backup / rollout_path.relative_to(codex_home)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(rollout_path, dest)
        write_rollout(rollout_path, events)
        row = {c: None for c in cols}
        row.update(
            {
                "id": thread_id,
                "rollout_path": str(rollout_path),
                "created_at": info["start_ms"] // 1000,
                "updated_at": info["end_ms"] // 1000,
                "source": "vscode",
                "model_provider": "",
                "cwd": cwd,
                "title": info["title"],
                "sandbox_policy": '{"type":"read-only"}',
                "approval_mode": "on-request",
                "tokens_used": info["tokens"],
                "has_user_event": 0,
                "archived": 0,
                "git_sha": row_dict.get("git_sha"),
                "git_branch": row_dict.get("git_branch"),
                "git_origin_url": row_dict.get("git_origin_url"),
                "cli_version": info["version"],
                "first_user_message": info["first_user"],
                "memory_mode": "enabled",
                "created_at_ms": info["start_ms"],
                "updated_at_ms": info["end_ms"],
                "preview": info["preview"],
            }
        )
        conn.execute(insert_sql, [row.get(c) for c in cols])
        index[thread_id] = {"id": thread_id, "thread_name": info["title"], "updated_at": iso_from_ms(info["end_ms"])}
        records = [
            r
            for r in records
            if not (r.get("project_cwd") == cwd and r.get("import_kind") == IMPORT_KIND and r.get("project_name") == project)
        ]
        records.append(
            {
                "source_path": str(source.path),
                "content_sha256": info["source_sha"],
                "imported_thread_id": thread_id,
                "source_session_id": source.source_id,
                "project_cwd": cwd,
                "project_name": project,
                "import_kind": IMPORT_KIND,
                "tool_format": TOOL_FORMAT if not args.no_convert_tools else "text_markers",
                "imported_at": int(datetime.now(timezone.utc).timestamp()),
            }
        )
        imported.append({"project": project, "thread_id": thread_id, "rollout": str(rollout_path)})

    conn.commit()
    conn.close()
    write_index(codex_home / "session_index.jsonl", index)
    (codex_home / "external_agent_session_imports.json").write_text(
        json.dumps({"records": records}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps({"backup": str(backup), "imported": imported}, ensure_ascii=False, indent=2))


def cmd_convert_tools(args: argparse.Namespace) -> None:
    codex_home = Path(args.codex_home).expanduser()
    external_path = codex_home / "external_agent_session_imports.json"
    external = load_json(external_path, {"records": []})
    targets = [
        r
        for r in external.get("records", [])
        if isinstance(r, dict)
        and r.get("import_kind") == IMPORT_KIND
        and (args.all or r.get("tool_format") != TOOL_FORMAT)
        and (not args.thread_id or r.get("imported_thread_id") in set(args.thread_id))
    ]
    if not args.execute:
        print(json.dumps({"dry_run": True, "would_convert": targets}, ensure_ascii=False, indent=2))
        return

    backup = backup_codex_state(codex_home, "history-tool-format-before")
    conn = sqlite3.connect(codex_home / "state_5.sqlite", timeout=30)
    conn.row_factory = sqlite3.Row
    converted = []
    for rec in targets:
        row = conn.execute("SELECT * FROM threads WHERE id=?", (rec.get("imported_thread_id"),)).fetchone()
        if not row:
            continue
        row_dict = dict(row)
        rollout_path = Path(row_dict["rollout_path"])
        if rollout_path.exists():
            dest = backup / rollout_path.relative_to(codex_home)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(rollout_path, dest)
        events, _info = build_rollout(
            Path(rec["source_path"]),
            rec["imported_thread_id"],
            rec.get("project_name") or row_dict["title"],
            rec.get("project_cwd") or row_dict["cwd"],
            row=row_dict,
            convert_tools=True,
        )
        write_rollout(rollout_path, events)
        rec["tool_format"] = TOOL_FORMAT
        rec["tool_format_updated_at"] = int(datetime.now(timezone.utc).timestamp())
        converted.append({"thread_id": rec["imported_thread_id"], "project": rec.get("project_name"), "rollout": str(rollout_path)})
    conn.close()
    external_path.write_text(json.dumps(external, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"backup": str(backup), "converted": converted}, ensure_ascii=False, indent=2))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-home", default=str(default_codex_home()))
    sub = parser.add_subparsers(dest="cmd", required=True)

    discover = sub.add_parser("discover")
    discover.add_argument("--claude-root", action="append", default=[])
    discover.set_defaults(func=cmd_discover)

    import_latest = sub.add_parser("import-latest")
    import_latest.add_argument("--claude-root", action="append", default=[])
    import_latest.add_argument("--map", action="append", default=[])
    import_latest.add_argument("--include-project", action="append", default=[])
    import_latest.add_argument("--no-convert-tools", action="store_true")
    import_latest.add_argument("--execute", action="store_true")
    import_latest.set_defaults(func=cmd_import_latest)

    convert = sub.add_parser("convert-tools")
    convert.add_argument("--thread-id", action="append", default=[])
    convert.add_argument("--all", action="store_true")
    convert.add_argument("--execute", action="store_true")
    convert.set_defaults(func=cmd_convert_tools)
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
