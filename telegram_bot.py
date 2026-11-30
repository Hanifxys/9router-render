#!/usr/bin/env python3
"""
Ultra-lightweight (stdlib-only) 24/7 concurrent Telegram AI Agent & Sandbox for 9Router.
Features:
- Default model: worker-fast (ag/gemini-4-neon-medium primary + failover)
- Clean Telegram HTML formatting (no raw **markdown** stars)
- Multimodal support: Photos, Text/Code Documents, and Voice/Audio notes
- Isolated Sandbox (/home/node/sandbox) for sync (/run) & long-running background jobs (/bg, /jobs, /log, /kill)
- Strict owner lock (TELEGRAM_ALLOWED_USER_IDS required for sandbox execution)
"""
import base64
import html
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
ALLOWED_IDS_RAW = os.environ.get("TELEGRAM_ALLOWED_USER_IDS", "").strip()
ALLOWED_IDS = {x.strip() for x in ALLOWED_IDS_RAW.split(",") if x.strip()}
ROUTER_PORT = os.environ.get("PORT", "10000")
ROUTER_BASE = f"http://127.0.0.1:{ROUTER_PORT}/v1"
ROUTER_API_KEY = os.environ.get("ROUTER_API_KEY", "").strip()
DEFAULT_MODEL = os.environ.get("TELEGRAM_DEFAULT_MODEL", "worker-fast").strip()
MAX_HISTORY = 16

SANDBOX_DIR = Path(os.environ.get("SANDBOX_DIR", "/home/node/sandbox"))
SANDBOX_LOGS = SANDBOX_DIR / "logs"
SANDBOX_DIR.mkdir(parents=True, exist_ok=True)
SANDBOX_LOGS.mkdir(parents=True, exist_ok=True)

TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
TG_FILE_API = f"https://api.telegram.org/file/bot{BOT_TOKEN}"

state_lock = threading.Lock()
chat_models: dict[int, str] = {}
chat_history: dict[int, list[dict]] = {}
jobs: dict[int, dict] = {}
job_counter = 0


def http_json(url: str, payload: dict | None = None, headers: dict | None = None, timeout: int = 60) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = {"Content-Type": "application/json"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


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

    # Headings -> Bold lines
    text = re.sub(r"^#{1,6}\s+(.+)$", r"<b>\1</b>", text, flags=re.MULTILINE)
    # Bold **text** or __text__
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text, flags=re.DOTALL)
    text = re.sub(r"__(.+?)__", r"<b>\1</b>", text, flags=re.DOTALL)
    # Italic *text* (only non-space bounded so bullet lists aren't touched)
    text = re.sub(r"(?<!\w)\*([^\s*][^*]*?[^\s*])\*(?!\w)", r"<i>\1</i>", text)
    # Bullet lists "- " or "* " -> "• "
    text = re.sub(r"^(\s*)[-*]\s+", r"\1• ", text, flags=re.MULTILINE)

    for i, code in enumerate(inline_codes):
        text = text.replace(f"@@INLINECODE{i}@@", code)
    for i, block in enumerate(code_blocks):
        text = text.replace(f"@@CODEBLOCK{i}@@", block)
    return text


def send_message(chat_id: int, text: str, raw_plain: bool = False) -> None:
    if not text:
        return
    formatted = text if raw_plain else md_to_telegram_html(text)
    chunk_size = 3800
    for i in range(0, len(formatted), chunk_size):
        chunk = formatted[i : i + chunk_size]
        payload = {"chat_id": chat_id, "text": chunk}
        if not raw_plain:
            payload["parse_mode"] = "HTML"
        try:
            http_json(f"{TG_API}/sendMessage", payload, timeout=20)
        except Exception:
            # Fallback to plain text if HTML tags split across chunks
            plain_chunk = re.sub(r"<[^>]+>", "", chunk)
            try:
                http_json(f"{TG_API}/sendMessage", {"chat_id": chat_id, "text": plain_chunk}, timeout=20)
            except Exception as exc2:
                print(f"[tg-bot] sendMessage fallback error: {exc2}", flush=True)


def keep_typing(chat_id: int, stop_event: threading.Event) -> None:
    while not stop_event.is_set():
        try:
            http_json(f"{TG_API}/sendChatAction", {"chat_id": chat_id, "action": "typing"}, timeout=8)
        except Exception:
            pass
        stop_event.wait(4.0)


def ask_9router(chat_id: int, user_content, history_summary: str | None = None) -> str:
    with state_lock:
        model = chat_models.get(chat_id, DEFAULT_MODEL)
        history = chat_history.setdefault(chat_id, [])
        messages_to_send = list(history) + [{"role": "user", "content": user_content}]
        # Store compact text in history to keep RAM low & avoid re-sending huge base64 blobs every turn
        stored_user = history_summary if history_summary is not None else user_content
        history.append({"role": "user", "content": stored_user})
        if len(history) > MAX_HISTORY:
            history[:] = history[-MAX_HISTORY:]

    headers = {"Authorization": f"Bearer {ROUTER_API_KEY}"} if ROUTER_API_KEY else {}
    payload = {
        "model": model,
        "messages": messages_to_send,
        "stream": False,
    }
    try:
        resp = http_json(f"{ROUTER_BASE}/chat/completions", payload=payload, headers=headers, timeout=180)
        reply = resp["choices"][0]["message"]["content"]
        with state_lock:
            chat_history.setdefault(chat_id, []).append({"role": "assistant", "content": reply})
        return reply
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")[:400]
        return f"9Router HTTP {e.code} ({model}): {body}"
    except Exception as exc:
        return f"9Router error ({model}): {exc}"


