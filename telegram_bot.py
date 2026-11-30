#!/usr/bin/env python3
"""
Ultra-lightweight (stdlib + pypdf) 24/7 Agentic AI Workstation Bot for 9Router.
Features:
- Persistent SQLite + FTS5 Brain (Agent Soul, 100+ Skills, 180+ Nomad/Infra Docs, Graphify, Memories, Chat History)
- Architecture & Visual Design Engine: Mermaid PNG (via sendPhoto) + Draw.io XML + Interactive Graphify HTML
- Tuned High-Speed Multimodal Pipeline:
  * Photo (<=1280px optimal tier)
  * Video / Video Note / GIF (ffmpeg 4 keyframes + 8kHz mono WAV)
  * Voice / Audio (ffmpeg 8kHz mono WAV fast-path)
  * Rich Documents (.pdf via pypdf, .docx/.xlsx XML extraction, code/.nomad/.hcl/.log) WITH full agentic tools enabled
- Autonomous Tool-Calling (13 native tools, zero extra Node RAM):
  ops_search, graphify_tool, render_diagram, skill_tool, soul_memory_tool,
  workspace_list/search/read_file, jira_api, confluence_api, gitlab_api, git_exec, sandbox_exec
- Instant Hot-Reload (/update) & Workspace Refresh (/syncworkspace)
"""
import base64
import html
import io
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import brain_db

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
DB_PATH = brain_db.DB_PATH

for _d in (SANDBOX_DIR, SANDBOX_LOGS, WORKSPACE_DIR, BUNDLE_DIR):
    _d.mkdir(parents=True, exist_ok=True)
brain_db.init_db(DB_PATH)

TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
TG_FILE_API = f"https://api.telegram.org/file/bot{BOT_TOKEN}"
RAW_REPO_BASE = "https://raw.githubusercontent.com/Hanifxys/9router-render/master"

state_lock = threading.Lock()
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


