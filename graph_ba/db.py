"""SQLite storage and import helpers for graph-ba."""
from __future__ import annotations

import re
import sqlite3
import sys
import time
from itertools import chain
from pathlib import Path
from typing import Optional, List, Tuple

from .config import CONFIG_FILENAME
from .jdm_provider import load_jdm_provider_graph, provider_jdm_files
from .junit_provider import load_junit_provider_graph, provider_junit_files
from .provider_graph import load_provider_graph, provider_graph_files

DB_PATH = Path.cwd() / "reports" / "graph.db"
SCHEMA_VERSION = 5

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS artifacts (
    id          TEXT PRIMARY KEY,
    type        TEXT NOT NULL,
    origin      TEXT NOT NULL DEFAULT '',
    title       TEXT NOT NULL DEFAULT '',
    source_file TEXT NOT NULL DEFAULT '',
    line_number INTEGER NOT NULL DEFAULT 0,
    defined     INTEGER NOT NULL DEFAULT 1,
    provider    TEXT NOT NULL DEFAULT '',
    test_level  TEXT NOT NULL DEFAULT '',
    example     TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS artifact_origins (
    id          TEXT PRIMARY KEY,
    label       TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS edges (
    source_id   TEXT NOT NULL,
    target_id   TEXT NOT NULL,
    relation_type TEXT NOT NULL DEFAULT 'MENTIONS',
    context     TEXT NOT NULL DEFAULT '',
    source_file TEXT NOT NULL DEFAULT '',
    line_number INTEGER NOT NULL DEFAULT 0,
    provider    TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (source_id, target_id, relation_type, source_file, line_number, provider, context)
);

CREATE TABLE IF NOT EXISTS test_runs (
    provider    TEXT NOT NULL,
    test_id     TEXT NOT NULL REFERENCES artifacts(id),
    run_id      TEXT NOT NULL,
    "commit"    TEXT NOT NULL,
    status      TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    evidence    TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (test_id, provider, run_id)
);

CREATE TABLE IF NOT EXISTS provider_diagnostics (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    provider    TEXT NOT NULL,
    gate        TEXT NOT NULL,
    rule        TEXT NOT NULL,
    node_id     TEXT NOT NULL DEFAULT '',
    severity    TEXT NOT NULL DEFAULT 'ERR',
    message     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS relation_types (
    id          TEXT PRIMARY KEY,
    label       TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    direction   TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_edges_source ON edges(source_id);
CREATE INDEX IF NOT EXISTS idx_edges_target ON edges(target_id);
CREATE INDEX IF NOT EXISTS idx_edges_relation_type ON edges(relation_type);
CREATE INDEX IF NOT EXISTS idx_artifacts_type ON artifacts(type);
CREATE INDEX IF NOT EXISTS idx_artifacts_origin ON artifacts(origin);

CREATE TABLE IF NOT EXISTS semantic_clusters (
    cluster_name TEXT NOT NULL,
    artifact_id  TEXT NOT NULL,
    PRIMARY KEY (cluster_name, artifact_id)
);

CREATE INDEX IF NOT EXISTS idx_clusters_artifact ON semantic_clusters(artifact_id);

CREATE TABLE IF NOT EXISTS file_paths (
    filename    TEXT PRIMARY KEY,
    full_path   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scanned_files (
    path  TEXT PRIMARY KEY,
    mtime REAL NOT NULL
);

-- FTS5 virtual table for full-text search over artifacts
CREATE VIRTUAL TABLE IF NOT EXISTS artifacts_fts USING fts5(
    id, type, origin, title, source_file,
    content=artifacts,
    content_rowid=rowid
);

-- FTS5 for edge context search
CREATE VIRTUAL TABLE IF NOT EXISTS edges_fts USING fts5(
    source_id, target_id, relation_type, context,
    tokenize='unicode61'
);

-- FTS5 for semantic cluster search
CREATE VIRTUAL TABLE IF NOT EXISTS clusters_fts USING fts5(
    cluster_name, artifact_id,
    tokenize='unicode61'
);

-- Triggers to keep FTS in sync with artifacts
CREATE TRIGGER IF NOT EXISTS artifacts_ai AFTER INSERT ON artifacts BEGIN
    INSERT INTO artifacts_fts(rowid, id, type, origin, title, source_file)
    VALUES (new.rowid, new.id, new.type, new.origin, new.title, new.source_file);
END;
CREATE TRIGGER IF NOT EXISTS artifacts_ad AFTER DELETE ON artifacts BEGIN
    INSERT INTO artifacts_fts(artifacts_fts, rowid, id, type, origin, title, source_file)
    VALUES ('delete', old.rowid, old.id, old.type, old.origin, old.title, old.source_file);
END;
CREATE TRIGGER IF NOT EXISTS artifacts_au AFTER UPDATE ON artifacts BEGIN
    INSERT INTO artifacts_fts(artifacts_fts, rowid, id, type, origin, title, source_file)
    VALUES ('delete', old.rowid, old.id, old.type, old.origin, old.title, old.source_file);
    INSERT INTO artifacts_fts(rowid, id, type, origin, title, source_file)
    VALUES (new.rowid, new.id, new.type, new.origin, new.title, new.source_file);
END;
"""


def _drop_schema(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        DROP TRIGGER IF EXISTS artifacts_ai;
        DROP TRIGGER IF EXISTS artifacts_ad;
        DROP TRIGGER IF EXISTS artifacts_au;
        DROP TABLE IF EXISTS artifacts_fts;
        DROP TABLE IF EXISTS edges_fts;
        DROP TABLE IF EXISTS clusters_fts;
        DROP TABLE IF EXISTS scanned_files;
        DROP TABLE IF EXISTS semantic_clusters;
        DROP TABLE IF EXISTS edges;
        DROP TABLE IF EXISTS test_runs;
        DROP TABLE IF EXISTS provider_diagnostics;
        DROP TABLE IF EXISTS relation_types;
        DROP TABLE IF EXISTS artifacts;
        DROP TABLE IF EXISTS artifact_origins;
        DROP TABLE IF EXISTS file_paths;
        DROP TABLE IF EXISTS meta;
    """)


def get_db(path: Optional[Path] = None) -> sqlite3.Connection:
    p = path or DB_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p))
    conn.row_factory = sqlite3.Row
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    has_schema = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='artifacts'"
    ).fetchone()
    if has_schema and version != SCHEMA_VERSION:
        print("schema changed — rebuilding graph", file=sys.stderr)
        _drop_schema(conn)
    conn.executescript(SCHEMA)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    return conn


# ── Import ────────────────────────────────────────────────────────

def _remember_files(files: dict[str, float], paths) -> None:
    for f in paths:
        if f.is_file():
            files[str(f.resolve())] = f.stat().st_mtime


def _remember_configured_sources(
    root: Path,
    files: dict[str, float],
    section,
    *,
    include_globs: bool = True,
) -> None:
    if not section:
        return
    for dir_str in getattr(section, "dirs", []):
        p = root / dir_str
        if not p.exists():
            continue
        for ext in getattr(section, "extensions", []):
            _remember_files(files, p.rglob(f"*.{ext}"))
    if include_globs:
        for pattern in getattr(section, "files", []):
            _remember_files(files, root.glob(pattern))


def _scan_file_mtimes(root: Path, config) -> dict[str, float]:
    files: dict[str, float] = {}
    _remember_files(files, [root / CONFIG_FILENAME])
    _remember_files(files, provider_graph_files(root, config))
    _remember_files(files, provider_junit_files(root, config))
    _remember_files(files, provider_jdm_files(root, config))
    for d in config.scan_dirs:
        p = root / d
        if not p.exists():
            continue
        for f in p.rglob("*.md"):
            if f.is_file():
                files[str(f.resolve())] = f.stat().st_mtime
    _remember_configured_sources(root, files, getattr(config, "code", None))
    _remember_configured_sources(root, files, getattr(config, "tests", None))
    if getattr(config, "ui", None):
        for pattern in config.ui.files:
            _remember_files(files, root.glob(pattern))
    if getattr(config, "graph_native", None):
        for dir_str in config.graph_native.dirs:
            p = root / dir_str
            if not p.exists():
                continue
            for ext in config.graph_native.artifact_extensions:
                for f in p.rglob(f"*.{ext.lstrip('.')}"):
                    if f.is_file():
                        files[str(f.resolve())] = f.stat().st_mtime
        for pattern in config.graph_native.files:
            _remember_files(files, root.glob(pattern))
        for pattern in config.graph_native.change_files:
            _remember_files(files, root.glob(pattern))
    if getattr(config, "codegraph", None):
        from .codegraph_provider import resolve_codegraph_database

        db_path = resolve_codegraph_database(root, config.codegraph.database)
        _remember_files(files, [db_path])
    return files


def _stored_file_mtimes(db: sqlite3.Connection) -> Optional[dict[str, float]]:
    try:
        rows = db.execute("SELECT path, mtime FROM scanned_files").fetchall()
    except sqlite3.Error:
        return None
    if not rows:
        return None
    return {r["path"]: float(r["mtime"]) for r in rows}


def graph_is_stale(db: sqlite3.Connection, root: Path, config) -> bool:
    """Compare current source mtimes with the last import snapshot."""
    current = _scan_file_mtimes(root.resolve(), config)
    stored = _stored_file_mtimes(db)
    return stored != current


def _import_counts(db: sqlite3.Connection) -> tuple[int, int, int, int, int, int]:
    n_nodes = db.execute("SELECT count(*) FROM artifacts").fetchone()[0]
    n_edges = db.execute("SELECT count(*) FROM edges").fetchone()[0]
    n_clusters = db.execute("SELECT count(DISTINCT cluster_name) FROM semantic_clusters").fetchone()[0]
    n_code = db.execute(
        "SELECT count(DISTINCT source_id) FROM edges WHERE source_id LIKE 'CODE:%'"
    ).fetchone()[0]
    n_test = db.execute(
        "SELECT count(DISTINCT source_id) FROM edges WHERE source_id LIKE 'TEST:%'"
    ).fetchone()[0]
    n_ui = db.execute(
        "SELECT count(DISTINCT source_id) FROM edges WHERE source_id LIKE 'UI:%'"
    ).fetchone()[0]
    return n_nodes, n_edges, n_clusters, n_code, n_test, n_ui


def _print_import_summary(db: sqlite3.Connection, *, suffix: str = "") -> None:
    (
        n_nodes,
        n_edges,
        n_clusters,
        n_code,
        n_test,
        n_ui,
    ) = _import_counts(db)
    print(f"Imported: {n_nodes} artifacts, {n_edges} edges, "
          f"{n_clusters} semantic clusters, {n_code} code files, "
          f"{n_test} test files, {n_ui} ui trace files{suffix}")
    db_path = db.execute("PRAGMA database_list").fetchone()[2]
    print(f"DB: {db_path}")


def do_import(root: Path, db: sqlite3.Connection, quiet: bool = False,
              force: bool = False) -> bool:
    """Import graph by running traceability scan and loading into SQLite."""
    from graph_ba import traceability as t
    from graph_ba.config import load_config

    root = root.resolve()
    config = load_config(root)
    current_files = _scan_file_mtimes(root, config)
    has_data = db.execute("SELECT count(*) FROM artifacts").fetchone()[0] > 0
    if not force and has_data and _stored_file_mtimes(db) == current_files:
        if not quiet:
            _print_import_summary(db, suffix=" (up to date, no changes)")
        return False

    registry = t.scan_definitions(root, config)
    references = t.scan_references(root, registry, config)
    index_xrefs = t.scan_index_cross_refs(root, config)
    code_refs = t.scan_code_references(root, config, warn_provider=not quiet)
    test_refs = t.scan_test_references(root, config)
    ui_refs = t.scan_ui_references(root, config)
    graph_native_change_traces = t.scan_graph_native_change_traces(root, config)
    graph_native_artifact_traces = t.scan_graph_native_artifact_traces(root, config)
    provider_graph = load_provider_graph(provider_graph_files(root, config), root, config)
    provider_graph.merge(load_junit_provider_graph(root, config))
    provider_graph.merge(load_jdm_provider_graph(root, config))
    G = t.build_graph(registry, references, config, index_xrefs, code_refs, test_refs,
                      ui_refs,
                      graph_native_change_traces=graph_native_change_traces,
                      graph_native_artifact_traces=graph_native_artifact_traces,
                      root=root)
    provider_graph.add_to(G)

    source_paths = [art.source_file for art in registry.values()]
    source_paths.extend(ref.source_file for ref in references)
    source_paths.extend(ref.code_file for ref in chain(code_refs, test_refs, ui_refs))
    source_paths.extend(ref.source_file for ref in chain(
        graph_native_change_traces, graph_native_artifact_traces
    ))
    source_paths.extend(
        path for node in provider_graph.nodes.values()
        if (path := root / node["source_file"]).resolve().is_relative_to(root)
    )
    with db:
        _replace_graph(db, root, config, current_files, G, registry, provider_graph, source_paths)

    if not quiet:
        _print_import_summary(db)
    return True


def _replace_graph(db, root, config, current_files, G, registry, provider_graph, source_paths):
    # Clear existing data
    db.executescript("""
        BEGIN IMMEDIATE;
        DELETE FROM edges_fts;
        DELETE FROM clusters_fts;
        DELETE FROM semantic_clusters;
        DELETE FROM edges;
        DELETE FROM test_runs;
        DELETE FROM provider_diagnostics;
        DELETE FROM relation_types;
        DELETE FROM artifacts;
        DELETE FROM artifact_origins;
        DELETE FROM file_paths;
        DELETE FROM scanned_files;
    """)

    # Insert project enum dictionaries for agent/SQL consumers.
    for origin in config.origins.values():
        db.execute(
            "INSERT OR REPLACE INTO artifact_origins (id, label, description) "
            "VALUES (?, ?, ?)",
            (origin.id, origin.label, origin.description)
        )
    for relation in config.relation_types.values():
        db.execute(
            "INSERT OR REPLACE INTO relation_types (id, label, description, direction) "
            "VALUES (?, ?, ?, ?)",
            (relation.id, relation.label, relation.description, relation.direction)
        )

    # Insert artifacts
    for node_id, node in G.nodes(data=True):
        art = registry.get(node_id)
        db.execute(
            "INSERT INTO artifacts (id, type, origin, title, source_file, line_number, defined, provider, test_level, example) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (node_id, node.get("type", "UNKNOWN"), node.get("origin", ""), node.get("title", ""),
             node.get("source_file", ""), art.line_number if art else node.get("line_number", 0),
             int(node.get("defined", False)), node.get("provider", ""), node.get("test_level", ""),
             node.get("example", ""))
        )

    db.executemany(
        "INSERT INTO test_runs (provider, test_id, run_id, \"commit\", status, finished_at, evidence) "
        "VALUES (:provider, :test_id, :run_id, :commit, :status, :finished_at, :evidence)",
        provider_graph.test_runs.values(),
    )
    db.executemany(
        "INSERT INTO provider_diagnostics (provider, gate, rule, node_id, severity, message) "
        "VALUES (:provider, :gate, :rule, :node_id, :severity, :message)",
        provider_graph.diagnostics,
    )

    # Insert edges
    for u, v, d in G.edges(data=True):
        db.execute(
            "INSERT OR IGNORE INTO edges "
            "(source_id, target_id, relation_type, context, source_file, line_number, provider) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (u, v, d.get("relation_type", "MENTIONS"), d.get("context", ""),
             d.get("source_file", ""), d.get("line", 0), d.get("provider", ""))
        )

    # Insert semantic clusters from config
    for cluster_name, ids in config.clusters.items():
        for aid in ids:
            db.execute(
                "INSERT OR IGNORE INTO semantic_clusters (cluster_name, artifact_id) "
                "VALUES (?, ?)", (cluster_name, aid)
            )

    # Build filename → full_path mapping
    file_map: dict = {}

    def remember_source(path: Path) -> None:
        try:
            relative = path.resolve().relative_to(root).as_posix()
        except ValueError:
            relative = path.name
        file_map[relative] = str(path)
        file_map.setdefault(path.name, str(path))

    for path in source_paths:
        remember_source(path)
    for fname, fpath in file_map.items():
        db.execute("INSERT OR IGNORE INTO file_paths (filename, full_path) VALUES (?, ?)",
                   (fname, fpath))

    # Populate FTS for edges and clusters
    db.execute("INSERT INTO edges_fts(source_id, target_id, relation_type, context) "
               "SELECT source_id, target_id, relation_type, context FROM edges")
    db.execute("INSERT INTO clusters_fts(cluster_name, artifact_id) "
               "SELECT cluster_name, artifact_id FROM semantic_clusters")

    for fpath, mtime in current_files.items():
        db.execute("INSERT OR REPLACE INTO scanned_files (path, mtime) VALUES (?, ?)",
                   (fpath, mtime))

    db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('import_time', ?)",
               (str(time.time()),))


