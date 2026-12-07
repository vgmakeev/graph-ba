"""MCP stdio server for structured graph-ba access."""
from __future__ import annotations

from contextlib import closing
import sqlite3
from pathlib import Path
from typing import Optional

from graph_ba.audit import run_anomalies, run_audit, run_coverage
from graph_ba.change_workflow import (
    ChangeWorkflowError,
    ChangeWorkflowService,
    init_change,
)
from graph_ba.change_authoring import ChangeAuthoringError, add_artifact, add_link
from graph_ba.config import load_config
from graph_ba.db import _fts_query, _load_nx, do_import, get_db, graph_is_stale
from graph_ba.diff_review import diff_review
from graph_ba.review import run_review
from graph_ba.signoff import build_signoff_payload, format_meter, render_signoff_markdown
from graph_ba.trace_query import trace_artifact

try:
    from mcp.server.fastmcp import FastMCP
except ImportError as exc:  # pragma: no cover - exercised only without extra
    raise SystemExit(
        "graph-ba-mcp requires the optional dependency: graph-ba[mcp]"
    ) from exc


mcp = FastMCP("graph-ba")


def _db_path(root: Path, db_path: Optional[str]) -> Path:
    return Path(db_path) if db_path else root / "reports" / "graph.db"


def _open(root: str = ".", db_path: Optional[str] = None):
    project_root = Path(root).resolve()
    db = get_db(_db_path(project_root, db_path))
    config = load_config(project_root)
    n = db.execute("SELECT count(*) FROM artifacts").fetchone()[0]
    if n == 0 or graph_is_stale(db, project_root, config):
        do_import(project_root, db, quiet=True)
    return project_root, config, db


@mcp.tool()
def ba_search(query: str, root: str = ".", db_path: Optional[str] = None,
              limit: int = 20) -> dict:
    """Full-text search across artifact IDs, titles, clusters and edge contexts."""
    _, _, db = _open(root, db_path)
    fq = _fts_query(query)
    artifacts = db.execute(
        "SELECT a.id, a.type, a.origin, a.title, a.source_file "
        "FROM artifacts_fts f JOIN artifacts a ON f.rowid = a.rowid "
        "WHERE artifacts_fts MATCH ? ORDER BY rank LIMIT ?",
        (fq, limit)
    ).fetchall()
    clusters = db.execute(
        "SELECT DISTINCT cluster_name FROM clusters_fts "
        "WHERE clusters_fts MATCH ? LIMIT ?",
        (fq, limit)
    ).fetchall()
    edges = db.execute(
        "SELECT source_id, target_id, relation_type, context FROM edges_fts "
        "WHERE edges_fts MATCH ? LIMIT ?",
        (fq, limit)
    ).fetchall()
    db.close()
    return {
        "artifacts": [dict(r) for r in artifacts],
        "clusters": [dict(r) for r in clusters],
        "edges": [dict(r) for r in edges],
    }


@mcp.tool()
def ba_schema(root: str = ".", db_path: Optional[str] = None) -> dict:
    """Return configured artifact types, origin enum and relation type enum."""
    _, config, db = _open(root, db_path)
    origins = db.execute(
        "SELECT id, label, description FROM artifact_origins ORDER BY id"
    ).fetchall()
    relations = db.execute(
        "SELECT id, label, description, direction FROM relation_types ORDER BY id"
    ).fetchall()
    db.close()
    return {
        "types": [
            {
                "id": tid,
                "label": tdef.label,
                "origin": tdef.origin,
                "restrict_to": tdef.restrict_to or [],
            }
            for tid, tdef in config.types.items()
        ],
        "origins": [dict(r) for r in origins],
        "relation_types": [dict(r) for r in relations],
        "coverage": [
            {"source": c.source, "target": c.target, "label": c.label}
            for c in config.coverage_pairs
        ],
    }


