"""Selective Human Sign-Off Lock & Compact Human Review Digest.

Hashes ONLY the configured critical scope (e.g. INV-*, WAIVE-*, FLOW-*, and
backend Pydantic/RBAC contract digests) into `signoff.lock.json` so humans
approve a compact, readable digest instead of rubber-stamping raw code/JSON,
while CI catches any silent agent drift.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import ProjectConfig
from .evidence import build_evidence_report, render_evidence_markdown
from .flows import build_flows_report, load_flows, render_flows_markdown
from .jdm_provider import load_jdm_documents, render_jdm_literate_markdown

LOCK_SCHEMA = "graph-ba.signoff-lock.v1"


def _sha256_canonical(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _extract_artifact_line(root: Path, source_file: str, line_number: int) -> str:
    full = root / source_file
    if not full.is_file():
        return ""
    lines = full.read_text(encoding="utf-8", errors="replace").splitlines()
    idx = max(0, (line_number or 1) - 1)
    if idx < len(lines):
        return lines[idx].strip()
    return ""


def compute_current_lock_entries(
    db: sqlite3.Connection,
    root: Path,
    config: ProjectConfig | None,
) -> dict[str, dict[str, Any]]:
    """Compute canonical SHA-256 entries for every configured critical item."""
    if not config or not config.lock:
        return {}

    lock_cfg = config.lock
    entries: dict[str, dict[str, Any]] = {}

    # 1. Critical spec artifacts (e.g. INV-*, WAIVE-*)
    if lock_cfg.artifact_types:
        placeholders = ",".join("?" for _ in lock_cfg.artifact_types)
        rows = db.execute(
            f"SELECT id, type, title, source_file, line_number "
            f"FROM artifacts WHERE defined = 1 AND type IN ({placeholders}) "
            f"ORDER BY id",
            lock_cfg.artifact_types,
        ).fetchall()
        for row in rows:
            line_text = _extract_artifact_line(root, row["source_file"], row["line_number"])
            payload = {
                "kind": "artifact",
                "id": row["id"],
                "type": row["type"],
                "title": (row["title"] or "").strip(),
                "line_text": line_text,
            }
            entries[row["id"]] = {
                "kind": "artifact",
                "type": row["type"],
                "source_file": row["source_file"],
                "title": (row["title"] or "").strip(),
                "sha256": _sha256_canonical(payload),
            }

    # 2. Cross-workspace choreographies (FLOW-*)
    if lock_cfg.include_flows:
        for flow in load_flows(root, config):
            entries[flow.id] = {
                "kind": "flow",
                "type": "FLOW",
                "source_file": flow.source_file,
                "title": flow.title,
                "sha256": _sha256_canonical(flow.to_canonical_dict()),
            }

    # 3. Executable GoRules JDM decision models (Spec + WHY + Rules + testCases)
    if lock_cfg.include_jdm:
        for doc in load_jdm_documents(root, config):
            key = f"jdm:{doc['id']}"
            entries[key] = {
                "kind": "jdm",
                "type": "RULE",
                "source_file": doc["rel_path"],
                "title": doc["title"],
                "sha256": _sha256_canonical(doc["canonical"]),
            }

    # 4. External backend contract digests (e.g. mini-contract-digest.json)
    for rel_digest in lock_cfg.contract_digest_files:
        digest_path = root / rel_digest
        if not digest_path.is_file():
            continue
        data = json.loads(digest_path.read_text(encoding="utf-8"))
        for cmd in data.get("commands", ()):
            code = str(cmd.get("code", "")).strip()
            if not code:
                continue
            key = f"contract:{code}"
            entries[key] = {
                "kind": "contract",
                "type": "CONTRACT",
                "source_file": rel_digest,
                "title": str(cmd.get("summary") or code),
                "sha256": _sha256_canonical(cmd),
            }

    return dict(sorted(entries.items()))


def write_signoff_lock(
    db: sqlite3.Connection,
    root: Path,
    config: ProjectConfig,
    *,
    signer: str,
    note: str = "",
) -> dict[str, Any]:
    """Sign and write `signoff.lock.json` for all configured critical entries."""
    if not config.lock:
        raise ValueError("No [lock] section configured in graph-ba.toml")

    entries = compute_current_lock_entries(db, root, config)
    lock_doc = {
        "schema": LOCK_SCHEMA,
        "signed_by": signer,
        "signed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "note": note,
        "count": len(entries),
        "entries": entries,
    }
    lock_path = root / config.lock.file
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text(json.dumps(lock_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return lock_doc


def verify_signoff_lock(
    db: sqlite3.Connection,
    root: Path,
    config: ProjectConfig | None,
) -> dict[str, Any]:
    """Compare current critical artifacts/flows/contracts against `signoff.lock.json`."""
    if not config or not config.lock:
        return {
            "enabled": False,
            "lock_file": "",
            "exists": False,
            "signed_by": "",
            "signed_at": "",
            "counts": {"locked": 0, "ok": 0, "drifted": 0, "unsigned": 0, "removed": 0},
            "drifted_ids": [],
            "unsigned_ids": [],
            "removed_ids": [],
        }

    lock_path = root / config.lock.file
    current = compute_current_lock_entries(db, root, config)
    if not lock_path.is_file():
        unsigned_ids = sorted(current.keys())
        return {
            "enabled": True,
            "lock_file": config.lock.file,
            "exists": False,
            "signed_by": "",
            "signed_at": "",
            "counts": {
                "locked": 0,
                "ok": 0,
                "drifted": 0,
                "unsigned": len(unsigned_ids),
                "removed": 0,
            },
            "drifted_ids": [],
            "unsigned_ids": unsigned_ids,
            "removed_ids": [],
        }

    saved = json.loads(lock_path.read_text(encoding="utf-8"))
    saved_entries: dict[str, dict[str, Any]] = saved.get("entries") or {}

    ok_ids: list[str] = []
    drifted_ids: list[str] = []
    unsigned_ids: list[str] = []
    removed_ids: list[str] = []

    for key, cur in current.items():
        prev = saved_entries.get(key)
        if prev is None:
            unsigned_ids.append(key)
        elif prev.get("sha256") != cur["sha256"]:
            drifted_ids.append(key)
        else:
            ok_ids.append(key)

    for key in sorted(saved_entries.keys()):
        if key not in current:
            removed_ids.append(key)

    return {
        "enabled": True,
        "lock_file": config.lock.file,
        "exists": True,
        "signed_by": str(saved.get("signed_by", "")),
        "signed_at": str(saved.get("signed_at", "")),
        "counts": {
            "locked": len(saved_entries),
            "ok": len(ok_ids),
            "drifted": len(drifted_ids),
            "unsigned": len(unsigned_ids),
            "removed": len(removed_ids),
        },
        "drifted_ids": drifted_ids,
        "unsigned_ids": unsigned_ids,
        "removed_ids": removed_ids,
    }


def render_review_digest_markdown(
    db: sqlite3.Connection,
    root: Path,
    config: ProjectConfig | None,
) -> str:
    """Render a compact, human-reviewable Markdown digest of all gates for sign-off."""
    flows = load_flows(root, config)
    flow_refs = {f.id: f.all_refs() for f in flows}
    evidence_report = build_evidence_report(db, config, flow_refs=flow_refs)
    flows_report = build_flows_report(root, config, db=db)
    lock_report = verify_signoff_lock(db, root, config)

    lines = [
        "# Human Review Digest (Pre-Sign-Off Summary)",
        "",
        "> Compact human-readable view of Layer -1 Evidence, Cross-Workspace Flows, "
        "Critical Invariants/Waivers, and Backend Pydantic/RBAC Contracts. "
        "Review this sheet before running `graph-ba lock --signer <name>`.",
        "",
    ]

    if lock_report["enabled"]:
        lc = lock_report["counts"]
        status_str = (
            "✅ CLEAN (matches human signature)"
            if lock_report["exists"] and lc["drifted"] == 0 and lc["unsigned"] == 0 and lc["removed"] == 0
            else "⚠️ REQUIRES HUMAN RE-SIGN"
        )
        lines.extend(
            [
                "## Sign-Off Lock Status",
                "",
                f"- **Status:** {status_str}",
                f"- **Lock file:** `{lock_report['lock_file']}`",
                f"- **Signed by:** `{lock_report['signed_by'] or '—'}` at `{lock_report['signed_at'] or '—'}`",
                f"- **Counts:** `{lc['ok']}` ok · `{lc['drifted']}` drifted · `{lc['unsigned']}` unsigned · `{lc['removed']}` removed",
                "",
            ]
        )
        if lock_report["drifted_ids"]:
            lines.append(f"- **Drifted (changed since sign-off):** {', '.join(f'`{x}`' for x in lock_report['drifted_ids'][:25])}")
        if lock_report["unsigned_ids"]:
            lines.append(f"- **Unsigned (new critical items):** {', '.join(f'`{x}`' for x in lock_report['unsigned_ids'][:25])}")
        if lock_report["removed_ids"]:
            lines.append(f"- **Removed since sign-off:** {', '.join(f'`{x}`' for x in lock_report['removed_ids'][:25])}")
        lines.append("")

    if evidence_report["enabled"]:
        lines.append(render_evidence_markdown(evidence_report))

    jdm_md = render_jdm_literate_markdown(root, config)
    if jdm_md:
        lines.append(jdm_md)

    if flows_report["enabled"]:
        lines.append(render_flows_markdown(flows_report))

    # Backend Contract Digest table (from mini-contract-digest.json)
    if config and config.lock and config.lock.contract_digest_files:
        for rel_digest in config.lock.contract_digest_files:
            digest_path = root / rel_digest
            if not digest_path.is_file():
                continue
            data = json.loads(digest_path.read_text(encoding="utf-8"))
            commands = data.get("commands") or []
            lines.extend(
                [
                    f"## Backend Command Contracts (`{rel_digest}`)",
                    "",
                    f"**Total commands:** {len(commands)}",
                    "",
                    "| Command | Input Fields & Bounds | Permission | Writes (DB) | External | Trace |",
                    "|---|---|---|---|---|---|",
                ]
            )
            for cmd in commands:
                fields_bits = []
                for fld in cmd.get("input_fields", ()):
                    req = "*" if fld.get("required") else ""
                    bounds = fld.get("bounds") or ""
                    b_str = f" ({bounds})" if bounds else ""
                    fields_bits.append(f"`{fld['name']}{req}`: {fld.get('type', 'any')}{b_str}")
                fields_col = "; ".join(fields_bits) if fields_bits else "—"
                perm = cmd.get("permission") or "—"
                writes = ", ".join(f"`{w}`" for w in (cmd.get("writes") or ())) or "—"
                ext = ", ".join(f"`{e}`" for e in (cmd.get("external") or ())) or "—"
                trace = ", ".join(f"`{t}`" for t in (cmd.get("trace") or ())) or "—"
                lines.append(
                    f"| `{cmd['code']}` | {fields_col} | `{perm}` | {writes} | {ext} | {trace} |"
                )
            lines.append("")

    return "\n".join(lines)


def render_literate_spec_markdown(
    db: sqlite3.Connection,
    root: Path,
    config: ProjectConfig | None,
) -> str:
    """Render a unified Literate Executable Specification uniting all worlds into one readable book.

    Combines:
      1. Sign-Off Lock status across Invariants, Waivers, JDM Decision Models, Flows, and Contracts,
      2. Executable GoRules JDM Decision Models (human WHY + decision tables + per-row rationales + testCases),
      3. Cross-Workspace Choreographies (FLOW-* Mermaid + role handovers + transition-pair coverage),
      4. Backend Command Contracts (Pydantic schemas/bounds + RBAC permissions + DB writes),
      5. Layer -1 Client Interviews & Waivers (SRC-* / REF-* / WAIVE-*),
      6. Canonical Invariants & FMEA Risks from the traceability graph.
    """
    flows = load_flows(root, config)
    flow_refs = {f.id: f.all_refs() for f in flows}
    evidence_report = build_evidence_report(db, config, flow_refs=flow_refs)
    flows_report = build_flows_report(root, config, db=db)
    lock_report = verify_signoff_lock(db, root, config)
    jdm_docs = load_jdm_documents(root, config)

    lines = [
        "# Literate Executable Specification (Unified Spec = Code = Proof)",
        "",
        "> Автоматически собранный человекочитаемый документ из живых исполняемых артефактов: "
        "GoRules JDM таблиц решений (с полем `why` и встроенными `testCases`), межролевых процессов `FLOW-*`, "
        "контрактов команд бэкенда и первоисточников `SRC-*`/`MTG-*`. "
        "Любое изменение в правилах, схеме или процессе меняет хеш в `signoff.lock.json`.",
        "",
    ]

    if lock_report["enabled"]:
        lc = lock_report["counts"]
        status_str = (
            "✅ CLEAN (соответствует подписи человека)"
            if lock_report["exists"] and lc["drifted"] == 0 and lc["unsigned"] == 0 and lc["removed"] == 0
            else "⚠️ REQUIRES HUMAN RE-SIGN"
        )
        lines.extend(
            [
                "## 1. Статус подписи (`signoff.lock.json`)",
                "",
                f"- **Статус:** {status_str}",
                f"- **Подписант:** `{lock_report['signed_by'] or '—'}` · **Дата:** `{lock_report['signed_at'] or '—'}`",
                f"- **Охват:** `{lc['ok']}` ok · `{lc['drifted']}` drifted · `{lc['unsigned']}` unsigned · `{lc['removed']}` removed",
                f"- **Исполняемых JDM-таблиц:** `{len(jdm_docs)}` · **Процессов `FLOW-*`:** `{len(flows)}`",
                "",
            ]
        )

    jdm_md = render_jdm_literate_markdown(root, config)
    if jdm_md:
        lines.append(jdm_md)

    if flows_report["enabled"]:
        lines.append(render_flows_markdown(flows_report))

    if config and config.lock and config.lock.contract_digest_files:
        for rel_digest in config.lock.contract_digest_files:
            digest_path = root / rel_digest
            if not digest_path.is_file():
                continue
            data = json.loads(digest_path.read_text(encoding="utf-8"))
            commands = data.get("commands") or []
            lines.extend(
                [
                    f"## Backend Command Contracts (`{rel_digest}`)",
                    "",
                    f"**Total commands:** {len(commands)}",
                    "",
                    "| Command | Input Fields & Bounds | Permission | Writes (DB) | Trace |",
                    "|---|---|---|---|---|",
                ]
            )
            for cmd in commands:
                fields_bits = []
                for fld in cmd.get("input_fields", ()):
                    req = "*" if fld.get("required") else ""
                    bounds = fld.get("bounds") or ""
                    b_str = f" ({bounds})" if bounds else ""
                    fields_bits.append(f"`{fld['name']}{req}`: {fld.get('type', 'any')}{b_str}")
                fields_col = "; ".join(fields_bits) if fields_bits else "—"
                perm = cmd.get("permission") or "—"
                writes = ", ".join(f"`{w}`" for w in (cmd.get("writes") or ())) or "—"
                trace = ", ".join(f"`{t}`" for t in (cmd.get("trace") or ())) or "—"
                lines.append(f"| `{cmd['code']}` | {fields_col} | `{perm}` | {writes} | {trace} |")
            lines.append("")

    if evidence_report["enabled"]:
        lines.append(render_evidence_markdown(evidence_report))

    # Append compact summary of locked canonical invariants & waivers from SQLite
    if config and config.lock and config.lock.artifact_types:
        placeholders = ",".join("?" for _ in config.lock.artifact_types)
        rows = db.execute(
            f"SELECT id, type, title, source_file FROM artifacts "
            f"WHERE defined = 1 AND type IN ({placeholders}) ORDER BY type, id",
            config.lock.artifact_types,
        ).fetchall()
        if rows:
            lines.extend(
                [
                    "## Canonical Invariants & Signed Waivers (Graph Registry)",
                    "",
                    f"**Total locked spec items:** {len(rows)}",
                    "",
                    "| ID | Type | Statement | Source |",
                    "|---|---|---|---|",
                ]
            )
            for row in rows:
                title = str(row["title"] or "").replace("|", "\\|").replace("\n", " ")
                lines.append(f"| `{row['id']}` | `{row['type']}` | {title} | `{row['source_file']}` |")
            lines.append("")

    return "\n".join(lines)
