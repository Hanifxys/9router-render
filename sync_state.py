#!/usr/bin/env python3
"""
Persistent state sync between Render container (/home/node/.9router, /home/node/workspace, /home/node/agent_bundle)
and a Private Hugging Face Dataset repo using HF_TOKEN + HF_DATASET_REPO.
"""
import hashlib
import json
import os
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from huggingface_hub import HfApi, snapshot_download

sys.path.insert(0, str(Path(__file__).resolve().parent))
import brain_db

DATA_DIR = Path(os.environ.get("DATA_DIR", "/home/node/.9router"))
BUNDLE_DIR = Path(os.environ.get("AGENT_BUNDLE_DIR", "/home/node/agent_bundle"))
WORKSPACE_DIR = Path(os.environ.get("WORKSPACE_DIR", "/home/node/workspace"))
HF_TOKEN = os.environ.get("HF_TOKEN", "").strip()
HF_DATASET_REPO = os.environ.get("HF_DATASET_REPO", "").strip()
SYNC_INTERVAL = int(os.environ.get("SYNC_INTERVAL_SECONDS", "300"))

PERSIST_ITEMS = ["db", "auth", "jwt-secret", "machine-id"]


def is_configured() -> bool:
    return bool(HF_TOKEN and HF_DATASET_REPO)


def _hash_file_into(h, label: bytes, fp: Path) -> None:
    if fp.exists() and fp.is_file():
        h.update(label)
        try:
            st = fp.stat()
            h.update(f"{st.st_size}:{int(st.st_mtime)}".encode())
        except OSError:
            pass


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
    _hash_file_into(h, b"memory.jsonl", BUNDLE_DIR / "memory.jsonl")
    _hash_file_into(h, b"agent_brain.db", BUNDLE_DIR / "agent_brain.db")
    _hash_file_into(h, b"agent_brain.db-wal", BUNDLE_DIR / "agent_brain.db-wal")
    return h.hexdigest()


def _safe_extract_tar(tar_path: Path, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest_dir.resolve()
    with tarfile.open(tar_path, "r:gz") as tf:
        safe_members = []
        for member in tf.getmembers():
            member_path = (dest_resolved / member.name).resolve()
            if not str(member_path).startswith(str(dest_resolved)):
                continue
            if member.issym() or member.islnk():
                continue
            safe_members.append(member)
        tf.extractall(dest_dir, members=safe_members)


def _configure_git_credentials(secrets_path: Path) -> None:
    try:
        secrets = json.loads(secrets_path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"[sync_state] Failed to parse agent-secrets.json: {exc}", flush=True)
        return

    git_name = secrets.get("GIT_USER_NAME", "").strip()
    git_email = secrets.get("GIT_USER_EMAIL", "").strip()
    gl_pat = secrets.get("GITLAB_PERSONAL_ACCESS_TOKEN", "").strip()

    try:
        if git_name:
            subprocess.run(["git", "config", "--global", "user.name", git_name], check=False)
        if git_email:
            subprocess.run(["git", "config", "--global", "user.email", git_email], check=False)
        subprocess.run(["git", "config", "--global", "credential.helper", "store"], check=False)

        if gl_pat:
            creds_file = Path.home() / ".git-credentials"
            lines = [
                f"https://oauth2:{gl_pat}@gitlab.com\n",
                f"https://mhmdhanif784:{gl_pat}@gitlab.com\n",
            ]
            creds_file.write_text("".join(lines), encoding="utf-8")
            os.chmod(creds_file, 0o600)
        print("[sync_state] Git identity & credentials configured.", flush=True)
    except Exception as exc:
        print(f"[sync_state] Git setup error: {exc}", flush=True)


def restore_workspace_and_secrets() -> None:
    if not is_configured():
        return
    BUNDLE_DIR.mkdir(parents=True, exist_ok=True)
    WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        print(f"[sync_state] Restoring workspace, secrets & SQLite Brain from {HF_DATASET_REPO}...", flush=True)
        snapshot_download(
            repo_id=HF_DATASET_REPO,
            repo_type="dataset",
            local_dir=str(BUNDLE_DIR),
            token=HF_TOKEN,
            allow_patterns=["workspace-oet-rms.tar.gz", "agent-secrets.json", "memory.jsonl", "agent_brain.db"],
        )
        tar_path = BUNDLE_DIR / "workspace-oet-rms.tar.gz"
        if tar_path.exists():
            _safe_extract_tar(tar_path, WORKSPACE_DIR)
            print(f"[sync_state] Extracted workspace snapshot -> {WORKSPACE_DIR}", flush=True)

        secrets_path = BUNDLE_DIR / "agent-secrets.json"
        if secrets_path.exists():
            os.chmod(secrets_path, 0o600)
            _configure_git_credentials(secrets_path)

        brain_db.init_db(BUNDLE_DIR / "agent_brain.db")
        print(f"[sync_state] SQLite Brain ready: {brain_db.get_brain_stats(BUNDLE_DIR / 'agent_brain.db')}", flush=True)
    except Exception as exc:
        print(f"[sync_state] Workspace/secrets restore skipped/failed: {exc}", flush=True)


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
        print("[sync_state] 9Router state restore completed.", flush=True)
    except Exception as exc:
        print(f"[sync_state] Restore skipped/failed (first run is normal): {exc}", flush=True)

    restore_workspace_and_secrets()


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
        mem_file = BUNDLE_DIR / "memory.jsonl"
        if mem_file.exists():
            api.upload_file(
                path_or_fileobj=str(mem_file),
                path_in_repo="memory.jsonl",
                repo_id=HF_DATASET_REPO,
                repo_type="dataset",
                token=HF_TOKEN,
                commit_message="chore: sync agent memory.jsonl",
            )
        db_file = BUNDLE_DIR / "agent_brain.db"
        if db_file.exists():
            snap_tmp = Path("/tmp/agent_brain_backup.db")
            brain_db.safe_sqlite_backup(db_file, snap_tmp)
            api.upload_file(
                path_or_fileobj=str(snap_tmp),
                path_in_repo="agent_brain.db",
                repo_id=HF_DATASET_REPO,
                repo_type="dataset",
                token=HF_TOKEN,
                commit_message="chore: sync agent_brain.db SQLite Brain snapshot",
            )
            snap_tmp.unlink(missing_ok=True)
        print("[sync_state] State & SQLite Brain backed up to private HF dataset.", flush=True)
    except Exception as exc:
        print(f"[sync_state] Backup error: {exc}", flush=True)


def watch() -> None:
    if not is_configured():
        return
    last_hash = compute_state_hash()
    print(f"[sync_state] Watching {DATA_DIR}, memory, & SQLite Brain every {SYNC_INTERVAL}s...", flush=True)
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
    elif cmd == "workspace":
        restore_workspace_and_secrets()
    elif cmd == "backup":
        backup()
    elif cmd == "watch":
        watch()
