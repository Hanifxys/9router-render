#!/usr/bin/env python3
"""
Ultra-lightweight (stdlib-only) 24/7 concurrent Agentic Telegram Bot & Sandbox for 9Router.
Capabilities:
- Fast default model: ag/gemini-4-neon-low (with /neon, /fast, /planner, /turbo, /model)
- Live Telegram status progress updates (editMessageText as tools execute)
- Clean Telegram HTML formatting (no raw ** or ### clutter)
- Full Multimodal: Photos, Documents/Files, Voice Notes/Audio
- Autonomous Agentic Tool-Calling (Antigravity-equivalent MCP suite without Node RAM overhead):
  * Workspace OET/RMS/Klik Code Search & Read (ripgrep + safe file reader)
  * Jira REST API v3 (atklik.atlassian.net)
  * Confluence REST API (atklik.atlassian.net/wiki)
  * GitLab REST API v4 (gitlab.com)
  * Git CLI with stored PAT credentials
  * Memory Knowledge Graph (memory.jsonl)
  * Isolated Sandbox execution (/run, /bg, /jobs, /log, /kill)
- Instant Hot-Reload (/update) & Workspace Refresh (/syncworkspace)
"""
import base64
import html
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
ALLOWED_IDS_RAW = os.environ.get("TELEGRAM_ALLOWED_USER_IDS", "").strip()
ALLOWED_IDS = {x.strip() for x in ALLOWED_IDS_RAW.split(",") if x.strip()}
ROUTER_PORT = os.environ.get("PORT", "10000")
ROUTER_BASE = f"http://127.0.0.1:{ROUTER_PORT}/v1"
ROUTER_API_KEY = os.environ.get("ROUTER_API_KEY", "").strip()
DEFAULT_MODEL = os.environ.get("TELEGRAM_DEFAULT_MODEL", "ag/gemini-4-neon-low").strip() or "ag/gemini-4-neon-low"
MAX_HISTORY = 16
MAX_TOOL_ITERATIONS = 8

SANDBOX_DIR = Path(os.environ.get("SANDBOX_DIR", "/home/node/sandbox"))
SANDBOX_LOGS = SANDBOX_DIR / "logs"
WORKSPACE_DIR = Path(os.environ.get("WORKSPACE_DIR", "/home/node/workspace"))
BUNDLE_DIR = Path(os.environ.get("AGENT_BUNDLE_DIR", "/home/node/agent_bundle"))
SECRETS_FILE = BUNDLE_DIR / "agent-secrets.json"
MEMORY_FILE = BUNDLE_DIR / "memory.jsonl"

for _d in (SANDBOX_DIR, SANDBOX_LOGS, WORKSPACE_DIR, BUNDLE_DIR):
    _d.mkdir(parents=True, exist_ok=True)

TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
TG_FILE_API = f"https://api.telegram.org/file/bot{BOT_TOKEN}"
RAW_REPO_BASE = "https://raw.githubusercontent.com/Hanifxys/9router-render/master"

state_lock = threading.Lock()
chat_models: dict[int, str] = {}
chat_history: dict[int, list[dict]] = {}
jobs: dict[int, dict] = {}
job_counter = 0


def load_secrets() -> dict:
    if SECRETS_FILE.exists():
        try:
            return json.loads(SECRETS_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def http_json(url: str, payload: dict | None = None, headers: dict | None = None, method: str | None = None, timeout: int = 60) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    req_method = method or ("POST" if data is not None else "GET")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=req_method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {"ok": True, "status": resp.status}


def download_telegram_file(file_id: str, max_bytes: int = 12 * 1024 * 1024) -> tuple[bytes, str]:
    info = http_json(f"{TG_API}/getFile", {"file_id": file_id}, timeout=20)
    file_path = info["result"]["file_path"]
    url = f"{TG_FILE_API}/{file_path}"
    with urllib.request.urlopen(url, timeout=30) as resp:
        raw = resp.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise ValueError(f"File too large (>{max_bytes // (1024*1024)} MB)")
        return raw, file_path


def md_to_telegram_html(text: str) -> str:
    """Convert common Markdown into clean Telegram HTML without raw ** or ### clutter."""
    code_blocks: list[str] = []

    def _stash_block(m: re.Match) -> str:
        code = html.escape(m.group(2).strip("\n"))
        code_blocks.append(f"<pre><code>{code}</code></pre>")
        return f"@@CODEBLOCK{len(code_blocks)-1}@@"

    text = re.sub(r"```([a-zA-Z0-9_+-]*)\n?(.*?)```", _stash_block, text, flags=re.DOTALL)

    inline_codes: list[str] = []

    def _stash_inline(m: re.Match) -> str:
        inline_codes.append(f"<code>{html.escape(m.group(1))}</code>")
        return f"@@INLINECODE{len(inline_codes)-1}@@"

    text = re.sub(r"`([^`\n]+)`", _stash_inline, text)
    text = html.escape(text)

    text = re.sub(r"^#{1,6}\s+(.+)$", r"<b>\1</b>", text, flags=re.MULTILINE)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text, flags=re.DOTALL)
    text = re.sub(r"__(.+?)__", r"<b>\1</b>", text, flags=re.DOTALL)
    text = re.sub(r"(?<!\w)\*([^\s*][^*]*?[^\s*])\*(?!\w)", r"<i>\1</i>", text)
    text = re.sub(r"^(\s*)[-*]\s+", r"\1• ", text, flags=re.MULTILINE)

    for i, code in enumerate(inline_codes):
        text = text.replace(f"@@INLINECODE{i}@@", code)
    for i, block in enumerate(code_blocks):
        text = text.replace(f"@@CODEBLOCK{i}@@", block)
    return text


