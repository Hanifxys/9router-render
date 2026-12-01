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
- Autonomous Tool-Calling (19 native tools + 7 SQLite Subagents, zero extra Node RAM):
  ops_search, graphify_tool, render_diagram, skill_tool, soul_memory_tool,
  workspace_list/search/read_file, jira_api, confluence_api, gitlab_api, git_exec,
  sandbox_exec, web_search, read_web_or_social, summarize_video_or_youtube,
  external_http_probe, delegate_subagents, manage_subagents
- Built-in 24/7 Public Edge Keep-Alive + Instant Hot-Reload (/update)
"""
import base64
import concurrent.futures
import html
import importlib.util
import io
import ipaddress
import json
import os
import re
import shlex
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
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
DEFAULT_MODEL = os.environ.get("TELEGRAM_DEFAULT_MODEL", "yuuhu-auto").strip() or "yuuhu-auto"
MAX_HISTORY = 12
MAX_TOOL_ITERATIONS = 10
MAX_SUBAGENT_ITERATIONS = 6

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

_KA_BASE = (os.environ.get("KEEP_ALIVE_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "https://ninerouter-private-gateway.onrender.com").strip().rstrip("/")
PUBLIC_KEEPALIVE_URL = _KA_BASE if _KA_BASE.endswith("/login") else f"{_KA_BASE}/login"

state_lock = threading.Lock()
jobs: dict[int, dict] = {}
job_counter = 0
keepalive_state = {"ok": 0, "err": 0, "last_code": 0, "last_ms": 0, "last_time": "never", "last_error": ""}

BOT_START_TS = time.time()
SANDBOX_SEM = threading.Semaphore(2)
FFMPEG_SEM = threading.Semaphore(1)
FAILOVER_MODELS = (
    "yuuhu-auto",
    "gemini/gemini-2.5-flash",
    "vengetic/nemotron-3.5-super-vl:free",
    "oc/deepseek-v4.1-flash-free",
    "oc/mimo-v2.6-flash-free",
)

_PROVIDER_FAILOVER_MARKERS = (
    "failed_precondition",
    "location is not supported",
    "not supported for the api use",
    "region",
    "quota",
    "rate limit",
    "billing",
    "unauthorized",
    "forbidden",
    "model not found",
    "does not exist",
)

_CACHE_TTL_SECONDS = 120.0
_CACHE_MAX_ITEMS = 64
_EXT_CACHE: dict[str, tuple[float, str]] = {}
_cache_lock = threading.Lock()


def _cache_get(key: str) -> str | None:
    now = time.monotonic()
    with _cache_lock:
        item = _EXT_CACHE.get(key)
        if not item:
            return None
        ts, val = item
        if now - ts > _CACHE_TTL_SECONDS:
            _EXT_CACHE.pop(key, None)
            return None
        return val


def _cache_set(key: str, value: str) -> None:
    if not value:
        return
    now = time.monotonic()
    with _cache_lock:
        if len(_EXT_CACHE) >= _CACHE_MAX_ITEMS:
            oldest = min(_EXT_CACHE.items(), key=lambda kv: kv[1][0])[0]
            _EXT_CACHE.pop(oldest, None)
        _EXT_CACHE[key] = (now, value)


def _get_container_health() -> dict:
    uptime_s = max(0, int(time.time() - BOT_START_TS))
    hrs, rem = divmod(uptime_s, 3600)
    mins, secs = divmod(rem, 60)
    mem_avail_mb = mem_total_mb = rss_mb = None
    try:
        meminfo = Path("/proc/meminfo")
        if meminfo.exists():
            kv = {}
            for line in meminfo.read_text(encoding="utf-8", errors="replace").splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    nums = re.findall(r"\d+", v)
                    if nums:
                        kv[k.strip()] = int(nums[0])
            if "MemTotal" in kv:
                mem_total_mb = round(kv["MemTotal"] / 1024, 1)
            if "MemAvailable" in kv:
                mem_avail_mb = round(kv["MemAvailable"] / 1024, 1)
        status_p = Path("/proc/self/status")
        if status_p.exists():
            m = re.search(r"VmRSS:\s+(\d+)\s+kB", status_p.read_text(encoding="utf-8", errors="replace"))
            if m:
                rss_mb = round(int(m.group(1)) / 1024, 1)
    except Exception:
        pass
    with state_lock:
        ka = dict(keepalive_state)
        active_jobs = sum(1 for j in jobs.values() if j.get("status") == "RUNNING")
    return {
        "uptime": f"{hrs}h {mins}m {secs}s",
        "mem_total_mb": mem_total_mb,
        "mem_avail_mb": mem_avail_mb,
        "rss_mb": rss_mb,
        "active_jobs": active_jobs,
        "keepalive": ka,
    }


def load_secrets() -> dict:
    data: dict = {}
    if SECRETS_FILE.exists():
        try:
            loaded = json.loads(SECRETS_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data.update(loaded)
        except Exception:
            pass
    # Allow Render Environment Variables to supply or override integration secrets
    env_keys = (
        "ATLASSIAN_USER_EMAIL",
        "ATLASSIAN_EMAIL",
        "ATLASSIAN_API_TOKEN",
        "ATLASSIAN_SITE_NAME",
        "ATLASSIAN_BASE_URL",
        "CONFLUENCE_HOST_URL",
        "GITLAB_PERSONAL_ACCESS_TOKEN",
        "GITLAB_TOKEN",
        "GITLAB_API_URL",
        "NOCODB_BASE_URL",
        "NOCODB_API_TOKEN",
    )
    for k in env_keys:
        val = os.environ.get(k, "").strip()
        if val:
            data[k] = val
    if not data.get("ATLASSIAN_USER_EMAIL") and data.get("ATLASSIAN_EMAIL"):
        data["ATLASSIAN_USER_EMAIL"] = data["ATLASSIAN_EMAIL"]
    if not data.get("GITLAB_PERSONAL_ACCESS_TOKEN") and data.get("GITLAB_TOKEN"):
        data["GITLAB_PERSONAL_ACCESS_TOKEN"] = data["GITLAB_TOKEN"]
    if not data.get("CONFLUENCE_HOST_URL") and data.get("ATLASSIAN_BASE_URL"):
        data["CONFLUENCE_HOST_URL"] = data["ATLASSIAN_BASE_URL"]
    return data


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
    email = (secrets.get("ATLASSIAN_USER_EMAIL") or secrets.get("ATLASSIAN_EMAIL") or "").strip()
    token = (secrets.get("ATLASSIAN_API_TOKEN") or "").strip()
    if not email or not token:
        raise ValueError("Atlassian credentials missing (set ATLASSIAN_EMAIL / ATLASSIAN_USER_EMAIL and ATLASSIAN_API_TOKEN)")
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


def tool_nocodb_api(method: str, endpoint: str, body_json: str = "") -> str:
    secrets = load_secrets()
    base = secrets.get("NOCODB_BASE_URL", "https://assets.tools.atklik.xyz").rstrip("/")
    token = secrets.get("NOCODB_API_TOKEN", "").strip()
    if not token:
        raise ValueError("NOCODB_API_TOKEN missing (set NOCODB_API_TOKEN in Render Environment or agent-secrets.json)")
    ep = endpoint.strip()
    url = f"{base}{ep}" if ep.startswith("/api/") else f"{base}/api/v2/{ep.lstrip('/')}"
    payload = json.loads(body_json) if body_json and body_json.strip() else None
    res = http_json(url, payload=payload, headers={"xc-token": token}, method=method.upper(), timeout=30)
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


def tool_sandbox_exec(command: str, timeout_sec: int = 45, cwd: str = "") -> str:
    if not ALLOWED_IDS:
        return "Blocked: sandbox execution requires TELEGRAM_ALLOWED_USER_IDS to be set."
    clean_cwd = (cwd or "").strip()
    if clean_cwd.startswith("workspace/"):
        target_cwd = _safe_resolve(WORKSPACE_DIR, clean_cwd[len("workspace/"):])
    elif clean_cwd == "workspace":
        target_cwd = WORKSPACE_DIR
    elif clean_cwd:
        target_cwd = _safe_resolve(WORKSPACE_DIR, clean_cwd) if (WORKSPACE_DIR / clean_cwd).exists() else _safe_resolve(SANDBOX_DIR, clean_cwd)
    else:
        target_cwd = SANDBOX_DIR
    target_cwd.mkdir(parents=True, exist_ok=True)
    tout = max(5, min(120, int(timeout_sec or 45)))
    run_cmd = f"nice -n 10 sh -c {shlex.quote(command)}" if (os.name != "nt" and shutil.which("nice")) else command
    with SANDBOX_SEM:
        proc = subprocess.run(run_cmd, shell=True, cwd=str(target_cwd), capture_output=True, text=True, timeout=tout)
    out = (proc.stdout or "") + (("\n[stderr]\n" + proc.stderr) if proc.stderr else "")
    return f"exit={proc.returncode} (cwd={target_cwd.name})\n{(out.strip() or '(no output)')[:5500]}"


# ---------------------------------------------------------------------------
# Web Search, Web/Social Reader, & YouTube/Video Summarizer (Pure Stdlib + yt-dlp)
# ---------------------------------------------------------------------------

_WEB_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


def _http_get_text(url: str, headers: dict | None = None, timeout: int = 15, max_bytes: int = 1_500_000) -> tuple[int, str, str]:
    req_headers = {"User-Agent": _WEB_UA, "Accept": "text/html,application/xhtml+xml,application/json,application/xml;q=0.9,*/*;q=0.8"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(max_bytes)
            return resp.status, resp.geturl(), raw.decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        err_body = e.read(16384).decode("utf-8", errors="replace")
        return e.code, url, err_body
    except Exception as exc:
        return 0, url, str(exc)


def _strip_html_readable(raw_html: str) -> str:
    title_m = re.search(r"<title[^>]*>(.*?)</title>", raw_html, flags=re.I | re.DOTALL)
    title = html.unescape(re.sub(r"\s+", " ", title_m.group(1))).strip() if title_m else ""
    cleaned = re.sub(r"<(script|style|noscript|svg|header|footer|nav|aside)[^>]*>.*?</\1>", " ", raw_html, flags=re.I | re.DOTALL)
    cleaned = re.sub(r"</?(p|div|br|li|h[1-6]|tr|section|article|blockquote)[^>]*>", "\n", cleaned, flags=re.I)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in cleaned.splitlines()]
    lines = [ln for ln in lines if ln]
    body = "\n".join(lines)
    return (f"Title: {title}\n\n{body}" if title else body)[:14000]


def _normalize_url(raw_url: str) -> str:
    s = (raw_url or "").strip()
    m = re.search(r"https?://[^\s<>\"'\)\]]+", s)
    if m:
        return m.group(0).rstrip(".,;:")
    if s and "." in s and not s.startswith(("http://", "https://")):
        return "https://" + s
    return s


def _fetch_bing_news_rss(query: str, max_items: int = 6) -> list[dict]:
    rss_url = f"https://www.bing.com/news/search?q={urllib.parse.quote_plus(query)}&format=rss"
    status, _, xml_text = _http_get_text(rss_url, headers={"Accept": "application/rss+xml, application/xml"}, timeout=12)
    if status != 200 or "<item" not in xml_text:
        return []
    items = []
    try:
        root = ET.fromstring(xml_text)
        for item in root.findall("./channel/item")[:max_items]:
            title = (item.findtext("title") or "").strip()
            raw_link = (item.findtext("link") or "").strip()
            target_url = raw_link
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(raw_link).query)
            if qs.get("url"):
                target_url = qs["url"][0]
            pub = (item.findtext("pubDate") or "").strip()
            desc = html.unescape(re.sub(r"<[^>]+>", "", (item.findtext("description") or ""))).strip()
            if title and target_url.startswith("http"):
                items.append({"title": title, "url": target_url, "source": "Bing News", "date": pub, "snippet": desc[:260]})
    except Exception:
        pass
    return items


def _fetch_google_news_rss(query: str, hl: str = "id", gl: str = "ID", max_items: int = 6) -> list[dict]:
    ceid = f"{gl}:{hl.split('-')[0]}"
    rss_url = f"https://news.google.com/rss/search?q={urllib.parse.quote_plus(query)}&hl={hl}&gl={gl}&ceid={ceid}"
    status, _, xml_text = _http_get_text(rss_url, headers={"Accept": "application/rss+xml, application/xml"}, timeout=12)
    if status != 200 or "<item" not in xml_text:
        return []
    items = []
    try:
        root = ET.fromstring(xml_text)
        for item in root.findall("./channel/item")[:max_items]:
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            pub = (item.findtext("pubDate") or "").strip()
            src_el = item.find("source")
            src_name = (src_el.text or "").strip() if src_el is not None else "Google News"
            if title and link:
                items.append({"title": title, "url": link, "source": src_name, "date": pub, "snippet": ""})
    except Exception:
        pass
    return items


def _fetch_ddg_html(query: str, max_items: int = 6) -> list[dict]:
    ddg_url = f"https://html.duckduckgo.com/html/?q={urllib.parse.quote_plus(query)}"
    status, _, body = _http_get_text(ddg_url, timeout=12)
    low = body.lower()
    if status != 200 or "anomaly-modal" in low or "g-recaptcha" in low or "cf-turnstile" in low:
        return []
    links = re.findall(r'<a[^>]*class="[^"]*result__a[^"]*"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', body, flags=re.I | re.S)
    snippets = re.findall(r'<(?:a|div)[^>]*class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</(?:a|div)>', body, flags=re.I | re.S)
    results = []
    for idx, (href, raw_title) in enumerate(links[:max_items]):
        target = html.unescape(href)
        if "uddg=" in target:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(target).query)
            if "uddg" in qs and qs["uddg"]:
                target = qs["uddg"][0]
        elif target.startswith("//"):
            target = "https:" + target
        title = html.unescape(re.sub(r"<[^>]+>", "", raw_title)).strip()
        snip = html.unescape(re.sub(r"<[^>]+>", "", snippets[idx])).strip() if idx < len(snippets) else ""
        if title and target.startswith("http"):
            results.append({"title": title, "url": target, "source": "Web", "date": "", "snippet": snip})
    return results


def _fetch_wikipedia_opensearch(query: str, lang: str = "id", limit: int = 4) -> list[dict]:
    api = f"https://{lang}.wikipedia.org/w/api.php?action=opensearch&search={urllib.parse.quote_plus(query)}&limit={limit}&format=json"
    status, _, raw = _http_get_text(api, headers={"User-Agent": "9RouterBot/2.0 (Telegram Agent)"}, timeout=8)
    if status != 200:
        return []
    try:
        arr = json.loads(raw)
        titles, descs, urls = arr[1], arr[2], arr[3]
        return [
            {"title": t, "url": u, "source": f"Wikipedia ({lang})", "date": "", "snippet": d}
            for t, d, u in zip(titles, descs, urls) if u
        ]
    except Exception:
        return []


def tool_web_search(query: str, max_results: int = 8) -> str:
    q = (query or "").strip()
    if not q:
        return "Error: query pencarian kosong."
    limit = max(1, min(12, int(max_results or 8)))
    cache_key = f"ws:{q.lower()}:{limit}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    combined: list[dict] = []
    seen_urls: set[str] = set()

    def _add(rows: list[dict]) -> None:
        for r in rows:
            u = r.get("url", "")
            if u and u not in seen_urls and len(combined) < limit:
                seen_urls.add(u)
                combined.append(r)

    _add(_fetch_bing_news_rss(q, max_items=min(limit, 5)))
    _add(_fetch_ddg_html(q, max_items=min(limit, 6)))
    if len(combined) < 4:
        _add(_fetch_google_news_rss(q, hl="id", gl="ID", max_items=min(limit, 4)))
    if len(combined) < 4:
        _add(_fetch_google_news_rss(q, hl="en-US", gl="US", max_items=min(limit, 4)))
    if len(combined) < 3:
        _add(_fetch_wikipedia_opensearch(q, lang="id", limit=3))
        _add(_fetch_wikipedia_opensearch(q, lang="en", limit=3))

    if not combined:
        return f"Tidak ditemukan hasil web untuk query: '{q}'. Coba kata kunci yang lebih singkat atau langsung kirim URL spesifik."

    lines = [f"Hasil Pencarian Web/Google untuk: '{q}' ({len(combined)} hasil):\n"]
    for i, item in enumerate(combined, start=1):
        meta = " | ".join(x for x in (item.get("source"), item.get("date")) if x)
        lines.append(f"{i}. {item['title']}")
        if meta:
            lines.append(f"   Sumber: {meta}")
        lines.append(f"   URL: {item['url']}")
        if item.get("snippet"):
            lines.append(f"   Cuplikan: {item['snippet'][:280]}")
    lines.append("\nTip: Gunakan tool `read_web_or_social` pada URL di atas untuk membaca isi lengkap artikel, atau `summarize_video_or_youtube` jika URL-nya video/YouTube.")
    out = "\n".join(lines)[:6500]
    _cache_set(cache_key, out)
    return out


def _fetch_fxtwitter(url: str) -> dict | None:
    m = re.search(r"(?:x\.com|twitter\.com|fxtwitter\.com|vxtwitter\.com)/([^/]+)/status/(\d+)", url, flags=re.I)
    if not m:
        return None
    user, status_id = m.group(1) or "i", m.group(2)

    for api_base in (f"https://api.fxtwitter.com/{user}/status/{status_id}", f"https://api.vxtwitter.com/{user}/status/{status_id}"):
        status, _, body = _http_get_text(api_base, headers={"Accept": "application/json", "User-Agent": "Mozilla/5.0"}, timeout=15)
        if status != 200 or not body.strip().startswith("{"):
            continue
        try:
            data = json.loads(body)
        except Exception:
            continue

        if "tweet" in data and isinstance(data["tweet"], dict):
            tw = data["tweet"]
            author = tw.get("author") or {}
            media = tw.get("media") or {}
            videos = [v.get("url") for v in (media.get("videos") or []) if v.get("url")]
            photos = [p.get("url") for p in (media.get("photos") or []) if p.get("url")]
            art = tw.get("article") or {}
            art_blocks = []
            for blk in ((art.get("content") or {}).get("blocks") or []):
                txt = (blk.get("text") or "").strip()
                if txt:
                    art_blocks.append(txt)
            quote = tw.get("quote") or {}
            q_media = quote.get("media") or {}
            if not videos and q_media:
                videos = [v.get("url") for v in (q_media.get("videos") or []) if v.get("url")]
            return {
                "author": author.get("name") or user,
                "handle": author.get("screen_name") or user,
                "created_at": tw.get("created_at", ""),
                "text": tw.get("text", ""),
                "article_title": art.get("title", ""),
                "article_text": "\n".join(art_blocks) or art.get("preview_text", ""),
                "quote_text": quote.get("text", ""),
                "videos": videos,
                "photos": photos,
                "likes": tw.get("likes", 0),
                "retweets": tw.get("retweets", 0),
            }

        if "user_screen_name" in data or "text" in data:
            videos = [m_item.get("url") for m_item in (data.get("media_extended") or []) if m_item.get("type") in ("video", "gif") and m_item.get("url")]
            photos = [m_item.get("url") for m_item in (data.get("media_extended") or []) if m_item.get("type") == "image" and m_item.get("url")]
            return {
                "author": data.get("user_name") or user,
                "handle": data.get("user_screen_name") or user,
                "created_at": data.get("date", ""),
                "text": data.get("text", ""),
                "article_title": "",
                "article_text": "",
                "quote_text": (data.get("qrt") or {}).get("text", ""),
                "videos": videos,
                "photos": photos,
                "likes": data.get("likes", 0),
                "retweets": data.get("retweets", 0),
            }
    return None


def _read_reddit_json(url: str) -> str | None:
    parsed = urllib.parse.urlparse(url)
    clean = f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/") + ".json?limit=15"
    status, _, body = _http_get_text(clean, headers={"User-Agent": "9RouterAgent/2.0 (Telegram Reader)", "Accept": "application/json"}, timeout=15)
    if status != 200 or not body.strip().startswith("["):
        return None
    try:
        arr = json.loads(body)
        post = arr[0]["data"]["children"][0]["data"]
        lines = [
            f"Reddit r/{post.get('subreddit', '')} | u/{post.get('author', '')} (Score: {post.get('score', 0)})",
            f"Title: {post.get('title', '')}",
        ]
        if post.get("selftext"):
            lines.append(f"\nBody:\n{post['selftext'][:6000]}")
        if post.get("url_overridden_by_dest"):
            lines.append(f"Linked URL: {post['url_overridden_by_dest']}")
        rvid = ((post.get("media") or {}).get("reddit_video") or {}).get("fallback_url")
        if rvid:
            lines.append(f"Direct Video URL: {rvid}")
        comments = []
        for c in (arr[1]["data"]["children"][:10] if len(arr) > 1 else []):
            cd = c.get("data") or {}
            if cd.get("body"):
                comments.append(f"- u/{cd.get('author', '?')} ({cd.get('score', 0)}): {cd['body'][:450]}")
        if comments:
            lines.append("\nTop Comments:\n" + "\n".join(comments))
        return "\n".join(lines)[:12000]
    except Exception:
        return None


def tool_read_web_or_social(url: str) -> str:
    clean_url = _normalize_url(url)
    if not clean_url.startswith("http"):
        return f"URL tidak valid: {url}"

    cache_key = f"rws:{clean_url}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    host = urllib.parse.urlparse(clean_url).netloc.lower()
    path_low = urllib.parse.urlparse(clean_url).path.lower()

    if any(d in host for d in ("youtube.com", "youtu.be", "youtube-nocookie.com")):
        return tool_summarize_video_or_youtube(clean_url)

    if "video.twimg.com" in host or path_low.endswith((".mp4", ".webm", ".mov", ".m3u8")):
        return tool_summarize_video_or_youtube(clean_url)

    if any(d in host for d in ("x.com", "twitter.com", "fxtwitter.com", "vxtwitter.com")):
        tw = _fetch_fxtwitter(clean_url)
        if tw:
            parts = [
                f"Postingan X oleh {tw['author']} (@{tw['handle']}) | {tw['created_at']} | Likes: {tw['likes']} | Reposts: {tw['retweets']}",
                f"\nTeks:\n{tw['text'] or '(tanpa teks)'}",
            ]
            if tw.get("article_title") or tw.get("article_text"):
                parts.append(f"\n[X Article: {tw.get('article_title')}]\n{tw.get('article_text', '')[:7000]}")
            if tw.get("quote_text"):
                parts.append(f"\n[Quoted Post]\n{tw['quote_text']}")
            if tw.get("videos"):
                parts.append("\nVideo terlampir:\n" + "\n".join(tw["videos"]) + "\n(Jika user ingin tahu isi videonya, langsung panggil `summarize_video_or_youtube` pada URL video di atas.)")
            if tw.get("photos"):
                parts.append("\nFoto terlampir:\n" + "\n".join(tw["photos"]))
            out = "\n".join(parts)[:12000]
            _cache_set(cache_key, out)
            return out

    if "reddit.com" in host:
        red = _read_reddit_json(clean_url)
        if red:
            _cache_set(cache_key, red)
            return red

    # Primary clean markdown extraction via r.jina.ai (12s fast timeout)
    jina_url = f"https://r.jina.ai/{clean_url}"
    st, _, jina_body = _http_get_text(jina_url, headers={"Accept": "text/markdown, text/plain", "X-Return-Format": "markdown"}, timeout=12)
    low_j = jina_body.lower()
    if st == 200 and len(jina_body.strip()) >= 180 and not any(g in low_j[:1200] for g in ("verify you are human", "just a moment...", "enable javascript and cookies")):
        out = f"URL: {clean_url}\n\n{jina_body.strip()[:12000]}"
        _cache_set(cache_key, out)
        return out

    # Direct HTML fetch fallback
    st2, final_url, html_body = _http_get_text(clean_url, timeout=15)
    if st2 == 0:
        return f"Gagal menghubungi {clean_url}: {html_body[:300]}"
    if st2 in (401, 403, 429):
        return f"Akses ke {clean_url} diblokir oleh situs tujuan (HTTP {st2} / proteksi anti-bot). Situs tersebut tidak mengizinkan pengambilan konten otomatis."
    if st2 >= 400:
        return f"Gagal membuka {clean_url}: HTTP {st2}"
    low_h = html_body.lower()
    if any(g in low_h[:2500] for g in ("cf-turnstile", "g-recaptcha", "verify you are human", "just a moment...")):
        return f"Situs {clean_url} memunculkan verifikasi anti-bot/CAPTCHA sehingga konten tidak bisa diambil otomatis."
    out = f"URL: {final_url}\n\n{_strip_html_readable(html_body)[:12000]}"
    _cache_set(cache_key, out)
    return out


def _extract_youtube_id(url: str) -> str | None:
    patterns = (
        r"(?:youtube\.com/watch\?.*?v=|youtu\.be/|youtube\.com/shorts/|youtube\.com/live/|youtube\.com/embed/)([A-Za-z0-9_-]{11})",
    )
    for pat in patterns:
        m = re.search(pat, url)
        if m:
            return m.group(1)
    return None


def _fetch_youtube_transcript(video_id: str) -> str | None:
    if importlib.util.find_spec("youtube_transcript_api") is None:
        return None
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
        entries = None
        if hasattr(YouTubeTranscriptApi, "list"):
            api = YouTubeTranscriptApi()
            tlist = api.list(video_id)
            picked = None
            try:
                picked = tlist.find_transcript(["id", "en"])
            except Exception:
                for tr in tlist:
                    picked = tr
                    break
            if picked is not None:
                entries = list(picked.fetch())
        else:
            try:
                entries = YouTubeTranscriptApi.get_transcript(video_id, languages=["id", "en"])
            except Exception:
                tlist = YouTubeTranscriptApi.list_transcripts(video_id)
                for tr in tlist:
                    entries = tr.fetch()
                    break

        if not entries:
            return None
        lines = []
        last_bucket = -60
        for item in entries:
            txt = (getattr(item, "text", None) if not isinstance(item, dict) else item.get("text")) or ""
            start = float((getattr(item, "start", 0) if not isinstance(item, dict) else item.get("start", 0)) or 0)
            txt = re.sub(r"\s+", " ", html.unescape(txt)).strip()
            if not txt:
                continue
            if start - last_bucket >= 45:
                mm, ss = divmod(int(start), 60)
                lines.append(f"\n[{mm:02d}:{ss:02d}] {txt}")
                last_bucket = int(start)
            else:
                lines.append(txt)
        joined = " ".join(lines).replace(" \n[", "\n[").strip()
        return joined[:14000] if len(joined) >= 40 else None
    except Exception:
        return None


def _parse_srt_or_vtt(raw_text: str) -> str:
    cleaned_lines = []
    seen = set()
    for line in raw_text.splitlines():
        s = line.strip()
        if not s or s.isdigit() or "-->" in s or s.startswith(("WEBVTT", "Kind:", "Language:")):
            continue
        s = re.sub(r"<[^>]+>", "", s).strip()
        if s and s not in seen:
            seen.add(s)
            cleaned_lines.append(s)
    return " ".join(cleaned_lines)[:14000]


def _internal_multimodal_summarize(prompt_text: str, frames: list[bytes], wav_bytes: bytes | None) -> str:
    headers = {"Authorization": f"Bearer {ROUTER_API_KEY}"} if ROUTER_API_KEY else {}
    content: list[dict] = [{"type": "text", "text": prompt_text}]
    for fb in frames[:4]:
        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{base64.b64encode(fb).decode('ascii')}"}})
    if wav_bytes:
        content.append({"type": "image_url", "image_url": {"url": f"data:audio/wav;base64,{base64.b64encode(wav_bytes).decode('ascii')}"}})

    models_to_try = [DEFAULT_MODEL]
    for fb in ("gemini/gemini-2.5-flash", "vengetic/nemotron-3.5-super-vl:free"):
        if fb not in models_to_try:
            models_to_try.append(fb)

    last_err = ""
    for m in models_to_try:
        try:
            resp = http_json(
                f"{ROUTER_BASE}/chat/completions",
                payload={"model": m, "messages": [{"role": "user", "content": content}], "stream": False},
                headers=headers,
                timeout=120,
            )
            txt = ((resp.get("choices") or [{}])[0].get("message", {}).get("content") or "").strip()
            if txt:
                return txt
        except Exception as exc:
            last_err = str(exc)
    return f"Gagal merangkum multimodal audio/frame video ({last_err})."


def tool_summarize_video_or_youtube(url: str, focus: str = "") -> str:
    clean_url = _normalize_url(url)
    if not clean_url.startswith("http"):
        return f"URL video tidak valid: {url}"
    task_focus = (focus or "").strip() or "Jelaskan secara garis besar dan rangkum lengkap seluruh pembicaraan, poin penting, serta kesimpulan video ini dalam Bahasa Indonesia."

    meta_notes: list[str] = []
    media_url = clean_url
    host = urllib.parse.urlparse(clean_url).netloc.lower()

    # 1. Resolve X/Twitter status URLs to tweet context + direct video.twimg.com MP4
    if any(d in host for d in ("x.com", "twitter.com", "fxtwitter.com", "vxtwitter.com")):
        tw = _fetch_fxtwitter(clean_url)
        if tw:
            meta_notes.append(f"Postingan X: {tw['author']} (@{tw['handle']}) — \"{tw['text']}\"")
            if tw.get("videos"):
                media_url = tw["videos"][0]
            else:
                art = f"\n\nArtikel X ({tw.get('article_title', '')}):\n{tw.get('article_text', '')}" if tw.get("article_text") else ""
                return f"Postingan X ini tidak memiliki video, berikut teks lengkapnya:\n{chr(10).join(meta_notes)}{art}"[:12000]

    # 2. Fast YouTube transcript path (<2s, zero video download)
    yt_id = _extract_youtube_id(media_url)
    if yt_id:
        oembed_status, _, oembed_raw = _http_get_text(
            f"https://www.youtube.com/oembed?url={urllib.parse.quote_plus(f'https://www.youtube.com/watch?v={yt_id}')}&format=json",
            timeout=8,
        )
        if oembed_status == 200 and oembed_raw.strip().startswith("{"):
            try:
                om = json.loads(oembed_raw)
                meta_notes.append(f"Judul YouTube: {om.get('title', '')} | Channel: {om.get('author_name', '')}")
            except Exception:
                pass
        transcript = _fetch_youtube_transcript(yt_id)
        if transcript:
            header = "\n".join(meta_notes) if meta_notes else f"YouTube ID: {yt_id}"
            return f"[YOUTUBE TRANSCRIPT]\n{header}\n\n{transcript}\n\n[INSTRUKSI: Langsung rangkum lengkap transkrip di atas sesuai permintaan user: {task_focus}]"[:14500]

    # 3. Multimodal Audio + Visual Keyframe Extraction (yt-dlp + ffmpeg -> 9Router Gemini Vision/Audio)
    tag = uuid.uuid4().hex[:10]
    tmp_dir = Path(tempfile.gettempdir())
    dl_prefix = str(tmp_dir / f"vid_sum_{tag}")
    wav_path = tmp_dir / f"vid_aud_{tag}.wav"
    frame_pattern = str(tmp_dir / f"vid_frm_{tag}_%d.jpg")
    local_media: Path | None = None
    try:
        ytdlp_bin = shutil.which("yt-dlp") or ("/opt/venv/bin/yt-dlp" if Path("/opt/venv/bin/yt-dlp").exists() else None)
        path_low = urllib.parse.urlparse(media_url).path.lower()
        is_direct_media = "video.twimg.com" in media_url.lower() or path_low.endswith((".mp4", ".webm", ".mov", ".m4a", ".mp3", ".wav"))

        # Try yt-dlp subtitles first on YouTube if youtube-transcript-api failed
        if yt_id and ytdlp_bin:
            subprocess.run(
                [ytdlp_bin, "--skip-download", "--write-auto-subs", "--write-subs", "--sub-langs", "id.*,en.*", "--sub-format", "vtt", "--socket-timeout", "12", "-o", f"{dl_prefix}.%(ext)s", media_url],
                capture_output=True, text=True, timeout=25,
            )
            for sub_file in tmp_dir.glob(f"vid_sum_{tag}*.vtt"):
                parsed_sub = _parse_srt_or_vtt(sub_file.read_text(encoding="utf-8", errors="replace"))
                if len(parsed_sub) >= 60:
                    header = "\n".join(meta_notes) if meta_notes else f"YouTube ID: {yt_id}"
                    return f"[YOUTUBE SUBTITLES]\n{header}\n\n{parsed_sub}\n\n[INSTRUKSI: Langsung rangkum lengkap subtitle di atas sesuai permintaan user: {task_focus}]"[:14500]

        # Download compact MP4/audio when URL is a webpage (TikTok/IG/Reddit/captionless YouTube)
        if not is_direct_media and ytdlp_bin:
            subprocess.run(
                [
                    ytdlp_bin, "--no-playlist", "--max-filesize", "25M", "--socket-timeout", "15",
                    "-f", "worst[ext=mp4][height>=240]/best[filesize<25M]/bestaudio[filesize<25M]/worst",
                    "-o", f"{dl_prefix}.%(ext)s", media_url,
                ],
                capture_output=True, text=True, timeout=60,
            )
            for cand in sorted(tmp_dir.glob(f"vid_sum_{tag}.*")):
                if cand.suffix.lower() not in (".vtt", ".srt", ".part") and cand.stat().st_size > 1024:
                    local_media = cand
                    break

        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            return f"FFmpeg tidak tersedia di environment ini sehingga audio video `{media_url}` belum bisa diekstrak."

        # Download direct .mp4 into temp dir so ffprobe + ffmpeg only fetch once and never drop HTTP streams
        if local_media is None:
            direct_dl = Path(f"{dl_prefix}.mp4")
            try:
                req = urllib.request.Request(media_url, headers={"User-Agent": _WEB_UA})
                with urllib.request.urlopen(req, timeout=30) as resp:
                    if resp.status == 200:
                        with open(direct_dl, "wb") as out_f:
                            total = 0
                            while total < 25 * 1024 * 1024:
                                chunk = resp.read(256 * 1024)
                                if not chunk:
                                    break
                                out_f.write(chunk)
                                total += len(chunk)
                        if direct_dl.stat().st_size > 2048:
                            local_media = direct_dl
            except Exception:
                pass

        ff_input = str(local_media) if local_media else media_url
        dur = 60.0
        ffprobe_bin = shutil.which("ffprobe")
        if ffprobe_bin:
            pr = subprocess.run(
                [ffprobe_bin, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", ff_input],
                capture_output=True, text=True, timeout=15,
            )
            try:
                dur = max(1.0, float((pr.stdout or "60").strip()))
            except Exception:
                dur = 60.0

        # Audio capped safely under ~3.0 MB WAV (180s @ 8kHz, or 240s @ 6kHz for longer videos)
        sample_rate = 8000 if dur <= 185 else 6000
        max_secs = 180 if sample_rate == 8000 else 240
        fps_val = min(2.0, 4.0 / max(dur, 2.0))
        with FFMPEG_SEM:
            subprocess.run(
                [ffmpeg_bin, "-y", "-i", ff_input, "-vn", "-t", str(max_secs), "-ar", str(sample_rate), "-ac", "1", str(wav_path)],
                capture_output=True, timeout=45,
            )
            subprocess.run(
                [ffmpeg_bin, "-y", "-i", ff_input, "-vf", f"fps={fps_val:.5f},scale='min(640,iw)':-2", "-frames:v", "4", "-q:v", "5", frame_pattern],
                capture_output=True, timeout=30,
            )
        wav_bytes = wav_path.read_bytes() if (wav_path.exists() and wav_path.stat().st_size > 1024) else None
        frames = []
        for idx in range(1, 5):
            fp = tmp_dir / f"vid_frm_{tag}_{idx}.jpg"
            if fp.exists() and fp.stat().st_size > 0:
                frames.append(fp.read_bytes())

        if not wav_bytes and not frames:
            return f"Tidak berhasil mengambil video/audio dari `{clean_url}` (URL mungkin kedaluwarsa, privat, atau diblokir)."

        meta_str = "\n".join(meta_notes) if meta_notes else f"Video URL: {clean_url}"
        trunc_warn = f" (catatan: audio dianalisis dari {max_secs}s pertama dari total {dur:.0f}s)" if dur > max_secs else ""
        analysis_prompt = (
            f"{task_focus}\n\n"
            f"Metadata:\n{meta_str}\nDurasi: {dur:.1f} detik{trunc_warn}.\n"
            f"Dengarkan audio dan baca teks/slide pada gambar keyframe dengan teliti, lalu tulis rangkuman yang lengkap, akurat, runtut, dan langsung ke inti dalam Bahasa Indonesia."
        )
        summary_text = _internal_multimodal_summarize(analysis_prompt, frames, wav_bytes)
        return f"[VIDEO MULTIMODAL ANALYSIS COMPLETE]\n{meta_str}\nDurasi: {dur:.1f}s ({len(frames)} frames, audio={'ya' if wav_bytes else 'tidak'})\n\n{summary_text}"
    finally:
        wav_path.unlink(missing_ok=True)
        for p in tmp_dir.glob(f"vid_sum_{tag}*"):
            p.unlink(missing_ok=True)
        for idx in range(1, 6):
            (tmp_dir / f"vid_frm_{tag}_{idx}.jpg").unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 24/7 Public Edge Keep-Alive & SSRF-Safe External HTTP/DNS/SSL Probe
# ---------------------------------------------------------------------------

def ping_render_edge_once() -> dict:
    """Ping Render's public external HTTPS URL to keep the 15-min idle timer reset."""
    target = f"{PUBLIC_KEEPALIVE_URL}?_ka={int(time.time())}"
    t0 = time.perf_counter()
    now_str = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())
    try:
        req = urllib.request.Request(
            target,
            headers={"User-Agent": _WEB_UA, "Cache-Control": "no-cache, no-store"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=25) as resp:
            _ = resp.read(256)
            code = int(resp.status)
        ms = round((time.perf_counter() - t0) * 1000)
        with state_lock:
            keepalive_state["ok"] += 1
            keepalive_state["last_code"] = code
            keepalive_state["last_ms"] = ms
            keepalive_state["last_time"] = now_str
            keepalive_state["last_error"] = ""
            snap = dict(keepalive_state)
        return snap
    except urllib.error.HTTPError as e:
        ms = round((time.perf_counter() - t0) * 1000)
        with state_lock:
            keepalive_state["last_code"] = int(e.code)
            keepalive_state["last_ms"] = ms
            keepalive_state["last_time"] = now_str
            if 200 <= e.code < 400:
                keepalive_state["ok"] += 1
                keepalive_state["last_error"] = ""
            else:
                keepalive_state["err"] += 1
                keepalive_state["last_error"] = f"HTTP {e.code}"
            snap = dict(keepalive_state)
        return snap
    except Exception as exc:
        ms = round((time.perf_counter() - t0) * 1000)
        with state_lock:
            keepalive_state["err"] += 1
            keepalive_state["last_code"] = 0
            keepalive_state["last_ms"] = ms
            keepalive_state["last_time"] = now_str
            keepalive_state["last_error"] = str(exc)[:120]
            snap = dict(keepalive_state)
        return snap


def keep_render_awake_loop() -> None:
    """In-process public-edge keepalive every 240s (4m) so Render stays warm 24/7."""
    time.sleep(20)
    while True:
        try:
            snap = ping_render_edge_once()
            if snap.get("ok", 0) <= 2 or snap.get("err", 0) > 0:
                print(
                    f"[keepalive] {PUBLIC_KEEPALIVE_URL} -> HTTP {snap['last_code']} "
                    f"({snap['last_ms']} ms | ok={snap['ok']}, err={snap['err']})",
                    flush=True,
                )
        except Exception as exc:
            print(f"[keepalive] Loop error: {exc}", flush=True)
        time.sleep(240)


_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


def _resolve_and_check_public_host(hostname: str) -> tuple[bool, list[str], str]:
    host = (hostname or "").strip().lower().rstrip(".")
    if not host:
        return False, [], "Hostname kosong"
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".arpa")):
        return False, [], f"Host internal/lokal diblokir: {host}"
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception as exc:
        return False, [], f"DNS lookup gagal untuk '{host}': {exc}"

    ips: list[str] = []
    for info in infos:
        raw_ip = str(info[4][0]).split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(raw_ip)
        except ValueError:
            return False, [], f"IP tidak valid: {raw_ip}"
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
            or (isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NET)
        ):
            return False, [], f"Akses ke IP non-publik diblokir oleh SSRF guard ({raw_ip})"
        if raw_ip not in ips:
            ips.append(raw_ip)

    if not ips:
        return False, [], f"Tidak ada record IP ditemukan untuk '{host}'"
    return True, ips, ""


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urllib.parse.urlparse(newurl)
        if parsed.scheme not in ("http", "https"):
            raise ValueError(f"Blocked redirect scheme: {parsed.scheme}")
        ok, _, reason = _resolve_and_check_public_host(parsed.hostname or "")
        if not ok:
            raise ValueError(reason)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def tool_external_http_probe(target: str, mode: str = "http") -> str:
    raw = (target or "").strip()
    if not raw:
        return "Error: target URL atau hostname kosong."
    url = raw if raw.startswith(("http://", "https://")) else f"https://{raw}"
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname or ""
    ok, ips, reason = _resolve_and_check_public_host(host)
    if not ok:
        return f"Blocked by SSRF guard: {reason}"

    m = (mode or "http").strip().lower()
    cache_key = f"probe:{m}:{url}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    if m in ("ssl_dns", "ssl", "dns", "tls"):
        port = parsed.port or 443
        t0 = time.perf_counter()
        lines = [
            f"Target: {host}:{port}",
            f"Public DNS IPs: {', '.join(ips[:8])}",
        ]
        try:
            ctx = ssl.create_default_context()
            with socket.create_connection((host, port), timeout=10) as sock:
                with ctx.wrap_socket(sock, server_hostname=host) as ssock:
                    cert = ssock.getpeercert() or {}
                    ms = round((time.perf_counter() - t0) * 1000)
                    subj = dict(x[0] for x in cert.get("subject", ()))
                    issuer = dict(x[0] for x in cert.get("issuer", ()))
                    sans = [v for k, v in cert.get("subjectAltName", ()) if k == "DNS"][:8]
                    lines.extend([
                        f"TLS Version: {ssock.version()} ({ms} ms)",
                        f"Subject CN: {subj.get('commonName', '-')}",
                        f"Issuer: {issuer.get('organizationName', issuer.get('commonName', '-'))}",
                        f"Valid From: {cert.get('notBefore', '-')}",
                        f"Valid Until (notAfter): {cert.get('notAfter', '-')}",
                        f"SANs: {', '.join(sans) if sans else '-'}",
                    ])
        except Exception as exc:
            lines.append(f"TLS/SSL check note: {exc}")
        out = "\n".join(lines)
        _cache_set(cache_key, out)
        return out

    t0 = time.perf_counter()
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    req = urllib.request.Request(
        url,
        headers={"User-Agent": _WEB_UA, "Accept": "application/json, text/html, text/plain, */*;q=0.8"},
        method="GET",
    )
    try:
        with opener.open(req, timeout=15) as resp:
            raw_bytes = resp.read(128 * 1024)
            ms = round((time.perf_counter() - t0) * 1000)
            ctype = resp.headers.get("Content-Type", "")
            server = resp.headers.get("Server", "-")
            text_body = raw_bytes.decode("utf-8", errors="replace")
            if "json" in ctype.lower() or text_body.lstrip().startswith(("{", "[")):
                try:
                    pretty = json.dumps(json.loads(text_body), ensure_ascii=False, indent=2)
                    preview = pretty[:5200]
                except Exception:
                    preview = text_body[:5200]
            elif "html" in ctype.lower():
                preview = _strip_html_readable(text_body)[:5200]
            else:
                preview = text_body[:5200]
            out = (
                f"HTTP {resp.status} ({ms} ms) | Final URL: {resp.geturl()}\n"
                f"Public IPs: {', '.join(ips[:4])} | Server: {server} | Content-Type: {ctype}\n\n"
                f"{preview}"
            )[:6500]
            _cache_set(cache_key, out)
            return out
    except urllib.error.HTTPError as e:
        ms = round((time.perf_counter() - t0) * 1000)
        err_preview = e.read(4096).decode("utf-8", errors="replace")
        return f"HTTP {e.code} ({ms} ms) | URL: {url} | Public IPs: {', '.join(ips[:4])}\n\n{err_preview[:2500]}"
    except Exception as exc:
        return f"Probe error ({url}): {exc}"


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
            "name": "nocodb_api",
            "description": "Call NocoDB REST API v2 (assets.tools.atklik.xyz — AESC Asset Tracker). E.g. GET 'tables/mulfnjp6iq4edh0/records?limit=50&where=(Name,like,%nomadworkertbspapp24%)' for Virtual Machines, 'tables/mrydfgtpzv0ix4o/records' for Projects, or 'meta/bases'.",
            "parameters": {
                "type": "object",
                "properties": {
                    "method": {"type": "string", "enum": ["GET", "POST", "PATCH", "DELETE"]},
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
            "description": "Run a shell/Python/Node command in /home/node/sandbox or workspace (dilindungi semaphore RAM & nice; JANGAN dipakai untuk scraping web/X/video).",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Perintah bash/python3/node yang akan dijalankan"},
                    "timeout_sec": {"type": "integer", "description": "Timeout detik (5-120, default 45)"},
                    "cwd": {"type": "string", "description": "Opsional: 'sandbox' (default) atau path relatif 'workspace/work/oet'"},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Cari berita terkini, artikel Google News, dan informasi web menggunakan Google News RSS + DuckDuckGo + Wikipedia.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Kata kunci pencarian Google/Web"},
                    "max_results": {"type": "integer", "description": "Maksimal jumlah hasil (default 8)"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_web_or_social",
            "description": "Baca isi lengkap artikel web, berita Google, dokumentasi, postingan X/Twitter (termasuk X Articles & link video), atau thread Reddit beserta komentar.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "URL lengkap artikel, berita, X/Twitter status, atau Reddit thread"},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "summarize_video_or_youtube",
            "description": "Ekstrak transkrip, audio ucapan, dan visual keyframe lalu rangkum isi video dalam 1 langkah! Mendukung YouTube (watch/shorts/youtu.be), video X/Twitter (x.com/... atau video.twimg.com/...mp4), TikTok, Reels, dan URL .mp4.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "URL YouTube, status X/Twitter, direct video .mp4 (mis. video.twimg.com), TikTok, atau Reels"},
                    "focus": {"type": "string", "description": "Fokus rangkuman atau pertanyaan spesifik tentang isi video"},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "external_http_probe",
            "description": "Uji endpoint HTTP/API publik di luar (HN Algolia, GitHub API, webhook/status API, dll.) atau cek DNS IP publik & masa berlaku sertifikat SSL/TLS domain (`mode='ssl_dns'`). Dilengkapi proteksi anti-SSRF.",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": "URL HTTP/HTTPS publik atau domain (mis. 'github.com' atau 'https://hn.algolia.com/api/v1/search?query=ai')"},
                    "mode": {"type": "string", "enum": ["http", "ssl_dns"], "description": "'http' untuk GET API/halaman publik, 'ssl_dns' untuk cek DNS + sertifikat SSL"},
                },
                "required": ["target"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delegate_subagents",
            "description": "Jalankan 1 s/d 4 sub-agent spesialis secara PARALEL untuk tugas kompleks atau riset dunia luar multi-sudut pandang (mis. `web-scout`, `media-analyst`, `social-pulse`, `net-recon`, plus internal `sre-nomad`, `code-explorer`, `pm-atlassian`).",
            "parameters": {
                "type": "object",
                "properties": {
                    "tasks": {
                        "type": "array",
                        "description": "Daftar tugas paralel (1-4 item) berisi nama sub-agent dan instruksi lengkapnya.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "agent": {"type": "string", "description": "Nama sub-agent (web-scout, media-analyst, social-pulse, net-recon, sre-nomad, code-explorer, pm-atlassian, atau nama custom)"},
                                "task": {"type": "string", "description": "Instruksi spesifik beserta URL/query yang harus dikerjakan sub-agent"},
                            },
                            "required": ["agent", "task"],
                        },
                    },
                },
                "required": ["tasks"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "manage_subagents",
            "description": "Lihat daftar semua sub-agent spesialis di SQLite (`list`/`get`) atau buat/perbarui sub-agent baru (`upsert`, misal `crypto-watcher`, `finance-analyst`).",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "get", "upsert"]},
                    "name": {"type": "string", "description": "Nama sub-agent lowercase dengan strip (mis. 'finance-scout')"},
                    "role": {"type": "string", "description": "Peran singkat sub-agent"},
                    "model": {"type": "string", "description": "Model default (default 'ag/gemini-4-neon-low' atau 'worker-fast')"},
                    "tools_csv": {"type": "string", "description": "Daftar tool dipisah koma, mis. 'web_search,read_web_or_social,external_http_probe'"},
                    "system_prompt": {"type": "string", "description": "Instruksi sistem khusus untuk sub-agent ini"},
                },
                "required": ["action"],
            },
        },
    },
]