@mcp.tool()
def ba_node(node_id: str, root: str = ".", db_path: Optional[str] = None) -> dict:
    """Return artifact details and immediate neighbors."""
    _, _, db = _open(root, db_path)
    row = db.execute("SELECT * FROM artifacts WHERE id = ?", (node_id,)).fetchone()
    if not row:
        db.close()
        return {"error": f"Artifact '{node_id}' not found", "id": node_id}
    clusters = db.execute(
        "SELECT cluster_name FROM semantic_clusters WHERE artifact_id = ?",
        (node_id,)
    ).fetchall()
    outgoing = db.execute(
        "SELECT e.target_id, a.type, a.title, e.relation_type, "
        "e.source_file, e.line_number, e.context "
        "FROM edges e LEFT JOIN artifacts a ON e.target_id = a.id "
        "WHERE e.source_id = ? ORDER BY a.type, e.target_id",
        (node_id,)
    ).fetchall()
    incoming = db.execute(
        "SELECT e.source_id, a.type, a.title, e.relation_type, "
        "e.source_file, e.line_number, e.context "
        "FROM edges e LEFT JOIN artifacts a ON e.source_id = a.id "
        "WHERE e.target_id = ? ORDER BY a.type, e.source_id",
        (node_id,)
    ).fetchall()
    db.close()
    return {
        "id": row["id"],
        "type": row["type"],
        "origin": row["origin"],
        "title": row["title"],
        "source_file": row["source_file"],
        "line_number": row["line_number"],
        "defined": bool(row["defined"]),
        "example": row["example"] if "example" in row.keys() else "",
        "clusters": [r["cluster_name"] for r in clusters],
        "outgoing": [dict(r) for r in outgoing],
        "incoming": [dict(r) for r in incoming],
    }


@mcp.tool()
def ba_review(node_id_or_file: str, root: str = ".",
              db_path: Optional[str] = None, semantic: bool = False,
              lines: int = 10, nums: bool = False,
              types: Optional[str] = None) -> dict:
    """Run structured artifact review."""
    project_root, config, db = _open(root, db_path)
    data = run_review(db, project_root, config, node_id_or_file,
                      semantic=semantic, lines=lines, nums=nums, types=types)
    db.close()
    return data


@mcp.tool()
def ba_impact(node_id: str, root: str = ".", db_path: Optional[str] = None) -> dict:
    """Return descendants and ancestors for an artifact."""
    import networkx as nx

    _, _, db = _open(root, db_path)
    G = _load_nx(db)
    db.close()
    if node_id not in G:
        return {"error": f"Node '{node_id}' not found", "node": node_id}
    descendants = {}
    for nid in nx.descendants(G, node_id):
        t = G.nodes[nid].get("type", "?")
        descendants.setdefault(t, []).append(nid)
    ancestors = {}
    for nid in nx.ancestors(G, node_id):
        t = G.nodes[nid].get("type", "?")
        ancestors.setdefault(t, []).append(nid)
    return {
        "node": node_id,
        "type": G.nodes[node_id].get("type", "?"),
        "descendants": {"total": sum(len(v) for v in descendants.values()),
                        "by_type": {t: sorted(ids) for t, ids in descendants.items()}},
        "ancestors": {"total": sum(len(v) for v in ancestors.values()),
                      "by_type": {t: sorted(ids) for t, ids in ancestors.items()}},
    }


@mcp.tool()
def ba_coverage(root: str = ".", db_path: Optional[str] = None) -> dict:
    """Return cross-layer, code, test and UI coverage."""
    _, config, db = _open(root, db_path)
    data = run_coverage(db, config)
    db.close()
    return data


@mcp.tool()
def ba_anomalies(root: str = ".", db_path: Optional[str] = None,
                 min_component: int = 2) -> dict:
    """Return graph anomaly report."""
    _, _, db = _open(root, db_path)
    data = run_anomalies(db, min_component)
    db.close()
    return data


@mcp.tool()
def ba_audit(root: str = ".", db_path: Optional[str] = None,
             top: int = 30) -> dict:
    """Return global audit report."""
    project_root, config, db = _open(root, db_path)
    data = run_audit(db, project_root, config, top)
    db.close()
    return data