def send_message(chat_id: int, text: str, raw_plain: bool = False) -> int | None:
    if not text:
        return None
    formatted = text if raw_plain else md_to_telegram_html(text)
    chunk_size = 3800
    first_msg_id = None
    for i in range(0, len(formatted), chunk_size):
        chunk = formatted[i : i + chunk_size]
        payload = {"chat_id": chat_id, "text": chunk}
        if not raw_plain:
            payload["parse_mode"] = "HTML"
        try:
            res = http_json(f"{TG_API}/sendMessage", payload, timeout=20)
            if first_msg_id is None:
                first_msg_id = res.get("result", {}).get("message_id")
        except Exception:
            plain_chunk = re.sub(r"<[^>]+>", "", chunk)
            try:
                res = http_json(f"{TG_API}/sendMessage", {"chat_id": chat_id, "text": plain_chunk}, timeout=20)
                if first_msg_id is None:
                    first_msg_id = res.get("result", {}).get("message_id")
            except Exception as exc2:
                print(f"[tg-bot] sendMessage fallback error: {exc2}", flush=True)
    return first_msg_id


def edit_status_message(chat_id: int, message_id: int | None, text: str, raw_plain: bool = False) -> None:
    if not text:
        return
    if message_id is None:
        send_message(chat_id, text, raw_plain=raw_plain)
        return
    formatted = text if raw_plain else md_to_telegram_html(text)
    first_chunk = formatted[:3800]
    rest = formatted[3800:]

    payload = {"chat_id": chat_id, "message_id": message_id, "text": first_chunk}
    if not raw_plain:
        payload["parse_mode"] = "HTML"
    try:
        http_json(f"{TG_API}/editMessageText", payload, timeout=20)
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        if "message is not modified" in err_body.lower():
            return
        # Fallback: send plain text if HTML tag split across chunk boundary
        plain_chunk = re.sub(r"<[^>]+>", "", first_chunk)
        try:
            http_json(f"{TG_API}/editMessageText", {"chat_id": chat_id, "message_id": message_id, "text": plain_chunk}, timeout=20)
        except Exception:
            send_message(chat_id, text, raw_plain=raw_plain)
            return
    except Exception:
        send_message(chat_id, text, raw_plain=raw_plain)
        return

    if rest:
        for i in range(0, len(rest), 3800):
            chunk = rest[i : i + 3800]
            try:
                http_json(
                    f"{TG_API}/sendMessage",
                    {"chat_id": chat_id, "text": chunk, **({"parse_mode": "HTML"} if not raw_plain else {})},
                    timeout=20,
                )
            except Exception:
                plain_chunk = re.sub(r"<[^>]+>", "", chunk)
                try:
                    http_json(f"{TG_API}/sendMessage", {"chat_id": chat_id, "text": plain_chunk}, timeout=20)
                except Exception:
                    pass


def keep_typing(chat_id: int, stop_event: threading.Event) -> None:
    while not stop_event.is_set():
        try:
            http_json(f"{TG_API}/sendChatAction", {"chat_id": chat_id, "action": "typing"}, timeout=8)
        except Exception:
            pass
        stop_event.wait(4.0)


def check_sandbox_allowed(chat_id: int, notify: bool = True) -> bool:
    if not ALLOWED_IDS:
        if notify:
            send_message(
                chat_id,
                "<b>Akses Sandbox/Ops terkunci demi keamanan!</b>\n"
                "Set dulu env <code>TELEGRAM_ALLOWED_USER_IDS</code> di Render dengan User ID kamu (ketik /whoami untuk lihat ID).",
                raw_plain=True,
            )
        return False
    return True


def _safe_resolve(base: Path, subpath: str) -> Path:
    clean = (subpath or "").strip().lstrip("/\\")
    target = (base / clean).resolve()
    base_res = base.resolve()
    if target != base_res and not str(target).startswith(str(base_res) + os.sep):
        raise ValueError(f"Path traversal blocked: {subpath}")
    return target


# ---------------------------------------------------------------------------
# Agentic MCP-Equivalent Tool Implementations (Zero Node Process Overhead)
# ---------------------------------------------------------------------------

def tool_workspace_list(subpath: str = "") -> str:
    target = _safe_resolve(WORKSPACE_DIR, subpath)
    if not target.exists():
        return f"Directory not found: {subpath or '(root)'}"
    if target.is_file():
        return f"File exists: {subpath} ({target.stat().st_size} bytes)"
    entries = []
    for p in sorted(target.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))[:120]:
        tag = "[DIR] " if p.is_dir() else f"[{p.stat().st_size}B] "
        entries.append(f"{tag}{p.name}")
    return "\n".join(entries) or "(empty directory)"


def tool_workspace_search(pattern: str, subpath: str = "") -> str:
    target = _safe_resolve(WORKSPACE_DIR, subpath)
    if not target.exists():
        return f"Target path not found: {subpath}"
    try:
        proc = subprocess.run(
            ["rg", "-n", "-i", "--max-count", "40", "--max-filesize", "512K", pattern, str(target)],
            capture_output=True,
            text=True,
            timeout=20,
        )
        out = (proc.stdout or "").strip()
        if not out:
            return f"No matches found for '{pattern}' in {subpath or 'workspace'}."
        out = out.replace(str(WORKSPACE_DIR.resolve()) + os.sep, "")
        return out[:6000]
    except Exception as exc:
        return f"Search error: {exc}"