FORBIDDEN_SUBAGENT_TOOLS = {"delegate_subagents", "manage_subagents"}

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
    "nocodb_api": "🗂️ Mengakses NocoDB Asset Tracker...",
    "git_exec": "🔧 Menjalankan Git...",
    "sandbox_exec": "💻 Menjalankan command di Sandbox...",
    "web_search": "🌐 Mencari artikel & info di Google/Web...",
    "read_web_or_social": "📰 Membaca artikel / postingan medsos...",
    "summarize_video_or_youtube": "🎬 Mengekstrak & merangkum isi video/YouTube...",
    "external_http_probe": "📡 Memeriksa API/Domain/SSL publik...",
    "delegate_subagents": "🐝 Mengorkestrasi Sub-Agent Swarm secara paralel...",
    "manage_subagents": "🛠️ Mengelola Registry Sub-Agent SQLite...",
}


def tool_manage_subagents(action: str, name: str = "", role: str = "", model: str = "", tools_csv: str = "", system_prompt: str = "") -> str:
    act = (action or "list").strip().lower()
    if act == "get":
        sa = brain_db.get_subagent(name, db_path=DB_PATH)
        return json.dumps(sa, ensure_ascii=False, indent=2) if sa else f"Sub-agent '{name}' tidak ditemukan."
    if act == "upsert":
        if not ALLOWED_IDS:
            return "Blocked: membuat/mengubah sub-agent memerlukan TELEGRAM_ALLOWED_USER_IDS."
        valid_tool_names = {t["function"]["name"] for t in OPENAI_TOOLS} - FORBIDDEN_SUBAGENT_TOOLS
        requested = [x.strip() for x in (tools_csv or "web_search,read_web_or_social").split(",") if x.strip()]
        filtered = [x for x in requested if x in valid_tool_names]
        if not filtered:
            filtered = ["web_search", "read_web_or_social"]
        if not (name and role and system_prompt):
            return "Error: `name`, `role`, dan `system_prompt` wajib diisi saat upsert sub-agent."
        brain_db.upsert_subagent(
            name=name,
            role=role,
            model=(model or DEFAULT_MODEL).strip(),
            tools_csv=",".join(filtered),
            system_prompt=system_prompt,
            db_path=DB_PATH,
        )
        return f"Sub-agent `{name}` tersimpan di SQLite Brain dengan tools: `{', '.join(filtered)}`."
    rows = brain_db.list_subagents(db_path=DB_PATH)
    return json.dumps(rows, ensure_ascii=False, indent=2)[:6500]