# ── Query helpers ─────────────────────────────────────────────────
def _fts_query(q: str) -> str:
    """Auto-add wildcard suffix to each token for prefix matching.
    'order delivery' -> 'order* delivery*'
    Passes through if user already uses FTS5 syntax (*, OR, AND, quotes).
    """
    if any(c in q for c in ('*', '"', 'OR', 'AND', 'NOT', 'NEAR')):
        return q
    safe_q = re.sub(r"[^\w]+", " ", q, flags=re.UNICODE)
    tokens = safe_q.strip().split()
    result = []
    for t in tokens:
        if not t:
            continue
        result.append(t + "*")
    return " ".join(result)


def _load_nx(db: sqlite3.Connection):
    import networkx as nx
    G = nx.MultiDiGraph()
    for r in db.execute("SELECT * FROM artifacts").fetchall():
        G.add_node(r["id"], type=r["type"], title=r["title"],
                   origin=r["origin"], source_file=r["source_file"],
                   defined=bool(r["defined"]))
    for r in db.execute("SELECT * FROM edges").fetchall():
        G.add_edge(r["source_id"], r["target_id"],
                   relation_type=r["relation_type"], context=r["context"],
                   source_file=r["source_file"], line=r["line_number"],
                   provider=r["provider"])
    return G



