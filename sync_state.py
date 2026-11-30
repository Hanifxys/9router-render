#!/usr/bin/env python3
"""
Persistent state sync between Hugging Face Spaces ephemeral disk (/home/user/data/9router)
and a Private Hugging Face Dataset repo using HF_TOKEN + HF_DATASET_REPO.
"""
import hashlib
import os
import sys
import time
from pathlib import Path
from huggingface_hub import HfApi, snapshot_download

DATA_DIR = Path(os.environ.get("DATA_DIR", "/home/user/data/9router"))
HF_TOKEN = os.environ.get("HF_TOKEN", "").strip()
HF_DATASET_REPO = os.environ.get("HF_DATASET_REPO", "").strip()
SYNC_INTERVAL = int(os.environ.get("SYNC_INTERVAL_SECONDS", "300"))

PERSIST_ITEMS = ["db", "auth", "jwt-secret", "machine-id"]


def is_configured() -> bool:
    return bool(HF_TOKEN and HF_DATASET_REPO)


def compute_state_hash() -> str:
    h = hashlib.sha256()
    for name in PERSIST_ITEMS:
        target = DATA_DIR / name
        if not target.exists():
            continue
        if target.is_file():
            h.update(name.encode())
            h.update(target.read_bytes())
        elif target.is_dir():
            for p in sorted(target.rglob("*")):
                if p.is_file() and not p.name.endswith((".wal", ".shm", ".lock")):
                    rel = p.relative_to(DATA_DIR).as_posix()
                    h.update(rel.encode())
                    try:
                        h.update(p.read_bytes())
                    except OSError:
                        pass
    return h.hexdigest()


def restore() -> None:
    if not is_configured():
        print("[sync_state] HF_TOKEN or HF_DATASET_REPO not set; running without persistent sync.", flush=True)
        return
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    api = HfApi(token=HF_TOKEN)
    try:
        api.create_repo(repo_id=HF_DATASET_REPO, repo_type="dataset", private=True, exist_ok=True)
        print(f"[sync_state] Restoring state from private dataset: {HF_DATASET_REPO}", flush=True)
        snapshot_download(
            repo_id=HF_DATASET_REPO,
            repo_type="dataset",
            local_dir=str(DATA_DIR),
            token=HF_TOKEN,
            allow_patterns=["db/**", "auth/**", "jwt-secret", "machine-id"],
        )
        print("[sync_state] Restore completed.", flush=True)
    except Exception as exc:
        print(f"[sync_state] Restore skipped/failed (first run is normal): {exc}", flush=True)


def backup() -> None:
    if not is_configured() or not DATA_DIR.exists():
        return
    api = HfApi(token=HF_TOKEN)
    try:
        api.upload_folder(
            folder_path=str(DATA_DIR),
            repo_id=HF_DATASET_REPO,
            repo_type="dataset",
            token=HF_TOKEN,
            allow_patterns=["db/**", "auth/**", "jwt-secret", "machine-id"],
            ignore_patterns=["**/*.wal", "**/*.shm", "**/*.lock", "logs/**", "runtime/**"],
            commit_message="chore: sync 9router persistent state",
        )
        print("[sync_state] State backed up to private HF dataset.", flush=True)
    except Exception as exc:
        print(f"[sync_state] Backup error: {exc}", flush=True)


def watch() -> None:
    if not is_configured():
        return
    last_hash = compute_state_hash()
    print(f"[sync_state] Watching {DATA_DIR} every {SYNC_INTERVAL}s...", flush=True)
    while True:
        time.sleep(SYNC_INTERVAL)
        current_hash = compute_state_hash()
        if current_hash != last_hash:
            backup()
            last_hash = current_hash


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "restore"
    if cmd == "restore":
        restore()
    elif cmd == "backup":
        backup()
    elif cmd == "watch":
        watch()