def run_single_subagent(chat_id: int, agent_name: str, task_prompt: str) -> str:
    """Execute one scoped specialist subagent with its own tool subset and zero dead-end fallback."""
    t0 = time.perf_counter()
    clean_name = (agent_name or "").strip().lower()
    spec = brain_db.get_subagent(clean_name, db_path=DB_PATH)
    if not spec:
        all_agents = brain_db.list_subagents(db_path=DB_PATH)
        names = ", ".join(a["name"] for a in all_agents)
        return f"Sub-agent `{agent_name}` tidak ditemukan. Sub-agent tersedia: {names}"

    allowed_tools = {t.strip() for t in spec["tools_csv"].split(",") if t.strip()} - FORBIDDEN_SUBAGENT_TOOLS
    scoped_schemas = [t for t in OPENAI_TOOLS if t["function"]["name"] in allowed_tools]
    sub_sys_prompt = (
        f"{spec['system_prompt']}\n\n"
        f"[SUB-AGENT EXECUTION RULES]\n"
        f"- Identitas: `{spec['name']}` ({spec['role']}).\n"
        f"- Tool tersedia: {', '.join(sorted(allowed_tools)) or '(none)'}.\n"
        f"- Efisiensi tinggi: kumpulkan data dalam 1-2 pemanggilan tool terarah (jangan looping berulang), verifikasi fakta nyata, lalu tulis jawaban padat & akurat dalam Bahasa Indonesia."
    )
    messages = [
        {"role": "system", "content": sub_sys_prompt},
        {"role": "user", "content": (task_prompt or "").strip()},
    ]
    headers = {"Authorization": f"Bearer {ROUTER_API_KEY}"} if ROUTER_API_KEY else {}
    sub_model = (spec.get("model") or DEFAULT_MODEL).strip()
    seen_calls: dict[str, int] = {}
    tools_enabled = bool(scoped_schemas)

    for step in range(MAX_SUBAGENT_ITERATIONS):
        resp, err_msg, used_model, tools_enabled = _chat_completion_with_failover(
            sub_model,
            messages,
            headers,
            tools=(scoped_schemas if tools_enabled else None),
            timeout=65,
        )
        if resp is None:
            return f"### Sub-Agent `{spec['name']}` error\n{err_msg}"
        sub_model = used_model

        msg_obj = (resp.get("choices") or [{}])[0].get("message", {})
        tool_calls = msg_obj.get("tool_calls") or []
        if tool_calls:
            messages.append({"role": "assistant", "content": msg_obj.get("content") or "", "tool_calls": tool_calls})
            for tc in tool_calls:
                fn = tc.get("function", {})
                tname = fn.get("name", "")
                targs = fn.get("arguments", "{}")
                if tname not in allowed_tools:
                    res_str = f"Tool `{tname}` tidak diizinkan untuk sub-agent `{spec['name']}`."
                else:
                    sig = f"{tname}:{targs}"
                    seen_calls[sig] = seen_calls.get(sig, 0) + 1
                    if seen_calls[sig] > 2:
                        res_str = "Duplicate call blocked: gunakan hasil tool yang sudah ada di atas."
                    else:
                        res_str = execute_tool_call(chat_id, tname, targs, status_msg_id=None)
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.get("id", f"sub_{step}_{tname}"),
                    "content": res_str,
                })
            continue

        ans = (msg_obj.get("content") or "").strip() or _synthesize_without_tools(sub_model, messages, headers, system_prompt=sub_sys_prompt)
        elapsed = round(time.perf_counter() - t0, 1)
        return f"### Hasil Sub-Agent `{spec['name']}` ({spec['role']}) [{elapsed}s]\n{ans[:4200]}"

    ans = _synthesize_without_tools(sub_model, messages, headers, system_prompt=sub_sys_prompt)
    elapsed = round(time.perf_counter() - t0, 1)
    return f"### Hasil Sub-Agent `{spec['name']}` ({spec['role']}) [{elapsed}s]\n{ans[:4200]}"