# ── Review command (validate + context combined) ─────────────────
def _resolve_file(db: sqlite3.Connection, filename: str) -> Optional[str]:
    """Resolve a filename to its full path using the file_paths table."""
    row = db.execute("SELECT full_path FROM file_paths WHERE filename = ?",
                     (filename,)).fetchone()
    if row:
        return row["full_path"]
    # Fallback: try partial match
    row = db.execute("SELECT full_path FROM file_paths WHERE filename LIKE ?",
                     (f"%{filename}%",)).fetchone()
    return row["full_path"] if row else None


def _read_snippet(filepath: str, center_line: int, radius: int = 4) -> Optional[str]:
    """Read a snippet of a file around a given line number."""
    p = Path(filepath)
    if not p.exists():
        return None
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except Exception:
        return None
    start = max(0, center_line - radius - 1)
    end = min(len(lines), center_line + radius)
    result = []
    for i in range(start, end):
        marker = "→" if i == center_line - 1 else " "
        result.append(f"  {marker} {i+1:4d}│ {lines[i]}")
    return "\n".join(result)


# ── Numeric extraction for validation ────────────────────────────
class _FileCache:
    """Lazy file-content cache to avoid re-reading files across checks."""
    def __init__(self):
        self._cache: dict = {}

    def get_lines(self, path: str) -> Optional[List[str]]:
        if path not in self._cache:
            try:
                self._cache[path] = Path(path).read_text(encoding="utf-8").splitlines()
            except Exception:
                self._cache[path] = None
        return self._cache[path]