@mcp.tool()
def ba_path(from_id: str, to_id: str, root: str = ".",
            db_path: Optional[str] = None) -> dict:
    """Return shortest directed or undirected path between two artifacts."""
    import networkx as nx

    _, _, db = _open(root, db_path)
    G = _load_nx(db)
    db.close()
    if from_id not in G:
        return {"error": f"Node '{from_id}' not found", "from": from_id}
    if to_id not in G:
        return {"error": f"Node '{to_id}' not found", "to": to_id}
    for label, graph in [("directed", G), ("undirected", G.to_undirected())]:
        try:
            path = nx.shortest_path(graph, from_id, to_id)
            return {"mode": label, "steps": len(path) - 1, "path": path}
        except nx.NetworkXNoPath:
            continue
    return {"mode": None, "steps": None, "path": []}


@mcp.tool()
def ba_trace(
    artifact_id: str,
    root: str = ".",
    db_path: Optional[str] = None,
    direction: str = "both",
    depth: int = 3,
    relations: list[str] | None = None,
    commit: str | None = None,
) -> dict:
    """Return typed contract, implementation and test traces with run results."""
    try:
        _, _, db = _open(root, db_path)
        with closing(db):
            return trace_artifact(
                db, artifact_id, direction=direction, depth=depth,
                relations=set(relations) if relations is not None else None, commit=commit,
            )
    except ValueError as exc:
        return {"error": str(exc)}


@mcp.tool()
def ba_diff(
    target_id: Optional[str] = None,
    root: str = ".",
    db_path: Optional[str] = None,
    base_ref: Optional[str] = None,
    mode: Optional[str] = None,
) -> dict:
    """Review semantic/graph Git delta and scoped gaps without a CHG manifest."""
    project_root, _, db = _open(root, db_path)
    try:
        return diff_review(
            project_root,
            db,
            base_ref=base_ref,
            target_id=target_id,
            mode=mode,
        )
    except ChangeWorkflowError as exc:
        return {"error": str(exc), "target": target_id or ""}
    finally:
        db.close()


@mcp.tool()
def ba_change_diff(change_id: str, root: str = ".") -> dict:
    """Return the stable-ID contract delta for a Git-native change."""
    try:
        return ChangeWorkflowService(Path(root)).diff(change_id)
    except ChangeWorkflowError as exc:
        return {"error": str(exc), "change": change_id}


@mcp.tool()
def ba_change_context(
    change_id: str,
    root: str = ".",
    db_path: Optional[str] = None,
) -> dict:
    """Return bounded typed context for implementing a proposed contract delta."""
    _, _, db = _open(root, db_path)
    try:
        return ChangeWorkflowService(Path(root), db).context(change_id)
    except ChangeWorkflowError as exc:
        return {"error": str(exc), "change": change_id}
    finally:
        db.close()


@mcp.tool()
def ba_change_check(change_id: str, root: str = ".") -> dict:
    """Check whether a Git-native contract proposal is ready for human review."""
    try:
        return ChangeWorkflowService(Path(root)).proposal_check(change_id)
    except ChangeWorkflowError as exc:
        return {"error": str(exc), "change": change_id}


@mcp.tool()
def ba_change_init(
    change_id: str,
    intent: str,
    root: str = ".",
    title: str = "",
    base_ref: Optional[str] = None,
    target_ref: Optional[str] = None,
    sources: Optional[list[str]] = None,
    scope: Optional[list[str]] = None,
) -> dict:
    """Create one change manifest; branch creation remains a human CLI action."""
    try:
        path = init_change(
            Path(root),
            change_id,
            title=title,
            intent=intent,
            base_ref=base_ref,
            target_ref=target_ref,
            sources=sources or (),
            scope=scope or (),
        )
        return {"change": change_id, "manifest": str(path), "created": True}
    except ChangeWorkflowError as exc:
        return {"error": str(exc), "change": change_id}