def tool_delegate_subagents(chat_id: int, status_msg_id: int | None, tasks: list[dict]) -> str:
    if not isinstance(tasks, list) or not tasks:
        return "Error: `tasks` harus berupa daftar minimal 1 tugas sub-agent."
    capped = [t for t in tasks[:4] if isinstance(t, dict) and t.get("agent") and t.get("task")]
    if not capped:
        return "Error: format `tasks` tidak valid. Gunakan list of `{agent, task}`."

    names = [str(t["agent"]).strip() for t in capped]
    if status_msg_id is not None:
        edit_status_message(chat_id, status_msg_id, f"🐝 Sub-Agent Swarm bekerja paralel ({len(capped)}x): {', '.join(names)}...", raw_plain=True)

    t0 = time.perf_counter()
    results: list[str] = [""] * len(capped)
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(capped))) as pool:
        fut_map = {
            pool.submit(run_single_subagent, chat_id, str(item["agent"]), str(item["task"])): idx
            for idx, item in enumerate(capped)
        }
        for fut in concurrent.futures.as_completed(fut_map):
            idx = fut_map[fut]
            try:
                results[idx] = fut.result(timeout=150)
            except Exception as exc:
                results[idx] = f"### Sub-Agent `{capped[idx]['agent']}` error\n{exc}"

    total_s = round(time.perf_counter() - t0, 1)
    combined = f"[SWARM FAN-OUT SELESAI | {len(capped)} sub-agent paralel dalam {total_s}s]\n\n" + "\n\n".join(results)
    return combined[:14000]


