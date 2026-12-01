#!/usr/bin/env python3
"""
Persistent SQLite + FTS5 Brain, Graphify Knowledge Graph, & Diagram Engine for @nomad7bot.
Thread-safe short-lived SQLite connections with WAL mode. Zero external pip dependencies.
"""
import base64
import json
import os
import re
import sqlite3
import time
import urllib.request
import zlib
from collections import deque
from pathlib import Path

DB_PATH = Path(os.environ.get("AGENT_BUNDLE_DIR", "/home/node/agent_bundle")) / "agent_brain.db"


def _connect(db_path: Path = DB_PATH) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=20.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


def init_db(db_path: Path = DB_PATH) -> None:
    with _connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS agent_soul (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS skills (
                name TEXT PRIMARY KEY,
                description TEXT NOT NULL,
                content TEXT NOT NULL,
                source TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS skills_fts USING fts5(
                name, description, content, tokenize='porter unicode61'
            );

            CREATE TABLE IF NOT EXISTS ops_knowledge (
                doc_id TEXT PRIMARY KEY,
                category TEXT NOT NULL,
                title TEXT NOT NULL,
                path TEXT NOT NULL,
                content TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS ops_knowledge_fts USING fts5(
                doc_id UNINDEXED, category, title, path, content, tokenize='porter unicode61'
            );

            CREATE TABLE IF NOT EXISTS memories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                topic TEXT NOT NULL,
                fact TEXT NOT NULL,
                tags TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                mem_id UNINDEXED, topic, fact, tags, tokenize='porter unicode61'
            );

            CREATE TABLE IF NOT EXISTS graph_nodes (
                node_id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                label TEXT NOT NULL,
                path TEXT NOT NULL,
                metadata TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS graph_edges (
                src TEXT NOT NULL,
                dst TEXT NOT NULL,
                relation TEXT NOT NULL,
                confidence TEXT NOT NULL,
                detail TEXT NOT NULL,
                PRIMARY KEY (src, dst, relation)
            );
            CREATE INDEX IF NOT EXISTS idx_graph_edges_src ON graph_edges(src);
            CREATE INDEX IF NOT EXISTS idx_graph_edges_dst ON graph_edges(dst);

            CREATE TABLE IF NOT EXISTS chat_sessions (
                chat_id INTEGER PRIMARY KEY,
                model TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_chat_messages_chat ON chat_messages(chat_id, id);

            CREATE TABLE IF NOT EXISTS chat_working_memory (
                chat_id INTEGER NOT NULL,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY (chat_id, key)
            );

            CREATE TABLE IF NOT EXISTS subagents (
                name TEXT PRIMARY KEY,
                role TEXT NOT NULL,
                model TEXT NOT NULL,
                tools_csv TEXT NOT NULL,
                system_prompt TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            );
            """
        )
        seed_default_subagents(conn)


def _fts_expr(query: str, require_all: bool = False) -> str:
    tokens = re.findall(r"[A-Za-z0-9_]+", query or "")
    if not tokens:
        return ""
    tokens = tokens[:8]
    quoted = [f'"{t}"*' for t in tokens]
    joiner = " AND " if require_all else " OR "
    return joiner.join(quoted)


# ---------------------------------------------------------------------------
# Agent Soul
# ---------------------------------------------------------------------------

def set_soul(key: str, value: str, db_path: Path = DB_PATH) -> None:
    now = int(time.time())
    with _connect(db_path) as conn:
        conn.execute(
            "INSERT INTO agent_soul(key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key.strip(), value.strip(), now),
        )


def list_soul(db_path: Path = DB_PATH) -> list[dict]:
    if not db_path.exists():
        return []
    with _connect(db_path) as conn:
        rows = conn.execute("SELECT key, value, updated_at FROM agent_soul ORDER BY key").fetchall()
        return [dict(r) for r in rows]


def get_soul_prompt(db_path: Path = DB_PATH) -> str:
    rows = list_soul(db_path)
    if not rows:
        return (
            "Kamu adalah asisten AI teknis dan arsitek sistem pribadi Muhamad Hanif di Telegram "
            "dengan akses penuh ke source code OET/RMS/Klik, SQLite Brain (Soul, Skills, Nomad/Consul Ops, Graphify), "
            "Diagram Designer (Mermaid/Drawio), Jira, Confluence, GitLab, Git, dan Sandbox Linux."
        )
    parts = ["[AGENT SOUL & OPERATING IDENTITY]"]
    for r in rows:
        parts.append(f"- {r['key']}: {r['value']}")
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Skills (SQLite + FTS5)
# ---------------------------------------------------------------------------

def upsert_skill(name: str, description: str, content: str, source: str = "custom", db_path: Path = DB_PATH) -> None:
    now = int(time.time())
    name = name.strip()
    description = (description or "").strip()
    content = (content or "").strip()
    with _connect(db_path) as conn:
        conn.execute(
            "INSERT INTO skills(name, description, content, source, updated_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(name) DO UPDATE SET description=excluded.description, content=excluded.content, "
            "source=excluded.source, updated_at=excluded.updated_at",
            (name, description, content, source, now),
        )
        conn.execute("DELETE FROM skills_fts WHERE name = ?", (name,))
        conn.execute(
            "INSERT INTO skills_fts(name, description, content) VALUES (?, ?, ?)",
            (name, description, content),
        )


def search_skills(query: str, limit: int = 6, db_path: Path = DB_PATH) -> list[dict]:
    if not db_path.exists():
        return []
    with _connect(db_path) as conn:
        expr = _fts_expr(query)
        rows = []
        if expr:
            try:
                rows = conn.execute(
                    "SELECT s.name, s.description, s.source, bm25(skills_fts) AS rank "
                    "FROM skills_fts JOIN skills s ON s.name = skills_fts.name "
                    "WHERE skills_fts MATCH ? ORDER BY rank LIMIT ?",
                    (expr, limit),
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []
        if not rows:
            like_q = f"%{(query or '').strip()}%"
            rows = conn.execute(
                "SELECT name, description, source, 0.0 AS rank FROM skills "
                "WHERE name LIKE ? OR description LIKE ? ORDER BY name LIMIT ?",
                (like_q, like_q, limit),
            ).fetchall()
        return [dict(r) for r in rows]


def get_skill(name: str, db_path: Path = DB_PATH) -> dict | None:
    if not db_path.exists():
        return None
    with _connect(db_path) as conn:
        row = conn.execute("SELECT name, description, content, source, updated_at FROM skills WHERE name = ?", (name.strip(),)).fetchone()
        if not row:
            row = conn.execute(
                "SELECT name, description, content, source, updated_at FROM skills WHERE name LIKE ? LIMIT 1",
                (f"%{name.strip()}%",),
            ).fetchone()
        return dict(row) if row else None


# ---------------------------------------------------------------------------
# Ops / Nomad / Consul / Runbook Knowledge (SQLite + FTS5)
# ---------------------------------------------------------------------------

def upsert_ops_doc(doc_id: str, category: str, title: str, path: str, content: str, db_path: Path = DB_PATH) -> None:
    now = int(time.time())
    with _connect(db_path) as conn:
        conn.execute(
            "INSERT INTO ops_knowledge(doc_id, category, title, path, content, updated_at) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(doc_id) DO UPDATE SET category=excluded.category, title=excluded.title, path=excluded.path, "
            "content=excluded.content, updated_at=excluded.updated_at",
            (doc_id, category, title, path, content, now),
        )
        conn.execute("DELETE FROM ops_knowledge_fts WHERE doc_id = ?", (doc_id,))
        conn.execute(
            "INSERT INTO ops_knowledge_fts(doc_id, category, title, path, content) VALUES (?, ?, ?, ?, ?)",
            (doc_id, category, title, path, content),
        )


def search_ops(query: str, limit: int = 6, db_path: Path = DB_PATH) -> list[dict]:
    if not db_path.exists():
        return []
    with _connect(db_path) as conn:
        expr = _fts_expr(query)
        rows = []
        if expr:
            try:
                rows = conn.execute(
                    "SELECT o.doc_id, o.category, o.title, o.path, substr(o.content, 1, 900) AS snippet, "
                    "bm25(ops_knowledge_fts) AS rank "
                    "FROM ops_knowledge_fts JOIN ops_knowledge o ON o.doc_id = ops_knowledge_fts.doc_id "
                    "WHERE ops_knowledge_fts MATCH ? ORDER BY rank LIMIT ?",
                    (expr, limit),
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []
        if not rows:
            like_q = f"%{(query or '').strip()}%"
            rows = conn.execute(
                "SELECT doc_id, category, title, path, substr(content, 1, 900) AS snippet, 0.0 AS rank "
                "FROM ops_knowledge WHERE title LIKE ? OR path LIKE ? OR content LIKE ? LIMIT ?",
                (like_q, like_q, like_q, limit),
            ).fetchall()
        return [dict(r) for r in rows]


def get_ops_doc(doc_id_or_path: str, db_path: Path = DB_PATH) -> dict | None:
    if not db_path.exists():
        return None
    q = (doc_id_or_path or "").strip()
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT doc_id, category, title, path, content, updated_at FROM ops_knowledge "
            "WHERE doc_id = ? OR path LIKE ? OR title LIKE ? LIMIT 1",
            (q, f"%{q}%", f"%{q}%"),
        ).fetchone()
        return dict(row) if row else None


# ---------------------------------------------------------------------------
# Episodic Memories (SQLite + FTS5)
# ---------------------------------------------------------------------------

def save_memory(topic: str, fact: str, tags: str = "", db_path: Path = DB_PATH) -> int:
    now = int(time.time())
    with _connect(db_path) as conn:
        cur = conn.execute(
            "INSERT INTO memories(topic, fact, tags, created_at) VALUES (?, ?, ?, ?)",
            (topic.strip(), fact.strip(), tags.strip(), now),
        )
        mem_id = cur.lastrowid
        conn.execute(
            "INSERT INTO memories_fts(mem_id, topic, fact, tags) VALUES (?, ?, ?, ?)",
            (str(mem_id), topic.strip(), fact.strip(), tags.strip()),
        )
        return int(mem_id)


def search_memories(query: str, limit: int = 8, db_path: Path = DB_PATH) -> list[dict]:
    if not db_path.exists():
        return []
    with _connect(db_path) as conn:
        q = (query or "").strip()
        if not q:
            rows = conn.execute(
                "SELECT id, topic, fact, tags, created_at FROM memories ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]
        expr = _fts_expr(q)
        rows = []
        if expr:
            try:
                rows = conn.execute(
                    "SELECT m.id, m.topic, m.fact, m.tags, m.created_at "
                    "FROM memories_fts JOIN memories m ON m.id = CAST(memories_fts.mem_id AS INTEGER) "
                    "WHERE memories_fts MATCH ? ORDER BY bm25(memories_fts) LIMIT ?",
                    (expr, limit),
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []
        if not rows:
            like_q = f"%{q}%"
            rows = conn.execute(
                "SELECT id, topic, fact, tags, created_at FROM memories "
                "WHERE topic LIKE ? OR fact LIKE ? OR tags LIKE ? ORDER BY id DESC LIMIT ?",
                (like_q, like_q, like_q, limit),
            ).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Graphify Engine (Nodes, Edges, BFS Neighborhood, Shortest Path, HTML Viz)
# ---------------------------------------------------------------------------

def upsert_graph_node(conn: sqlite3.Connection, node_id: str, kind: str, label: str, path: str = "", metadata: dict | None = None) -> None:
    conn.execute(
        "INSERT INTO graph_nodes(node_id, kind, label, path, metadata) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(node_id) DO UPDATE SET kind=excluded.kind, label=excluded.label, path=excluded.path, metadata=excluded.metadata",
        (node_id, kind, label, path, json.dumps(metadata or {}, ensure_ascii=False)),
    )


def upsert_graph_edge(conn: sqlite3.Connection, src: str, dst: str, relation: str, confidence: str = "EXTRACTED", detail: str = "") -> None:
    conn.execute(
        "INSERT INTO graph_edges(src, dst, relation, confidence, detail) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(src, dst, relation) DO UPDATE SET confidence=excluded.confidence, detail=excluded.detail",
        (src, dst, relation, confidence, detail),
    )


def graph_index_directory(root_dir: Path, scope_prefix: str = "", db_path: Path = DB_PATH) -> dict:
    """Scan Nomad/HCL, package.json, go.mod, and code imports to build/update Graphify graph."""
    if not root_dir.exists():
        return {"nodes_added": 0, "edges_added": 0, "error": f"Path not found: {root_dir}"}

    skip_dirs = {
        "node_modules", ".git", "dist", "build", ".next", ".nuxt", ".output",
        "coverage", "vendor", "target", ".venv", "__pycache__", ".terraform",
    }
    nodes_count = 0
    edges_count = 0

    with _connect(db_path) as conn:
        for dirpath, dirnames, filenames in os.walk(root_dir):
            dirnames[:] = [d for d in dirnames if d not in skip_dirs]
            dp = Path(dirpath)
            try:
                rel_dir = dp.relative_to(root_dir).as_posix()
            except ValueError:
                rel_dir = dp.name
            dir_scope = f"{scope_prefix}/{rel_dir}".strip("/") if scope_prefix else rel_dir

            # 1. package.json service node
            if "package.json" in filenames:
                pj = dp / "package.json"
                try:
                    data = json.loads(pj.read_text(encoding="utf-8", errors="replace"))
                    pkg_name = data.get("name") or dp.name
                    nid = f"svc:{pkg_name}"
                    upsert_graph_node(conn, nid, "service_node", pkg_name, dir_scope, {"stack": "node"})
                    nodes_count += 1
                    for dep in list((data.get("dependencies") or {}).keys())[:12]:
                        if dep in ("express", "fastify", "hono", "axios", "redis", "ioredis", "pg", "mongoose", "kafkajs", "amqplib", "react", "next", "playwright"):
                            did = f"dep:{dep}"
                            upsert_graph_node(conn, did, "dependency", dep, "", {})
                            upsert_graph_edge(conn, nid, did, "USES_LIB", "EXTRACTED", dir_scope)
                            edges_count += 1
                except Exception:
                    pass

            # 2. go.mod service node
            if "go.mod" in filenames:
                gm = dp / "go.mod"
                try:
                    txt = gm.read_text(encoding="utf-8", errors="replace")
                    m = re.search(r"^module\s+(\S+)", txt, re.MULTILINE)
                    mod_name = m.group(1).split("/")[-1] if m else dp.name
                    nid = f"svc:{mod_name}"
                    upsert_graph_node(conn, nid, "service_go", mod_name, dir_scope, {"module": m.group(1) if m else mod_name})
                    nodes_count += 1
                    for key, label in (("gorm", "postgresql"), ("pgx", "postgresql"), ("redis", "redis"), ("sarama", "kafka"), ("kafka", "kafka"), ("gin", "gin"), ("fiber", "fiber"), ("echo", "echo"), ("consul", "consul")):
                        if key in txt.lower():
                            did = f"infra:{label}"
                            upsert_graph_node(conn, did, "infra", label, "", {})
                            upsert_graph_edge(conn, nid, did, "DEPENDS_ON", "EXTRACTED", "go.mod")
                            edges_count += 1
                except Exception:
                    pass

            # 3. Nomad / HCL files
            for fn in filenames:
                fp = dp / fn
                ext = fp.suffix.lower()
                rel_file = f"{dir_scope}/{fn}".strip("/")
                if ext in (".nomad", ".hcl"):
                    try:
                        txt = fp.read_text(encoding="utf-8", errors="replace")[:120000]
                        job_m = re.search(r'job\s+"([^"]+)"', txt)
                        job_name = job_m.group(1) if job_m else fp.stem
                        jid = f"nomad:{job_name}"
                        dcs = re.findall(r'datacenters\s*=\s*\[([^\]]+)\]', txt)
                        upsert_graph_node(conn, jid, "nomad_job", job_name, rel_file, {"datacenters": dcs[0] if dcs else ""})
                        nodes_count += 1

                        for svc_m in re.findall(r'service\s*\{[^}]*?name\s*=\s*"([^"]+)"', txt, re.DOTALL):
                            sid = f"consul:{svc_m}"
                            upsert_graph_node(conn, sid, "consul_service", svc_m, rel_file, {})
                            upsert_graph_edge(conn, jid, sid, "REGISTERS_CONSUL", "EXTRACTED", rel_file)
                            edges_count += 1

                        for up_m in re.findall(r'destination_name\s*=\s*"([^"]+)"', txt):
                            uid = f"consul:{up_m}"
                            upsert_graph_node(conn, uid, "consul_service", up_m, "", {})
                            upsert_graph_edge(conn, jid, uid, "CALLS_UPSTREAM", "EXTRACTED", rel_file)
                            edges_count += 1

                        for dc in ("tbs", "bsd", "prod", "preprod", "sandbox"):
                            if re.search(rf"\b{dc}\b", fn.lower()) or re.search(rf'"{dc}"', txt.lower()):
                                dcid = f"env:{dc}"
                                upsert_graph_node(conn, dcid, "environment", dc.upper(), "", {})
                                upsert_graph_edge(conn, jid, dcid, "DEPLOYED_IN", "INFERRED", rel_file)
                                edges_count += 1
                    except Exception:
                        pass

                # 4. Cross-service URL / HTTP references inside JS/TS/Go/Python/Shell
                elif ext in (".js", ".mjs", ".ts", ".go", ".py", ".sh") and fp.stat().st_size < 256 * 1024:
                    try:
                        txt = fp.read_text(encoding="utf-8", errors="replace")
                        src_svc = dir_scope.split("/")[1] if "/" in dir_scope else dir_scope
                        src_id = f"svc:{src_svc or fp.stem}"
                        found_targets = set(re.findall(r"\b((?:oet|rms)-[a-z0-9-]+|crmbe-service|workflow-service|template-service|system-service|user-service|webui|point-service|program-service|ticket-service|report-service|configuration-service|notification-service|kafka-service|cron-service)\b", txt))
                        if found_targets:
                            upsert_graph_node(conn, src_id, "module_group", src_svc or fp.stem, dir_scope, {})
                            nodes_count += 1
                            for tgt in found_targets:
                                if tgt == src_svc:
                                    continue
                                tid = f"consul:{tgt}"
                                upsert_graph_node(conn, tid, "service_ref", tgt, "", {})
                                upsert_graph_edge(conn, src_id, tid, "REFERENCES", "INFERRED", rel_file)
                                edges_count += 1
                    except Exception:
                        pass

    return {"nodes_touched": nodes_count, "edges_touched": edges_count}


def graph_query(query: str, mode: str = "bfs", depth: int = 2, db_path: Path = DB_PATH) -> dict:
    if not db_path.exists():
        return {"nodes": [], "edges": [], "god_nodes": []}
    q = (query or "").strip().lower()
    with _connect(db_path) as conn:
        god_rows = conn.execute(
            "SELECT n.node_id, n.kind, n.label, COUNT(*) AS degree "
            "FROM graph_nodes n JOIN graph_edges e ON n.node_id = e.src OR n.node_id = e.dst "
            "GROUP BY n.node_id ORDER BY degree DESC LIMIT 10"
        ).fetchall()

        if not q:
            seeds = [dict(r) for r in god_rows[:5]]
        else:
            seeds = [
                dict(r)
                for r in conn.execute(
                    "SELECT node_id, kind, label, path, metadata FROM graph_nodes "
                    "WHERE lower(label) LIKE ? OR lower(node_id) LIKE ? OR lower(path) LIKE ? LIMIT 8",
                    (f"%{q}%", f"%{q}%", f"%{q}%"),
                ).fetchall()
            ]

        visited: dict[str, dict] = {s["node_id"]: s for s in seeds if "node_id" in s}
        frontier = list(visited.keys())
        collected_edges: list[dict] = []
        seen_edge_keys = set()

        for _ in range(max(1, min(int(depth), 3))):
            if not frontier:
                break
            placeholders = ",".join("?" for _ in frontier)
            erows = conn.execute(
                f"SELECT src, dst, relation, confidence, detail FROM graph_edges "
                f"WHERE src IN ({placeholders}) OR dst IN ({placeholders}) LIMIT 80",
                frontier + frontier,
            ).fetchall()
            next_frontier = []
            for er in erows:
                ek = (er["src"], er["dst"], er["relation"])
                if ek not in seen_edge_keys:
                    seen_edge_keys.add(ek)
                    collected_edges.append(dict(er))
                for nid in (er["src"], er["dst"]):
                    if nid not in visited:
                        nrow = conn.execute(
                            "SELECT node_id, kind, label, path, metadata FROM graph_nodes WHERE node_id = ?",
                            (nid,),
                        ).fetchone()
                        if nrow:
                            visited[nid] = dict(nrow)
                            next_frontier.append(nid)
            frontier = next_frontier[:25]

        return {
            "matched_seeds": [s.get("label") for s in seeds],
            "nodes": list(visited.values())[:40],
            "edges": collected_edges[:60],
            "god_nodes": [dict(r) for r in god_rows],
        }


def graph_shortest_path(src_query: str, dst_query: str, db_path: Path = DB_PATH) -> dict:
    if not db_path.exists():
        return {"found": False, "path": []}
    with _connect(db_path) as conn:
        src_rows = conn.execute(
            "SELECT node_id FROM graph_nodes WHERE lower(label) LIKE ? OR lower(node_id) LIKE ? LIMIT 3",
            (f"%{src_query.lower()}%", f"%{src_query.lower()}%"),
        ).fetchall()
        dst_rows = conn.execute(
            "SELECT node_id FROM graph_nodes WHERE lower(label) LIKE ? OR lower(node_id) LIKE ? LIMIT 5",
            (f"%{dst_query.lower()}%", f"%{dst_query.lower()}%"),
        ).fetchall()
        if not src_rows or not dst_rows:
            return {"found": False, "error": "Source or target node not found in graph."}

        targets = {r["node_id"] for r in dst_rows}
        adj: dict[str, list[tuple[str, str]]] = {}
        for er in conn.execute("SELECT src, dst, relation FROM graph_edges").fetchall():
            adj.setdefault(er["src"], []).append((er["dst"], er["relation"]))
            adj.setdefault(er["dst"], []).append((er["src"], f"<-{er['relation']}"))

        q_bfs = deque([(r["node_id"], [(r["node_id"], "START")]) for r in src_rows])
        seen = {r["node_id"] for r in src_rows}
        while q_bfs:
            cur, path = q_bfs.popleft()
            if cur in targets:
                return {"found": True, "hops": len(path) - 1, "path": path}
            if len(path) >= 7:
                continue
            for nxt, rel in adj.get(cur, []):
                if nxt not in seen:
                    seen.add(nxt)
                    q_bfs.append((nxt, path + [(nxt, rel)]))
        return {"found": False, "error": f"No connection path found within 6 hops between {src_query} and {dst_query}."}


def export_graph_html(title: str = "Graphify Architecture Map", filter_query: str = "", db_path: Path = DB_PATH) -> bytes:
    data = graph_query(filter_query, depth=2, db_path=db_path)
    nodes_js = json.dumps([{"id": n["node_id"], "label": n.get("label", n["node_id"]), "kind": n.get("kind", "node"), "path": n.get("path", "")} for n in data["nodes"]])
    edges_js = json.dumps([{"source": e["src"], "target": e["dst"], "rel": e["relation"], "conf": e["confidence"]} for e in data["edges"]])
    html_doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>{html_escape(title)}</title>
<style>
  body {{ margin:0; background:#0b1020; color:#e5e7eb; font-family:system-ui,-apple-system,sans-serif; overflow:hidden; }}
  #hud {{ position:fixed; top:12px; left:12px; right:12px; z-index:10; display:flex; justify-content:space-between; align-items:center; pointer-events:none; }}
  .card {{ background:rgba(17,24,39,0.88); border:1px solid #374151; padding:10px 14px; border-radius:10px; pointer-events:auto; max-width:90vw; }}
  h1 {{ margin:0 0 4px; font-size:15px; color:#60a5fa; }}
  p {{ margin:0; font-size:12px; color:#9ca3af; }}
  #tooltip {{ position:fixed; bottom:14px; left:14px; background:rgba(17,24,39,0.95); border:1px solid #4b5563; padding:10px 14px; border-radius:8px; font-size:12px; display:none; max-width:90vw; }}
  svg {{ width:100vw; height:100vh; display:block; cursor:grab; }}
</style>
</head>
<body>
<div id="hud">
  <div class="card">
    <h1>{html_escape(title)}</h1>
    <p>Nodes: {len(data["nodes"])} | Edges: {len(data["edges"])} | Tap/drag nodes to inspect</p>
  </div>
</div>
<div id="tooltip"></div>
<svg id="g"></svg>
<script>
const nodes = {nodes_js};
const edges = {edges_js};
const W = window.innerWidth, H = window.innerHeight;
const svg = document.getElementById('g'), tip = document.getElementById('tooltip');
const colors = {{ nomad_job:'#f97316', consul_service:'#38bdf8', service_go:'#22c55e', service_node:'#a855f7', environment:'#eab308', infra:'#ef4444' }};
nodes.forEach((n, i) => {{ const a = (i / Math.max(nodes.length,1)) * Math.PI * 2; n.x = W/2 + Math.cos(a)*Math.min(W,H)*0.28; n.y = H/2 + Math.sin(a)*Math.min(W,H)*0.28; n.vx=0; n.vy=0; }});
const byId = Object.fromEntries(nodes.map(n => [n.id, n]));
for (let step=0; step<180; step++) {{
  for (let i=0; i<nodes.length; i++) for (let j=i+1; j<nodes.length; j++) {{
    const dx = nodes[j].x - nodes[i].x, dy = nodes[j].y - nodes[i].y, d2 = Math.max(dx*dx+dy*dy, 80);
    const f = 3200 / d2, inv = f / Math.sqrt(d2);
    nodes[i].vx -= dx*inv; nodes[i].vy -= dy*inv; nodes[j].vx += dx*inv; nodes[j].vy += dy*inv;
  }}
  edges.forEach(e => {{ const a = byId[e.source], b = byId[e.target]; if(!a||!b) return; const dx=b.x-a.x, dy=b.y-a.y; a.vx+=dx*0.015; a.vy+=dy*0.015; b.vx-=dx*0.015; b.vy-=dy*0.015; }});
  nodes.forEach(n => {{ n.vx = (n.vx + (W/2-n.x)*0.008)*0.78; n.vy = (n.vy + (H/2-n.y)*0.008)*0.78; n.x = Math.max(40, Math.min(W-40, n.x+n.vx)); n.y = Math.max(60, Math.min(H-40, n.y+n.vy)); }});
}}
const ns = 'http://www.w3.org/2000/svg';
edges.forEach(e => {{ const a=byId[e.source], b=byId[e.target]; if(!a||!b) return; const l=document.createElementNS(ns,'line'); l.setAttribute('x1',a.x); l.setAttribute('y1',a.y); l.setAttribute('x2',b.x); l.setAttribute('y2',b.y); l.setAttribute('stroke', e.conf==='INFERRED'?'#64748b':'#38bdf8'); l.setAttribute('stroke-opacity','0.45'); l.setAttribute('stroke-width','1.4'); if(e.conf==='INFERRED') l.setAttribute('stroke-dasharray','4,3'); svg.appendChild(l); }});
nodes.forEach(n => {{
  const g = document.createElementNS(ns,'g');
  const c = document.createElementNS(ns,'circle'); c.setAttribute('cx',n.x); c.setAttribute('cy',n.y); c.setAttribute('r', 9); c.setAttribute('fill', colors[n.kind]||'#94a3b8'); c.setAttribute('stroke','#0f172a'); c.setAttribute('stroke-width','2');
  const t = document.createElementNS(ns,'text'); t.setAttribute('x',n.x+12); t.setAttribute('y',n.y+4); t.setAttribute('fill','#e5e7eb'); t.setAttribute('font-size','11'); t.textContent = n.label;
  g.appendChild(c); g.appendChild(t);
  g.addEventListener('click', () => {{ tip.style.display='block'; tip.innerHTML = '<b>'+n.label+'</b> ('+n.kind+')<br/>ID: '+n.id+(n.path?'<br/>Path: '+n.path:''); }});
  svg.appendChild(g);
}});
</script>
</body>
</html>"""
    return html_doc.encode("utf-8")


def html_escape(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


# ---------------------------------------------------------------------------
# Diagram Rendering (Mermaid PNG via mermaid.ink + Draw.io XML)
# ---------------------------------------------------------------------------

def mermaid_to_png_url(mermaid_code: str, use_pako: bool = True) -> str:
    code = (mermaid_code or "").strip()
    if use_pako:
        state = json.dumps({"code": code, "mermaid": {"theme": "dark"}}).encode("utf-8")
        compressed = zlib.compress(state, level=9)
        encoded = base64.urlsafe_b64encode(compressed).decode("ascii")
        return f"https://mermaid.ink/img/pako:{encoded}?type=png&bgColor=0b1020"
    encoded_plain = base64.urlsafe_b64encode(code.encode("utf-8")).decode("ascii")
    return f"https://mermaid.ink/img/{encoded_plain}?type=png&bgColor=0b1020"


def render_mermaid_png(mermaid_code: str) -> bytes:
    last_err = None
    for use_pako in (True, False):
        url = mermaid_to_png_url(mermaid_code, use_pako=use_pako)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "9Router-Agent/1.0"})
            with urllib.request.urlopen(req, timeout=25) as resp:
                data = resp.read()
                if data[:8] == b"\x89PNG\r\n\x1a\n" or len(data) > 500:
                    return data
        except Exception as exc:
            last_err = exc
    raise RuntimeError(f"Mermaid PNG render failed: {last_err}")


# ---------------------------------------------------------------------------
# Chat Persistence & Backup
# ---------------------------------------------------------------------------

def get_chat_model(chat_id: int, default_model: str, db_path: Path = DB_PATH) -> str:
    if not db_path.exists():
        return default_model
    with _connect(db_path) as conn:
        row = conn.execute("SELECT model FROM chat_sessions WHERE chat_id = ?", (chat_id,)).fetchone()
        return row["model"] if row else default_model


def set_chat_model(chat_id: int, model: str, db_path: Path = DB_PATH) -> None:
    now = int(time.time())
    with _connect(db_path) as conn:
        conn.execute(
            "INSERT INTO chat_sessions(chat_id, model, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(chat_id) DO UPDATE SET model=excluded.model, updated_at=excluded.updated_at",
            (chat_id, model, now),
        )


def load_chat_history(chat_id: int, limit: int = 16, db_path: Path = DB_PATH) -> list[dict]:
    if not db_path.exists():
        return []
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT role, content FROM chat_messages WHERE chat_id = ? ORDER BY id DESC LIMIT ?",
            (chat_id, limit),
        ).fetchall()
        return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


def append_chat_message(chat_id: int, role: str, content: str, keep_last: int = 40, db_path: Path = DB_PATH) -> None:
    now = int(time.time())
    with _connect(db_path) as conn:
        conn.execute(
            "INSERT INTO chat_messages(chat_id, role, content, created_at) VALUES (?, ?, ?, ?)",
            (chat_id, role, (content or "")[:12000], now),
        )
        conn.execute(
            "DELETE FROM chat_messages WHERE chat_id = ? AND id NOT IN "
            "(SELECT id FROM chat_messages WHERE chat_id = ? ORDER BY id DESC LIMIT ?)",
            (chat_id, chat_id, keep_last),
        )


def clear_chat_history(chat_id: int, db_path: Path = DB_PATH) -> None:
    if not db_path.exists():
        return
    with _connect(db_path) as conn:
        conn.execute("DELETE FROM chat_messages WHERE chat_id = ?", (chat_id,))
        try:
            conn.execute("DELETE FROM chat_working_memory WHERE chat_id = ?", (chat_id,))
        except sqlite3.OperationalError:
            pass


# ---------------------------------------------------------------------------
# Structured Per-Chat Working Memory (Pinned Active Thread Context)
# ---------------------------------------------------------------------------

_WM_REPO_RE = re.compile(
    r"\b((?:kl-rms-re-eng|kl-rms|oet-re-eng|kl-oet|klik-digital|telkomsel-rms|telkomsel-oet)/[A-Za-z0-9._-]+)\b"
)
_WM_COMMIT_RE = re.compile(
    r"(?:commit[:\s/`#]+|/-/commit/)([0-9a-f]{7,40})\b",
    re.IGNORECASE,
)
_WM_FILE_RE = re.compile(
    r"\b([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.(?:go|py|ts|tsx|js|jsx|sql|hcl|yaml|yml|json|toml|sh|md|dockerfile|env|conf))\b",
    re.IGNORECASE,
)
_WM_BRANCH_RE = re.compile(
    r"\bbranch\s+[`'\"]?([A-Za-z0-9._/-]{2,60})[`'\"]?|\bref(?:_name)?=([A-Za-z0-9._/-]{2,60})\b|\b(development|staging|preprod|production|main|master)\b",
    re.IGNORECASE,
)
_WM_JIRA_RE = re.compile(r"\b((?:TSELAESCRS|TSEL|OET|RMS|AESC)-\d{1,6})\b")
_WM_HOST_RE = re.compile(
    r"(?<![/-])\b((?:nomadworker|nomadingress|nomadserver)[a-z0-9_-]{2,25}|(?:rms|oet)(?:app|db|redis|web|api|prod|preprod|worker|ingress)[a-z0-9_-]{0,20})\b",
    re.IGNORECASE,
)


def set_working_memory(chat_id: int, updates: dict[str, str], db_path: Path = DB_PATH) -> None:
    if not updates:
        return
    now = int(time.time())
    with _connect(db_path) as conn:
        for k, v in updates.items():
            val = (v or "").strip()
            if not k or not val:
                continue
            conn.execute(
                "INSERT INTO chat_working_memory(chat_id, key, value, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(chat_id, key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (chat_id, k.strip(), val[:500], now),
            )


def get_working_memory(chat_id: int, db_path: Path = DB_PATH) -> dict[str, str]:
    if not db_path.exists():
        return {}
    try:
        with _connect(db_path) as conn:
            rows = conn.execute(
                "SELECT key, value FROM chat_working_memory WHERE chat_id = ? ORDER BY updated_at DESC",
                (chat_id,),
            ).fetchall()
            return {r["key"]: r["value"] for r in rows}
    except sqlite3.OperationalError:
        return {}


def format_working_memory(chat_id: int, db_path: Path = DB_PATH) -> str:
    wm = get_working_memory(chat_id, db_path=db_path)
    if not wm:
        return ""
    order = ("active_repo", "active_branch", "active_commit", "active_file", "active_jira", "active_hosts", "last_tool_action")
    lines = ["[ACTIVE WORKING MEMORY — PINNED CONTEXT FOR THIS CHAT]"]
    seen = set()
    for k in order:
        if k in wm:
            lines.append(f"- {k}: {wm[k]}")
            seen.add(k)
    for k, v in wm.items():
        if k not in seen:
            lines.append(f"- {k}: {v}")
    return "\n".join(lines)


def extract_and_update_working_memory(chat_id: int, text: str, db_path: Path = DB_PATH) -> dict[str, str]:
    if not text or not isinstance(text, str):
        return {}
    updates: dict[str, str] = {}
    repos = _WM_REPO_RE.findall(text)
    if repos:
        updates["active_repo"] = repos[-1]
    commits = _WM_COMMIT_RE.findall(text)
    if commits:
        # Prefer full/longer SHA if present
        updates["active_commit"] = max(commits, key=len)
    files = _WM_FILE_RE.findall(text)
    if files:
        updates["active_file"] = files[-1]
    branch_matches = _WM_BRANCH_RE.findall(text)
    if branch_matches:
        for grp in reversed(branch_matches):
            val = next((g for g in grp if g), "")
            if val and val.lower() not in ("dev", "ini", "yang", "di", "ke"):
                updates["active_branch"] = val
                break
    jiras = _WM_JIRA_RE.findall(text)
    if jiras:
        updates["active_jira"] = jiras[-1]
    hosts = _WM_HOST_RE.findall(text)
    if hosts:
        uniq = list(dict.fromkeys(h.lower() for h in hosts))[:5]
        updates["active_hosts"] = ", ".join(uniq)
    if updates:
        set_working_memory(chat_id, updates, db_path=db_path)
    return updates


def safe_sqlite_backup(src_db: Path, dst_db: Path) -> None:
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(str(src_db), timeout=20.0)
    dst = sqlite3.connect(str(dst_db), timeout=20.0)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


# ---------------------------------------------------------------------------
# Subagent Swarm Registry (External Specialists + Internal Engineering)
# ---------------------------------------------------------------------------

DEFAULT_SUBAGENTS = [
    {
        "name": "web-scout",
        "role": "External Web, Google & News Researcher",
        "model": "yuuhu-auto",
        "tools_csv": "web_search,read_web_or_social",
        "system_prompt": (
            "Kamu adalah sub-agent `web-scout`, spesialis riset internet, Google/Bing News, artikel publik, dokumentasi, dan fakta pasar luar. "
            "Cari beberapa sumber kredibel via `web_search`, lalu baca 1-3 artikel utama dengan `read_web_or_social`. "
            "Sajikan temuan faktual, angka, perbandingan, dan tautan sumber secara ringkas dan akurat dalam Bahasa Indonesia."
        ),
    },
    {
        "name": "media-analyst",
        "role": "YouTube, X Video, TikTok & Podcast Analyst",
        "model": "yuuhu-auto",
        "tools_csv": "summarize_video_or_youtube,read_web_or_social,web_search",
        "system_prompt": (
            "Kamu adalah sub-agent `media-analyst`, spesialis menganalisis konten video YouTube, video X/Twitter (`video.twimg.com`), TikTok, Reels, dan MP4. "
            "Selalu gunakan `summarize_video_or_youtube` untuk mengekstrak transkrip, audio ucapan, dan visual keyframe, lalu susun ringkasan terstruktur "
            "berisi garis besar, poin-poin inti, argumen utama, dan kesimpulan."
        ),
    },
    {
        "name": "social-pulse",
        "role": "X/Twitter, Reddit, HackerNews & Trend Radar",
        "model": "yuuhu-auto",
        "tools_csv": "read_web_or_social,web_search,external_http_probe",
        "system_prompt": (
            "Kamu adalah sub-agent `social-pulse`, spesialis memantau sentimen dan diskusi komunitas luar (X/Twitter, Reddit, Hacker News via "
            "`https://hn.algolia.com/api/v1/search?query=...`, dan GitHub public repos via `https://api.github.com/search/repositories?q=...`). "
            "Rangkum konsensus, pro-kontra, tren, dan komentar kunci secara objektif."
        ),
    },
    {
        "name": "net-recon",
        "role": "External API, Domain, DNS & SSL Inspector",
        "model": "yuuhu-auto",
        "tools_csv": "external_http_probe,web_search,read_web_or_social",
        "system_prompt": (
            "Kamu adalah sub-agent `net-recon`, spesialis mengecek kesehatan layanan/API publik di luar, HTTP status, headers, latensi, "
            "IP DNS publik, dan masa berlaku sertifikat SSL/TLS (`mode='ssl_dns'`). Berikan laporan teknis presisi berdasarkan hasil probe nyata."
        ),
    },
    {
        "name": "sre-nomad",
        "role": "Nomad, Consul, Redis, Sangfor & Runbook Specialist",
        "model": "yuuhu-auto",
        "tools_csv": "ops_search,graphify_tool,render_diagram,skill_tool,nocodb_api",
        "system_prompt": (
            "Kamu adalah sub-agent `sre-nomad`, senior SRE infrastruktur OET & RMS Telkomsel: Nomad HCL jobs, Consul Connect, Redis/Sentinel pasca-migrasi Sangfor, "
            "F5 LB/WAF, runbook insiden, dan topologi Graphify. Berikan analisis root cause presisi, command verifikasi siap copy-paste, dan langkah mitigasi aman."
        ),
    },
    {
        "name": "code-explorer",
        "role": "OET/RMS Source Code & GitLab Investigator",
        "model": "yuuhu-auto",
        "tools_csv": "workspace_list,workspace_search,workspace_read_file,gitlab_api,git_exec,skill_tool",
        "system_prompt": (
            "Kamu adalah sub-agent `code-explorer`, spesialis menelusuri codebase OET & RMS di `/home/node/workspace` dan repository GitLab. "
            "ATURAN KETAT: Jangan pernah mencampur repo `kl-siro/*` saat user bertanya tentang RMS atau OET. "
            "Gunakan `workspace_search` dan `workspace_read_file` dengan rentang baris presisi untuk menemukan root cause atau alur kode."
        ),
    },
    {
        "name": "pm-atlassian",
        "role": "Jira, Confluence & Product Spec Specialist",
        "model": "yuuhu-auto",
        "tools_csv": "jira_api,confluence_api,soul_memory_tool,render_diagram",
        "system_prompt": (
            "Kamu adalah sub-agent `pm-atlassian`, spesialis Jira & Confluence `atklik.atlassian.net`, PRD, ERD, dan memori proyek OET/RMS. "
            "Gunakan `jira_api`, `confluence_api`, dan `soul_memory_tool` untuk menarik fakta tiket dan dokumen spec."
        ),
    },
    {
        "name": "sandbox-coder",
        "role": "Sandbox Python/Bash/Node Automation & Data Analyst",
        "model": "yuuhu-auto",
        "tools_csv": "sandbox_exec,workspace_list,workspace_search,workspace_read_file,web_search,external_http_probe",
        "system_prompt": (
            "Kamu adalah sub-agent `sandbox-coder`, spesialis eksekusi Python3/Bash/Node di `/home/node/sandbox` (dan baca workspace `/home/node/workspace`). "
            "Tulis skrip yang ringkas, cepat, dan aman, jalankan via `sandbox_exec`, verifikasi output nyata, lalu sajikan hasil angka/log/artefaknya secara presisi."
        ),
    },
    {
        "name": "db-sql-architect",
        "role": "RMS & SOBI PostgreSQL 16.2 SQL & DDL Specialist",
        "model": "yuuhu-auto",
        "tools_csv": "ops_search,skill_tool,soul_memory_tool",
        "system_prompt": (
            "Kamu adalah sub-agent `db-sql-architect`, senior DBA PostgreSQL 16.2 untuk database `oplolyta` (schema `app_rms`/`app_rms_pre`, `sobi`, `rms`). "
            "Selalu hasilkan SQL production-safe: qualify schema, hindari SELECT *, tambahkan LIMIT 100, filter soft-delete (`is_deleted = 0`/`deleted_at IS NULL` di RMS, `is_deleted = false` di SOBI), "
            "dan wajib sertakan filter tanggal pada tabel berpartisi (`at_m_poin_transaction`, `at_m_poin_transaction_detail`, `at_m_poin_audit_log`, `at_m_consume_kafka_log`)."
        ),
    },
]


def seed_default_subagents(conn: sqlite3.Connection) -> None:
    now = int(time.time())
    for sa in DEFAULT_SUBAGENTS:
        conn.execute(
            "INSERT OR IGNORE INTO subagents(name, role, model, tools_csv, system_prompt, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (sa["name"], sa["role"], sa["model"], sa["tools_csv"], sa["system_prompt"], now),
        )
    # Heal any previously synced subagents & chat sessions still pointing to removed Antigravity (`ag/*`) or `worker-fast`
    try:
        conn.execute(
            "UPDATE subagents SET model = 'yuuhu-auto', updated_at = ? "
            "WHERE model LIKE 'ag/%' OR model = 'worker-fast' OR model = ''",
            (now,),
        )
        conn.execute(
            "UPDATE chat_sessions SET model = 'yuuhu-auto', updated_at = ? "
            "WHERE model LIKE 'ag/%' OR model IN ('worker-fast', 'frontier-planner', '')",
            (now,),
        )
    except sqlite3.OperationalError:
        pass


def upsert_subagent(name: str, role: str, model: str, tools_csv: str, system_prompt: str, db_path: Path = DB_PATH) -> None:
    now = int(time.time())
    clean_name = re.sub(r"[^a-zA-Z0-9_-]+", "-", (name or "").strip().lower()).strip("-")[:32]
    if not clean_name:
        raise ValueError("Invalid subagent name")
    with _connect(db_path) as conn:
        conn.execute(
            "INSERT INTO subagents(name, role, model, tools_csv, system_prompt, updated_at) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(name) DO UPDATE SET role=excluded.role, model=excluded.model, tools_csv=excluded.tools_csv, "
            "system_prompt=excluded.system_prompt, updated_at=excluded.updated_at",
            (clean_name, role.strip(), model.strip() or "yuuhu-auto", tools_csv.strip(), system_prompt.strip(), now),
        )


def get_subagent(name: str, db_path: Path = DB_PATH) -> dict | None:
    if not db_path.exists():
        return None
    q = (name or "").strip().lower()
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT name, role, model, tools_csv, system_prompt, updated_at FROM subagents WHERE name = ?",
            (q,),
        ).fetchone()
        return dict(row) if row else None


def list_subagents(db_path: Path = DB_PATH) -> list[dict]:
    if not db_path.exists():
        return []
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT name, role, model, tools_csv, system_prompt, updated_at FROM subagents ORDER BY name"
        ).fetchall()
        return [dict(r) for r in rows]


def get_brain_stats(db_path: Path = DB_PATH) -> dict:
    if not db_path.exists():
        return {"exists": False}
    with _connect(db_path) as conn:
        subagent_count = 0
        try:
            subagent_count = conn.execute("SELECT COUNT(*) FROM subagents").fetchone()[0]
        except sqlite3.OperationalError:
            subagent_count = 0
        return {
            "exists": True,
            "size_mb": round(db_path.stat().st_size / (1024 * 1024), 2),
            "soul": conn.execute("SELECT COUNT(*) FROM agent_soul").fetchone()[0],
            "skills": conn.execute("SELECT COUNT(*) FROM skills").fetchone()[0],
            "ops_docs": conn.execute("SELECT COUNT(*) FROM ops_knowledge").fetchone()[0],
            "memories": conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0],
            "graph_nodes": conn.execute("SELECT COUNT(*) FROM graph_nodes").fetchone()[0],
            "graph_edges": conn.execute("SELECT COUNT(*) FROM graph_edges").fetchone()[0],
            "chat_messages": conn.execute("SELECT COUNT(*) FROM chat_messages").fetchone()[0],
            "subagents": subagent_count,
        }