@mcp.tool()
def ba_change_discover(
    change_id: str,
    query: str = "",
    root: str = ".",
    db_path: Optional[str] = None,
    limit: int = 20,
) -> dict:
    """Find likely current contract and source artifacts for a change."""
    _, _, db = _open(root, db_path)
    service = ChangeWorkflowService(Path(root), db)
    try:
        manifest = service.manifest(change_id)
        return service.discover(
            query or str(manifest.get("intent") or ""),
            limit=limit,
            seed_ids=[*manifest.get("sources", []), *manifest.get("scope", [])],
        )
    except ChangeWorkflowError as exc:
        return {"error": str(exc), "change": change_id}
    finally:
        db.close()


@mcp.tool()
def ba_change_status(change_id: str, root: str = ".") -> dict:
    """Return Git lifecycle and approval status for a change."""
    try:
        return ChangeWorkflowService(Path(root)).status(change_id)
    except ChangeWorkflowError as exc:
        return {"error": str(exc), "change": change_id}


@mcp.tool()
def ba_change_rebase_check(change_id: str, root: str = ".") -> dict:
    """Return semantic overlap with the change target ref; never mutates Git."""
    try:
        return ChangeWorkflowService(Path(root)).rebase_status(change_id)
    except ChangeWorkflowError as exc:
        return {"error": str(exc), "change": change_id}


@mcp.tool()
def ba_change_add_artifact(
    change_id: str,
    artifact_type: str,
    artifact_id: str,
    title: str,
    root: str = ".",
    body: str = "",
    target_file: Optional[str] = None,
    state: str = "active",
    links: Optional[list[str]] = None,
    migrate: bool = False,
) -> dict:
    """Append one validated graph-native artifact; cannot approve a change."""
    try:
        return add_artifact(
            Path(root),
            change_id,
            artifact_type,
            artifact_id,
            title=title,
            body=body,
            target_file=target_file,
            state=state,
            links=links or (),
            migrate=migrate,
        )
    except ChangeAuthoringError as exc:
        return {"error": str(exc), "change": change_id}


@mcp.tool()
def ba_change_add_link(
    change_id: str,
    source_id: str,
    relation: str,
    target_id: str,
    root: str = ".",
) -> dict:
    """Add one validated typed link; cannot approve a change."""
    try:
        return add_link(Path(root), change_id, source_id, relation, target_id)
    except ChangeAuthoringError as exc:
        return {"error": str(exc), "change": change_id}


@mcp.tool()
def ba_meter(
    root: str = ".",
    db_path: Optional[str] = None,
    types: Optional[list[str]] = None,
    commit: Optional[str] = None,
    verbose: bool = False,
) -> dict:
    """Return compact verification meter + structured counts across lint, audit, providers, risks, and test proof."""
    project_root, config, db = _open(root, db_path)
    with closing(db):
        payload = build_signoff_payload(
            db, project_root, config, types=types, commit=commit
        )
    payload["meter"] = format_meter(payload, verbose=verbose)
    return payload


@mcp.tool()
def ba_signoff(
    root: str = ".",
    db_path: Optional[str] = None,
    types: Optional[list[str]] = None,
    commit: Optional[str] = None,
) -> dict:
    """Return human-readable Markdown sign-off sheet with distinguishing examples and FMEA risks."""
    project_root, config, db = _open(root, db_path)
    with closing(db):
        payload = build_signoff_payload(
            db, project_root, config, types=types, commit=commit
        )
    return {
        "counts": payload["counts"],
        "markdown": render_signoff_markdown(payload),
    }


@mcp.tool()
def ba_sql(query: str, root: str = ".", db_path: Optional[str] = None) -> dict:
    """Run a read-only SQL query against the graph cache."""
    _, _, db = _open(root, db_path)
    db.execute("PRAGMA query_only=ON")
    try:
        rows = db.execute(query).fetchall()
    except sqlite3.Error as exc:
        db.close()
        return {"error": str(exc)}
    db.close()
    return {"rows": [dict(r) for r in rows]}


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