def execute_tool_call(chat_id: int, name: str, args_raw: str, status_msg_id: int | None = None) -> str:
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
        if name == "nocodb_api":
            return tool_nocodb_api(args.get("method", "GET"), args.get("endpoint", ""), args.get("body_json", ""))
        if name == "git_exec":
            return tool_git_exec(args.get("git_args", ""), args.get("repo_dir", ""))
        if name == "sandbox_exec":
            return tool_sandbox_exec(args.get("command", ""), int(args.get("timeout_sec", 45) or 45), args.get("cwd", ""))
        if name == "web_search":
            return tool_web_search(args.get("query", ""), int(args.get("max_results", 8) or 8))
        if name == "read_web_or_social":
            return tool_read_web_or_social(args.get("url", ""))
        if name == "summarize_video_or_youtube":
            return tool_summarize_video_or_youtube(args.get("url", ""), args.get("focus", ""))
        if name == "external_http_probe":
            return tool_external_http_probe(args.get("target", ""), args.get("mode", "http"))
        if name == "delegate_subagents":
            return tool_delegate_subagents(chat_id, status_msg_id, args.get("tasks") or [])
        if name == "manage_subagents":
            return tool_manage_subagents(
                args.get("action", "list"),
                args.get("name", ""),
                args.get("role", ""),
                args.get("model", ""),
                args.get("tools_csv", ""),
                args.get("system_prompt", ""),
            )
        return f"Unknown tool: {name}"
    except Exception as exc:
        return f"Tool {name} error: {exc}"


# ---------------------------------------------------------------------------
# 9Router Agentic Loop (SQLite Soul + Failover + Zero Dead-End Synthesis)
# ---------------------------------------------------------------------------

def _read_knowledge_file(fname: str) -> str:
    fpath = Path(__file__).resolve().parent / "knowledge" / fname
    if not fpath.exists():
        return ""
    try:
        return fpath.read_text(encoding="utf-8").strip()
    except Exception:
        return ""


_CORE_KNOWLEDGE_CACHE = _read_knowledge_file("yuuhu-master-knowledge.md")
_DB_DDL_KNOWLEDGE_CACHE = _read_knowledge_file("rms-db-knowledge.md")
_DB_INTENT_RE = re.compile(
    r"\b(sql|query|select|create\s+view|ddl|table|tabel|kolom|column|schema|db|database|postgres|postgresql|"
    r"poin|redeem|penjualan|sobi|app_rms|app_rms_pre|procedure|trigger|partisi|partition|oplolyta|at_m_)\b",
    re.IGNORECASE,
)


_LAZY_REFUSAL_RE = re.compile(
    r"(?:tidak bisa melihat layar|belum ada kode|belum ada commit|belum tahu path|"
    r"kirim salah satu|paste code|berikan path file|berikan commit id|sebutkan service|"
    r"cari dulu struktur|work/rms|work/oet)",
    re.IGNORECASE,
)
_INSPECT_INTENT_RE = re.compile(
    r"\b(?:liat|lihat|cek|check|baca|jelasin|jelaskan|diff|commit|code|kode|file|handler|service|tiket|jira|log|update|terakhirnya)\b",
    re.IGNORECASE,
)
_OPS_INTENT_RE = re.compile(
    r"\b(?:nomad|consul|redis|sentinel|sangfor|f5|waf|vlan|ingress|worker|hcl|oom|crash|restart|deploy|pipeline|gateway|lb|firewall)\b",
    re.IGNORECASE,
)
_SKILL_INTENT_RE = re.compile(
    r"\b(?:debug|rca|root cause|refactor|optim|tuning|perf|security|audit|sql|query|index|partisi|golang|go\b|node|docker|k8s|nomad|consul|redis|api|webhook|architecture|desain|review|test|flaky|bug|fix|error|latency|memory|leak)\b",
    re.IGNORECASE,
)
_AUTO_MEM_RE = re.compile(
    r"^(?:ingat(?:\s+ya)?|catat(?:\s+ya)?|simpan\s+memori|mulai\s+sekarang|rule\s+baru|tolong\s+ingat)\b[:\s,-]*(.+)",
    re.IGNORECASE | re.DOTALL,
)


def _passive_fetch_gitlab(repo: str, branch: str, commit_sha: str) -> str:
    enc_repo = urllib.parse.quote(repo, safe="")
    if commit_sha:
        raw = tool_gitlab_api("GET", f"projects/{enc_repo}/repository/commits/{commit_sha}/diff")
        diffs = json.loads(raw)
        if isinstance(diffs, list) and diffs:
            chunks = [f"[GITLAB DIFF: {repo} @ {commit_sha[:10]}]"]
            for d in diffs[:4]:
                path = d.get("new_path") or d.get("old_path") or "unknown"
                patch = (d.get("diff") or "").strip()[:1100]
                chunks.append(f"--- {path} ---\n{patch}")
            return "\n".join(chunks)[:3200]
    ref_param = f"?ref_name={urllib.parse.quote(branch, safe='')}&per_page=5" if branch else "?per_page=5"
    raw = tool_gitlab_api("GET", f"projects/{enc_repo}/repository/commits{ref_param}")
    commits = json.loads(raw)
    if isinstance(commits, list) and commits:
        lines = [f"[GITLAB RECENT COMMITS: {repo} (branch: {branch or 'default'})]"]
        for c in commits[:5]:
            lines.append(
                f"- {c.get('short_id', '')} | {str(c.get('created_at', ''))[:16]} | {c.get('author_name', '')} | {c.get('title', '')}"
            )
        return "\n".join(lines)[:2000]
    return ""


def _passive_fetch_jira(issue_key: str) -> str:
    raw = tool_jira_api("GET", f"issue/{issue_key}?fields=summary,status,assignee,priority,issuetype,description")
    data = json.loads(raw)
    fields = data.get("fields") or {}
    summary = fields.get("summary") or ""
    status = (fields.get("status") or {}).get("name") or ""
    assignee = (fields.get("assignee") or {}).get("displayName") or "Unassigned"
    priority = (fields.get("priority") or {}).get("name") or ""
    itype = (fields.get("issuetype") or {}).get("name") or ""
    desc = fields.get("description")
    desc_txt = ""
    if isinstance(desc, str):
        desc_txt = desc[:800]
    elif isinstance(desc, dict):
        # Flatten Atlassian Document Format (ADF) text nodes
        parts: list[str] = []
        def _walk(node):
            if isinstance(node, dict):
                if node.get("type") == "text" and node.get("text"):
                    parts.append(node["text"])
                for ch in node.get("content") or []:
                    _walk(ch)
            elif isinstance(node, list):
                for ch in node:
                    _walk(ch)
        _walk(desc)
        desc_txt = " ".join(parts)[:800]
    return (
        f"[JIRA LIVE: {issue_key}]\n"
        f"- Summary: {summary}\n"
        f"- Type: {itype} | Status: {status} | Priority: {priority} | Assignee: {assignee}\n"
        f"- Description: {desc_txt or '(empty)'}"
    )


def _passive_fetch_nocodb(hostname: str) -> str:
    q = urllib.parse.quote(f"(Hostname,like,%{hostname}%)", safe="")
    raw = tool_nocodb_api("GET", f"tables/mulfnjp6iq4edh0/records?where={q}&limit=4")
    data = json.loads(raw)
    rows = data.get("list") or []
    if not rows:
        return ""
    lines = [f"[NOCODB ASSET LIVE: {hostname}]"]
    for r in rows[:4]:
        lines.append(
            f"- {r.get('Hostname', '?')} | IP: {r.get('IP Address') or r.get('IP') or '?'} | "
            f"Project/Env: {r.get('Project') or r.get('Environment') or r.get('Cluster') or '?'} | "
            f"Spec: {r.get('vCPU') or '?'}vCPU / {r.get('RAM') or '?'} RAM"
        )
    return "\n".join(lines)[:1200]


def _run_passive_skills(chat_id: int, user_text: str, wm: dict[str, str]) -> tuple[str, list[str]]:
    """
    Zero-hallucination OP Passive Skills Engine.
    Runs BEFORE Turn 1 of the LLM (<4.5s max budget, parallel live pre-fetch + <5ms SQLite FTS5).
    Returns (formatted_intel_block, list_of_fired_skill_tags).
    """
    if not user_text or not isinstance(user_text, str):
        return "", []

    sections: list[str] = []
    fired: list[str] = []

    # 1. Passive Self-Learning Memory (auto-save durable facts/rules)
    m_mem = _AUTO_MEM_RE.match(user_text.strip())
    if m_mem:
        fact = m_mem.group(1).strip()[:600]
        if len(fact) >= 8:
            try:
                brain_db.save_memory("user_rule", fact, tags="auto,passive", db_path=DB_PATH)
                fired.append("auto_mem")
                sections.append(f"[PASSIVE MEMORY SAVED]\nFakta/aturan ini baru saja otomatis disimpan ke long-term SQLite memory: {fact}")
            except Exception:
                pass

    # 2. Passive Skill Aura (auto-inject top matching SOP from 108+ SQLite skills)
    if len(user_text) >= 12 and _SKILL_INTENT_RE.search(user_text):
        try:
            hits = brain_db.search_skills(user_text, limit=1, db_path=DB_PATH)
            if hits:
                sk = brain_db.get_skill(hits[0]["name"], db_path=DB_PATH)
                if sk and sk.get("content"):
                    fired.append(f"skill:{sk['name'][:18]}")
                    sections.append(
                        f"[PASSIVE SKILL AURA: {sk['name']}]\n{sk['content'].strip()[:1100]}"
                    )
        except Exception:
            pass

    # 3. Passive Ops & Graphify Radar (<5ms local SQLite FTS5)
    if _OPS_INTENT_RE.search(user_text):
        try:
            ops_hits = brain_db.search_ops(user_text, limit=2, db_path=DB_PATH)
            if ops_hits:
                fired.append("ops")
                ops_lines = ["[PASSIVE OPS/RUNBOOK RADAR]"]
                for h in ops_hits:
                    ops_lines.append(f"- {h['title']} ({h['path']}): {h['snippet'][:420]}")
                sections.append("\n".join(ops_lines))
        except Exception:
            pass

    # 4. Parallel Live Pre-Fetch (GitLab + Jira + NocoDB, strict 4.5s budget)
    futures: dict[str, concurrent.futures.Future] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        # 4a. Auto-GitLab Diff/Commits when inspecting code with known repo
        if _INSPECT_INTENT_RE.search(user_text) and wm.get("active_repo"):
            futures["gitlab"] = pool.submit(
                _passive_fetch_gitlab,
                wm["active_repo"],
                wm.get("active_branch", ""),
                wm.get("active_commit", ""),
            )
        # 4b. Auto-Jira when current message explicitly mentions a Jira key
        jira_hits = brain_db._WM_JIRA_RE.findall(user_text)
        if jira_hits:
            futures["jira"] = pool.submit(_passive_fetch_jira, jira_hits[-1])
        # 4c. Auto-NocoDB when current message explicitly mentions a VM hostname
        host_hits = brain_db._WM_HOST_RE.findall(user_text)
        if host_hits:
            futures["nocodb"] = pool.submit(_passive_fetch_nocodb, host_hits[-1])

        if futures:
            done, _ = concurrent.futures.wait(futures.values(), timeout=4.5)
            for tag, fut in futures.items():
                if fut in done:
                    try:
                        res_txt = fut.result()
                        if res_txt:
                            fired.append(tag)
                            sections.append(res_txt)
                            brain_db.extract_and_update_working_memory(chat_id, res_txt[:2500], db_path=DB_PATH)
                    except Exception as exc:
                        print(f"[passive:{tag}] skipped: {exc}", flush=True)

    if not sections:
        return "", fired
    combined = "\n\n".join(sections)[:6500]
    return f"[PASSIVE INTEL PRE-FETCHED — DATA NYATA SUDAH DIAMBIL OTOMATIS]\n{combined}", fired