def tool_workspace_read_file(path: str, start_line: int = 1, end_line: int = 160) -> str:
    target = _safe_resolve(WORKSPACE_DIR, path)
    if not target.is_file():
        return f"File not found: {path}"
    start = max(1, int(start_line or 1))
    end = min(start + 250, max(start, int(end_line or (start + 159))))
    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    selected = lines[start - 1 : end]
    numbered = [f"{idx}: {line}" for idx, line in enumerate(selected, start=start)]
    header = f"File: {path} (lines {start}-{min(end, len(lines))} of {len(lines)})\n"
    return (header + "\n".join(numbered))[:6500]


def _atlassian_headers(secrets: dict) -> dict:
    email = secrets.get("ATLASSIAN_USER_EMAIL", "").strip()
    token = secrets.get("ATLASSIAN_API_TOKEN", "").strip()
    if not email or not token:
        raise ValueError("Atlassian credentials missing in agent-secrets.json")
    b64 = base64.b64encode(f"{email}:{token}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {b64}"}


def tool_jira_api(method: str, endpoint: str, body_json: str = "") -> str:
    secrets = load_secrets()
    site = secrets.get("ATLASSIAN_SITE_NAME", "atklik").strip()
    ep = endpoint.strip()
    if ep.startswith("/rest/"):
        url = f"https://{site}.atlassian.net{ep}"
    else:
        url = f"https://{site}.atlassian.net/rest/api/3/{ep.lstrip('/')}"
    payload = json.loads(body_json) if body_json and body_json.strip() else None
    res = http_json(url, payload=payload, headers=_atlassian_headers(secrets), method=method.upper(), timeout=30)
    return json.dumps(res, ensure_ascii=False)[:6500]


def tool_confluence_api(method: str, endpoint: str, body_json: str = "") -> str:
    secrets = load_secrets()
    host = secrets.get("CONFLUENCE_HOST_URL", "https://atklik.atlassian.net").rstrip("/")
    ep = endpoint.strip()
    if ep.startswith("/wiki/"):
        url = f"{host}{ep}"
    elif ep.startswith("/rest/") or ep.startswith("/api/"):
        url = f"{host}/wiki{ep}"
    else:
        url = f"{host}/wiki/rest/api/{ep.lstrip('/')}"
    payload = json.loads(body_json) if body_json and body_json.strip() else None
    res = http_json(url, payload=payload, headers=_atlassian_headers(secrets), method=method.upper(), timeout=30)
    return json.dumps(res, ensure_ascii=False)[:6500]


def tool_gitlab_api(method: str, endpoint: str, body_json: str = "") -> str:
    secrets = load_secrets()
    base = secrets.get("GITLAB_API_URL", "https://gitlab.com/api/v4").rstrip("/")
    pat = secrets.get("GITLAB_PERSONAL_ACCESS_TOKEN", "").strip()
    if not pat:
        raise ValueError("GITLAB_PERSONAL_ACCESS_TOKEN missing in agent-secrets.json")
    url = f"{base}/{endpoint.lstrip('/')}"
    payload = json.loads(body_json) if body_json and body_json.strip() else None
    res = http_json(url, payload=payload, headers={"PRIVATE-TOKEN": pat}, method=method.upper(), timeout=30)
    return json.dumps(res, ensure_ascii=False)[:6500]


def tool_git_exec(git_args: str, repo_dir: str = "") -> str:
    tokens = shlex.split(git_args or "")
    if not tokens:
        return "Error: empty git_args"
    subcmd = tokens[0].lower()
    mutating = {"clone", "commit", "push", "pull", "fetch", "checkout", "switch", "reset", "rm", "clean", "merge", "rebase", "init", "add", "stash", "tag"}
    if subcmd in mutating and not ALLOWED_IDS:
        return "Blocked: mutating git commands require TELEGRAM_ALLOWED_USER_IDS to be configured."

    base = SANDBOX_DIR
    clean_dir = (repo_dir or "").strip()
    if clean_dir.startswith("workspace/"):
        target = _safe_resolve(WORKSPACE_DIR, clean_dir[len("workspace/"):])
    elif clean_dir:
        if (WORKSPACE_DIR / clean_dir).exists():
            target = _safe_resolve(WORKSPACE_DIR, clean_dir)
        else:
            target = _safe_resolve(SANDBOX_DIR, clean_dir)
    else:
        target = base

    target.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(["git"] + tokens, cwd=str(target), capture_output=True, text=True, timeout=60)
    out = (proc.stdout or "") + (("\n[stderr]\n" + proc.stderr) if proc.stderr else "")
    return (f"exit={proc.returncode}\n{out.strip()}")[:6000]


def tool_memory_graph(action: str, query: str = "") -> str:
    act = (action or "read").lower().strip()
    if act == "append":
        if not ALLOWED_IDS:
            return "Blocked: writing memory requires TELEGRAM_ALLOWED_USER_IDS."
        entry = query.strip()
        try:
            json.loads(entry)
        except Exception:
            entry = json.dumps({"type": "observation", "note": entry, "ts": int(time.time())})
        with open(MEMORY_FILE, "a", encoding="utf-8") as mf:
            mf.write(entry + "\n")
        return "Appended observation to memory.jsonl"

    if not MEMORY_FILE.exists():
        return "memory.jsonl not found or empty."
    lines = MEMORY_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    if act == "search" and query.strip():
        q = query.strip().lower()
        hits = [ln for ln in lines if q in ln.lower()][:40]
        return "\n".join(hits)[:6000] or f"No memory entries matching '{query}'."
    return "\n".join(lines[-50:])[:6000]


