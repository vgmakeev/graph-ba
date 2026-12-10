"""Layer -1 Discovery & Reference Evidence completeness (SRC-* / REF-* -> spec or WAIVE-*).

Answers: "Did we account for every client interview fact, spreadsheet/legacy artifact,
and industry-standard/OSS reference item?"
Every configured evidence artifact must link to either:
  1. At least one canonical specification artifact (INV/VIEW/INT/OPT/FLOW/DEV), OR
  2. An explicit waiver artifact (WAIVE-*).
"""

from __future__ import annotations

import sqlite3
from typing import Any

from .config import ProjectConfig


def build_evidence_report(
    db: sqlite3.Connection,
    config: ProjectConfig | None,
    *,
    flow_refs: dict[str, set[str]] | None = None,
) -> dict[str, Any]:
    """Compute Layer -1 completeness for configured evidence_types (e.g. SRC, REF)."""
    if not config or not config.evidence or not config.evidence.evidence_types:
        return {
            "enabled": False,
            "evidence_types": [],
            "waiver_types": [],
            "counts": {"total": 0, "covered": 0, "waived": 0, "unaddressed": 0},
            "unaddressed_ids": [],
            "items": [],
        }

    ev_cfg = config.evidence
    ev_types = list(ev_cfg.evidence_types)
    waiver_types = set(ev_cfg.waiver_types or ["WAIVE"])

    if ev_cfg.target_types:
        target_types = set(ev_cfg.target_types)
    else:
        target_types = set()
        if config.signoff:
            target_types.update(config.signoff.requirement_types)
            target_types.update(config.signoff.risk_types)
        target_types.add("FLOW")
        if not target_types:
            target_types = {"INV", "INT", "VIEW", "OPT", "DEV", "FLOW"}

    placeholders = ",".join("?" for _ in ev_types)
    rows = db.execute(
        f"SELECT id, type, title, source_file, line_number "
        f"FROM artifacts WHERE defined = 1 AND type IN ({placeholders}) "
        f"ORDER BY type, source_file, line_number, id",
        ev_types,
    ).fetchall()

    # Invert flow_refs (flow_id -> set of referenced IDs) to evidence_id -> flows
    ev_to_flows: dict[str, list[str]] = {}
    for fid, refs in (flow_refs or {}).items():
        for ref in refs:
            ev_to_flows.setdefault(ref, []).append(fid)

    items: list[dict[str, Any]] = []
    covered_count = 0
    waived_count = 0
    unaddressed_ids: list[str] = []

    for row in rows:
        eid = row["id"]
        linked_rows = db.execute(
            "SELECT DISTINCT a.id, a.type "
            "FROM edges e "
            "JOIN artifacts a ON a.id = CASE WHEN e.source_id = ? THEN e.target_id ELSE e.source_id END "
            "WHERE (e.source_id = ? OR e.target_id = ?) AND a.id != ? AND a.defined = 1 "
            "ORDER BY a.type, a.id",
            (eid, eid, eid, eid),
        ).fetchall()

        covered_by = sorted(
            {
                r["id"]
                for r in linked_rows
                if r["type"] in target_types
            }
            | set(ev_to_flows.get(eid, ()))
        )
        waived_by = sorted(
            {
                r["id"]
                for r in linked_rows
                if r["type"] in waiver_types
            }
        )

        if covered_by:
            verdict = "covered"
            covered_count += 1
        elif waived_by:
            verdict = "waived"
            waived_count += 1
        else:
            verdict = "unaddressed"
            unaddressed_ids.append(eid)

        items.append(
            {
                "id": eid,
                "type": row["type"],
                "title": row["title"] or "",
                "source_file": row["source_file"],
                "line_number": row["line_number"],
                "covered_by": covered_by,
                "waived_by": waived_by,
                "verdict": verdict,
            }
        )

    return {
        "enabled": True,
        "evidence_types": ev_types,
        "waiver_types": sorted(waiver_types),
        "counts": {
            "total": len(items),
            "covered": covered_count,
            "waived": waived_count,
            "unaddressed": len(unaddressed_ids),
        },
        "unaddressed_ids": unaddressed_ids,
        "items": items,
    }


def render_evidence_markdown(report: dict[str, Any]) -> str:
    """Render Layer -1 Evidence completeness table in Markdown."""
    if not report.get("enabled"):
        return ""
    c = report["counts"]
    badges = {
        "covered": "✅ Covered",
        "waived": "🟡 Waived",
        "unaddressed": "🔴 Unaddressed",
    }
    lines = [
        "## Layer -1 · Discovery & Reference Evidence Completeness",
        "",
        f"**Summary:** **{c['covered']}** covered · **{c['waived']}** waived · "
        f"**{c['unaddressed']}** unaddressed (total **{c['total']}**)",
        "",
        "| Evidence ID | Type | Summary | Linked Spec / Waiver | Status |",
        "|---|---|---|---|---|",
    ]
    for item in report["items"]:
        links = [f"`{x}`" for x in item["covered_by"]] + [f"`{x}` (waive)" for x in item["waived_by"]]
        link_str = ", ".join(links) if links else "*none*"
        title = (item["title"] or "").replace("|", "\\|")
        lines.append(
            f"| `{item['id']}` | `{item['type']}` | {title} | {link_str} | {badges[item['verdict']]} |"
        )
    lines.append("")
    return "\n".join(lines)