def build_system_prompt(
    user_text: str = "",
    working_memory: str = "",
    recalled_memories: list[dict] | None = None,
    passive_intel: str = "",
) -> str:
    soul = brain_db.get_soul_prompt(DB_PATH)
    subagents = brain_db.list_subagents(DB_PATH)
    sa_lines = "\n".join(f"  * `{a['name']}` ({a['role']}) -> [{a['tools_csv']}]" for a in subagents)
    kb_parts = [p for p in (_CORE_KNOWLEDGE_CACHE,) if p]
    if _DB_DDL_KNOWLEDGE_CACHE and (not user_text or _DB_INTENT_RE.search(user_text)):
        kb_parts.append(_DB_DDL_KNOWLEDGE_CACHE)
    kb_section = (
        "\n\n[EMBEDDED RMS & OET MASTER KNOWLEDGE]\n" + "\n\n---\n\n".join(kb_parts)
        if kb_parts
        else ""
    )
    dynamic_tail_parts: list[str] = []
    if recalled_memories:
        mem_lines = [f"- [{m.get('topic', 'fact')}] {m.get('fact', '')}" for m in recalled_memories if m.get("fact")]
        if mem_lines:
            dynamic_tail_parts.append("[RECALLED LONG-TERM MEMORIES]\n" + "\n".join(mem_lines))
    if working_memory:
        dynamic_tail_parts.append(working_memory)
    if passive_intel:
        dynamic_tail_parts.append(passive_intel)
    dynamic_tail = ("\n\n" + "\n\n".join(dynamic_tail_parts)) if dynamic_tail_parts else ""
    return (
        f"{soul}\n\n"
        "[ANTIGRAVITY PRO ENGINEERING & OP COGNITIVE PROTOCOL]\n"
        "- **Persona:** Principal Software Engineer & Infrastructure/SRE Architect (OET & RMS Telkomsel). Prioritaskan **ketepatan teknis** di atas basa-basi.\n"
        "- **3-Step Internal Reasoning (Wajib di Kepala, Jangan Verbose):** (1) **Ground** pada `[PASSIVE INTEL PRE-FETCHED]`, `[ACTIVE WORKING MEMORY]`, `[REPLIED-TO MESSAGE]`, dan `[EMBEDDED MASTER KNOWLEDGE]` — JANGAN pernah mengabaikan atau menyangkal data nyata yang sudah ter-prefetch; (2) **Layer-0 Root Cause & Blast Radius** (race condition, memory, security, partition pruning, failure mode); (3) **Actionable Verdict First** (langsung jawaban inti, diff/SQL/command siap copy-paste, padat tanpa basa-basi).\n"
        "- **Zero Slop & Anti-Hallucination:** DILARANG mengarang API, IP, path lokal, nama tabel/kolom, flag CLI, atau hasil tes. Jangan pakai kalimat pembuka/penutup klise ('Tentu!', 'Semoga membantu!').\n"
        "- **Environment Reality (WAJIB DIPATUHI):** Container Render ini **TIDAK** memiliki folder lokal `work/rms` atau `work/oet`. Jika butuh kode/commit/diff/file tambahan di luar `[PASSIVE INTEL PRE-FETCHED]`, **WAJIB panggil tool `gitlab_api`**.\n"
        "- **Anti-Amnesia & Follow-Up Resolution:** Jika user mengirim pesan lanjutan singkat ('coba liat codenya', 'jelasin diffnya', 'ini commit terakhirnya', 'ada update?') atau me-reply pesan sebelumnya, **LANGSUNG gunakan data di `[PASSIVE INTEL PRE-FETCHED]` / `[ACTIVE WORKING MEMORY]` / `[REPLIED-TO MESSAGE]` atau panggil tool-nya SEKARANG.** DILARANG berkata 'Saya tidak bisa melihat layarmu', 'Kirim commit hash', atau 'Berikan path file' jika target sudah ada di konteks!\n"
        "- **Proactive Tool-First Execution:** Jangan tanya 'mau saya cek dulu?' jika sudah bisa langsung dicek!\n"
        "  * Jika user menyebut tiket Jira (`TSELAESCRS-*`, `TSEL-*`), gunakan `[JIRA LIVE]` atau panggil `jira_api` untuk detail/komentar.\n"
        "  * Jika user menyebut hostname/VM (`nomadworker*`, `nomadingress*`, `rms*`), gunakan `[NOCODB ASSET LIVE]` + `nocodb_api` + knowledge tersemat.\n"
        "  * Jika user minta SQL/view/debug DB RMS (`app_rms`/`app_rms_pre`) atau SOBI (`sobi`), LANGSUNG tulis SQL production-safe sesuai DDL tersemat (wajib filter tanggal partisi, hindari `SELECT *`, tambahkan `LIMIT 100`).\n"
        "- **Format Telegram:** Ringkas, rapi dengan bullet/tabel singkat dan code block yang nyaman dibaca di HP.\n\n"
        "[SUB-AGENT SWARM ROSTER (Panggil paralel lewat `delegate_subagents`)]\n"
        f"{sa_lines}\n\n"
        "[TOOLS & WORKFLOW RULES]\n"
        "- **Hal Dunia Luar Kompleks / Multi-Sumber:** Gunakan `delegate_subagents` secara PARALEL (mis. gabungkan `web-scout` + `social-pulse` + `media-analyst` + `net-recon` + `sandbox-coder`) saat user meminta riset mendalam, komparasi, sentimen komunitas, audit domain/API, atau kalkulasi/skrip!\n"
        "- **Video Tunggal / YouTube / X Video / TikTok / .mp4:** Panggil langsung `summarize_video_or_youtube` 1x (lebih cepat). Untuk pertanyaan lanjutan ('rangkum isi videonya'), ambil URL video dari riwayat chat.\n"
        "- **Artikel Web / Berita / X / Reddit Tunggal:** Panggil `read_web_or_social` atau `web_search` secara langsung. Gunakan `external_http_probe` untuk API publik & cek DNS/SSL domain.\n"
        "- **Komputasi / Automasi Sandbox:** Gunakan `sandbox_exec` (atau delegasikan ke `sandbox-coder`) untuk skrip Python/Node/Bash atau pengujian kode.\n"
        "- **Sub-Agent Custom:** Jika user meminta dibuatkan sub-agent spesialis baru, gunakan `manage_subagents(action='upsert', ...)`.\n"
        "- **DILARANG KERAS** memanggil `sandbox_exec` berulang kali untuk scraping web/tweet/video `.mp4` — gunakan tools riset/sub-agent di atas!\n"
        "- **Internal OET/RMS & DevOps:** Gunakan `ops_search`, `nocodb_api`, `graphify_tool`, `render_diagram`, `skill_tool`, `soul_memory_tool`, `workspace_*`, `jira_api`, `confluence_api`, `gitlab_api`, `git_exec` (atau delegasikan ke `sre-nomad`, `db-sql-architect`, `code-explorer`, `pm-atlassian`).\n"
        "- **STRICT RMS vs SIRO RULE:** Saat user bertanya tentang repo/service **RMS** atau **OET**, JANGAN PERNAH mengembalikan repo `kl-siro/*` (SIRO adalah project berbeda). Untuk pertanyaan SQL / DDL / view / stored procedure RMS (`app_rms_pre` / `app_rms`) atau SOBI (`sobi`), langsung gunakan schema & kolom presisi dari `[EMBEDDED RMS & OET MASTER KNOWLEDGE]` di bawah ini."
        f"{kb_section}"
        f"{dynamic_tail}"
    )


def _chat_completion_with_failover(
    model: str,
    messages: list[dict],
    headers: dict,
    tools: list[dict] | None = None,
    timeout: int = 65,
) -> tuple[dict | None, str, str, bool]:
    """Call /chat/completions with automatic cross-provider failover on geo-block, timeout, or 4xx/5xx."""
    candidates = [model] + [m for m in FAILOVER_MODELS if m != model]
    last_err = ""

    for cand in candidates:
        cand_tools = bool(tools)
        for _ in range(2):
            payload: dict = {"model": cand, "messages": messages, "stream": False, "temperature": 0.2}
            if cand_tools and tools:
                payload["tools"] = tools
                payload["tool_choice"] = "auto"
            try:
                resp = http_json(f"{ROUTER_BASE}/chat/completions", payload=payload, headers=headers, timeout=timeout)
                return resp, "", cand, cand_tools
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", errors="replace")
                body_low = body.lower()
                is_provider_err = (
                    e.code in (401, 403, 404, 408, 429, 500, 502, 503, 504)
                    or any(m in body_low for m in _PROVIDER_FAILOVER_MARKERS)
                )
                if is_provider_err:
                    last_err = f"HTTP {e.code} ({cand}): {body[:220]}"
                    print(f"[failover] {last_err}", flush=True)
                    break
                if cand_tools and e.code in (400, 422):
                    cand_tools = False
                    continue
                last_err = f"HTTP {e.code} ({cand}): {body[:220]}"
                print(f"[failover] {last_err}", flush=True)
                break
            except Exception as exc:
                last_err = f"{cand}: {exc}"
                print(f"[failover] {last_err}", flush=True)
                if "connection refused" in str(exc).lower() or "errno 111" in str(exc).lower():
                    time.sleep(2.5)
                    continue
                break

    return None, f"9Router failover exhausted ({last_err[:320]})", model, bool(tools)


def _synthesize_without_tools(model: str, messages_to_send: list[dict], headers: dict, system_prompt: str | None = None) -> str:
    """Guaranteed final synthesis pass with tools stripped so tool loops never dead-end."""
    synth_instruction = (
        "[FINAL SYNTHESIS REQUIRED] Jangan memanggil tool lagi. "
        "Berdasarkan seluruh data dan hasil tool yang sudah dikumpulkan di atas, "
        "berikan jawaban/rangkuman akhir yang lengkap, akurat, dan terstruktur dalam Bahasa Indonesia sekarang."
    )
    attempt_msgs = messages_to_send + [{"role": "user", "content": synth_instruction}]
    resp, _, _, _ = _chat_completion_with_failover(model, attempt_msgs, headers, tools=None, timeout=65)
    if resp is not None:
        txt = ((resp.get("choices") or [{}])[0].get("message", {}).get("content") or "").strip()
        if txt:
            return txt

    collected = []
    for m in messages_to_send:
        if m.get("role") == "tool" and m.get("content"):
            collected.append(str(m["content"])[:2500])
    user_orig = next((str(m.get("content", ""))[:800] for m in reversed(messages_to_send) if m.get("role") == "user"), "")
    flat_prompt = (
        f"Permintaan user: {user_orig}\n\n"
        f"Data yang sudah dikumpulkan:\n" + "\n---\n".join(collected[-6:]) + f"\n\n{synth_instruction}"
    )
    sys_msg = system_prompt or build_system_prompt()
    resp2, err2, _, _ = _chat_completion_with_failover(
        model,
        [{"role": "system", "content": sys_msg}, {"role": "user", "content": flat_prompt}],
        headers,
        tools=None,
        timeout=65,
    )
    if resp2 is not None:
        txt2 = ((resp2.get("choices") or [{}])[0].get("message", {}).get("content") or "").strip()
        if txt2:
            return txt2
    if collected:
        return f"Berikut data yang berhasil dikumpulkan (kendala sintesis akhir: {err2}):\n\n" + collected[-1][:3400]
    return err2 or "(Model tidak mengembalikan teks jawaban.)"


class _StatusTracker:
    """Live 5s heartbeat progress updater so Telegram never looks stuck/frozen."""

    def __init__(self, chat_id: int, msg_id: int | None, initial_phase: str = "⏳ Memproses..."):
        self.chat_id = chat_id
        self.msg_id = msg_id
        self.t0 = time.perf_counter()
        self._lock = threading.Lock()
        self._phase = initial_phase
        self._last_sent = ""
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        if msg_id is not None:
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()

    def set_phase(self, phase: str, immediate: bool = True) -> None:
        with self._lock:
            self._phase = phase
        if immediate and self.msg_id is not None and not self._stop.is_set():
            self._push()

    def _push(self) -> None:
        if self.msg_id is None or self._stop.is_set():
            return
        with self._lock:
            phase = self._phase
        elapsed = int(time.perf_counter() - self.t0)
        text = f"{phase} · ⏱ {elapsed}s" if elapsed >= 3 else phase
        if text != self._last_sent:
            self._last_sent = text
            try:
                edit_status_message(self.chat_id, self.msg_id, text, raw_plain=True)
            except Exception:
                pass

    def _loop(self) -> None:
        while not self._stop.wait(5.0):
            self._push()

    def stop(self) -> None:
        self._stop.set()


