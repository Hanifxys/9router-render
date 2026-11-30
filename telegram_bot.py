#!/usr/bin/env python3
"""
Ultra-lightweight (stdlib-only, <15 MB RAM) 24/7 Telegram Bot bridge for 9Router.
Connects Telegram long-polling directly to local 9Router OpenAI-compatible API.
"""
import json
import os
import time
import urllib.error
import urllib.request

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
ALLOWED_IDS_RAW = os.environ.get("TELEGRAM_ALLOWED_USER_IDS", "").strip()
ALLOWED_IDS = {x.strip() for x in ALLOWED_IDS_RAW.split(",") if x.strip()}
ROUTER_PORT = os.environ.get("PORT", "10000")
ROUTER_BASE = f"http://127.0.0.1:{ROUTER_PORT}/v1"
ROUTER_API_KEY = os.environ.get("ROUTER_API_KEY", "").strip()
DEFAULT_MODEL = os.environ.get("TELEGRAM_DEFAULT_MODEL", "frontier-planner").strip()
MAX_HISTORY = 16

TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"

chat_models: dict[int, str] = {}
chat_history: dict[int, list[dict[str, str]]] = {}


def http_json(url: str, payload: dict | None = None, headers: dict | None = None, timeout: int = 60) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = {"Content-Type": "application/json"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def send_message(chat_id: int, text: str) -> None:
    if not text:
        return
    # Telegram hard limit is 4096 chars per message
    chunk_size = 3900
    for i in range(0, len(text), chunk_size):
        chunk = text[i : i + chunk_size]
        try:
            http_json(f"{TG_API}/sendMessage", {"chat_id": chat_id, "text": chunk}, timeout=20)
        except Exception as exc:
            print(f"[tg-bot] sendMessage error: {exc}", flush=True)


def send_typing(chat_id: int) -> None:
    try:
        http_json(f"{TG_API}/sendChatAction", {"chat_id": chat_id, "action": "typing"}, timeout=10)
    except Exception:
        pass


def ask_9router(chat_id: int, user_text: str) -> str:
    model = chat_models.get(chat_id, DEFAULT_MODEL)
    history = chat_history.setdefault(chat_id, [])
    history.append({"role": "user", "content": user_text})
    if len(history) > MAX_HISTORY:
        history[:] = history[-MAX_HISTORY:]

    headers = {}
    if ROUTER_API_KEY:
        headers["Authorization"] = f"Bearer {ROUTER_API_KEY}"

    payload = {
        "model": model,
        "messages": history,
        "stream": False,
    }
    try:
        resp = http_json(f"{ROUTER_BASE}/chat/completions", payload=payload, headers=headers, timeout=180)
        reply = resp["choices"][0]["message"]["content"]
        history.append({"role": "assistant", "content": reply})
        return reply
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")[:400]
        return f"9Router HTTP {e.code} ({model}): {body}"
    except Exception as exc:
        return f"9Router error ({model}): {exc}"


def handle_message(msg: dict) -> None:
    chat_id = msg["chat"]["id"]
    user_id = str(msg.get("from", {}).get("id", ""))
    text = (msg.get("text") or "").strip()
    if not text:
        return

    if text == "/whoami":
        send_message(chat_id, f"Your Telegram User ID: {user_id}\nChat ID: {chat_id}")
        return

    if ALLOWED_IDS and user_id not in ALLOWED_IDS:
        send_message(chat_id, f"Unauthorized (ID: {user_id}). Add your ID to TELEGRAM_ALLOWED_USER_IDS on Render.")
        return

    if text in ("/start", "/help"):
        active = chat_models.get(chat_id, DEFAULT_MODEL)
        send_message(
            chat_id,
            f"9Router 24/7 Bot Active!\n"
            f"Active Model: {active}\n\n"
            f"Commands:\n"
            f"/planner - Switch to frontier-planner (Claude 5.5 / Carbon)\n"
            f"/fast - Switch to worker-fast (Neon / DeepSeek / Hydrogen)\n"
            f"/model <name> - Switch to custom model/combo\n"
            f"/reset - Clear chat context\n"
            f"/whoami - Show your Telegram User ID",
        )
        return

    if text == "/planner":
        chat_models[chat_id] = "frontier-planner"
        send_message(chat_id, "Switched model -> frontier-planner")
        return

    if text == "/fast":
        chat_models[chat_id] = "worker-fast"
        send_message(chat_id, "Switched model -> worker-fast")
        return

    if text.startswith("/model "):
        new_model = text.split(" ", 1)[1].strip()
        if new_model:
            chat_models[chat_id] = new_model
            send_message(chat_id, f"Switched model -> {new_model}")
        return

    if text == "/reset":
        chat_history[chat_id] = []
        send_message(chat_id, "Conversation context cleared.")
        return

    send_typing(chat_id)
    reply = ask_9router(chat_id, text)
    send_message(chat_id, reply)


def main() -> None:
    if not BOT_TOKEN:
        print("[tg-bot] TELEGRAM_BOT_TOKEN not set; Telegram bridge disabled.", flush=True)
        return

    # Wait briefly for 9Router local server to come up
    time.sleep(5)
    print(f"[tg-bot] Starting 24/7 Telegram polling -> {ROUTER_BASE} (default model: {DEFAULT_MODEL})", flush=True)

    offset = 0
    while True:
        try:
            res = http_json(f"{TG_API}/getUpdates?timeout=30&offset={offset}", timeout=40)
            for upd in res.get("result", []):
                offset = upd["update_id"] + 1
                msg = upd.get("message")
                if msg:
                    handle_message(msg)
        except Exception as exc:
            print(f"[tg-bot] Poll error: {exc}", flush=True)
            time.sleep(5)


if __name__ == "__main__":
    main()