def build_multipart(fields: dict[str, str], files: list[tuple[str, str, str, bytes]]) -> tuple[bytes, str]:
    boundary = f"----9RouterBoundary{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for k, v in fields.items():
        chunks.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode("utf-8"))
    for field_name, filename, content_type, data in files:
        chunks.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field_name}\"; filename=\"{filename}\"\r\n"
            f"Content-Type: {content_type}\r\n\r\n".encode("utf-8")
        )
        chunks.append(data)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def send_photo_bytes(chat_id: int, png_bytes: bytes, caption: str = "", filename: str = "diagram.png") -> dict:
    fields = {"chat_id": str(chat_id)}
    if caption:
        fields["caption"] = caption[:1000]
    body, ctype = build_multipart(fields, [("photo", filename, "image/png", png_bytes)])
    req = urllib.request.Request(f"{TG_API}/sendPhoto", data=body, headers={"Content-Type": ctype}, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def send_document_bytes(chat_id: int, file_bytes: bytes, filename: str, caption: str = "") -> dict:
    fields = {"chat_id": str(chat_id)}
    if caption:
        fields["caption"] = caption[:1000]
    body, ctype = build_multipart(fields, [("document", filename, "application/octet-stream", file_bytes)])
    req = urllib.request.Request(f"{TG_API}/sendDocument", data=body, headers={"Content-Type": ctype}, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def download_telegram_file(file_id: str, max_bytes: int = 20 * 1024 * 1024) -> tuple[bytes, str]:
    info = http_json(f"{TG_API}/getFile", {"file_id": file_id}, timeout=20)
    file_path = info["result"]["file_path"]
    url = f"{TG_FILE_API}/{file_path}"
    with urllib.request.urlopen(url, timeout=45) as resp:
        raw = resp.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise ValueError(f"File terlalu besar (>{max_bytes // (1024*1024)} MB)")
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
# 13 Agentic Tools (SQLite Brain + Graphify + Diagrams + Workspace + MCP APIs)
# ---------------------------------------------------------------------------

def tool_ops_search(query: str, full_doc: bool = False) -> str:
    if full_doc:
        doc = brain_db.get_ops_doc(query, db_path=DB_PATH)
        if not doc:
            return f"Ops/Nomad doc not found: {query}"
        return f"[{doc['category']}] {doc['title']} ({doc['path']})\n\n{doc['content'][:6000]}"
    hits = brain_db.search_ops(query, limit=6, db_path=DB_PATH)
    if not hits:
        return f"No Nomad/Infra/Runbook docs matched '{query}'."
    out = []
    for h in hits:
        out.append(f"### [{h['category']}] {h['title']}\nPath: {h['path']}\n{h['snippet'][:700]}\n")
    return "\n".join(out)[:6500]


def tool_graphify(chat_id: int, action: str, query: str = "", target_b: str = "") -> str:
    act = (action or "query").lower().strip()
    if act == "path":
        res = brain_db.graph_shortest_path(query, target_b, db_path=DB_PATH)
        return json.dumps(res, ensure_ascii=False, indent=2)[:6000]
    if act == "rebuild":
        target = _safe_resolve(WORKSPACE_DIR, query) if query else WORKSPACE_DIR
        res = brain_db.graph_index_directory(target, scope_prefix=query, db_path=DB_PATH)
        return json.dumps(res, ensure_ascii=False)
    if act == "export_html":
        html_bytes = brain_db.export_graph_html(title=f"Graphify: {query or 'OET & RMS Architecture'}", filter_query=query, db_path=DB_PATH)
        fname = f"graphify_{re.sub(r'[^a-zA-Z0-9_-]+', '_', query or 'full')[:32]}.html"
        send_document_bytes(chat_id, html_bytes, fname, caption=f"Interactive Graphify Map ({query or 'All'})")
        return f"Sent interactive Graphify HTML file '{fname}' ({len(html_bytes)} bytes) to Telegram chat."
    res = brain_db.graph_query(query, depth=2, db_path=DB_PATH)
    return json.dumps(res, ensure_ascii=False, indent=2)[:6500]


def tool_render_diagram(chat_id: int, diagram_type: str, title: str, code: str) -> str:
    dtype = (diagram_type or "mermaid").lower().strip()
    safe_name = re.sub(r"[^a-zA-Z0-9_-]+", "_", title or "architecture")[:40].strip("_") or "diagram"
    if dtype == "drawio":
        xml_str = (code or "").strip()
        if "<mxfile" not in xml_str:
            xml_str = (
                '<mxfile host="app.diagrams.net"><diagram name="' + html.escape(title or "Page-1") + '">'
                '<mxGraphModel><root><mxCell id="0"/><mxCell id="1" parent="0"/>'
                + xml_str +
                "</root></mxGraphModel></diagram></mxfile>"
            )
        data = xml_str.encode("utf-8")
        send_document_bytes(chat_id, data, f"{safe_name}.drawio", caption=title or "Draw.io Architecture Diagram")
        return f"Sent Draw.io diagram '{safe_name}.drawio' ({len(data)} bytes) directly to Telegram chat."

    png_bytes = brain_db.render_mermaid_png(code)
    send_photo_bytes(chat_id, png_bytes, caption=title or "Architecture Diagram", filename=f"{safe_name}.png")
    return f"Rendered and sent PNG diagram '{title}' ({len(png_bytes)} bytes) directly to Telegram chat."


def tool_skill(action: str, name_or_query: str = "", description: str = "", content: str = "") -> str:
    act = (action or "search").lower().strip()
    if act == "read":
        sk = brain_db.get_skill(name_or_query, db_path=DB_PATH)
        if not sk:
            return f"Skill not found: {name_or_query}"
        return f"Skill: {sk['name']} ({sk['source']})\nDescription: {sk['description']}\n\n{sk['content'][:6000]}"
    if act == "save":
        if not ALLOWED_IDS:
            return "Blocked: saving skills requires TELEGRAM_ALLOWED_USER_IDS."
        brain_db.upsert_skill(name_or_query, description, content, source="telegram_custom", db_path=DB_PATH)
        return f"Saved skill '{name_or_query}' into SQLite Brain."
    hits = brain_db.search_skills(name_or_query, limit=8, db_path=DB_PATH)
    return json.dumps(hits, ensure_ascii=False, indent=2)[:5500] if hits else f"No skills found matching '{name_or_query}'."


def tool_soul_memory(action: str, key_or_topic: str = "", value_or_fact: str = "", tags: str = "") -> str:
    act = (action or "search_memory").lower().strip()
    if act == "get_soul":
        return json.dumps(brain_db.list_soul(db_path=DB_PATH), ensure_ascii=False, indent=2)
    if act == "update_soul":
        if not ALLOWED_IDS:
            return "Blocked: updating soul requires TELEGRAM_ALLOWED_USER_IDS."
        brain_db.set_soul(key_or_topic, value_or_fact, db_path=DB_PATH)
        return f"Updated Agent Soul key '{key_or_topic}'."
    if act == "save_memory":
        mid = brain_db.save_memory(key_or_topic or "general", value_or_fact, tags=tags, db_path=DB_PATH)
        return f"Saved persistent memory #{mid} under topic '{key_or_topic}'."
    hits = brain_db.search_memories(key_or_topic, limit=10, db_path=DB_PATH)
    return json.dumps(hits, ensure_ascii=False, indent=2)[:6000] if hits else "No matching memories found."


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
    url = f"https://{site}.atlassian.net{ep}" if ep.startswith("/rest/") else f"https://{site}.atlassian.net/rest/api/3/{ep.lstrip('/')}"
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

    clean_dir = (repo_dir or "").strip()
    if clean_dir.startswith("workspace/"):
        target = _safe_resolve(WORKSPACE_DIR, clean_dir[len("workspace/"):])
    elif clean_dir:
        target = _safe_resolve(WORKSPACE_DIR, clean_dir) if (WORKSPACE_DIR / clean_dir).exists() else _safe_resolve(SANDBOX_DIR, clean_dir)
    else:
        target = SANDBOX_DIR

    target.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(["git"] + tokens, cwd=str(target), capture_output=True, text=True, timeout=60)
    out = (proc.stdout or "") + (("\n[stderr]\n" + proc.stderr) if proc.stderr else "")
    return f"exit={proc.returncode}\n{out.strip()}"[:6000]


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
            "name": "ops_search",
            "description": "Fast SQLite FTS5 search across 180+ Nomad (.nomad/.hcl), Consul, Runbooks, SOPs, and OET/RMS infra docs.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search terms or doc path/title"},
                    "full_doc": {"type": "boolean", "description": "Set true to read full content of the top matching doc"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "graphify_tool",
            "description": "Query the pre-built OET/RMS/Nomad/Consul Knowledge Graph (Graphify): inspect service neighbors & god nodes ('query'), find shortest path ('path'), rebuild ('rebuild'), or send interactive HTML map ('export_html').",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["query", "path", "rebuild", "export_html"]},
                    "query": {"type": "string", "description": "Service, Nomad job, or repo name (e.g. 'oet-webui', 'crmbe')"},
                    "target_b": {"type": "string", "description": "Destination node when action='path'"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "render_diagram",
            "description": "Generate an architecture, sequence, ERD, or flow diagram and send it directly to Telegram! Use 'mermaid' to send a crisp PNG image or 'drawio' to send a .drawio XML file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "diagram_type": {"type": "string", "enum": ["mermaid", "drawio"]},
                    "title": {"type": "string", "description": "Short diagram title"},
                    "code": {"type": "string", "description": "Valid Mermaid syntax (flowchart TD, sequenceDiagram, erDiagram) or Draw.io XML"},
                },
                "required": ["diagram_type", "title", "code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "skill_tool",
            "description": "Search, read, or save reusable Antigravity engineering skills in SQLite Brain (100+ pre-loaded skills).",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["search", "read", "save"]},
                    "name_or_query": {"type": "string", "description": "Skill name or search keywords"},
                    "description": {"type": "string", "description": "Short description when saving"},
                    "content": {"type": "string", "description": "Markdown skill instructions when saving"},
                },
                "required": ["action", "name_or_query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "soul_memory_tool",
            "description": "Read/update Agent Soul persona or save/search persistent long-term episodic memories in SQLite Brain.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["search_memory", "save_memory", "get_soul", "update_soul"]},
                    "key_or_topic": {"type": "string", "description": "Memory topic/query or Soul key"},
                    "value_or_fact": {"type": "string", "description": "Fact or Soul rule to save"},
                    "tags": {"type": "string", "description": "Optional comma-separated tags"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "workspace_list",
            "description": "List directories and files in the synced OET/RMS/Klik source workspace (/home/node/workspace).",
            "parameters": {
                "type": "object",
                "properties": {"subpath": {"type": "string", "description": "Relative path, e.g. 'work/oet' or 'work/rms/internal'"}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "workspace_search",
            "description": "Search source code across OET/RMS/Klik workspace using ripgrep.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Search keyword or regex"},
                    "subpath": {"type": "string", "description": "Optional relative subdirectory"},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "workspace_read_file",
            "description": "Read numbered lines from a file inside /home/node/workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "start_line": {"type": "integer"},
                    "end_line": {"type": "integer"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "jira_api",
            "description": "Call Atlassian Jira REST API v3 (atklik.atlassian.net). E.g. GET 'search/jql?jql=assignee=currentUser()&maxResults=10'.",
            "parameters": {
                "type": "object",
                "properties": {
                    "method": {"type": "string", "enum": ["GET", "POST", "PUT", "DELETE"]},
                    "endpoint": {"type": "string"},
                    "body_json": {"type": "string"},
                },
                "required": ["method", "endpoint"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "confluence_api",
            "description": "Call Atlassian Confluence REST API (atklik.atlassian.net/wiki). E.g. GET 'content/search?cql=title~\"RMS\"&limit=10'.",
            "parameters": {
                "type": "object",
                "properties": {
                    "method": {"type": "string", "enum": ["GET", "POST", "PUT", "DELETE"]},
                    "endpoint": {"type": "string"},
                    "body_json": {"type": "string"},
                },
                "required": ["method", "endpoint"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gitlab_api",
            "description": "Call GitLab REST API v4 (gitlab.com).",
            "parameters": {
                "type": "object",
                "properties": {
                    "method": {"type": "string", "enum": ["GET", "POST", "PUT", "DELETE"]},
                    "endpoint": {"type": "string"},
                    "body_json": {"type": "string"},
                },
                "required": ["method", "endpoint"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "git_exec",
            "description": "Run git commands inside sandbox or workspace with GitLab PAT configured.",
            "parameters": {
                "type": "object",
                "properties": {"git_args": {"type": "string"}, "repo_dir": {"type": "string"}},
                "required": ["git_args"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "sandbox_exec",
            "description": "Run a shell command in /home/node/sandbox.",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        },
    },
]

TOOL_STATUS_LABELS = {
    "ops_search": "🛰️ Mencari di Nomad/Consul/Runbook Brain...",
    "graphify_tool": "🕸️ Menelusuri Graphify Knowledge Graph...",
    "render_diagram": "🎨 Menggambar & mengirim Diagram Arsitektur...",
    "skill_tool": "🧩 Membuka Skill dari SQLite Brain...",
    "soul_memory_tool": "🧠 Mengakses Soul & Persistent Memory...",
    "workspace_list": "📂 Membuka daftar folder OET/RMS...",
    "workspace_search": "🔍 Mencari source code OET/RMS...",
    "workspace_read_file": "📖 Membaca source file...",
    "jira_api": "📋 Mengakses Jira (atklik.atlassian.net)...",
    "confluence_api": "📄 Mengakses Confluence...",
    "gitlab_api": "🦊 Mengakses GitLab API...",
    "git_exec": "🔧 Menjalankan Git...",
    "sandbox_exec": "💻 Menjalankan command di Sandbox...",
}


def execute_tool_call(chat_id: int, name: str, args_raw: str) -> str:
    try:
        args = json.loads(args_raw) if args_raw else {}
    except Exception:
        args = {}
    try:
        if name == "ops_search":
            return tool_ops_search(args.get("query", ""), bool(args.get("full_doc", False)))
        if name == "graphify_tool":
            return tool_graphify(chat_id, args.get("action", "query"), args.get("query", ""), args.get("target_b", ""))
        if name == "render_diagram":
            return tool_render_diagram(chat_id, args.get("diagram_type", "mermaid"), args.get("title", "Architecture"), args.get("code", ""))
        if name == "skill_tool":
            return tool_skill(args.get("action", "search"), args.get("name_or_query", ""), args.get("description", ""), args.get("content", ""))
        if name == "soul_memory_tool":
            return tool_soul_memory(args.get("action", "search_memory"), args.get("key_or_topic", ""), args.get("value_or_fact", ""), args.get("tags", ""))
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
        if name == "sandbox_exec":
            return tool_sandbox_exec(args.get("command", ""))
        return f"Unknown tool: {name}"
    except Exception as exc:
        return f"Tool {name} error: {exc}"


# ---------------------------------------------------------------------------
# 9Router Agentic Loop (SQLite Soul + Persistent History + Live Progress)
# ---------------------------------------------------------------------------

def build_system_prompt() -> str:
    soul = brain_db.get_soul_prompt(DB_PATH)
    return (
        f"{soul}\n\n"
        "[TOOLS & WORKFLOW RULES]\n"
        "- Gunakan `ops_search` untuk cek konfigurasi Nomad HCL, Consul service, runbook, atau infra OET/RMS dalam <2ms.\n"
        "- Gunakan `graphify_tool` untuk melihat dependensi antar service/repo atau kirim peta interaktif (`export_html`).\n"
        "- Gunakan `render_diagram` (type `mermaid` untuk gambar PNG, atau `drawio` untuk file `.drawio`) setiap kali user meminta desain arsitektur/flow/ERD.\n"
        "- Gunakan `skill_tool` bila butuh panduan mendalam (incident-responder, go-programming-expert, graphify, dll.).\n"
        "- Gunakan `soul_memory_tool` untuk menyimpan fakta penting jangka panjang atau memperbarui Soul.\n"
        "- Gunakan `workspace_*`, `jira_api`, `confluence_api`, `gitlab_api`, `git_exec`, dan `sandbox_exec` untuk kerja langsung."
    )


def ask_9router(chat_id: int, user_content, history_summary: str | None = None, status_msg_id: int | None = None, enable_tools: bool = True) -> str:
    model = brain_db.get_chat_model(chat_id, DEFAULT_MODEL, db_path=DB_PATH)
    history = brain_db.load_chat_history(chat_id, limit=MAX_HISTORY, db_path=DB_PATH)
    sys_prompt = build_system_prompt()
    messages_to_send = [{"role": "system", "content": sys_prompt}] + history + [{"role": "user", "content": user_content}]

    stored_user = history_summary if history_summary is not None else (user_content if isinstance(user_content, str) else "[Multimodal]")
    brain_db.append_chat_message(chat_id, "user", stored_user, db_path=DB_PATH)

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
                result_str = execute_tool_call(chat_id, tname, targs)
                messages_to_send.append({
                    "role": "tool",
                    "tool_call_id": tc.get("id", f"call_{step}_{tname}"),
                    "content": result_str,
                })
            continue

        reply = (msg_obj.get("content") or "").strip() or "(Empty response from model)"
        brain_db.append_chat_message(chat_id, "assistant", reply, db_path=DB_PATH)
        return reply

    return "Agent mencapai batas maksimum iterasi tool (8 langkah). Coba pecah pertanyaan lebih spesifik."


# ---------------------------------------------------------------------------
# Tuned High-Speed Multimodal Pipeline (Photo, Video, Voice/Audio, PDF/DOCX/XLSX)
# ---------------------------------------------------------------------------

def _pick_optimal_photo(photos: list[dict]) -> dict:
    under_1280 = [p for p in photos if max(p.get("width", 0), p.get("height", 0)) <= 1280]
    if under_1280:
        return max(under_1280, key=lambda p: p.get("width", 0) * p.get("height", 0))
    return photos[-1]


def _extract_docx_text(raw: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        xml_bytes = zf.read("word/document.xml")
    root = ET.fromstring(xml_bytes)
    paragraphs = []
    for p in root.iter():
        if p.tag.endswith("}p"):
            texts = [t.text for t in p.iter() if t.tag.endswith("}t") and t.text]
            if texts:
                paragraphs.append("".join(texts))
    return "\n".join(paragraphs)[:60000]


def _extract_xlsx_text(raw: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        shared = []
        if "xl/sharedStrings.xml" in zf.namelist():
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root.iter():
                if si.tag.endswith("}t") and si.text:
                    shared.append(si.text)
        sheets = [n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")]
    return f"Sheets: {', '.join(sheets)}\nExtracted strings ({len(shared)}):\n" + "\n".join(shared[:1200])[:60000]


def _extract_pdf_text(raw: bytes) -> str:
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(raw))
    pages = []
    for idx, page in enumerate(reader.pages[:40], start=1):
        txt = (page.extract_text() or "").strip()
        if txt:
            pages.append(f"--- Page {idx} ---\n{txt}")
    return f"PDF Total Pages: {len(reader.pages)}\n" + "\n".join(pages)[:55000]


def _process_video_ffmpeg(raw: bytes, ext: str = "mp4") -> tuple[list[bytes], bytes | None, float]:
    tag = uuid.uuid4().hex[:10]
    in_path = Path(f"/tmp/tg_vid_{tag}.{ext}")
    frame_pattern = f"/tmp/tg_frm_{tag}_%d.jpg"
    wav_path = Path(f"/tmp/tg_aud_{tag}.wav")
    try:
        in_path.write_bytes(raw)
        # Probe duration
        dur = 8.0
        pr = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(in_path)],
            capture_output=True, text=True, timeout=10,
        )
        try:
            dur = max(1.0, float((pr.stdout or "8").strip()))
        except Exception:
            dur = 8.0

        fps_val = min(4.0, 4.0 / max(dur, 1.0))
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(in_path), "-vf", f"fps={fps_val:.4f},scale='min(640,iw)':-2", "-frames:v", "4", "-q:v", "5", frame_pattern],
            capture_output=True, timeout=20,
        )
        frames = []
        for idx in range(1, 5):
            fp = Path(f"/tmp/tg_frm_{tag}_{idx}.jpg")
            if fp.exists() and fp.stat().st_size > 0:
                frames.append(fp.read_bytes())

        # Extract up to 25s mono 8kHz WAV audio if video has an audio track
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(in_path), "-vn", "-t", "25", "-ar", "8000", "-ac", "1", str(wav_path)],
            capture_output=True, timeout=15,
        )
        wav_bytes = wav_path.read_bytes() if (wav_path.exists() and wav_path.stat().st_size > 1024) else None
        return frames, wav_bytes, dur
    finally:
        in_path.unlink(missing_ok=True)
        wav_path.unlink(missing_ok=True)
        for idx in range(1, 6):
            Path(f"/tmp/tg_frm_{tag}_{idx}.jpg").unlink(missing_ok=True)


def _convert_audio_to_wav(raw: bytes, ext: str = "ogg") -> bytes:
    tag = uuid.uuid4().hex[:10]
    in_path = Path(f"/tmp/tg_in_{tag}.{ext}")
    out_path = Path(f"/tmp/tg_out_{tag}.wav")
    try:
        in_path.write_bytes(raw)
        proc = subprocess.run(
            ["ffmpeg", "-y", "-i", str(in_path), "-ar", "8000", "-ac", "1", "-t", "120", str(out_path)],
            capture_output=True, timeout=20,
        )
        if proc.returncode == 0 and out_path.exists() and out_path.stat().st_size > 200:
            return out_path.read_bytes()
        return raw
    finally:
        in_path.unlink(missing_ok=True)
        out_path.unlink(missing_ok=True)


def build_multimodal_input(msg: dict) -> tuple[object, str, bool]:
    """Return (user_content, history_summary, enable_tools)."""
    caption = (msg.get("caption") or "").strip()

    # 1. Photo (tuned <=1280px resolution tier)
    if msg.get("photo"):
        best_photo = _pick_optimal_photo(msg["photo"])
        raw, fpath = download_telegram_file(best_photo["file_id"])
        b64 = base64.b64encode(raw).decode("ascii")
        prompt_text = caption or "Analisa gambar/screenshot ini secara teknis, akurat, dan ringkas."
        content = [
            {"type": "text", "text": prompt_text},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
        ]
        return content, f"[Photo {best_photo.get('width')}x{best_photo.get('height')}] {prompt_text}", False

    # 2. Video / Video Note / Animation (keyframes + audio WAV)
    vid_obj = msg.get("video") or msg.get("video_note") or msg.get("animation")
    if vid_obj:
        raw, fpath = download_telegram_file(vid_obj["file_id"], max_bytes=20 * 1024 * 1024)
        ext = Path(fpath).suffix.lstrip(".").lower() or "mp4"
        frames, wav_bytes, dur = _process_video_ffmpeg(raw, ext=ext)
        prompt_text = caption or f"Analisa video berdurasi {dur:.1f}s ini (berikut {len(frames)} keyframe visual dan audio jika ada)."
        content: list[dict] = [{"type": "text", "text": prompt_text}]
        for fb in frames:
            content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{base64.b64encode(fb).decode('ascii')}"}})
        if wav_bytes:
            content.append({"type": "image_url", "image_url": {"url": f"data:audio/wav;base64,{base64.b64encode(wav_bytes).decode('ascii')}"}})
        return content, f"[Video {dur:.1f}s, {len(frames)} frames] {prompt_text}", False

    # 3. Voice Note / Audio (tuned 8kHz mono WAV via fast data:audio/wav path)
    audio_obj = msg.get("voice") or msg.get("audio")
    if audio_obj:
        raw, fpath = download_telegram_file(audio_obj["file_id"])
        ext = Path(fpath).suffix.lstrip(".").lower() or "ogg"
        if ext == "oga":
            ext = "ogg"
        wav_bytes = _convert_audio_to_wav(raw, ext=ext)
        b64 = base64.b64encode(wav_bytes).decode("ascii")
        prompt_text = caption or "Dengarkan pesan suara ini, transkripsikan intinya, lalu jawab permintaan saya secara langsung."
        content = [
            {"type": "text", "text": prompt_text},
            {"type": "image_url", "image_url": {"url": f"data:audio/wav;base64,{b64}"}},
        ]
        return content, f"[Voice/Audio {len(wav_bytes)}B WAV] {prompt_text}", False

    # 4. Document / File (keep enable_tools=True so bot can correlate with Jira/Nomad/Code!)
    if msg.get("document"):
        doc = msg["document"]
        fname = doc.get("file_name", "uploaded_file")
        mime = (doc.get("mime_type") or "").lower()
        ext = Path(fname).suffix.lower()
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
            return content, f"[Image File: {fname}] {prompt_text}", False

        if ext == ".pdf" or mime == "application/pdf":
            extracted = _extract_pdf_text(raw)
            prompt_text = caption or f"Ringkas & analisa dokumen PDF `{fname}` ini."
            return (
                f"{prompt_text}\n\nIsi PDF `{fname}` (tersimpan di `{saved_path}`):\n```\n{extracted}\n```",
                f"[PDF: {fname} saved to {saved_path}] {prompt_text}",
                True,
            )

        if ext == ".docx":
            extracted = _extract_docx_text(raw)
            prompt_text = caption or f"Ringkas & analisa dokumen Word `{fname}` ini."
            return (
                f"{prompt_text}\n\nIsi DOCX `{fname}` (tersimpan di `{saved_path}`):\n```\n{extracted}\n```",
                f"[DOCX: {fname} saved to {saved_path}] {prompt_text}",
                True,
            )

        if ext == ".xlsx":
            extracted = _extract_xlsx_text(raw)
            prompt_text = caption or f"Analisa isi spreadsheet `{fname}` ini."
            return (
                f"{prompt_text}\n\nIsi XLSX `{fname}` (tersimpan di `{saved_path}`):\n```\n{extracted}\n```",
                f"[XLSX: {fname} saved to {saved_path}] {prompt_text}",
                True,
            )

        try:
            decoded = raw[:60000].decode("utf-8")
            trunc_note = "\n...(truncated to 60KB)" if len(raw) > 60000 else ""
            prompt_text = caption or f"Analisa isi file `{fname}` ini."
            return (
                f"{prompt_text}\n\nFile `{fname}` (tersimpan di `{saved_path}`):\n```\n{decoded}{trunc_note}\n```",
                f"[File: {fname} saved to {saved_path}] {prompt_text}",
                True,
            )
        except UnicodeDecodeError:
            return (
                f"File biner `{fname}` ({len(raw)} bytes) disimpan di sandbox: `{saved_path}`. "
                f"Bisa langsung diproses pakai `/run` atau `sandbox_exec`. {caption}",
                f"[Binary file saved: {saved_path}]",
                True,
            )

    return None, "", False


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
                jobs[jid] = {"id": jid, "cmd": cmd, "pid": proc.pid, "proc": proc, "status": "RUNNING", "started": t0, "log": log_file, "exit_code": None}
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
    t_db = time.perf_counter()
    _ = brain_db.search_ops("oet-webui nomad", limit=3, db_path=DB_PATH)
    _ = brain_db.graph_query("oet-webui", depth=2, db_path=DB_PATH)
    db_ms = round((time.perf_counter() - t_db) * 1000, 2)

    lines = [f"**Live System & 9Router Benchmark:**\n- `SQLite FTS5 + Graphify`: **{db_ms} ms**"]
    for m in ("ag/gemini-4-neon-low", "worker-fast", "frontier-planner", "ag/gemini-4-hydrogen-low"):
        t0 = time.perf_counter()
        try:
            resp = http_json(
                f"{ROUTER_BASE}/chat/completions",
                payload={"model": m, "messages": [{"role": "user", "content": "Reply OK"}], "stream": False, "max_tokens": 12},
                headers=headers, timeout=45,
            )
            ms = round((time.perf_counter() - t0) * 1000)
            lines.append(f"- `{m}`: OK ({ms} ms | `{resp.get('model', '?')}`)")
        except Exception as exc:
            ms = round((time.perf_counter() - t0) * 1000)
            lines.append(f"- `{m}`: ERR ({ms} ms | `{str(exc)[:80]}`)")
    send_message(chat_id, "\n".join(lines))


def show_mcp_status(chat_id: int) -> None:
    secrets = load_secrets()
    ws_count = sum(1 for _ in WORKSPACE_DIR.rglob("*") if _.is_file()) if WORKSPACE_DIR.exists() else 0
    stats = brain_db.get_brain_stats(DB_PATH)
    msg = (
        f"**Status SQLite Brain, MCP & Workspace Cloud:**\n"
        f"- **SQLite Brain (`agent_brain.db`):** `{stats.get('size_mb', 0)} MB` | Soul `{stats.get('soul', 0)}` | Skills `{stats.get('skills', 0)}` | Nomad/Ops `{stats.get('ops_docs', 0)}` | Memories `{stats.get('memories', 0)}`\n"
        f"- **Graphify Knowledge Graph:** `{stats.get('graph_nodes', 0)}` nodes | `{stats.get('graph_edges', 0)}` edges\n"
        f"- **Workspace OET/RMS/Klik:** `{ws_count}` files di `/home/node/workspace`\n"
        f"- **Jira & Confluence (`atklik`):** {'Connected' if secrets.get('ATLASSIAN_API_TOKEN') else 'Missing Token'}\n"
        f"- **GitLab & Git CLI:** {'Connected' if secrets.get('GITLAB_PERSONAL_ACCESS_TOKEN') else 'Missing Token'}\n"
        f"- **Multimodal Engines:** `ffmpeg` + `pypdf` + `mermaid.ink` + `drawio`"
    )
    send_message(chat_id, msg)


def hot_update_bot(chat_id: int) -> None:
    if not check_sandbox_allowed(chat_id):
        return
    msg_id = send_message(chat_id, "⏳ Mengunduh update brain_db, sync_state, & telegram_bot dari GitHub...", raw_plain=True)
    gh_token = os.environ.get("GITHUB_TOKEN", "").strip()
    headers = {"Authorization": f"Bearer {gh_token}"} if gh_token else {}
    updated = []
    try:
        for fname in ("brain_db.py", "sync_state.py", "telegram_bot.py"):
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

        edit_status_message(chat_id, msg_id, f"**Hot-reload sukses!** Updated: `{', '.join(updated)}`. Restarting process (~1 detik)...")
        time.sleep(0.5)
        os.execv(sys.executable, [sys.executable, "/app/telegram_bot.py"])
    except Exception as exc:
        edit_status_message(chat_id, msg_id, f"Hot-update via raw GitHub gagal (`{exc}`). Pastikan `GITHUB_TOKEN` (PAT read) diisi di Render jika repo Private.")


def sync_workspace_cmd(chat_id: int) -> None:
    if not check_sandbox_allowed(chat_id):
        return
    msg_id = send_message(chat_id, "⏳ Sinkronisasi Workspace, Secrets & SQLite Brain dari Private HF Dataset...", raw_plain=True)
    proc = subprocess.run([sys.executable, "/app/sync_state.py", "workspace"], capture_output=True, text=True, timeout=120)
    ws_count = sum(1 for _ in WORKSPACE_DIR.rglob("*") if _.is_file()) if WORKSPACE_DIR.exists() else 0
    stats = brain_db.get_brain_stats(DB_PATH)
    out = (proc.stdout or "") + (proc.stderr or "")
    edit_status_message(chat_id, msg_id, f"**Sync selesai** (`{ws_count}` files | Brain `{stats.get('skills', 0)}` skills, `{stats.get('ops_docs', 0)}` Nomad/Ops)\n```\n{out.strip()[-1200:]}\n```")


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
        active = brain_db.get_chat_model(chat_id, DEFAULT_MODEL, db_path=DB_PATH)
        stats = brain_db.get_brain_stats(DB_PATH)
        send_message(
            chat_id,
            f"**9Router Antigravity Mobile Edition** (`{active}`)\n"
            f"SQLite Brain: `{stats.get('skills', 0)}` Skills | `{stats.get('ops_docs', 0)}` Nomad/Ops | `{stats.get('graph_nodes', 0)}` Graph Nodes\n\n"
            f"**Model & Speed:**\n"
            f"- `/neon` — `ag/gemini-4-neon-low` *(Default super cepat)*\n"
            f"- `/fast` — `worker-fast` *(Neon Medium + Hydrogen)*\n"
            f"- `/planner` — `frontier-planner` *(Claude 5.5 + Carbon `87.3 tok/s`)*\n"
            f"- `/turbo` — `ag/gemini-4-hydrogen-low` *(`21.9 tok/s`)*\n"
            f"- `/bench` — tes SQLite + latency 9Router\n\n"
            f"**Brain, Nomad & Design:**\n"
            f"- `/soul` | `/soul set <key> <val>` — lihat/ubah Soul agent\n"
            f"- `/skills [query]` | `/skill <nama>` — cari/buka 108+ skill\n"
            f"- `/nomad <query>` — cari instan Nomad HCL/Consul/Runbook\n"
            f"- `/graph [query]` — Graphify dependensi + kirim peta HTML interaktif\n"
            f"- `/design <topik>` — buat diagram arsitektur PNG langsung ke chat\n"
            f"- `/mcp` | `/syncworkspace` | `/update` | `/reset`\n\n"
            f"**Multimodal & Sandbox:**\n"
            f"Kirim langsung **Foto, Video, Voice Note, PDF, DOCX, XLSX, atau Kode**!\n"
            f"`/run <cmd>` | `/bg <cmd>` | `/jobs` | `/log <id>` | `/kill <id>`",
        )
        return

    if text == "/neon":
        brain_db.set_chat_model(chat_id, "ag/gemini-4-neon-low", db_path=DB_PATH)
        send_message(chat_id, "Model -> `ag/gemini-4-neon-low` (fast default)")
        return

    if text == "/fast":
        brain_db.set_chat_model(chat_id, "worker-fast", db_path=DB_PATH)
        send_message(chat_id, "Model -> `worker-fast`")
        return

    if text == "/planner":
        brain_db.set_chat_model(chat_id, "frontier-planner", db_path=DB_PATH)
        send_message(chat_id, "Model -> `frontier-planner` (Claude 5.5 / Carbon)")
        return

    if text == "/turbo":
        brain_db.set_chat_model(chat_id, "ag/gemini-4-hydrogen-low", db_path=DB_PATH)
        send_message(chat_id, "Model -> `ag/gemini-4-hydrogen-low`")
        return

    if text == "/bench":
        send_message(chat_id, "⏳ Menjalankan SQLite + 9Router benchmark...", raw_plain=True)
        run_bench(chat_id)
        return

    if text in ("/mcp", "/brain"):
        show_mcp_status(chat_id)
        return

    if text == "/update":
        hot_update_bot(chat_id)
        return

    if text == "/syncworkspace":
        sync_workspace_cmd(chat_id)
        return

    if text == "/soul":
        rows = brain_db.list_soul(db_path=DB_PATH)
        lines = ["**Agent Soul (`agent_brain.db`):**"] + [f"- **{r['key']}:** {r['value']}" for r in rows]
        send_message(chat_id, "\n".join(lines))
        return

    if text.startswith("/soul set "):
        if not check_sandbox_allowed(chat_id):
            return
        rest = text[len("/soul set "):].strip()
        parts = rest.split(" ", 1)
        if len(parts) == 2:
            brain_db.set_soul(parts[0], parts[1], db_path=DB_PATH)
            send_message(chat_id, f"Agent Soul `{parts[0]}` berhasil disimpan permanen.")
        else:
            send_message(chat_id, "Format: `/soul set <key> <nilai>`")
        return

    if text == "/skills" or text.startswith("/skills "):
        q = text[len("/skills"):].strip()
        hits = brain_db.search_skills(q, limit=15, db_path=DB_PATH)
        lines = [f"**Skills SQLite ({len(hits)} hasil):**"] + [f"- `{h['name']}` ({h['source']}) — {h['description'][:90]}" for h in hits]
        send_message(chat_id, "\n".join(lines))
        return

    if text.startswith("/skill "):
        sk = brain_db.get_skill(text.split(" ", 1)[1].strip(), db_path=DB_PATH)
        send_message(chat_id, f"**Skill: `{sk['name']}`**\n{sk['description']}\n\n{sk['content'][:3200]}" if sk else "Skill tidak ditemukan.")
        return

    if text.startswith("/nomad "):
        q = text.split(" ", 1)[1].strip()
        send_message(chat_id, tool_ops_search(q, full_doc=False))
        return

    if text == "/graph" or text.startswith("/graph "):
        q = text[len("/graph"):].strip()
        g = brain_db.graph_query(q, depth=2, db_path=DB_PATH)
        html_bytes = brain_db.export_graph_html(title=f"Graphify: {q or 'OET & RMS'}", filter_query=q, db_path=DB_PATH)
        fname = f"graphify_{re.sub(r'[^a-zA-Z0-9_-]+', '_', q or 'full')[:32]}.html"
        send_document_bytes(chat_id, html_bytes, fname, caption=f"Graphify Map ({len(g['nodes'])} nodes, {len(g['edges'])} edges)")
        gods = ", ".join(f"`{gn['label']}`({gn['degree']})" for gn in g.get("god_nodes", [])[:6])
        send_message(chat_id, f"**Graphify `{q or 'ALL'}`:** `{len(g['nodes'])}` nodes, `{len(g['edges'])}` edges.\n**God Nodes:** {gods}")
        return

    if text.startswith("/design "):
        topic = text.split(" ", 1)[1].strip()
        status_msg_id = send_message(chat_id, "🎨 Merancang diagram arsitektur...", raw_plain=True)
        design_prompt = (
            f"Buatkan diagram arsitektur Mermaid yang jelas, rapi, dan akurat untuk: {topic}. "
            f"Jika menyangkut OET/RMS/Nomad/Consul, cek dulu faktanya dengan `ops_search` atau `graphify_tool`, "
            f"lalu WAJIB panggil tool `render_diagram` (diagram_type='mermaid') agar PNG langsung terkirim ke Telegram."
        )
        reply = ask_9router(chat_id, design_prompt, status_msg_id=status_msg_id, enable_tools=True)
        edit_status_message(chat_id, status_msg_id, reply)
        return

    if text.startswith("/model "):
        new_model = text.split(" ", 1)[1].strip()
        if new_model:
            brain_db.set_chat_model(chat_id, new_model, db_path=DB_PATH)
            send_message(chat_id, f"Model -> `{new_model}`")
        return

    if text == "/reset":
        brain_db.clear_chat_history(chat_id, db_path=DB_PATH)
        send_message(chat_id, "Riwayat chat di SQLite dibersihkan.")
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
            lines = ["**Sandbox Background Jobs:**"] + [f"- **#{jid}** [{j['status']}] ({round(time.time()-j['started'])}s) `{j['cmd'][:60]}`" for jid, j in sorted(jobs.items())]
        send_message(chat_id, "\n".join(lines))
        return

    if text.startswith("/log "):
        if not check_sandbox_allowed(chat_id):
            return
        try:
            jid = int(text.split(" ", 1)[1].strip())
            lf = SANDBOX_LOGS / f"job_{jid}.log"
            content = lf.read_text(encoding="utf-8", errors="replace").strip() if lf.exists() else "(log not found)"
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

    # Multimodal or Agentic Text Chat
    status_msg_id = send_message(chat_id, "⏳ Memproses...", raw_plain=True)
    stop_typing = threading.Event()
    t_type = threading.Thread(target=keep_typing, args=(chat_id, stop_typing), daemon=True)
    t_type.start()
    try:
        has_media = any(msg.get(k) for k in ("photo", "document", "voice", "audio", "video", "video_note", "animation"))
        if has_media:
            edit_status_message(chat_id, status_msg_id, "📎 Memproses media (optimasi cepat)...", raw_plain=True)
            user_content, summary, tools_flag = build_multimodal_input(msg)
            if user_content is None:
                edit_status_message(chat_id, status_msg_id, "Media tidak dikenali.", raw_plain=True)
                return
            reply = ask_9router(chat_id, user_content, history_summary=summary, status_msg_id=status_msg_id, enable_tools=tools_flag)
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
    print(f"[tg-bot] Starting Antigravity Mobile Edition -> {ROUTER_BASE} (default: {DEFAULT_MODEL})", flush=True)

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