def check_sandbox_allowed(chat_id: int) -> bool:
    if not ALLOWED_IDS:
        send_message(
            chat_id,
            "<b>Sandbox terkunci demi keamanan!</b>\n"
            "Set dulu env <code>TELEGRAM_ALLOWED_USER_IDS</code> di Render dengan User ID kamu (ketik /whoami untuk lihat ID).",
            raw_plain=False,
        )
        return False
    return True


def run_sync_sandbox(chat_id: int, cmd: str) -> None:
    if not check_sandbox_allowed(chat_id):
        return
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd,
            shell=True,
            cwd=str(SANDBOX_DIR),
            capture_output=True,
            text=True,
            timeout=60,
        )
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
            proc = subprocess.Popen(
                cmd,
                shell=True,
                cwd=str(SANDBOX_DIR),
                stdout=lf,
                stderr=subprocess.STDOUT,
                text=True,
            )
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
        send_message(
            chat_id,
            f"Background Job **#{jid}** selesai! Exit: `{rc}` ({elapsed}s)\n```\n{tail or '(no output)'}\n```",
        )

    threading.Thread(target=_runner, daemon=True).start()


def run_bench(chat_id: int) -> None:
    headers = {"Authorization": f"Bearer {ROUTER_API_KEY}"} if ROUTER_API_KEY else {}
    lines = ["**Live 9Router Latency Benchmark:**"]
    for m in ("worker-fast", "frontier-planner", "ag/gemini-4-hydrogen-low"):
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


def build_multimodal_input(msg: dict):
    """Handle photo, document/file, and voice/audio messages."""
    caption = (msg.get("caption") or "").strip()

    # 1. Photo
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

    # 2. Voice note or Audio file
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

    # 3. Document / File
    if msg.get("document"):
        doc = msg["document"]
        fname = doc.get("file_name", "uploaded_file")
        mime = doc.get("mime_type", "")
        raw, _ = download_telegram_file(doc["file_id"])
        # Save a copy in sandbox so user can also execute/process it with /run or /bg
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

        # Decode text/code/log/json/csv files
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
            f"**9Router 24/7 AI Agent & Sandbox Aktif!**\n"
            f"Model Aktif: `{active}`\n"
            f"Support: **Chat, Foto, File/Dokumen, Voice Note, & Sandbox**\n\n"
            f"**Model Commands:**\n"
            f"- `/neon` atau `/fast` — `worker-fast` (Gemini 4 Neon + Hydrogen failover)\n"
            f"- `/planner` — `frontier-planner` (Claude 5.5 + Carbon)\n"
            f"- `/turbo` — `ag/gemini-4-hydrogen-low` (21.9 tok/s)\n"
            f"- `/model <nama>` — ganti model/combo bebas\n"
            f"- `/bench` — tes latency real-time\n"
            f"- `/reset` — hapus riwayat chat\n\n"
            f"**Sandbox Commands** (`/home/node/sandbox`):\n"
            f"- `/run <cmd>` — jalankan command cepat (maks 60s)\n"
            f"- `/bg <cmd>` — jalankan task lama di background (auto-notif saat selesai)\n"
            f"- `/jobs` — lihat daftar background job\n"
            f"- `/log <id>` — baca output log job\n"
            f"- `/kill <id>` — hentikan job",
        )
        return

    if text in ("/neon", "/fast"):
        with state_lock:
            chat_models[chat_id] = "worker-fast"
        send_message(chat_id, "Model switched -> `worker-fast` (Gemini 4 Neon primary)")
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
        send_message(chat_id, "Menjalankan live benchmark...")
        run_bench(chat_id)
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

    # Sandbox commands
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

    # Multimodal or text chat
    stop_typing = threading.Event()
    t_type = threading.Thread(target=keep_typing, args=(chat_id, stop_typing), daemon=True)
    t_type.start()
    try:
        if msg.get("photo") or msg.get("document") or msg.get("voice") or msg.get("audio"):
            user_content, summary = build_multimodal_input(msg)
            if user_content is None:
                return
            reply = ask_9router(chat_id, user_content, history_summary=summary)
        elif text:
            reply = ask_9router(chat_id, text)
        else:
            return
    except Exception as exc:
        reply = f"Error memproses media/pesan: `{exc}`"
    finally:
        stop_typing.set()

    send_message(chat_id, reply)


def main() -> None:
    if not BOT_TOKEN:
        print("[tg-bot] TELEGRAM_BOT_TOKEN not set; Telegram bridge disabled.", flush=True)
        return

    time.sleep(5)
    print(f"[tg-bot] Starting 24/7 Multimodal + Sandbox Telegram Bot -> {ROUTER_BASE} (default: {DEFAULT_MODEL})", flush=True)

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