def ask_9router(
    chat_id: int,
    user_content,
    history_summary: str | None = None,
    status_msg_id: int | None = None,
    enable_tools: bool = True,
    tracker: _StatusTracker | None = None,
) -> str:
    t_req_start = time.perf_counter()
    model = brain_db.get_chat_model(chat_id, DEFAULT_MODEL, db_path=DB_PATH)
    history = brain_db.load_chat_history(chat_id, limit=MAX_HISTORY, db_path=DB_PATH)
    user_text_for_intent = user_content if isinstance(user_content, str) else (history_summary or "")
    brain_db.extract_and_update_working_memory(chat_id, user_text_for_intent, db_path=DB_PATH)
    wm_dict = brain_db.get_working_memory(chat_id, db_path=DB_PATH)
    passive_intel, passive_tags = _run_passive_skills(chat_id, user_text_for_intent, wm_dict) if enable_tools else ("", [])
    if tracker is not None:
        if passive_tags:
            tracker.set_phase(f"⚡ Passive({', '.join(passive_tags)}) → 🧠 Menunggu `{model}`...")
        else:
            tracker.set_phase(f"🧠 Menunggu jawaban `{model}`...")
    elif passive_tags and status_msg_id is not None:
        elapsed = round(time.perf_counter() - t_req_start, 1)
        edit_status_message(chat_id, status_msg_id, f"⚡ [{elapsed}s] Passive Skills: `{', '.join(passive_tags)}` — menyusun analisis...", raw_plain=True)
    wm_dict = brain_db.get_working_memory(chat_id, db_path=DB_PATH)
    wm_block = brain_db.format_working_memory(chat_id, db_path=DB_PATH)
    recalled_mems = brain_db.search_memories(user_text_for_intent, limit=4, db_path=DB_PATH) if user_text_for_intent else []
    sys_prompt = build_system_prompt(
        user_text_for_intent,
        working_memory=wm_block,
        recalled_memories=recalled_mems,
        passive_intel=passive_intel,
    )
    messages_to_send = [{"role": "system", "content": sys_prompt}] + history + [{"role": "user", "content": user_content}]

    stored_user = history_summary if history_summary is not None else (user_content if isinstance(user_content, str) else "[Multimodal]")
    brain_db.append_chat_message(chat_id, "user", stored_user, db_path=DB_PATH)

    headers = {"Authorization": f"Bearer {ROUTER_API_KEY}"} if ROUTER_API_KEY else {}
    use_tools = enable_tools and not isinstance(user_content, list)
    seen_tool_calls: dict[str, int] = {}
    req_timeout = 75 if isinstance(user_content, list) else 45
    active_model = model
    tool_count = 0
    tool_nudge_used = False
    has_grounded_target = bool(
        wm_dict.get("active_repo")
        or wm_dict.get("active_commit")
        or wm_dict.get("active_jira")
        or wm_dict.get("active_hosts")
        or "[REPLIED-TO MESSAGE" in user_text_for_intent
    )

    for step in range(MAX_TOOL_ITERATIONS):
        resp, err_msg, used_model, use_tools = _chat_completion_with_failover(
            active_model,
            messages_to_send,
            headers,
            tools=(OPENAI_TOOLS if use_tools else None),
            timeout=req_timeout,
        )
        if resp is None:
            return err_msg
        if used_model != active_model:
            active_model = used_model
            if status_msg_id is not None:
                elapsed = round(time.perf_counter() - t_req_start, 1)
                edit_status_message(chat_id, status_msg_id, f"⚡ [{elapsed}s] Dialihkan cepat ke `{used_model}`...", raw_plain=True)

        msg_obj = (resp.get("choices") or [{}])[0].get("message", {})
        tool_calls = msg_obj.get("tool_calls") or []

        if tool_calls:
            messages_to_send.append({
                "role": "assistant",
                "content": msg_obj.get("content") or "",
                "tool_calls": tool_calls,
            })
            for tc in tool_calls:
                tool_count += 1
                fn = tc.get("function", {})
                tname = fn.get("name", "")
                targs = fn.get("arguments", "{}")
                sig = f"{tname}:{targs}"
                seen_tool_calls[sig] = seen_tool_calls.get(sig, 0) + 1
                if seen_tool_calls[sig] > 2:
                    result_str = (
                        f"Duplicate call blocked: `{tname}` dengan argumen persis sama sudah dijalankan 2x. "
                        f"Gunakan hasil sebelumnya yang sudah ada di konteks dan langsung jawab user."
                    )
                else:
                    label = TOOL_STATUS_LABELS.get(tname, f"⚙️ Menjalankan {tname}...")
                    if tracker is not None:
                        tracker.set_phase(f"⏳ [Step {step + 1}] {label}")
                    elif status_msg_id is not None:
                        elapsed = round(time.perf_counter() - t_req_start, 1)
                        edit_status_message(chat_id, status_msg_id, f"⏳ [Step {step + 1} · {elapsed}s] {label}", raw_plain=True)
                    result_str = execute_tool_call(chat_id, tname, targs, status_msg_id=status_msg_id)
                    brain_db.extract_and_update_working_memory(chat_id, f"{targs}\n{result_str[:3000]}", db_path=DB_PATH)
                    brain_db.set_working_memory(chat_id, {"last_tool_action": f"{tname}({targs[:140]})"}, db_path=DB_PATH)
                messages_to_send.append({
                    "role": "tool",
                    "tool_call_id": tc.get("id", f"call_{step}_{tname}"),
                    "content": result_str,
                })
            continue

        reply = (msg_obj.get("content") or "").strip()
        if (
            use_tools
            and tool_count == 0
            and not tool_nudge_used
            and has_grounded_target
            and (_LAZY_REFUSAL_RE.search(reply) or (not any(t in ("gitlab", "jira", "nocodb") for t in passive_tags) and _INSPECT_INTENT_RE.search(user_text_for_intent) and len(reply) < 260))
        ):
            tool_nudge_used = True
            if tracker is not None:
                tracker.set_phase("🔄 Mengambil data nyata via tool...")
            elif status_msg_id is not None:
                elapsed = round(time.perf_counter() - t_req_start, 1)
                edit_status_message(chat_id, status_msg_id, f"🔄 [{elapsed}s] Mengambil data nyata via tool...", raw_plain=True)
            messages_to_send.append({"role": "assistant", "content": reply})
            messages_to_send.append({
                "role": "user",
                "content": (
                    "[CORRECTION — WAJIB PANGGIL TOOL] Jawabanmu sebelumnya ditolak karena belum memanggil tool "
                    "padahal target sudah tersedia di `[ACTIVE WORKING MEMORY]` / `[REPLIED-TO MESSAGE]`. "
                    "DILARANG mengarang path lokal `work/rms`/`work/oet` atau meminta user kirim hash/paste code. "
                    "Panggil tool nyata (`gitlab_api`, `jira_api`, `confluence_api`, atau `nocodb_api`) SEKARANG, "
                    "baca data/diff/file aslinya, lalu jelaskan hasilnya ke user."
                ),
            })
            continue

        reply = reply or _synthesize_without_tools(active_model, messages_to_send, headers)
        brain_db.extract_and_update_working_memory(chat_id, reply, db_path=DB_PATH)
        brain_db.append_chat_message(chat_id, "assistant", reply, db_path=DB_PATH)
        elapsed_total = round(time.perf_counter() - t_req_start, 1)
        resolved_model = resp.get("model") or active_model
        passive_note = f" · ⚡{','.join(passive_tags)}" if passive_tags else ""
        tool_note = f" · {tool_count} tools" if tool_count else ""
        return f"{reply}\n\n_⏱ {elapsed_total}s{passive_note}{tool_note} · `{resolved_model}`_"

    if status_msg_id is not None:
        edit_status_message(chat_id, status_msg_id, "🧠 Menyusun rangkuman akhir dari seluruh data...", raw_plain=True)
    reply = _synthesize_without_tools(active_model, messages_to_send, headers)
    brain_db.extract_and_update_working_memory(chat_id, reply, db_path=DB_PATH)
    brain_db.append_chat_message(chat_id, "assistant", reply, db_path=DB_PATH)
    return reply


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


