"""Compact Freehand-style verification meter and human sign-off sheet with distinguishing examples."""

from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path
from typing import Any

from .config import ProjectConfig
from .evidence import build_evidence_report, render_evidence_markdown
from .flows import build_flows_report, load_flows, render_flows_markdown
from .lint import do_lint
from .signoff_lock import verify_signoff_lock
from .test_quality import audit_test_proof_quality

DEFAULT_NON_REQ_TYPES = frozenset(
    {
        "FILE", "CODE", "TEST", "UI", "ACTION", "SURFACE",
        "RESOURCE", "RULE", "TASK", "CONNECTION", "UNKNOWN",
        "TRANSITION", "INVARIANT", "POLICY", "DECISION",
    }
)


def _git_head_sha(root: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except OSError:
        pass
    return ""


def _resolve_commit(root: Path, commit: str | None) -> tuple[str | None, str]:
    """Resolve optional commit filter (including `HEAD`) and current git HEAD SHA."""
    head_sha = _git_head_sha(root)
    if not commit:
        return None, head_sha
    if commit in {"HEAD", "@"}:
        return (head_sha or commit), head_sha
    return commit, head_sha


def _resolve_risk_types(config: ProjectConfig | None) -> list[str]:
    if config and config.signoff and config.signoff.risk_types:
        return list(config.signoff.risk_types)
    return []


def _resolve_target_types(
    db: sqlite3.Connection,
    config: ProjectConfig | None,
    types: list[str] | None,
    risk_types: list[str],
) -> list[str]:
    if types:
        return list(types)
    risk_set = set(risk_types)
    if config and config.signoff and config.signoff.requirement_types:
        return [t for t in config.signoff.requirement_types if t not in risk_set]
    if config and config.type_order:
        chosen = [
            t
            for t in config.type_order
            if t not in DEFAULT_NON_REQ_TYPES and t not in risk_set
        ]
        if chosen:
            return chosen
    rows = db.execute(
        "SELECT DISTINCT type FROM artifacts WHERE defined = 1 ORDER BY type"
    ).fetchall()
    return [
        r["type"]
        for r in rows
        if r["type"] not in DEFAULT_NON_REQ_TYPES and r["type"] not in risk_set
    ]


def _latest_runs_by_test(
    db: sqlite3.Connection,
    commit: str | None = None,
) -> dict[str, dict[str, Any]]:
    sql = (
        'SELECT provider, test_id, run_id, "commit" AS commit_sha, status, finished_at, evidence '
        "FROM test_runs"
    )
    params: list[Any] = []
    if commit:
        sql += ' WHERE "commit" = ?'
        params.append(commit)
    sql += " ORDER BY finished_at DESC"
    latest: dict[str, dict[str, Any]] = {}
    for row in db.execute(sql, params).fetchall():
        tid = row["test_id"]
        if tid not in latest:
            latest[tid] = dict(row)
    return latest


def _provider_diagnostics(db: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = db.execute(
        "SELECT provider, gate, rule, node_id, severity, message "
        "FROM provider_diagnostics ORDER BY severity, gate, node_id"
    ).fetchall()
    return [dict(r) for r in rows]


def _dangling_count(db: sqlite3.Connection) -> int:
    return int(
        db.execute(
            "SELECT count(*) FROM artifacts WHERE defined = 0 AND type != 'UNKNOWN'"
        ).fetchone()[0]
    )


def _linked_implementations(db: sqlite3.Connection, artifact_id: str) -> list[dict[str, Any]]:
    rows = db.execute(
        "SELECT DISTINCT a.id, a.type, a.source_file, a.line_number "
        "FROM edges e "
        "JOIN artifacts a ON a.id = e.source_id "
        "WHERE e.target_id = ? AND e.relation_type IN ('IMPLEMENTS', 'RENDERS') "
        "UNION "
        "SELECT DISTINCT ui.id, ui.type, ui.source_file, ui.line_number "
        "FROM edges e_impl "
        "JOIN edges e_ui ON e_ui.target_id = e_impl.source_id AND e_ui.relation_type = 'RENDERS' "
        "JOIN artifacts ui ON ui.id = e_ui.source_id "
        "WHERE e_impl.target_id = ? AND e_impl.relation_type = 'IMPLEMENTS' "
        "ORDER BY 2, 1",
        (artifact_id, artifact_id),
    ).fetchall()
    return [dict(r) for r in rows]


def _linked_examples(
    db: sqlite3.Connection,
    artifact_id: str,
    latest_runs: dict[str, dict[str, Any]],
    head_sha: str,
    hollow_test_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    hollow_set = hollow_test_ids or set()
    test_rows = db.execute(
        "SELECT DISTINCT a.id, a.title, a.example, a.test_level, a.source_file, a.line_number "
        "FROM edges e "
        "JOIN artifacts a ON a.id = e.source_id "
        "WHERE e.target_id = ? AND e.relation_type = 'VERIFIES' AND a.type = 'TEST' "
        "ORDER BY a.id",
        (artifact_id,),
    ).fetchall()
    examples: list[dict[str, Any]] = []
    for tr in test_rows:
        run = latest_runs.get(tr["id"])
        is_hollow = tr["id"] in hollow_set
        raw_status = run["status"] if run else "not_run"
        status = "hollow" if is_hollow else raw_status
        run_commit = run["commit_sha"] if run else ""
        stale = bool(
            run
            and head_sha
            and run_commit
            and not (head_sha.startswith(run_commit) or run_commit.startswith(head_sha))
        )
        examples.append(
            {
                "test_id": tr["id"],
                "example": tr["example"] or tr["title"] or tr["id"],
                "test_level": tr["test_level"] or "",
                "source_file": tr["source_file"],
                "line_number": tr["line_number"],
                "status": status,
                "hollow": is_hollow,
                "commit": run_commit,
                "stale": stale,
                "evidence": run["evidence"] if run else "",
            }
        )

    # Suppress coarse file-level NOT_RUN stubs when function-level tests exist for the same file,
    # and deduplicate identical (source_file, line_number) test functions preferring real runs.
    detailed_files = {ex["source_file"] for ex in examples if ex["line_number"] > 0 and ex["source_file"]}
    filtered = [
        ex
        for ex in examples
        if not (ex["line_number"] == 0 and ex["status"] == "not_run" and ex["source_file"] in detailed_files)
    ]
    status_rank = {"hollow": 5, "failed": 4, "error": 4, "passed": 3, "skipped": 2, "not_run": 1}
    by_loc: dict[tuple[str, int], dict[str, Any]] = {}
    ordered: list[dict[str, Any]] = []
    for ex in filtered:
        if ex["source_file"] and ex["line_number"] > 0:
            loc = (ex["source_file"], ex["line_number"])
            prev = by_loc.get(loc)
            if prev is None:
                by_loc[loc] = ex
                ordered.append(ex)
            elif status_rank.get(ex["status"], 0) > status_rank.get(prev["status"], 0):
                idx = ordered.index(prev)
                ordered[idx] = ex
                by_loc[loc] = ex
        else:
            ordered.append(ex)
    return ordered


def _build_risks(
    db: sqlite3.Connection,
    risk_types: list[str],
    req_verdicts: dict[str, str],
    latest_runs: dict[str, dict[str, Any]],
    head_sha: str,
    hollow_test_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    if not risk_types:
        return []
    placeholders = ",".join("?" for _ in risk_types)
    rows = db.execute(
        f"SELECT id, type, origin, title, source_file, line_number "
        f"FROM artifacts WHERE defined = 1 AND type IN ({placeholders}) "
        f"ORDER BY source_file, line_number, id",
        risk_types,
    ).fetchall()
    req_ids = set(req_verdicts.keys())
    risks: list[dict[str, Any]] = []
    for row in rows:
        fid = row["id"]
        edge_rows = db.execute(
            "SELECT source_id, target_id FROM edges WHERE source_id = ? OR target_id = ?",
            (fid, fid),
        ).fetchall()
        mitigated_by: list[str] = []
        seen: set[str] = set()
        for er in edge_rows:
            other = er["target_id"] if er["source_id"] == fid else er["source_id"]
            if other in req_ids and other not in seen:
                seen.add(other)
                mitigated_by.append(other)
        mitigated_by.sort()
        direct_examples = _linked_examples(db, fid, latest_runs, head_sha, hollow_test_ids)
        direct_passed = any(ex["status"] == "passed" for ex in direct_examples)
        direct_failed = any(ex["status"] in ("failed", "error", "hollow") for ex in direct_examples)

        mitigation_verdicts = [req_verdicts[mid] for mid in mitigated_by]
        if direct_failed or any(v == "failed" for v in mitigation_verdicts):
            verdict = "failed"
        elif direct_passed or (mitigated_by and all(v == "passed" for v in mitigation_verdicts)):
            verdict = "proved"
        elif mitigated_by:
            verdict = "mitigated_unproved"
        else:
            verdict = "unmitigated"

        risks.append(
            {
                "id": fid,
                "type": row["type"],
                "title": row["title"],
                "source_file": row["source_file"],
                "line_number": row["line_number"],
                "mitigated_by": mitigated_by,
                "direct_examples": direct_examples,
                "verdict": verdict,
            }
        )
    return risks


def build_signoff_payload(
    db: sqlite3.Connection,
    root: Path,
    config: ProjectConfig | None,
    *,
    types: list[str] | None = None,
    commit: str | None = None,
    quick_lint: bool = True,
) -> dict[str, Any]:
    """Build structured meter + human sign-off data combining lint, providers, risks, and proof."""
    resolved_commit, head_sha = _resolve_commit(root, commit)
    risk_types = _resolve_risk_types(config)
    target_types = _resolve_target_types(db, config, types, risk_types)
    latest_runs = _latest_runs_by_test(db, commit=resolved_commit)
    diagnostics = _provider_diagnostics(db)
    lint_findings = do_lint(db, root, config, quick=quick_lint)

    reqs: list[dict[str, Any]] = []
    if target_types:
        placeholders = ",".join("?" for _ in target_types)
        rows = db.execute(
            f"SELECT id, type, origin, title, source_file, line_number "
            f"FROM artifacts WHERE defined = 1 AND type IN ({placeholders}) "
            f"ORDER BY source_file, line_number, id",
            target_types,
        ).fetchall()
    else:
        rows = []

    req_texts = {r["id"]: (r["title"] or "") for r in rows}
    test_quality_findings, hollow_test_ids = audit_test_proof_quality(
        db, root, req_texts=req_texts
    )
    if test_quality_findings:
        lint_findings = [*lint_findings, *test_quality_findings]
        sev_order = {"ERR": 0, "WARN": 1, "INFO": 2}
        lint_findings.sort(
            key=lambda f: (sev_order.get(f["severity"], 9), f["category"], f["artifact_id"])
        )

    for row in rows:
        rid = row["id"]
        examples = _linked_examples(db, rid, latest_runs, head_sha, hollow_test_ids)
        implementations = _linked_implementations(db, rid)
        has_passed = any(ex["status"] == "passed" for ex in examples)
        has_failed = any(ex["status"] in ("failed", "error", "hollow") for ex in examples)
        has_stale = any(ex["status"] == "passed" and ex["stale"] for ex in examples)
        verdict = "failed" if has_failed else ("passed" if has_passed else "missing")
        reqs.append(
            {
                "id": rid,
                "type": row["type"],
                "origin": row["origin"],
                "title": row["title"],
                "source_file": row["source_file"],
                "line_number": row["line_number"],
                "verdict": verdict,
                "stale": has_stale,
                "implementations": implementations,
                "examples": examples,
            }
        )

    req_verdicts = {r["id"]: r["verdict"] for r in reqs}
    risks = _build_risks(db, risk_types, req_verdicts, latest_runs, head_sha, hollow_test_ids)

    n_impl = int(
        db.execute(
            "SELECT count(*) FROM artifacts WHERE defined = 1 AND origin = 'implementation'"
        ).fetchone()[0]
    )
    n_tests = int(
        db.execute(
            "SELECT count(*) FROM artifacts WHERE defined = 1 AND type = 'TEST'"
        ).fetchone()[0]
    )
    n_lint_err = sum(1 for f in lint_findings if f["severity"] == "ERR")
    n_lint_warn = sum(1 for f in lint_findings if f["severity"] == "WARN")
    n_prov_err = sum(1 for d in diagnostics if d["severity"] == "ERR")
    n_prov_warn = sum(1 for d in diagnostics if d["severity"] == "WARN")
    n_dangling = _dangling_count(db)

    passed_reqs = [r["id"] for r in reqs if r["verdict"] == "passed"]
    failed_reqs = [r["id"] for r in reqs if r["verdict"] == "failed"]
    missing_reqs = [r["id"] for r in reqs if r["verdict"] == "missing"]
    stale_reqs = [r["id"] for r in reqs if r["verdict"] == "passed" and r["stale"]]

    proved_risks = [r["id"] for r in risks if r["verdict"] == "proved"]
    unmitigated_risks = [r["id"] for r in risks if r["verdict"] == "unmitigated"]
    unproved_risks = [r["id"] for r in risks if r["verdict"] == "mitigated_unproved"]
    failed_risks = [r["id"] for r in risks if r["verdict"] == "failed"]

    flow_specs = load_flows(root, config)
    flow_refs = {f.id: f.all_refs() for f in flow_specs}
    evidence_report = build_evidence_report(db, config, flow_refs=flow_refs)
    flows_report = build_flows_report(root, config, db=db)
    lock_report = verify_signoff_lock(db, root, config)

    return {
        "commit": resolved_commit or "",
        "head_commit": head_sha,
        "types": target_types,
        "risk_types": risk_types,
        "counts": {
            "requirements": len(reqs),
            "implementation": n_impl,
            "tests": n_tests,
            "dangling": n_dangling,
            "lint_err": n_lint_err,
            "lint_warn": n_lint_warn,
            "provider_err": n_prov_err,
            "provider_warn": n_prov_warn,
            "passed": len(passed_reqs),
            "failed": len(failed_reqs),
            "missing": len(missing_reqs),
            "stale": len(stale_reqs),
            "risks_total": len(risks),
            "risks_proved": len(proved_risks),
            "risks_unmitigated": len(unmitigated_risks),
            "risks_unproved": len(unproved_risks),
            "risks_failed": len(failed_risks),
            "evidence_total": evidence_report["counts"]["total"],
            "evidence_covered": evidence_report["counts"]["covered"],
            "evidence_waived": evidence_report["counts"]["waived"],
            "evidence_unaddressed": evidence_report["counts"]["unaddressed"],
            "flows_total": flows_report["counts"]["flows"],
            "flows_steps": flows_report["counts"]["steps"],
            "flows_pairs": flows_report["counts"]["transition_pairs"],
            "flows_handovers": flows_report["counts"]["handovers"],
            "flows_err": flows_report["counts"]["errors"],
            "flows_warn": flows_report["counts"]["warnings"],
            "lock_drifted": lock_report["counts"]["drifted"],
            "lock_unsigned": lock_report["counts"]["unsigned"],
            "lock_removed": lock_report["counts"]["removed"],
        },
        "passed_ids": passed_reqs,
        "failed_ids": failed_reqs,
        "missing_ids": missing_reqs,
        "stale_ids": stale_reqs,
        "lint_findings": lint_findings,
        "diagnostics": diagnostics,
        "risks": risks,
        "evidence": evidence_report,
        "flows": flows_report,
        "lock": lock_report,
        "requirements": reqs,
    }


def format_meter(payload: dict[str, Any], *, verbose: bool = False) -> str:
    """Render a compact Freehand-style verification meter (high signal, minimal tokens)."""
    c = payload["counts"]
    total = c["requirements"]
    pct = (100.0 * c["passed"] / total) if total else 100.0
    commit_tag = f" [commit {payload['commit'][:8]}]" if payload["commit"] else ""
    stale_tag = f", {c['stale']} stale" if c.get("stale") else ""
    failed_tag = f", {c['failed']} failed" if c["failed"] else ""

    lines = [
        f"graph:     {total} reqs | {c['implementation']} impl | {c['tests']} tests",
        f"lint:      {c['lint_err']} err, {c['lint_warn']} warn",
        f"audit:     {c['dangling']} dangling",
        f"providers: {c['provider_err']} err, {c['provider_warn']} warn",
        f"proof:     {c['passed']}/{total} passed ({pct:.1f}%){commit_tag}{failed_tag}{stale_tag}",
    ]
    if c.get("risks_total", 0) > 0:
        r_total = c["risks_total"]
        r_proved = c["risks_proved"]
        r_unmit = c["risks_unmitigated"]
        extra_bits = []
        if r_unmit:
            extra_bits.append(f"{r_unmit} unmitigated")
        if c.get("risks_failed"):
            extra_bits.append(f"{c['risks_failed']} failed")
        extra_str = f" ({', '.join(extra_bits)})" if extra_bits else ""
        lines.append(f"risks:     {r_proved}/{r_total} mitigated & proved{extra_str}")
    ev = payload.get("evidence") or {}
    if ev.get("enabled"):
        ec = ev["counts"]
        lines.append(
            f"evidence:  {ec['covered'] + ec['waived']}/{ec['total']} addressed "
            f"({ec['covered']} covered, {ec['waived']} waived, {ec['unaddressed']} unaddressed)"
        )
    fl = payload.get("flows") or {}
    if fl.get("enabled"):
        fc = fl["counts"]
        lines.append(
            f"flows:     {fc['flows']} flows | {fc['steps']} steps | {fc['handovers']} handovers | "
            f"{fc['transition_pairs']} N-switch pairs ({fc['errors']} err, {fc['warnings']} warn)"
        )
    lk = payload.get("lock") or {}
    if lk.get("enabled"):
        lc = lk["counts"]
        state = "clean" if lk["exists"] and lc["drifted"] == 0 and lc["unsigned"] == 0 and lc["removed"] == 0 else "NEEDS RE-SIGN"
        lines.append(
            f"lock:      {state} ({lc['ok']} ok, {lc['drifted']} drifted, {lc['unsigned']} unsigned, {lc['removed']} removed)"
        )

    for f in payload["lint_findings"]:
        if f["severity"] == "ERR" or verbose:
            lines.append(
                f"  [lint:{f['category']}] {f['artifact_id']} ({f['file']}:{f['line']}) -> {f['message']}"
            )
    for d in payload["diagnostics"]:
        lines.append(
            f"  [provider:{d['provider']}/{d['gate']}:{d['rule']}] {d['node_id']} -> {d['message']}"
        )
    if payload["failed_ids"]:
        lines.append(f"  failed:  {', '.join(payload['failed_ids'])}")
    if payload.get("stale_ids"):
        lines.append(f"  stale:   {', '.join(payload['stale_ids'])}")
    if payload["missing_ids"]:
        shown = payload["missing_ids"] if verbose else payload["missing_ids"][:10]
        extra = len(payload["missing_ids"]) - len(shown)
        suffix = f" (+{extra} more)" if extra > 0 else ""
        lines.append(f"  missing: {', '.join(shown)}{suffix}")
    unmit_risk_ids = [r["id"] for r in payload.get("risks", []) if r["verdict"] == "unmitigated"]
    if unmit_risk_ids:
        lines.append(f"  unmitigated risks: {', '.join(unmit_risk_ids)}")
    for d in (payload.get("flows") or {}).get("diagnostics", ()):
        if d["severity"] == "ERR" or verbose:
            lines.append(f"  [flow:{d['rule']}] {d['flow_id']} -> {d['message']}")
    unaddr = (payload.get("evidence") or {}).get("unaddressed_ids", ())
    if unaddr:
        lines.append(f"  unaddressed evidence: {', '.join(unaddr[:15])}")
    lk = payload.get("lock") or {}
    if lk.get("drifted_ids"):
        lines.append(f"  lock drifted: {', '.join(lk['drifted_ids'][:15])}")
    if lk.get("unsigned_ids") and verbose:
        lines.append(f"  lock unsigned: {', '.join(lk['unsigned_ids'][:15])}")

    return "\n".join(lines)


def render_signoff_markdown(payload: dict[str, Any]) -> str:
    """Render a human-readable sign-off report with distinguishing examples and FMEA risks."""
    c = payload["counts"]
    summary_parts = [
        f"**{c['passed']}/{c['requirements']}** proved by `PASSED` examples",
        f"lint errors: **{c['lint_err']}**",
        f"provider errors: **{c['provider_err']}**",
        f"dangling refs: **{c['dangling']}**",
    ]
    if c.get("risks_total", 0) > 0:
        summary_parts.append(
            f"FMEA risks proved: **{c['risks_proved']}/{c['risks_total']}**"
        )
    if c.get("stale", 0) > 0:
        summary_parts.append(f"stale proofs: **{c['stale']}**")

    lines = [
        "# Verification Sign-Off Report (Requirements + Distinguishing Examples)",
        "",
        f"**Summary:** {' · '.join(summary_parts)}",
        "",
    ]

    if payload["diagnostics"]:
        lines.extend(["## Provider Diagnostics", ""])
        for d in payload["diagnostics"]:
            lines.append(
                f"- **[{d['severity']}]** `{d['provider']}/{d['gate']}:{d['rule']}` "
                f"`{d['node_id']}` — {d['message']}"
            )
        lines.append("")

    if any(f["severity"] == "ERR" for f in payload["lint_findings"]):
        lines.extend(["## Requirement Lint Errors", ""])
        for f in payload["lint_findings"]:
            if f["severity"] == "ERR":
                lines.append(
                    f"- **[{f['category']}]** `{f['artifact_id']}` ({f['file']}:{f['line']}) — {f['message']}"
                )
        lines.append("")

    if payload.get("risks"):
        risk_badges = {
            "proved": "✅ Mitigated & proved",
            "mitigated_unproved": "🟡 Mitigated (unproved)",
            "unmitigated": "🔴 Unmitigated",
            "failed": "❌ Mitigation failed",
        }
        lines.extend(
            [
                "## Risks (FMEA) & Mitigations",
                "",
                "| Risk | Title | Mitigated by | Status |",
                "|---|---|---|---|",
            ]
        )
        for r in payload["risks"]:
            mits = ", ".join(f"`{m}`" for m in r["mitigated_by"])
            if not mits and r.get("direct_examples"):
                passed_direct = [ex for ex in r["direct_examples"] if ex["status"] == "passed"]
                chosen = passed_direct or r["direct_examples"]
                mits = ", ".join(f"direct test `{ex['test_id'].split('::')[-1]}`" for ex in chosen)
            if not mits:
                mits = "*none*"
            title = (r["title"] or "").replace("|", "\\|")
            lines.append(
                f"| `{r['id']}` | {title} | {mits} | {risk_badges[r['verdict']]} |"
            )
        lines.append("")

    ev_md = render_evidence_markdown(payload.get("evidence") or {})
    if ev_md:
        lines.append(ev_md)

    fl_md = render_flows_markdown(payload.get("flows") or {})
    if fl_md:
        lines.append(fl_md)

    lines.extend(["## Requirements & Distinguishing Examples", ""])
    badges = {"passed": "✅ Verified", "failed": "❌ Failed", "missing": "⬜ Missing proof"}
    for req in payload["requirements"]:
        lines.append(f"### `{req['id']}` — {badges[req['verdict']]}")
        if req["title"]:
            lines.append(f"> {req['title']}")
        meta = [f"*Source:* `{req['source_file']}:{req['line_number']}`"]
        if req.get("implementations"):
            impls = ", ".join(f"`{im['id']}`" for im in req["implementations"])
            meta.append(f"*Implements:* {impls}")
        lines.append(" · ".join(meta))
        lines.append("")
        if req["examples"]:
            for ex in req["examples"]:
                tags: list[str] = []
                if ex["test_level"]:
                    tags.append(ex["test_level"])
                if ex.get("stale") and ex.get("commit"):
                    tags.append(f"stale: {ex['commit'][:7]}")
                tag_str = f" [{', '.join(tags)}]" if tags else ""
                lines.append(
                    f"- **Example (`{ex['status'].upper()}`{tag_str}):** {ex['example']}  \n"
                    f"  *Test:* `{ex['source_file']}:{ex['line_number']}` (`{ex['test_id']}`)"
                )
        else:
            lines.append(f"- *No linked `TEST` node verifying `{req['id']}` yet.*")
        lines.append("")

    return "\n".join(lines)