def tool_sandbox_exec(command: str) -> str:
    if not ALLOWED_IDS:
        return "Blocked: sandbox execution requires TELEGRAM_ALLOWED_USER_IDS to be set."
    proc = subprocess.run(command, shell=True, cwd=str(SANDBOX_DIR), capture_output=True, text=True, timeout=45)
    out = (proc.stdout or "") + (("\n[stderr]\n" + proc.stderr) if proc.stderr else "")
    return f"exit={proc.returncode}\n{(out.strip() or '(no output)')[:5500]}"


OPENAI_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "workspace_list",
            "description": "List directories and files in the synced OET/RMS/Klik source workspace (/home/node/workspace). Roots include 'work' (oet, rms, klik repos), 'docs_oet_gitlab', 'docs_rms_gitlab', and 'docs_work_klik'.",
            "parameters": {
                "type": "object",
                "properties": {
                    "subpath": {"type": "string", "description": "Optional relative path inside workspace, e.g. 'work/oet' or 'work/rms/internal'"}
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "workspace_search",
            "description": "Search code, Nomad configs, SQL, or docs in OET/RMS/Klik workspace using ripgrep.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Search keyword or regex pattern"},
                    "subpath": {"type": "string", "description": "Optional relative subdirectory, e.g. 'work/oet' or 'work/rms'"},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "workspace_read_file",
            "description": "Read lines from a file inside the OET/RMS/Klik workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative path from workspace root"},
                    "start_line": {"type": "integer", "description": "1-based start line (default 1)"},
                    "end_line": {"type": "integer", "description": "1-based end line (default 160)"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "jira_api",
            "description": "Call Atlassian Jira REST API v3 (https://atklik.atlassian.net). E.g. GET 'search/jql?jql=assignee=currentUser()&maxResults=10' or 'issue/OET-123'.",
            "parameters": {
                "type": "object",
                "properties": {
                    "method": {"type": "string", "enum": ["GET", "POST", "PUT", "DELETE"]},
                    "endpoint": {"type": "string", "description": "Path relative to /rest/api/3/ (or full /rest/... path)"},
                    "body_json": {"type": "string", "description": "Optional JSON payload string for POST/PUT"},
                },
                "required": ["method", "endpoint"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "confluence_api",
            "description": "Call Atlassian Confluence REST API (https://atklik.atlassian.net/wiki). E.g. GET 'content/search?cql=title~\"RMS\"&limit=10' or 'space'.",
            "parameters": {
                "type": "object",
                "properties": {
                    "method": {"type": "string", "enum": ["GET", "POST", "PUT", "DELETE"]},
                    "endpoint": {"type": "string", "description": "Path relative to /wiki/rest/api/ (or /wiki/... path)"},
                    "body_json": {"type": "string", "description": "Optional JSON payload string for POST/PUT"},
                },
                "required": ["method", "endpoint"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gitlab_api",
            "description": "Call GitLab REST API v4 (gitlab.com). E.g. GET 'projects?membership=true&per_page=20' or 'projects/ID/merge_requests?state=opened'.",
            "parameters": {
                "type": "object",
                "properties": {
                    "method": {"type": "string", "enum": ["GET", "POST", "PUT", "DELETE"]},
                    "endpoint": {"type": "string", "description": "Path relative to /api/v4/"},
                    "body_json": {"type": "string", "description": "Optional JSON payload string"},
                },
                "required": ["method", "endpoint"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "git_exec",
            "description": "Execute git commands (clone, status, log, diff, pull, commit, push) inside sandbox or workspace with pre-configured GitLab PAT credentials.",
            "parameters": {
                "type": "object",
                "properties": {
                    "git_args": {"type": "string", "description": "Arguments after 'git', e.g. 'clone https://gitlab.com/kl-ops-excellence-tool/webui.git' or 'log -n 5 --oneline'"},
                    "repo_dir": {"type": "string", "description": "Optional subdirectory inside sandbox or workspace"},
                },
                "required": ["git_args"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_graph",
            "description": "Read, search, or append entries to the shared Antigravity memory.jsonl knowledge graph.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["read", "search", "append"]},
                    "query": {"type": "string", "description": "Search keyword or JSON/text observation to append"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "sandbox_exec",
            "description": "Execute a shell command in /home/node/sandbox (Python, Node, curl, jq, etc.).",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Shell command to run"},
                },
                "required": ["command"],
            },
        },
    },
]

TOOL_STATUS_LABELS = {
    "workspace_list": "📂 Membuka daftar folder OET/RMS...",
    "workspace_search": "🔍 Mencari kode di workspace OET/RMS...",
    "workspace_read_file": "📖 Membaca source file...",
    "jira_api": "📋 Mengakses Jira (atklik.atlassian.net)...",
    "confluence_api": "📄 Mengakses Confluence...",
    "gitlab_api": "🦊 Mengakses GitLab API...",
    "git_exec": "🔧 Menjalankan perintah Git...",
    "memory_graph": "🧠 Mengecek Memory Graph...",
    "sandbox_exec": "💻 Menjalankan command di Sandbox...",
}


def execute_tool_call(name: str, args_raw: str) -> str:
    try:
        args = json.loads(args_raw) if args_raw else {}
    except Exception:
        args = {}
    try:
        if name == "workspace_list":
            return tool_workspace_list(args.get("subpath", ""))
        if name == "workspace_search":
            return tool_workspace_search(args.get("pattern", ""), args.get("subpath", ""))
        if name == "workspace_read_file":
            return tool_workspace_read_file(args.get("path", ""), args.get("start_line", 1), args.get("end_line", 160))
        if name == "jira_api":
            return tool_jira_api(args.get("method", "GET"), args.get("endpoint", ""), args.get("body_json", ""))
        if name == "confluence_api":
            return tool_confluence_api(args.get("method", "GET"), args.get("endpoint", ""), args.get("body_json", ""))
        if name == "gitlab_api":
            return tool_gitlab_api(args.get("method", "GET"), args.get("endpoint", ""), args.get("body_json", ""))
        if name == "git_exec":
            return tool_git_exec(args.get("git_args", ""), args.get("repo_dir", ""))
        if name == "memory_graph":
            return tool_memory_graph(args.get("action", "read"), args.get("query", ""))
        if name == "sandbox_exec":
            return tool_sandbox_exec(args.get("command", ""))
        return f"Unknown tool: {name}"
    except Exception as exc:
        return f"Tool {name} error: {exc}"


# ---------------------------------------------------------------------------
# 9Router Agentic Loop (With Live Status Progress & Graceful No-Tool Fallback)
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = (
    "Kamu adalah asisten AI pribadi Muhamad Hanif di Telegram dengan akses penuh ke: "
    "(1) Source code OET, RMS, dan Klik di /home/node/workspace, "
    "(2) Jira & Confluence (atklik.atlassian.net), "
    "(3) GitLab API & Git CLI, "
    "(4) Memory Graph & Sandbox Linux (/home/node/sandbox). "
    "Jawab ringkas, akurat dalam bahasa Indonesia yang natural, dan selalu gunakan tool jika user menanyakan kode OET/RMS, tiket Jira, halaman Confluence, repo GitLab, atau eksekusi command."
)


def ask_9router(chat_id: int, user_content, history_summary: str | None = None, status_msg_id: int | None = None, enable_tools: bool = True) -> str:
    with state_lock:
        model = chat_models.get(chat_id, DEFAULT_MODEL)
        history = chat_history.setdefault(chat_id, [])
        messages_to_send = [{"role": "system", "content": SYSTEM_PROMPT}] + list(history) + [{"role": "user", "content": user_content}]
        stored_user = history_summary if history_summary is not None else user_content
        history.append({"role": "user", "content": stored_user})
        if len(history) > MAX_HISTORY:
            history[:] = history[-MAX_HISTORY:]

    headers = {"Authorization": f"Bearer {ROUTER_API_KEY}"} if ROUTER_API_KEY else {}
    use_tools = enable_tools and not isinstance(user_content, list)

    for step in range(MAX_TOOL_ITERATIONS):
        payload = {
            "model": model,
            "messages": messages_to_send,
            "stream": False,
        }
        if use_tools:
            payload["tools"] = OPENAI_TOOLS
            payload["tool_choice"] = "auto"

        try:
            resp = http_json(f"{ROUTER_BASE}/chat/completions", payload=payload, headers=headers, timeout=180)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            if use_tools and e.code in (400, 422):
                # Fallback gracefully without tools if selected upstream rejects tool schema
                use_tools = False
                continue
            return f"9Router HTTP {e.code} ({model}): {body[:400]}"
        except Exception as exc:
            return f"9Router error ({model}): {exc}"

        msg_obj = (resp.get("choices") or [{}])[0].get("message", {})
        tool_calls = msg_obj.get("tool_calls") or []

        if tool_calls:
            messages_to_send.append({
                "role": "assistant",
                "content": msg_obj.get("content") or "",
                "tool_calls": tool_calls,
            })
            for tc in tool_calls:
                fn = tc.get("function", {})
                tname = fn.get("name", "")
                targs = fn.get("arguments", "{}")
                label = TOOL_STATUS_LABELS.get(tname, f"⚙️ Menjalankan {tname}...")
                edit_status_message(chat_id, status_msg_id, label, raw_plain=True)
                result_str = execute_tool_call(tname, targs)
                messages_to_send.append({
                    "role": "tool",
                    "tool_call_id": tc.get("id", f"call_{step}_{tname}"),
                    "content": result_str,
                })
            continue

        reply = (msg_obj.get("content") or "").strip() or "(Empty response from model)"
        with state_lock:
            chat_history.setdefault(chat_id, []).append({"role": "assistant", "content": reply})
        return reply

    return "Agent mencapai batas maksimum iterasi tool (8 langkah). Coba pecah pertanyaan lebih spesifik."


# ---------------------------------------------------------------------------
# Sandbox & Ops Commands
# ---------------------------------------------------------------------------

def run_sync_sandbox(chat_id: int, cmd: str) -> None:
    if not check_sandbox_allowed(chat_id):
        return
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(cmd, shell=True, cwd=str(SANDBOX_DIR), capture_output=True, text=True, timeout=60)
        elapsed = round(time.perf_counter() - t0, 2)
        out = (proc.stdout or "") + (("\n[stderr]\n" + proc.stderr) if proc.stderr else "")
        out = out.strip() or "(no output)"
        if len(out) > 3200:
            out = out[-3200:]
        send_message(chat_id, f"**Exit:** `{proc.returncode}` ({elapsed}s)\n```\n{out}\n```")
    except subprocess.TimeoutExpired:
        send_message(chat_id, "Command timeout >60s. Gunakan `/bg <command>` untuk proses yang running lama!")
    except Exception as exc:
        send_message(chat_id, f"Sandbox error: `{exc}`")


def run_bg_sandbox(chat_id: int, cmd: str) -> None:
    global job_counter
    if not check_sandbox_allowed(chat_id):
        return
    with state_lock:
        job_counter += 1
        jid = job_counter
    log_file = SANDBOX_LOGS / f"job_{jid}.log"

    def _runner() -> None:
        t0 = time.time()
        with open(log_file, "w", encoding="utf-8", errors="replace") as lf:
            proc = subprocess.Popen(cmd, shell=True, cwd=str(SANDBOX_DIR), stdout=lf, stderr=subprocess.STDOUT, text=True)
            with state_lock:
                jobs[jid] = {
                    "id": jid,
                    "cmd": cmd,
                    "pid": proc.pid,
                    "proc": proc,
                    "status": "RUNNING",
                    "started": t0,
                    "log": log_file,
                    "exit_code": None,
                }
            send_message(chat_id, f"Background Job **#{jid}** started (PID `{proc.pid}`)\n`{cmd}`\nCek log: `/log {jid}` | Stop: `/kill {jid}`")
            rc = proc.wait()
            elapsed = round(time.time() - t0, 1)
            with state_lock:
                jobs[jid]["status"] = "DONE" if rc == 0 else f"FAILED({rc})"
                jobs[jid]["exit_code"] = rc
        tail = ""
        try:
            content = log_file.read_text(encoding="utf-8", errors="replace").strip()
            tail = content[-2400:] if len(content) > 2400 else content
        except Exception:
            pass
        send_message(chat_id, f"Background Job **#{jid}** selesai! Exit: `{rc}` ({elapsed}s)\n```\n{tail or '(no output)'}\n```")

    threading.Thread(target=_runner, daemon=True).start()


def run_bench(chat_id: int) -> None:
    headers = {"Authorization": f"Bearer {ROUTER_API_KEY}"} if ROUTER_API_KEY else {}
    lines = ["**Live 9Router Latency Benchmark:**"]
    for m in ("ag/gemini-4-neon-low", "worker-fast", "frontier-planner", "ag/gemini-4-hydrogen-low"):
        t0 = time.perf_counter()
        try:
            resp = http_json(
                f"{ROUTER_BASE}/chat/completions",
                payload={"model": m, "messages": [{"role": "user", "content": "Reply OK"}], "stream": False, "max_tokens": 12},
                headers=headers,
                timeout=45,
            )
            ms = round((time.perf_counter() - t0) * 1000)
            actual = resp.get("model", "?")
            lines.append(f"- `{m}`: OK ({ms} ms | `{actual}`)")
        except Exception as exc:
            ms = round((time.perf_counter() - t0) * 1000)
            lines.append(f"- `{m}`: ERR ({ms} ms | `{str(exc)[:80]}`)")
    send_message(chat_id, "\n".join(lines))


def show_mcp_status(chat_id: int) -> None:
    secrets = load_secrets()
    ws_count = sum(1 for _ in WORKSPACE_DIR.rglob("*") if _.is_file()) if WORKSPACE_DIR.exists() else 0
    mem_lines = len(MEMORY_FILE.read_text(encoding="utf-8", errors="replace").splitlines()) if MEMORY_FILE.exists() else 0
    jira_ok = bool(secrets.get("ATLASSIAN_API_TOKEN"))
    gl_ok = bool(secrets.get("GITLAB_PERSONAL_ACCESS_TOKEN"))
    git_cred_ok = (Path.home() / ".git-credentials").exists()

    msg = (
        f"**Status Ekosistem MCP & Workspace Cloud:**\n"
        f"- **Workspace OET/RMS/Klik:** `{ws_count}` file tersinkron di `/home/node/workspace`\n"
        f"- **Jira & Confluence (`atklik`):** {'Connected' if jira_ok else 'Missing Token'}\n"
        f"- **GitLab API (`gitlab.com`):** {'Connected' if gl_ok else 'Missing Token'}\n"
        f"- **Git CLI Credentials:** {'Configured' if git_cred_ok else 'Not configured'}\n"
        f"- **Memory Graph (`memory.jsonl`):** `{mem_lines}` entries\n"
        f"- **Sandbox Dir:** `/home/node/sandbox`"
    )
    send_message(chat_id, msg)


def hot_update_bot(chat_id: int) -> None:
    if not check_sandbox_allowed(chat_id):
        return
    msg_id = send_message(chat_id, "⏳ Mengunduh update bot terbaru dari GitHub...", raw_plain=True)
    gh_token = os.environ.get("GITHUB_TOKEN", "").strip()
    headers = {"Authorization": f"Bearer {gh_token}"} if gh_token else {}
    updated = []
    try:
        for fname in ("telegram_bot.py", "sync_state.py"):
            req = urllib.request.Request(f"{RAW_REPO_BASE}/{fname}", headers=headers)
            with urllib.request.urlopen(req, timeout=20) as r:
                content = r.read()
            tmp_path = Path(f"/tmp/{fname}.new")
            tmp_path.write_bytes(content)
            chk = subprocess.run([sys.executable, "-m", "py_compile", str(tmp_path)], capture_output=True, text=True)
            if chk.returncode != 0:
                raise RuntimeError(f"py_compile failed for {fname}: {chk.stderr}")
            Path(f"/app/{fname}").write_bytes(content)
            updated.append(fname)

        edit_status_message(chat_id, msg_id, f"**Hot-reload sukses!** Updated: `{', '.join(updated)}`. Restarting bot process (~1 detik)...")
        time.sleep(0.5)
        os.execv(sys.executable, [sys.executable, "/app/telegram_bot.py"])
    except Exception as exc:
        edit_status_message(
            chat_id,
            msg_id,
            f"Hot-update via raw GitHub gagal (`{exc}`). Jika repo GitHub Private, pastikan env `GITHUB_TOKEN` (PAT read) diisi di Render, atau gunakan auto-deploy Render.",
        )


def sync_workspace_cmd(chat_id: int) -> None:
    if not check_sandbox_allowed(chat_id):
        return
    msg_id = send_message(chat_id, "⏳ Sinkronisasi ulang Workspace OET/RMS & Secrets dari Private HF Dataset...", raw_plain=True)
    proc = subprocess.run([sys.executable, "/app/sync_state.py", "workspace"], capture_output=True, text=True, timeout=120)
    ws_count = sum(1 for _ in WORKSPACE_DIR.rglob("*") if _.is_file()) if WORKSPACE_DIR.exists() else 0
    out = (proc.stdout or "") + (proc.stderr or "")
    edit_status_message(chat_id, msg_id, f"**Sync Workspace selesai** (`{ws_count}` files di `/home/node/workspace`)\n```\n{out.strip()[-1500:]}\n```")


def build_multimodal_input(msg: dict):
    caption = (msg.get("caption") or "").strip()

    if msg.get("photo"):
        best_photo = msg["photo"][-1]
        raw, fpath = download_telegram_file(best_photo["file_id"])
        b64 = base64.b64encode(raw).decode("ascii")
        prompt_text = caption or "Analisa gambar ini secara jelas dan ringkas."
        content = [
            {"type": "text", "text": prompt_text},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
        ]
        return content, f"[Photo uploaded: {fpath}] {prompt_text}"

    audio_obj = msg.get("voice") or msg.get("audio")
    if audio_obj:
        raw, fpath = download_telegram_file(audio_obj["file_id"])
        ext = Path(fpath).suffix.lstrip(".").lower() or "ogg"
        if ext == "oga":
            ext = "ogg"
        b64 = base64.b64encode(raw).decode("ascii")
        prompt_text = caption or "Dengarkan pesan suara ini, transkripsikan intinya, lalu jawab permintaan saya."
        content = [
            {"type": "text", "text": prompt_text},
            {"type": "input_audio", "input_audio": {"data": b64, "format": ext}},
        ]
        return content, f"[Voice/Audio uploaded: {fpath}] {prompt_text}"

    if msg.get("document"):
        doc = msg["document"]
        fname = doc.get("file_name", "uploaded_file")
        mime = doc.get("mime_type", "")
        raw, _ = download_telegram_file(doc["file_id"])
        saved_path = SANDBOX_DIR / Path(fname).name
        saved_path.write_bytes(raw)

        if mime.startswith("image/"):
            b64 = base64.b64encode(raw).decode("ascii")
            prompt_text = caption or f"Analisa file gambar `{fname}` ini."
            content = [
                {"type": "text", "text": prompt_text},
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
            ]
            return content, f"[Image File: {fname} saved to {saved_path}] {prompt_text}"

        try:
            decoded = raw[:64000].decode("utf-8")
            trunc_note = "\n...(truncated to 64KB)" if len(raw) > 64000 else ""
            prompt_text = caption or f"Analisa isi file `{fname}` ini."
            full_prompt = (
                f"{prompt_text}\n\nFile `{fname}` (tersimpan juga di sandbox `{saved_path}`):\n"
                f"```\n{decoded}{trunc_note}\n```"
            )
            return full_prompt, f"[File: {fname} saved to {saved_path}] {prompt_text}"
        except UnicodeDecodeError:
            return (
                f"File biner `{fname}` ({len(raw)} bytes) sudah disimpan di sandbox: `{saved_path}`. "
                f"Kamu bisa proses file ini dengan `/run` atau `/bg`. {caption}",
                f"[Binary file saved: {saved_path}]",
            )

    return None, None


def handle_message(msg: dict) -> None:
    chat_id = msg["chat"]["id"]
    user_id = str(msg.get("from", {}).get("id", ""))
    text = (msg.get("text") or "").strip()

    if text == "/whoami":
        send_message(chat_id, f"**Telegram User ID:** `{user_id}`\n**Chat ID:** `{chat_id}`")
        return

    if ALLOWED_IDS and user_id not in ALLOWED_IDS:
        send_message(chat_id, f"Unauthorized (ID: `{user_id}`). Tambahkan ID kamu ke `TELEGRAM_ALLOWED_USER_IDS` di Render.")
        return

    if text in ("/start", "/help"):
        with state_lock:
            active = chat_models.get(chat_id, DEFAULT_MODEL)
        send_message(
            chat_id,
            f"**9Router 24/7 Agentic AI (OET/RMS + MCP + Sandbox)**\n"
            f"Model Aktif: `{active}`\n"
            f"Akses Aktif: **Source Code OET/RMS, Jira, Confluence, GitLab, Git, Foto, File, Voice, Sandbox**\n\n"
            f"**Model Commands:**\n"
            f"- `/neon` — `ag/gemini-4-neon-low` (Cepat ~4s, default)\n"
            f"- `/fast` — `worker-fast` (Neon Medium + Hydrogen failover)\n"
            f"- `/planner` — `frontier-planner` (Claude 5.5 + Carbon, `87.3 tok/s`)\n"
            f"- `/turbo` — `ag/gemini-4-hydrogen-low` (`21.9 tok/s`)\n"
            f"- `/model <nama>` — ganti model/combo bebas\n"
            f"- `/bench` — tes latency real-time\n"
            f"- `/reset` — bersihkan riwayat chat\n\n"
            f"**MCP, Ops & Sandbox Commands:**\n"
            f"- `/mcp` — cek status koneksi Workspace OET/RMS, Jira, Confluence, GitLab, Git\n"
            f"- `/syncworkspace` — tarik ulang source OET/RMS terbaru dari Private HF Dataset\n"
            f"- `/update` — hot-reload kode bot instan (~2 detik)\n"
            f"- `/run <cmd>` | `/bg <cmd>` | `/jobs` | `/log <id>` | `/kill <id>`",
        )
        return

    if text == "/neon":
        with state_lock:
            chat_models[chat_id] = "ag/gemini-4-neon-low"
        send_message(chat_id, "Model switched -> `ag/gemini-4-neon-low` (fast default)")
        return

    if text == "/fast":
        with state_lock:
            chat_models[chat_id] = "worker-fast"
        send_message(chat_id, "Model switched -> `worker-fast` (Neon Medium + Hydrogen)")
        return

    if text == "/planner":
        with state_lock:
            chat_models[chat_id] = "frontier-planner"
        send_message(chat_id, "Model switched -> `frontier-planner` (Claude 5.5 / Carbon)")
        return

    if text == "/turbo":
        with state_lock:
            chat_models[chat_id] = "ag/gemini-4-hydrogen-low"
        send_message(chat_id, "Model switched -> `ag/gemini-4-hydrogen-low`")
        return

    if text == "/bench":
        send_message(chat_id, "⏳ Menjalankan live benchmark...", raw_plain=True)
        run_bench(chat_id)
        return

    if text == "/mcp":
        show_mcp_status(chat_id)
        return

    if text == "/update":
        hot_update_bot(chat_id)
        return

    if text == "/syncworkspace":
        sync_workspace_cmd(chat_id)
        return

    if text.startswith("/model "):
        new_model = text.split(" ", 1)[1].strip()
        if new_model:
            with state_lock:
                chat_models[chat_id] = new_model
            send_message(chat_id, f"Model switched -> `{new_model}`")
        return

    if text == "/reset":
        with state_lock:
            chat_history[chat_id] = []
        send_message(chat_id, "Riwayat chat dibersihkan.")
        return

    if text.startswith("/run "):
        run_sync_sandbox(chat_id, text.split(" ", 1)[1].strip())
        return

    if text.startswith("/bg "):
        run_bg_sandbox(chat_id, text.split(" ", 1)[1].strip())
        return

    if text == "/jobs":
        if not check_sandbox_allowed(chat_id):
            return
        with state_lock:
            if not jobs:
                send_message(chat_id, "Belum ada background job.")
                return
            lines = ["**Sandbox Background Jobs:**"]
            for jid, j in sorted(jobs.items()):
                age = round(time.time() - j["started"])
                lines.append(f"- **#{jid}** [{j['status']}] ({age}s) `{j['cmd'][:60]}`")
        send_message(chat_id, "\n".join(lines))
        return

    if text.startswith("/log "):
        if not check_sandbox_allowed(chat_id):
            return
        try:
            jid = int(text.split(" ", 1)[1].strip())
            log_file = SANDBOX_LOGS / f"job_{jid}.log"
            content = log_file.read_text(encoding="utf-8", errors="replace").strip() if log_file.exists() else "(log not found)"
            send_message(chat_id, f"**Log Job #{jid}:**\n```\n{content[-3200:] or '(empty)'}\n```")
        except Exception as exc:
            send_message(chat_id, f"Error membaca log: `{exc}`")
        return

    if text.startswith("/kill "):
        if not check_sandbox_allowed(chat_id):
            return
        try:
            jid = int(text.split(" ", 1)[1].strip())
            with state_lock:
                j = jobs.get(jid)
            if j and j["status"] == "RUNNING":
                j["proc"].terminate()
                send_message(chat_id, f"Job **#{jid}** dihentikan.")
            else:
                send_message(chat_id, f"Job **#{jid}** tidak sedang berjalan.")
        except Exception as exc:
            send_message(chat_id, f"Error stop job: `{exc}`")
        return

    # Multimodal or Agentic Text Chat with live status bubble
    status_msg_id = send_message(chat_id, "⏳ Memproses...", raw_plain=True)
    stop_typing = threading.Event()
    t_type = threading.Thread(target=keep_typing, args=(chat_id, stop_typing), daemon=True)
    t_type.start()
    try:
        if msg.get("photo") or msg.get("document") or msg.get("voice") or msg.get("audio"):
            edit_status_message(chat_id, status_msg_id, "📎 Mengunduh media & menganalisa...", raw_plain=True)
            user_content, summary = build_multimodal_input(msg)
            if user_content is None:
                edit_status_message(chat_id, status_msg_id, "Media tidak dikenali.", raw_plain=True)
                return
            reply = ask_9router(chat_id, user_content, history_summary=summary, status_msg_id=status_msg_id, enable_tools=False)
        elif text:
            reply = ask_9router(chat_id, text, status_msg_id=status_msg_id, enable_tools=True)
        else:
            return
    except Exception as exc:
        reply = f"Error memproses media/pesan: `{exc}`"
    finally:
        stop_typing.set()

    edit_status_message(chat_id, status_msg_id, reply)


def main() -> None:
    if not BOT_TOKEN:
        print("[tg-bot] TELEGRAM_BOT_TOKEN not set; Telegram bridge disabled.", flush=True)
        return

    time.sleep(5)
    print(f"[tg-bot] Starting 24/7 Agentic MCP + Sandbox Telegram Bot -> {ROUTER_BASE} (default: {DEFAULT_MODEL})", flush=True)

    offset = 0
    while True:
        try:
            res = http_json(f"{TG_API}/getUpdates?timeout=30&offset={offset}", timeout=40)
            for upd in res.get("result", []):
                offset = upd["update_id"] + 1
                msg = upd.get("message")
                if msg:
                    threading.Thread(target=handle_message, args=(msg,), daemon=True).start()
        except Exception as exc:
            print(f"[tg-bot] Poll error: {exc}", flush=True)
            time.sleep(5)


if __name__ == "__main__":
    main()