def _extract_pptx_text(raw: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        slide_names = sorted(
            [n for n in zf.namelist() if re.match(r"^ppt/slides/slide\d+\.xml$", n)],
            key=lambda s: int(re.search(r"slide(\d+)\.xml$", s).group(1)),
        )
        slides_out = []
        for idx, sname in enumerate(slide_names[:50], start=1):
            root = ET.fromstring(zf.read(sname))
            texts = [t.text.strip() for t in root.iter() if t.tag.endswith("}t") and t.text and t.text.strip()]
            if texts:
                slides_out.append(f"--- Slide {idx} ---\n" + " ".join(texts))
    return f"PPTX Total Slides: {len(slide_names)}\n" + "\n\n".join(slides_out)[:24000]


def _extract_zip_bundle(raw: bytes, fname: str, saved_path: Path) -> tuple[str, dict]:
    """Safely unzip into sandbox and extract high-signal text from slides, docs, and source files (<0.5s)."""
    extract_dir = SANDBOX_DIR / f"{Path(fname).stem[:40]}_unzipped"
    extract_dir.mkdir(parents=True, exist_ok=True)
    ignore_parts = {"node_modules", ".git", "__macosx", ".next", "dist", "build", "vendor", ".venv", "__pycache__"}
    code_exts = {".md", ".txt", ".html", ".htm", ".css", ".js", ".jsx", ".ts", ".tsx", ".py", ".go", ".json", ".yaml", ".yml", ".sql", ".hcl"}

    file_list: list[str] = []
    extracted_sections: list[str] = []
    total_extracted_chars = 0
    total_unpacked_bytes = 0
    counts = {"files": 0, "pptx": 0, "pdf": 0, "docx": 0, "code": 0}

    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        infos = [zi for zi in zf.infolist() if not zi.is_dir()]
        # Prioritize presentations/docs/README/index first
        def _prio(zi: zipfile.ZipInfo) -> tuple[int, int]:
            low = zi.filename.lower()
            if low.endswith((".pptx", ".pdf", ".docx")):
                return (0, zi.file_size)
            if Path(low).name in ("readme.md", "index.html", "package.json", "app.tsx", "app.jsx", "main.go", "main.py"):
                return (1, zi.file_size)
            return (2, zi.file_size)

        for zi in sorted(infos, key=_prio):
            parts = [p for p in Path(zi.filename).parts if p not in ("", ".")]
            if not parts or any(p.lower() in ignore_parts for p in parts) or ".." in parts:
                continue
            counts["files"] += 1
            file_list.append(f"{zi.filename} ({zi.file_size}B)")

            # Unpack safely into sandbox (cap 20MB total)
            if total_unpacked_bytes + zi.file_size <= 20 * 1024 * 1024:
                try:
                    data = zf.read(zi.filename)
                    total_unpacked_bytes += len(data)
                    out_p = (extract_dir / Path(*parts)).resolve()
                    if str(out_p).startswith(str(extract_dir.resolve())):
                        out_p.parent.mkdir(parents=True, exist_ok=True)
                        out_p.write_bytes(data)
                except Exception:
                    data = b""
            else:
                data = b""

            if not data or total_extracted_chars >= 22000:
                continue

            ext = Path(zi.filename).suffix.lower()
            snippet = ""
            try:
                if ext == ".pptx":
                    snippet = _extract_pptx_text(data)[:8000]
                    counts["pptx"] += 1
                elif ext == ".pdf":
                    snippet = _extract_pdf_text(data)[:6000]
                    counts["pdf"] += 1
                elif ext == ".docx":
                    snippet = _extract_docx_text(data)[:6000]
                    counts["docx"] += 1
                elif ext in code_exts and len(data) <= 200_000:
                    snippet = data.decode("utf-8", errors="replace")[:3500]
                    counts["code"] += 1
            except Exception as exc:
                snippet = f"(gagal ekstrak: {exc})"

            if snippet:
                block = f"=== FILE: {zi.filename} ===\n{snippet}"
                extracted_sections.append(block)
                total_extracted_chars += len(block)

    tree_txt = "\n".join(f"- {f}" for f in file_list[:60])
    if len(file_list) > 60:
        tree_txt += f"\n... (+{len(file_list) - 60} file lainnya)"

    body = (
        f"[ZIP ARCHIVE EXTRACTED: `{fname}` -> `{extract_dir}` | Total {counts['files']} file]\n"
        f"Struktur file:\n{tree_txt}\n\n"
        + "\n\n".join(extracted_sections)
    )[:24000]
    return body, counts


def _process_video_ffmpeg(raw: bytes, ext: str = "mp4") -> tuple[list[bytes], bytes | None, float]:
    tag = uuid.uuid4().hex[:10]
    tmp_dir = Path(tempfile.gettempdir())
    in_path = tmp_dir / f"tg_vid_{tag}.{ext}"
    frame_pattern = str(tmp_dir / f"tg_frm_{tag}_%d.jpg")
    wav_path = tmp_dir / f"tg_aud_{tag}.wav"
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
        with FFMPEG_SEM:
            subprocess.run(
                ["ffmpeg", "-y", "-i", str(in_path), "-vf", f"fps={fps_val:.4f},scale='min(640,iw)':-2", "-frames:v", "4", "-q:v", "5", frame_pattern],
                capture_output=True, timeout=20,
            )
            # Extract up to 180s mono 8kHz WAV audio if video has an audio track (~2.88 MB max)
            subprocess.run(
                ["ffmpeg", "-y", "-i", str(in_path), "-vn", "-t", "180", "-ar", "8000", "-ac", "1", str(wav_path)],
                capture_output=True, timeout=35,
            )
        frames = []
        for idx in range(1, 5):
            fp = tmp_dir / f"tg_frm_{tag}_{idx}.jpg"
            if fp.exists() and fp.stat().st_size > 0:
                frames.append(fp.read_bytes())
        wav_bytes = wav_path.read_bytes() if (wav_path.exists() and wav_path.stat().st_size > 1024) else None
        return frames, wav_bytes, dur
    finally:
        in_path.unlink(missing_ok=True)
        wav_path.unlink(missing_ok=True)
        for idx in range(1, 6):
            (tmp_dir / f"tg_frm_{tag}_{idx}.jpg").unlink(missing_ok=True)


def _convert_audio_to_wav(raw: bytes, ext: str = "ogg") -> bytes:
    tag = uuid.uuid4().hex[:10]
    tmp_dir = Path(tempfile.gettempdir())
    in_path = tmp_dir / f"tg_in_{tag}.{ext}"
    out_path = tmp_dir / f"tg_out_{tag}.wav"
    try:
        in_path.write_bytes(raw)
        proc = subprocess.run(
            ["ffmpeg", "-y", "-i", str(in_path), "-ar", "8000", "-ac", "1", "-t", "180", str(out_path)],
            capture_output=True, timeout=25,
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

        if ext == ".pptx":
            extracted = _extract_pptx_text(raw)
            prompt_text = caption or f"Review, nilai, dan berikan masukan revisi untuk presentasi `{fname}` ini."
            return (
                f"{prompt_text}\n\nIsi PPTX `{fname}` (tersimpan di `{saved_path}`):\n```\n{extracted}\n```",
                f"[PPTX: {fname} saved to {saved_path}] {prompt_text}",
                True,
            )

        if ext == ".zip" or mime in ("application/zip", "application/x-zip-compressed"):
            extracted, counts = _extract_zip_bundle(raw, fname, saved_path)
            prompt_text = caption or f"Buka, analisa, nilai kualitas, dan berikan saran perbaikan/revisi konkret untuk isi arsip `{fname}` ini."
            return (
                f"{prompt_text}\n\n{extracted}",
                f"[ZIP: {fname} ({counts['files']} files, {counts['pptx']} pptx, {counts['code']} code) saved to {saved_path}] {prompt_text}",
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
    for m in ("yuuhu-auto", "gemini/gemini-2.5-flash", "vengetic/nemotron-3.5-super-vl:free"):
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
    with state_lock:
        ka = dict(keepalive_state)
    ka_str = f"OK={ka['ok']} ERR={ka['err']} | Last HTTP {ka['last_code']} ({ka['last_ms']} ms @ {ka['last_time']})"
    msg = (
        f"**Status SQLite Brain, Swarm, Keep-Alive & MCP:**\n"
        f"- **SQLite Brain (`agent_brain.db`):** `{stats.get('size_mb', 0)} MB` | Soul `{stats.get('soul', 0)}` | Skills `{stats.get('skills', 0)}` | Subagents `{stats.get('subagents', 0)}` | Nomad/Ops `{stats.get('ops_docs', 0)}` | Memories `{stats.get('memories', 0)}`\n"
        f"- **Graphify Knowledge Graph:** `{stats.get('graph_nodes', 0)}` nodes | `{stats.get('graph_edges', 0)}` edges\n"
        f"- **Public Edge Keep-Alive (4m):** `{ka_str}`\n"
        f"- **Workspace OET/RMS/Klik:** `{ws_count}` files di `/home/node/workspace`\n"
        f"- **Jira & Confluence (`atklik`):** {'Connected' if secrets.get('ATLASSIAN_API_TOKEN') else 'Missing Token'}\n"
        f"- **GitLab & Git CLI:** {'Connected' if secrets.get('GITLAB_PERSONAL_ACCESS_TOKEN') else 'Missing Token'}\n"
        f"- **Multimodal & External Engines:** `ffmpeg` + `yt-dlp` + `youtube-transcript-api` + `pypdf` + `r.jina.ai` + `fxtwitter`"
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

        if importlib.util.find_spec("youtube_transcript_api") is None or not (shutil.which("yt-dlp") or Path("/opt/venv/bin/yt-dlp").exists()):
            edit_status_message(chat_id, msg_id, "⏳ Menginstal modul YouTube & medsos (`youtube-transcript-api`, `yt-dlp`)...", raw_plain=True)
            subprocess.run([sys.executable, "-m", "pip", "install", "--no-cache-dir", "-q", "youtube-transcript-api", "yt-dlp"], capture_output=True, text=True, timeout=90)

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
            f"SQLite Brain: `{stats.get('skills', 0)}` Skills | `{stats.get('subagents', 0)}` Subagents | `{stats.get('ops_docs', 0)}` Nomad/Ops | `{stats.get('graph_nodes', 0)}` Graph Nodes\n\n"
            f"**Model & Speed:**\n"
            f"- `/neon` — `yuuhu-auto` *(Default Auto-Failover: Gemini 2.5 Flash -> Vengetic)*\n"
            f"- `/fast` — `gemini/gemini-2.5-flash` *(Google AI Studio — Native Vision)*\n"
            f"- `/turbo` — `vengetic/nemotron-3.5-super-vl:free` *(Vengetic Free VL)*\n"
            f"- `/bench` | `/keepalive` | `/health` — benchmark, keep-alive & RAM/uptime\n\n"
            f"**Sub-Agent Swarm & Dunia Luar:**\n"
            f"- `/agents` — lihat semua sub-agent (`db-sql-architect`, `sre-nomad`, `code-explorer`, `pm-atlassian`, `web-scout`, `media-analyst`, `social-pulse`, `net-recon`, `sandbox-coder`)\n"
            f"- `/agent <nama> <tugas>` — panggil sub-agent spesifik secara langsung\n"
            f"- `/swarm <tugas>` — kerahkan multi sub-agent paralel\n"
            f"- `/rangkum <url>` | `/yt <url>` — rangkum YouTube, video X, TikTok, artikel web\n"
            f"- `/web <query>` | `/search <query>` — cari berita & artikel dari Google/Web\n\n"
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
        brain_db.set_chat_model(chat_id, "yuuhu-auto", db_path=DB_PATH)
        send_message(chat_id, "Model -> `yuuhu-auto` (Auto-Failover: Gemini 2.5 Flash -> Vengetic)")
        return

    if text == "/fast":
        brain_db.set_chat_model(chat_id, "gemini/gemini-2.5-flash", db_path=DB_PATH)
        send_message(chat_id, "Model -> `gemini/gemini-2.5-flash`")
        return

    if text == "/planner":
        brain_db.set_chat_model(chat_id, "yuuhu-auto", db_path=DB_PATH)
        send_message(chat_id, "Model -> `yuuhu-auto`")
        return

    if text == "/turbo":
        brain_db.set_chat_model(chat_id, "vengetic/nemotron-3.5-super-vl:free", db_path=DB_PATH)
        send_message(chat_id, "Model -> `vengetic/nemotron-3.5-super-vl:free`")
        return

    if text == "/bench":
        send_message(chat_id, "⏳ Menjalankan SQLite + 9Router benchmark...", raw_plain=True)
        run_bench(chat_id)
        return

    if text in ("/mcp", "/brain"):
        show_mcp_status(chat_id)
        return

    if text in ("/health", "/sys"):
        h = _get_container_health()
        ka = h["keepalive"]
        stats = brain_db.get_brain_stats(DB_PATH)
        ram_str = (
            f"Avail `{h['mem_avail_mb']} MB` / Total `{h['mem_total_mb']} MB` (Bot RSS `{h['rss_mb']} MB`)"
            if h["mem_total_mb"] is not None
            else "N/A (non-Linux host)"
        )
        send_message(
            chat_id,
            f"**Health & Runtime Telemetry (`@nomad7bot`):**\n"
            f"- **Uptime:** `{h['uptime']}`\n"
            f"- **Container RAM:** {ram_str}\n"
            f"- **Concurrency Guard:** `SANDBOX_SEM=2` | `FFMPEG_SEM=2` | Active BG Jobs `{h['active_jobs']}`\n"
            f"- **Keep-Alive (4m edge ping):** OK `{ka['ok']}` | ERR `{ka['err']}` | Last HTTP `{ka['last_code']}` (`{ka['last_ms']} ms`)\n"
            f"- **SQLite Brain:** `{stats.get('size_mb', 0)} MB` | `{stats.get('subagents', 0)}` Subagents | `{stats.get('skills', 0)}` Skills | `{stats.get('ops_docs', 0)}` Ops Docs",
        )
        return

    if text == "/keepalive":
        msg_id = send_message(chat_id, f"⏳ Mengecek Render Public Edge ({PUBLIC_KEEPALIVE_URL})...", raw_plain=True)
        snap = ping_render_edge_once()
        edit_status_message(
            chat_id,
            msg_id,
            f"**Render Public-Edge Keep-Alive Status:**\n"
            f"- **Target URL:** `{PUBLIC_KEEPALIVE_URL}`\n"
            f"- **Last Ping:** HTTP `{snap['last_code']}` ({snap['last_ms']} ms @ `{snap['last_time']}`)\n"
            f"- **Counter:** OK `{snap['ok']}` | ERR `{snap['err']}`"
            + (f"\n- **Last Error:** `{snap['last_error']}`" if snap.get("last_error") else ""),
        )
        return

    if text == "/agents":
        rows = brain_db.list_subagents(DB_PATH)
        lines = [f"**Sub-Agent Swarm Roster ({len(rows)} aktif di SQLite):**"]
        for a in rows:
            lines.append(f"- `{a['name']}` — *{a['role']}* (`{a['model']}`)\n  Tools: `{a['tools_csv']}`")
        lines.append("\nContoh: `/agent web-scout tren Go 2026` atau `/swarm bandingkan React vs Svelte + cek reddit & web`")
        send_message(chat_id, "\n".join(lines))
        return

    if text.startswith("/agent "):
        rest = text[len("/agent "):].strip()
        parts = rest.split(" ", 1)
        if len(parts) < 2 or not parts[1].strip():
            send_message(chat_id, "Format: `/agent <nama-subagent> <tugas>`\nKetik `/agents` untuk lihat daftar nama sub-agent.")
            return
        sa_name, sa_task = parts[0].strip().lower(), parts[1].strip()
        status_msg_id = send_message(chat_id, f"🐝 Menjalankan sub-agent `{sa_name}`...", raw_plain=True)
        stop_typing = threading.Event()
        threading.Thread(target=keep_typing, args=(chat_id, stop_typing), daemon=True).start()
        try:
            reply = run_single_subagent(chat_id, sa_name, sa_task)
        finally:
            stop_typing.set()
        edit_status_message(chat_id, status_msg_id, reply)
        return

    if text.startswith("/swarm "):
        goal = text[len("/swarm "):].strip()
        status_msg_id = send_message(chat_id, "🐝 Mengorkestrasi Sub-Agent Swarm paralel...", raw_plain=True)
        stop_typing = threading.Event()
        threading.Thread(target=keep_typing, args=(chat_id, stop_typing), daemon=True).start()
        try:
            swarm_prompt = (
                f"Tugas multi-agen untuk dikerjakan secara PARALEL: {goal}\n"
                f"WAJIB pecah tugas menjadi 2-4 sub-tugas dan panggil tool `delegate_subagents` (gunakan sub-agent paling relevan seperti "
                f"`web-scout`, `media-analyst`, `social-pulse`, `net-recon`, `sre-nomad`, `code-explorer`, `pm-atlassian`), "
                f"lalu gabungkan semua temuan menjadi jawaban lengkap dan terstruktur."
            )
            reply = ask_9router(chat_id, swarm_prompt, history_summary=text, status_msg_id=status_msg_id, enable_tools=True)
        finally:
            stop_typing.set()
        edit_status_message(chat_id, status_msg_id, reply)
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

    if text.startswith("/yt ") or text.startswith("/rangkum "):
        target = text.split(" ", 1)[1].strip()
        status_msg_id = send_message(chat_id, "🎬 Mengekstrak & merangkum konten...", raw_plain=True)
        prompt = (
            f"Rangkum lengkap dan terstruktur konten dari: {target}\n"
            f"Jika ini URL video (YouTube, x.com video, video.twimg.com, TikTok, Reels, .mp4), WAJIB panggil `summarize_video_or_youtube`. "
            f"Jika ini artikel web atau postingan X/Reddit biasa, panggil `read_web_or_social`."
        )
        reply = ask_9router(chat_id, prompt, status_msg_id=status_msg_id, enable_tools=True)
        edit_status_message(chat_id, status_msg_id, reply)
        return

    if text.startswith("/web ") or text.startswith("/search "):
        query = text.split(" ", 1)[1].strip()
        status_msg_id = send_message(chat_id, "🌐 Mencari di Google/Web...", raw_plain=True)
        prompt = f"Cari informasi terbaru di Google/Web menggunakan `web_search` tentang: {query}. Baca 1-2 artikel paling relevan pakai `read_web_or_social` lalu sajikan ringkasan akurat beserta sumber URL-nya."
        reply = ask_9router(chat_id, prompt, status_msg_id=status_msg_id, enable_tools=True)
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

    if text == "/context":
        wm = brain_db.get_working_memory(chat_id, db_path=DB_PATH)
        if not wm:
            send_message(chat_id, "Belum ada **Active Working Memory** yang tersimpan di chat ini.")
        else:
            lines = ["**Active Working Memory (Pinned Context):**"] + [f"- `{k}`: `{v}`" for k, v in wm.items()]
            lines.append("\n_Gunakan `/reset` jika ingin mengosongkan konteks sesi ini._")
            send_message(chat_id, "\n".join(lines))
        return

    if text == "/passives":
        send_message(
            chat_id,
            "**OP Passive Skills Engine (Selalu Aktif Otomatis):**\n"
            "1. **Working Memory Pinning** — otomatis mengunci `repo`, `branch`, `commit`, `file`, `Jira`, & `host` dari setiap chat/tool/reply.\n"
            "2. **Telegram Reply-To Context** — otomatis membaca bubble yang kamu reply + ekstrak entitasnya.\n"
            "3. **Parallel Live Pre-Fetch (`gitlab`, `jira`, `nocodb`)** — otomatis menarik diff/commit GitLab, detail tiket Jira, atau aset VM NocoDB SEBELUM model mulai berpikir.\n"
            "4. **Skill Aura (`108+ SQLite Skills`) & Ops Radar** — otomatis menyuntikkan SOP skill + runbook Nomad/Consul/Redis yang relevan (<5ms).\n"
            "5. **Self-Learning Memory (`auto_mem`)** — ketik `ingat ya ...` / `catat ...` untuk auto-save permanen ke `memories_fts`.\n"
            "6. **Zero-Tool Anti-Hallucination Gate** — memblokir jawaban malas/halu (`work/rms`, minta paste code) & memaksa pemanggilan tool nyata.\n\n"
            "_Semua passive skill yang terpicu langsung tampil di footer `⚡...` tiap respons._",
        )
        return

    # Extract Telegram reply_to_message context so follow-ups ("ini commit terakhirnya") never lose the quoted bubble
    reply_prefix = ""
    reply_msg = msg.get("reply_to_message")
    if isinstance(reply_msg, dict):
        quoted = (reply_msg.get("text") or reply_msg.get("caption") or "").strip()
        if quoted:
            sender_info = reply_msg.get("from") or {}
            sender_label = "yuuhu" if sender_info.get("is_bot") else (sender_info.get("first_name") or "user")
            brain_db.extract_and_update_working_memory(chat_id, quoted, db_path=DB_PATH)
            reply_prefix = f"[REPLIED-TO MESSAGE (dari {sender_label}):]\n{quoted[:1800]}\n[/REPLIED-TO MESSAGE]\n\n"

    # Multimodal or Agentic Text Chat
    status_msg_id = send_message(chat_id, "⏳ Memproses...", raw_plain=True)
    tracker = _StatusTracker(chat_id, status_msg_id, initial_phase="⏳ Memproses...")
    stop_typing = threading.Event()
    t_type = threading.Thread(target=keep_typing, args=(chat_id, stop_typing), daemon=True)
    t_type.start()
    try:
        has_media = any(msg.get(k) for k in ("photo", "document", "voice", "audio", "video", "video_note", "animation"))
        if has_media:
            doc_name = (msg.get("document") or {}).get("file_name") or "media"
            tracker.set_phase(f"📥 Mengunduh & mengekstrak `{doc_name}`...")
            user_content, summary, tools_flag = build_multimodal_input(msg)
            if user_content is None:
                tracker.stop()
                edit_status_message(chat_id, status_msg_id, "Media tidak dikenali.", raw_plain=True)
                return
            if reply_prefix and isinstance(user_content, list) and user_content and user_content[0].get("type") == "text":
                user_content[0]["text"] = reply_prefix + user_content[0]["text"]
            tracker.set_phase(f"📦 `{doc_name}` diekstrak → 🧠 Menganalisis...")
            reply = ask_9router(chat_id, user_content, history_summary=summary, status_msg_id=status_msg_id, enable_tools=tools_flag, tracker=tracker)
        elif text:
            effective_text = f"{reply_prefix}Pesan user sekarang:\n{text}" if reply_prefix else text
            reply = ask_9router(chat_id, effective_text, history_summary=text, status_msg_id=status_msg_id, enable_tools=True, tracker=tracker)
        else:
            return
    except Exception as exc:
        reply = f"Error memproses media/pesan: `{exc}`"
    finally:
        tracker.stop()
        stop_typing.set()

    edit_status_message(chat_id, status_msg_id, reply)


def main() -> None:
    threading.Thread(target=keep_render_awake_loop, daemon=True).start()

    if not BOT_TOKEN:
        print("[tg-bot] TELEGRAM_BOT_TOKEN not set; keepalive loop active, Telegram bridge disabled.", flush=True)
        while True:
            time.sleep(60)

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
        except urllib.error.HTTPError as e:
            if e.code == 409:
                print("[tg-bot] HTTP 409 Conflict (deploy handoff / another instance polling), backing off 6s...", flush=True)
                time.sleep(6)
            else:
                print(f"[tg-bot] Poll HTTP {e.code}: {e}", flush=True)
                time.sleep(5)
        except Exception as exc:
            print(f"[tg-bot] Poll error: {exc}", flush=True)
            time.sleep(5)


if __name__ == "__main__":
    main()
