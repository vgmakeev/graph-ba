"""Click command line interface for graph-ba."""

from __future__ import annotations

from contextlib import closing
import json
import re
import sqlite3
import sys
from pathlib import Path

import click

from graph_ba.audit import run_anomalies, run_coverage
from graph_ba.change_workflow import ChangeWorkflowError, ChangeWorkflowService
from graph_ba.db import _load_nx, do_import
from graph_ba.diff_review import diff_review
from graph_ba.provider_graph import ProviderGraphError
from graph_ba.provider_refresh import refresh_provider_inputs
from graph_ba.review import run_validate

from .artifact_state import _artifact_state_payload
from .cli_core import (
    _change_manifest_path,
    _conn,
    _json_out,
    local_json_option,
    _read_change_manifest,
    _require_graph,
    change_group,
    cli,
    fmt_table,
)
from .gate_analysis import _change_payload, _pack_payload
from .gates import _gate_payload, _graph_slice_payload
from .rendering import (
    _render_diff_review_summary,
    _render_evidence_plan_markdown,
    _render_graph_summary,
    _render_pack_markdown,
)
from .signoff import build_signoff_payload, format_meter, render_signoff_markdown


# ── Schema ────────────────────────────────────────────────────────

# ── CLI ───────────────────────────────────────────────────────────


def _run_refresh_if_requested(root: Path, config, *, refresh: bool, force_refresh: bool = False) -> dict | None:
    if not (refresh or force_refresh) or config is None:
        return None
    result = refresh_provider_inputs(root, config, force=force_refresh)
    if not result["pass"]:
        failed = [p for p in result["providers"] if p["status"] == "failed"]
        details = "; ".join(
            f"{p['name']} (rc={p.get('returncode')}): {p.get('stderr_tail') or p.get('stdout_tail') or 'missing outputs'}"
            for p in failed
        )
        raise click.ClickException(f"Provider refresh failed: {details}")
    return result


@cli.command("import")
@click.option(
    "--force", is_flag=True, help="Force full rebuild even if files are unchanged"
)
@click.option(
    "--refresh", is_flag=True, help="Refresh stale [[providers.refresh]] outputs before importing"
)
@click.pass_context
def cmd_import(ctx, force, refresh):
    """Scan artifacts and populate the SQLite DB."""
    from graph_ba.config import load_config

    root = Path(ctx.obj.get("root", ".")).resolve()
    if refresh:
        try:
            config = load_config(root)
        except FileNotFoundError as exc:
            raise click.ClickException(str(exc)) from exc
        _run_refresh_if_requested(root, config, refresh=True)
    with closing(_conn(ctx)) as db:
        try:
            do_import(root, db, force=force)
        except ProviderGraphError as exc:
            raise click.ClickException(str(exc)) from exc


@cli.command("init")
@click.option(
    "--preset",
    type=click.Choice(["default", "ears-fmea", "mini"]),
    default="default",
    show_default=True,
    help="Template preset: 'default' (REQ/FEAT), 'ears-fmea' (EARS+FMEA), or 'mini' (Mini + mini-admin-3 + EARS/FMEA)",
)
@click.pass_context
def cmd_init(ctx, preset):
    """Create a template graph-ba.toml in the project root."""
    from graph_ba.config import CONFIG_FILENAME

    root = Path(ctx.obj.get("root", "."))
    config_path = root / CONFIG_FILENAME
    if config_path.exists():
        print(f"Config already exists: {config_path}")
        return

    if preset == "mini":
        template = """\
# graph-ba.toml — Canonical Mini + mini-admin-3 preset (docs/spec/, 6 traced IDs + OQ)
#
# Spec layout (0% API/DB/UI names; implementation traces back via `trace=...`):
#   docs/spec/glossary.md        — canonical terms, sources of truth, banned synonyms
#   docs/spec/domains/*.md       — Write Truth: INV-*, OPT-*, DEV-* (FMEA), OQ-*
#   docs/spec/workplaces/*.md    — Read & UX Truth: VIEW-* (Read Surface, questions, actions, examples)
#   docs/spec/integrations/*.md  — External boundaries: INT-* (idempotency & degradation matrix)
#   docs/spec/flows/*.md         — Multi-role handoffs: FLOW-*

[scan]
dirs = ["docs/spec"]

[types.INV]
label = "Domain Invariants & Rules"
origin = "canonical"
ref = '(?<![A-Za-z0-9-])(INV-[A-Z0-9]+-\\d{2,4})(?![A-Za-z0-9-])'
classify = 'INV-[A-Z0-9]+-\\d{2,4}'

[types.INT]
label = "External Integrations"
origin = "canonical"
ref = '(?<![A-Za-z0-9-])(INT-[A-Z0-9]+-\\d{2,4})(?![A-Za-z0-9-])'
classify = 'INT-[A-Z0-9]+-\\d{2,4}'

[types.VIEW]
label = "Workplace Views (Read Surface)"
origin = "canonical"
ref = '(?<![A-Za-z0-9-])(VIEW-[A-Z0-9]+-[A-Z0-9]+)(?![A-Za-z0-9-])'
classify = 'VIEW-[A-Z0-9]+-[A-Z0-9]+'

[types.FLOW]
label = "End-to-End Handoff Flows"
origin = "canonical"
ref = '(?<![A-Za-z0-9-])(FLOW-[A-Z0-9]+-\\d{2,4})(?![A-Za-z0-9-])'
classify = 'FLOW-[A-Z0-9]+-\\d{2,4}'

[types.DEV]
label = "Deviations & Risks (FMEA)"
origin = "canonical"
ref = '(?<![A-Za-z0-9-])(DEV-[A-Z0-9]+-\\d{2,4})(?![A-Za-z0-9-])'
classify = 'DEV-[A-Z0-9]+-\\d{2,4}'

[types.OPT]
label = "Platform Options"
origin = "canonical"
ref = '(?<![A-Za-z0-9-])(OPT-[A-Z0-9]+-\\d{2,4})(?![A-Za-z0-9-])'
classify = 'OPT-[A-Z0-9]+-\\d{2,4}'

[types.OQ]
label = "Open Questions (Blockers)"
origin = "human"
ref = '(?<![A-Za-z0-9-])(OQ-[A-Z0-9]+-\\d{2,4})(?![A-Za-z0-9-])'
classify = 'OQ-[A-Z0-9]+-\\d{2,4}'

[[definitions]]
type = "INV"
file = "docs/spec/domains/*.md"
mode = "heading"
pattern = '^-\\s+\\*\\*[`\\[]?(INV-[A-Z0-9]+-\\d{2,4})[`\\]]?:?(?:\\*\\*)?\\s*(.+)'

[[definitions]]
type = "OPT"
file = "docs/spec/domains/*.md"
mode = "heading"
pattern = '^-\\s+\\*\\*[`\\[]?(OPT-[A-Z0-9]+-\\d{2,4})[`\\]]?:?(?:\\*\\*)?\\s*(.+)'

[[definitions]]
type = "OPT"
file = "docs/spec/domains/*.md"
mode = "table"
pattern = '^\\|\\s*\\*\\*[`\\[]?(OPT-[A-Z0-9]+-\\d{2,4})[`\\]]?\\*\\*\\s*\\|\\s*([^|]+)'

[[definitions]]
type = "DEV"
file = "docs/spec/domains/*.md"
mode = "table"
pattern = '^\\|\\s*\\*\\*[`\\[]?(DEV-[A-Z0-9]+-\\d{2,4})[`\\]]?\\*\\*\\s*\\|\\s*([^|]+)'

[[definitions]]
type = "INT"
file = "docs/spec/integrations/*.md"
mode = "heading"
pattern = '^-\\s+\\*\\*[`\\[]?(INT-[A-Z0-9]+-\\d{2,4})[`\\]]?:?(?:\\*\\*)?\\s*(.+)'

[[definitions]]
type = "VIEW"
file = "docs/spec/workplaces/*.md"
mode = "heading"
pattern = '^\\s*(?:-|\\d+\\.)\\s+\\*\\*[`\\[]?(VIEW-[A-Z0-9]+-[A-Z0-9]+)[`\\]]?:?(?:\\*\\*)?\\s*(.+)'

[[definitions]]
type = "FLOW"
file = "docs/spec/flows/*.md"
mode = "heading"
pattern = '^#+\\s+.*\\([`\\[]?(FLOW-[A-Z0-9]+-\\d{2,4})[`\\]]?\\)\\s*$'

[[definitions]]
type = "OQ"
file = "docs/spec/**/*.md"
mode = "heading"
pattern = '^-\\s+(?:\\[[ xX]\\]\\s+)?\\*\\*[`\\[]?(OQ-[A-Z0-9]+-\\d{2,4})[`\\]]?:?(?:\\*\\*)?\\s*(.+)'

[lint]
glossary_file = "docs/spec/glossary.md"
meetings_dir = "docs/input/meetings_refined"

[lint.spec_hygiene]
enabled = true
severity = "WARN"

[tests]
dirs = ["tests"]
extensions = ["py", "ts", "tsx"]

[providers]
graph_files = ["reports/graphba/mini-observed.json", "reports/graphba/mini-admin-observed.json"]
junit_files = ["reports/junit/*.xml"]

[[providers.refresh]]
name = "mini-admin-3"
command = ["npx", "mini-admin", "check", "--all-roles", "--export-graphba", "reports/graphba/mini-admin-observed.json"]
inputs = ["web/src"]
outputs = ["reports/graphba/mini-admin-observed.json"]

[[providers.refresh]]
name = "mini-observed"
command = ["uv", "run", "mini", "context", "graphba", "--ui-graph", "reports/graphba/mini-admin-observed.json", "--output", "reports/graphba/mini-observed.json"]
inputs = ["mini_app", "reports/graphba/mini-admin-observed.json"]
outputs = ["reports/graphba/mini-observed.json"]

[signoff]
requirement_types = ["INV", "INT", "VIEW", "FLOW", "OPT"]
risk_types = ["DEV"]
"""
        config_path.write_text(template, encoding="utf-8")
        print(f"Created Mini + mini-admin-3 config: {config_path}")
        print("Next: graph-ba check --refresh --signoff reports/signoff.md")
        return
    elif preset == "ears-fmea":
        template = """\
# graph-ba.toml — OKF + EARS + FMEA + GoRules JDM + JUnit preset
# Recommended file header (Open Knowledge Format v0.3):
#   ---
#   type: specification
#   title: "..."
#   description: "..."
#   resource: "<module-or-domain>"
#   tags: [ears, fmea]
#   trust_tier: verified   # verified | draft | raw
#   ---

[scan]
dirs = ["docs"]

[types.R]
label = "EARS Requirement"
origin = "canonical"
ref = '(?<![A-Za-z0-9_-])(R-(?:[A-Z0-9]+-)?\\d{2,4})(?![A-Za-z0-9_-])'
classify = 'R-(?:[A-Z0-9]+-)?\\d{2,4}'

[types.FM]
label = "FMEA Failure Mode / Risk"
origin = "human"
ref = '(?<![A-Za-z0-9_-])(FM-(?:[A-Z0-9]+-)?\\d{2,4})(?![A-Za-z0-9_-])'
classify = 'FM-(?:[A-Z0-9]+-)?\\d{2,4}'

[types.DT]
label = "Decision Table"
origin = "canonical"
ref = '(?<![A-Za-z0-9_-])(DT-(?:[A-Z0-9]+-)?\\d{2,4})(?![A-Za-z0-9_-])'
classify = 'DT-(?:[A-Z0-9]+-)?\\d{2,4}'

[types.OPT]
label = "Extension / Option"
origin = "canonical"
ref = '(?<![A-Za-z0-9_-])(OPT-(?:[A-Z0-9]+-)?\\d{2,4})(?![A-Za-z0-9_-])'
classify = 'OPT-(?:[A-Z0-9]+-)?\\d{2,4}'

[[definitions]]
type = "R"
file = "docs/**/*.md"
mode = "heading"
pattern = '^###\\s+(R-(?:[A-Z0-9]+-)?\\d{2,4})\\s*(?:[—–\\-:]\\s*)?(.*)'

[[definitions]]
type = "FM"
file = "docs/**/*.md"
mode = "heading"
pattern = '^###\\s+(FM-(?:[A-Z0-9]+-)?\\d{2,4})\\s*(?:[—–\\-:]\\s*)?(.*)'

[[definitions]]
type = "DT"
file = "docs/**/*.md"
mode = "heading"
pattern = '^###\\s+(DT-(?:[A-Z0-9]+-)?\\d{2,4})\\s*(?:[—–\\-:]\\s*)?(.*)'

[[definitions]]
type = "OPT"
file = "docs/**/*.md"
mode = "heading"
pattern = '^###\\s+(OPT-(?:[A-Z0-9]+-)?\\d{2,4})\\s*(?:[—–\\-:]\\s*)?(.*)'

[lint]
glossary_file = "docs/glossary.md"

[lint.ears]
types = ["R"]
severity = "ERR"

[lint.ste]
# ASD-STE100-inspired controlled-language style (RU + EN): short active sentences, no канцелярит
types = ["R", "OPT"]
max_sentence_words = 35
severity = "WARN"

[lint.okf]
# Open Knowledge Format v0.3 frontmatter (`type`, `title`, `description`, `trust_tier`)
enabled = true
severity = "WARN"

[tests]
dirs = ["tests"]
extensions = ["py", "ts", "tsx", "js", "go"]

[providers]
# Optional observed framework/runtime projections (`graph-ba.provider.v1`)
graph_files = ["reports/graphba/*.json"]
# Native JUnit XML ingestion — turns test runs + docstrings into verified examples
junit_files = ["reports/junit/*.xml"]
# Optional GoRules JDM decision tables — traced as IMPLEMENTS + static dead-rule checks
jdm_files = ["rules/**/*.json"]

# Optional provider refresher triggered by `graph-ba check --refresh`
# [[providers.refresh]]
# name = "observed"
# command = ["python", "scripts/export_observed.py"]
# inputs = ["src", "tests"]
# outputs = ["reports/graphba/observed.json"]

[signoff]
requirement_types = ["R", "DT", "OPT"]
risk_types = ["FM"]
"""
        config_path.write_text(template, encoding="utf-8")
        print(f"Created EARS+FMEA config: {config_path}")
        print("Next: graph-ba check --signoff reports/signoff.md")
        return

    template = """\
# graph-ba.toml — project configuration for graph-ba
# Defines artifact types, scan rules, and cross-reference patterns.

[scan]
# Directories to scan for .md files (relative to project root)
dirs = ["docs"]

# ID normalization rules
[normalize]
# Character replacements (e.g. Cyrillic → Latin)
char_map = {}
# Zero-padding rules: { pattern = "regex with group(1)=number", format = "python format string" }
zero_pad = []

# Range expansion pattern (for references like REQ.1.1–REQ.1.5)
range_pattern = '((?:REQ|FUNC)\\.\\d+\\.)(\\d+)\\s*[–\\-]\\s*(?:(?:REQ|FUNC)\\.\\d+\\.)(\\d+)'

# ── Artifact origin enum ──
# graph-ba ships defaults: human, derived, canonical, evidence,
# implementation, container, unknown. Projects can override labels or add
# stricter provenance classes.
# [origins.human]
# label = "Human primary source"
# description = "Client, stakeholder, refined meeting or human dictation input."
#
# [origins.reviewed_derived]
# label = "Reviewed derived artifact"
# description = "Agent or analyst output reviewed by a human analyst."

# ── Edge relation enum ──
# graph-ba emits weak MENTIONS/INDEX plus semantic IMPLEMENTS/VERIFIES/RENDERS.
# It also suggests semantic relation names for agent-first traceability:
# DERIVES_FROM, NORMALIZES, IMPLEMENTS, VERIFIES, RENDERS, CONFLICTS_WITH,
# SUPERSEDES, TRACE_GAP. Projects can add their own relation types.
# [relations.NORMALIZES]
# label = "Normalizes"
# description = "Canonical AC normalizes raw source material."
# direction = "canonical_to_source"

# ── Artifact types ──
# Each type needs:
#   ref = regex to find references in text (group 1 = full ID)
#   classify = regex to classify an ID string (used with fullmatch)
#   label = human-readable name
#   origin = optional provenance class (human, derived, evidence, implementation, ...)
#   restrict_to = optional list of files/dirs where this pattern is allowed

[types.REQ]
label = "Requirements"
origin = "derived"
ref = '(?<![A-Za-z])(REQ-\\d{2,4})(?!\\d)'
classify = 'REQ-\\d{2,4}'

[types.FEAT]
label = "Features"
origin = "derived"
ref = '(?<![A-Za-z])(FEAT-\\d{2,4})(?!\\d)'
classify = 'FEAT-\\d{2,4}'

# ── Definition scan rules ──
# type = artifact type ID
# file = relative path (supports * glob patterns)
# mode = "heading" (match heading lines) or "table" (match table rows)
# pattern = regex (group 1 = ID, group 2 = title)

[[definitions]]
type = "REQ"
file = "docs/requirements.md"
mode = "table"
pattern = '^\\|\\s*(REQ-\\d{2,4})\\s*\\|'

[[definitions]]
type = "FEAT"
file = "docs/features.md"
mode = "heading"
pattern = '^##\\s+(FEAT-\\d{2,4})\\s*[—–\\-]\\s*(.*)'

# ── Index tables (extract cross-refs from table rows) ──
# file = path to index file
# first_col = regex matching the source ID in the first column

# [[index_tables]]
# file = "docs/features.md"
# first_col = '^\\|\\s*(FEAT-\\d{2,4})\\s*\\|'

# ── Coverage expectations ──
# source/target = type IDs, label = display name

# [[coverage]]
# source = "FEAT"
# target = "REQ"
# label = "FEAT → REQ"

# ── Review validation ──
[review]
# Required sections in artifacts of a given type
# required_sections = { "FEAT" = ["Goal", "Scope"] }

# Expected bidirectional links
# expected_bidir = { "FEAT" = ["REQ"] }

# Expected cross-layer links for review
# [[review.expected_cross_layer.FEAT]]
# type = "REQ"
# label = "requirements"

# ── Semantic clusters ──
[clusters]
# "Topic Name" = ["ID-01", "ID-02"]

# ── Code traceability ──
# Scan source files for @trace comments referencing artifacts.
# Example: // @trace: REQ-01, FEAT-02
# [code]
# dirs = ["src"]
# extensions = ["ts", "tsx", "py", "go"]
# marker = "@trace"
# coverage_types = ["FEAT", "REQ"]

# Optional: import typed graph and test-run exports.
# [providers]
# graph_files = ["reports/providers/*.json"]

# Optional: resolve each @trace location to its enclosing CodeGraph symbol.
# Falls back to the file-level CODE: node when the index or symbol is unavailable.
# [providers.codegraph]
# database = ".codegraph/codegraph.db"

# Optional: materialize generated/ignored provider projections before
# `graph-ba change ready` compiles the graph.
# [[providers.refresh]]
# name = "observed-adapter"
# command = ["make", "graphba-observed"]
# inputs = ["src", "tests"]
# outputs = ["reports/graphba/observed"]

# ── Test traceability ──
# Test files become TEST: nodes; any artifact ID found in a test file
# counts as test evidence (no marker needed).
# [tests]
# dirs = ["tests"]
# marker = "@trace"  # optional: link only IDs after an explicit @trace:
# extensions = ["py", "ts", "tsx", "js", "dart"]
# coverage_types = ["REQ"]

# ── UI traceability ──
# UI trace sidecars (e.g. trace.json mapping data-testid -> AC IDs) become
# UI: nodes; any artifact ID found in them counts as a UI link.
# [ui]
# files = ["app/src/features/*/api/trace.json"]
# coverage_types = ["REQ"]
"""
    config_path.write_text(template, encoding="utf-8")
    print(f"Created template config: {config_path}")
    print("Edit it to match your project's artifact naming conventions.")


@cli.command("diff")
@click.argument("target_id", required=False)
@click.option(
    "--base-ref",
    default=None,
    help="Git ref used as the accepted base; defaults to branch upstream, origin/HEAD, origin/main, main or HEAD",
)
@click.option(
    "--mode",
    default=None,
    type=click.Choice(["explore", "dev", "review", "release"]),
    help="Gate strictness for scoped gap comparison; defaults to dev",
)
@click.option(
    "--out",
    "out_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Write the complete diff review as JSON",
)
@local_json_option
@click.pass_context
def diff_command(ctx, target_id, base_ref, mode, out_path):
    """Review semantic/graph Git delta without creating a CHG manifest."""
    root = Path(ctx.obj.get("root", ".")).resolve()
    db = _conn(ctx)
    _require_graph(ctx, db)
    try:
        payload = diff_review(
            root,
            db,
            base_ref=base_ref,
            target_id=target_id,
            mode=mode,
        )
    except ChangeWorkflowError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        db.close()
    text = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    if out_path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text + "\n", encoding="utf-8")
        if not ctx.obj.get("json"):
            print(f"Wrote graph-ba diff review: {out_path}")
            return
    if ctx.obj.get("json"):
        print(text)
    else:
        print(_render_diff_review_summary(payload), end="")


@cli.command()
@click.argument("node_id")
@click.option("--depth", default=10, help="Max traversal depth")
@click.pass_context
def impact(ctx, node_id, depth):
    """Cascade impact analysis: what does changing this artifact affect?"""
    import networkx as nx

    db = _conn(ctx)
    _require_graph(ctx, db)
    G = _load_nx(db)
    db.close()

    if node_id not in G:
        if _json_out(ctx, {"error": f"Node '{node_id}' not found", "node": node_id}):
            return
        print(f"Node '{node_id}' not found")
        return

    # BFS from node, follow outgoing edges
    reachable = nx.descendants(G, node_id)

    # Group descendants by type
    descendants_by_type: dict = {}
    for nid in reachable:
        t = G.nodes[nid].get("type", "?")
        descendants_by_type.setdefault(t, []).append(nid)

    # Reverse: what affects this node?
    ancestors = nx.ancestors(G, node_id)
    ancestors_by_type: dict = {}
    for nid in ancestors:
        t = G.nodes[nid].get("type", "?")
        ancestors_by_type.setdefault(t, []).append(nid)

    # JSON output
    if _json_out(
        ctx,
        {
            "node": node_id,
            "type": G.nodes[node_id].get("type", "?"),
            "descendants": {
                "total": len(reachable),
                "by_type": {
                    t: sorted(ids) for t, ids in sorted(descendants_by_type.items())
                },
            },
            "ancestors": {
                "total": len(ancestors),
                "by_type": {
                    t: sorted(ids) for t, ids in sorted(ancestors_by_type.items())
                },
            },
        },
    ):
        return

    # Text output
    if not reachable:
        print(f"{node_id}: no cascade impact (no outgoing paths)")
        return

    print(f"Cascade impact {node_id}: {len(reachable)} artifacts")
    print()
    for t in sorted(descendants_by_type):
        ids = sorted(descendants_by_type[t])
        print(f"  [{t}] ({len(ids)}): {', '.join(ids[:15])}")
        if len(ids) > 15:
            print(f"         ... and {len(ids) - 15} more")

    if ancestors:
        print(f"\nReverse impact (what affects {node_id}): {len(ancestors)} artifacts")
        for t in sorted(ancestors_by_type):
            ids = sorted(ancestors_by_type[t])
            print(f"  [{t}] ({len(ids)}): {', '.join(ids[:15])}")
            if len(ids) > 15:
                print(f"         ... and {len(ids) - 15} more")


@cli.command("sql")
@click.argument("query")
@click.pass_context
def raw_sql(ctx, query):
    """Execute raw SQL query."""
    db = _conn(ctx)
    try:
        rows = db.execute(query).fetchall()
        if not rows:
            print("(empty)")
            db.close()
            return
        headers = rows[0].keys()
        print(fmt_table([tuple(r) for r in rows], list(headers)))
    except sqlite3.Error as e:
        print(f"SQL error: {e}", file=sys.stderr)
    db.close()


@cli.command()
@click.pass_context
def coverage(ctx):
    """Show cross-layer coverage matrix."""
    from graph_ba.config import load_config

    root = Path(ctx.obj.get("root", ".")).resolve()
    config = load_config(root)

    db = _conn(ctx)
    _require_graph(ctx, db)
    has_any = (
        config.coverage_pairs
        or (config.code and config.code.coverage_types)
        or (config.tests and config.tests.coverage_types)
        or (config.ui and config.ui.coverage_types)
    )
    if not has_any:
        print("No coverage pairs defined in graph-ba.toml [coverage]")
        db.close()
        return
    data = run_coverage(db, config)
    db.close()

    if _json_out(ctx, data):
        return

    if data["pairs"]:
        print("Cross-layer coverage matrix:")
        print()
        for r in data["pairs"]:
            bar = "█" * int(r["pct"] / 5) + "░" * (20 - int(r["pct"] / 5))
            print(
                f"  {r['source']:8s} ↔ {r['target']:8s}  {r['linked']:3d}/{r['total']:<3d}  "
                f"{bar}  {r['pct']:5.1f}%  [{r['status']}]"
            )

    if data["code_coverage"]:
        print("\nCode reference coverage:")
        print()
        for r in data["code_coverage"]:
            bar = "█" * int(r["pct"] / 5) + "░" * (20 - int(r["pct"] / 5))
            print(
                f"  CODE → {r['type']:8s}  {r['linked']:3d}/{r['total']:<3d}  "
                f"{bar}  {r['pct']:5.1f}%  [{r['status']}]"
            )

    if data["test_coverage"]:
        print("\nTest coverage:")
        print()
        for r in data["test_coverage"]:
            bar = "█" * int(r["pct"] / 5) + "░" * (20 - int(r["pct"] / 5))
            print(
                f"  TEST → {r['type']:8s}  {r['linked']:3d}/{r['total']:<3d}  "
                f"{bar}  {r['pct']:5.1f}%  [{r['status']}]"
            )

    if data["ui_coverage"]:
        print("\nUI trace coverage:")
        print()
        for r in data["ui_coverage"]:
            bar = "█" * int(r["pct"] / 5) + "░" * (20 - int(r["pct"] / 5))
            print(
                f"  UI   → {r['type']:8s}  {r['linked']:3d}/{r['total']:<3d}  "
                f"{bar}  {r['pct']:5.1f}%  [{r['status']}]"
            )


@cli.command("artifact-state")
@click.argument("artifact_id", required=False, default=None)
@click.option(
    "--snapshot",
    "snapshot_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Accepted fingerprint snapshot JSON to compare against",
)
@click.option(
    "--write-snapshot",
    "write_snapshot_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Write current fingerprints as accepted snapshot JSON",
)
@click.option(
    "--out",
    "out_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Write artifact state JSON to this file",
)
@click.pass_context
def artifact_state(ctx, artifact_id, snapshot_path, write_snapshot_path, out_path):
    """Compute lifecycle, fingerprints and implementation/evidence state."""
    db = _conn(ctx)
    _require_graph(ctx, db)
    root = Path(ctx.obj.get("root", ".")).resolve()
    payload = _artifact_state_payload(db, root, artifact_id, snapshot_path)
    db.close()

    if write_snapshot_path:
        snapshot = {
            "schema": "graph-ba.fingerprint-snapshot.v1",
            "artifacts": {
                item["id"]: {
                    "lifecycle": item["lifecycle"],
                    "fingerprints": item["fingerprints"],
                }
                for item in payload["artifacts"]
            },
        }
        write_snapshot_path.parent.mkdir(parents=True, exist_ok=True)
        write_snapshot_path.write_text(
            json.dumps(snapshot, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        payload["snapshot_written"] = str(write_snapshot_path)

    text = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    if out_path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text + "\n", encoding="utf-8")
        if not ctx.obj.get("json"):
            print(f"Wrote artifact state JSON: {out_path}")
            if write_snapshot_path:
                print(f"Wrote accepted fingerprint snapshot: {write_snapshot_path}")
            return
    print(text)


@change_group.command("show")
@click.argument("change_id")
@click.pass_context
def change_show(ctx, change_id):
    """Show change metadata, scope and computed state."""
    root = Path(ctx.obj.get("root", ".")).resolve()
    db = _conn(ctx)
    _require_graph(ctx, db)
    data = _change_payload(db, root, change_id)
    db.close()
    if _json_out(ctx, data):
        return
    meta = data["change"]
    print(f"{meta['id']} — {meta.get('title') or ''}")
    print(f"state={meta.get('state') or 'draft'} mode={meta.get('mode') or ''}")
    print(f"scope: {len(data['scope'])}")
    for item in data["scope"]:
        flags = item["computed"]
        print(
            f"  {item['id']} [{item['type']}] "
            f"implemented={flags['implemented']} verified={flags['verified']} stale={flags['stale']}"
        )


@change_group.command("diff")
@click.argument("change_id")
@click.pass_context
def change_diff(ctx, change_id):
    """Show the stable-ID contract delta against the Git base."""
    root = Path(ctx.obj.get("root", ".")).resolve()
    try:
        payload = ChangeWorkflowService(root).diff(change_id)
    except ChangeWorkflowError as exc:
        raise click.ClickException(str(exc)) from exc
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


@change_group.command("discover")
@click.argument("change_id")
@click.argument("query", required=False, default="")
@click.option("--limit", default=20, type=click.IntRange(1, 100))
@click.pass_context
def change_discover(ctx, change_id, query, limit):
    """Find likely contract and source artifacts for a change intent."""
    root = Path(ctx.obj.get("root", ".")).resolve()
    db = _conn(ctx)
    _require_graph(ctx, db)
    service = ChangeWorkflowService(root, db)
    try:
        manifest = service.manifest(change_id)
        payload = service.discover(
            query or str(manifest.get("intent") or ""),
            limit=limit,
            seed_ids=[*manifest.get("sources", []), *manifest.get("scope", [])],
        )
    except ChangeWorkflowError as exc:
        db.close()
        raise click.ClickException(str(exc)) from exc
    db.close()
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


@change_group.command("status")
@click.argument("change_id")
@click.pass_context
def change_status(ctx, change_id):
    """Show Git lifecycle, proposal fingerprint and approval state."""
    root = Path(ctx.obj.get("root", ".")).resolve()
    try:
        payload = ChangeWorkflowService(root).status(change_id)
    except ChangeWorkflowError as exc:
        raise click.ClickException(str(exc)) from exc
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


@cli.command("gate")
@click.argument("target_id")
@click.option(
    "--mode",
    default=None,
    type=click.Choice(["explore", "dev", "review", "release"]),
    help="Gate strictness; defaults to change.yaml mode or dev",
)
@click.option(
    "--snapshot",
    "snapshot_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Accepted fingerprint snapshot for stale checks",
)
@click.option(
    "--out",
    "out_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Write gate JSON to this file",
)
@click.option("--summary", is_flag=True, help="Print a concise readiness summary")
@click.option("--findings-only", is_flag=True, help="Print only gate findings as JSON")
@click.option("--worklist-only", is_flag=True, help="Print only the agent worklist as JSON")
@local_json_option
@click.pass_context
def gate(
    ctx,
    target_id,
    mode,
    snapshot_path,
    out_path,
    summary,
    findings_only,
    worklist_only,
):
    """Evaluate change/release readiness from graph facts."""
    root = Path(ctx.obj.get("root", ".")).resolve()
    db = _conn(ctx)
    _require_graph(ctx, db)
    result = _gate_payload(db, root, target_id, mode, snapshot_path)
    db.close()
    if sum(bool(value) for value in (summary, findings_only, worklist_only)) > 1:
        raise click.ClickException(
            "choose only one of --summary, --findings-only or --worklist-only"
        )
    full_text = json.dumps(result, ensure_ascii=False, indent=2, default=str)
    if out_path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(full_text + "\n", encoding="utf-8")
        if not ctx.obj.get("json") and not (summary or findings_only or worklist_only):
            print(f"Wrote gate JSON: {out_path}")
            if not result["pass"]:
                raise click.ClickException(f"Gate failed: {result['verdict']}")
            return
    if summary and not ctx.obj.get("json"):
        print(_render_graph_summary(result), end="")
    elif findings_only:
        print(
            json.dumps(
                {
                    "target": target_id,
                    "mode": result["mode"],
                    "verdict": result["verdict"],
                    "findings": result["findings"],
                },
                ensure_ascii=False,
                indent=2,
                default=str,
            )
        )
    elif worklist_only:
        print(
            json.dumps(
                {
                    "target": target_id,
                    "mode": result["mode"],
                    "verdict": result["verdict"],
                    "agent_worklist": result["agent_worklist"],
                },
                ensure_ascii=False,
                indent=2,
                default=str,
            )
        )
    else:
        print(full_text)
    if not result["pass"]:
        raise click.ClickException(f"Gate failed: {result['verdict']}")


@cli.command("pack")
@click.argument("target_id")
@click.option(
    "--out",
    "out_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Write pack markdown to this file",
)
@click.option(
    "--format", "output_format", type=click.Choice(["md", "json"]), default="md"
)
@click.pass_context
def pack(ctx, target_id, out_path, output_format):
    """Compile an agent pack for a change, screen family, screen or artifact."""
    root = Path(ctx.obj.get("root", ".")).resolve()
    db = _conn(ctx)
    _require_graph(ctx, db)
    payload = _pack_payload(db, root, target_id)
    db.close()
    if output_format == "json":
        text = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    else:
        text = _render_pack_markdown(payload)
    if out_path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text.rstrip() + "\n", encoding="utf-8")
        if not ctx.obj.get("json"):
            print(f"Wrote graph-ba pack: {out_path}")
            return
    print(text)


@cli.command("graph")
@click.argument("target_id")
@click.option(
    "--mode",
    default=None,
    type=click.Choice(["explore", "dev", "review", "release"]),
    help="Gate strictness for findings; defaults to change.yaml mode or dev",
)
@click.option(
    "--snapshot",
    "snapshot_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Accepted fingerprint snapshot for stale checks",
)
@click.option(
    "--content",
    "content_mode",
    type=click.Choice(["none", "excerpt", "full"]),
    default="excerpt",
    help="How much artifact content to include",
)
@click.option(
    "--content-limit",
    default=1200,
    show_default=True,
    help="Maximum characters per content excerpt",
)
@click.option(
    "--include-mentions",
    is_flag=True,
    help="Alias for --view navigation; include bounded weak navigation context",
)
@click.option(
    "--view",
    type=click.Choice(["contract", "delivery", "navigation", "full"]),
    default="delivery",
    show_default=True,
    help="Project the full knowledge graph for contract, delivery, navigation or full exploration",
)
@click.option(
    "--out",
    "out_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Write graph slice JSON to this file",
)
@click.option(
    "--summary",
    is_flag=True,
    help="Print a concise readiness/worklist summary instead of full JSON",
)
@click.option("--findings-only", is_flag=True, help="Print only graph findings as JSON")
@click.option("--worklist-only", is_flag=True, help="Print only the agent worklist as JSON")
@local_json_option
@click.pass_context
def graph_slice(
    ctx,
    target_id,
    mode,
    snapshot_path,
    content_mode,
    content_limit,
    include_mentions,
    view,
    out_path,
    summary,
    findings_only,
    worklist_only,
):
    """Export scoped nodes, typed edges, content excerpts and findings as JSON."""
    root = Path(ctx.obj.get("root", ".")).resolve()
    db = _conn(ctx)
    _require_graph(ctx, db)
    payload = _graph_slice_payload(
        db,
        root,
        target_id,
        mode,
        snapshot_path,
        content_mode,
        content_limit,
        include_mentions,
        view=view,
    )
    db.close()
    if sum(bool(value) for value in (summary, findings_only, worklist_only)) > 1:
        raise click.ClickException(
            "choose only one of --summary, --findings-only or --worklist-only"
        )
    text = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    if out_path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text.rstrip() + "\n", encoding="utf-8")
        if not ctx.obj.get("json") and not (summary or findings_only or worklist_only):
            print(f"Wrote graph-ba graph slice: {out_path}")
            return
    if summary and not ctx.obj.get("json"):
        print(_render_graph_summary(payload), end="")
    elif findings_only:
        print(
            json.dumps(
                {
                    "target": target_id,
                    "mode": payload["mode"],
                    "verdict": payload["verdict"],
                    "findings": payload["findings"],
                },
                ensure_ascii=False,
                indent=2,
                default=str,
            )
        )
    elif worklist_only:
        print(
            json.dumps(
                {
                    "target": target_id,
                    "mode": payload["mode"],
                    "verdict": payload["verdict"],
                    "agent_worklist": payload["agent_worklist"],
                },
                ensure_ascii=False,
                indent=2,
                default=str,
            )
        )
    else:
        print(text)


@cli.command("evidence-plan")
@click.argument("target_id")
@click.option(
    "--mode",
    default=None,
    type=click.Choice(["explore", "dev", "review", "release"]),
    help="Gate strictness for evidence policy findings; defaults to change.yaml mode or dev",
)
@click.option(
    "--snapshot",
    "snapshot_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Accepted fingerprint snapshot for stale checks",
)
@click.option(
    "--format", "output_format", type=click.Choice(["json", "md"]), default="json"
)
@click.option(
    "--out",
    "out_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Write evidence plan to this file",
)
@click.pass_context
def evidence_plan(ctx, target_id, mode, snapshot_path, output_format, out_path):
    """Explain which evidence kinds each scoped AC requires and why."""
    root = Path(ctx.obj.get("root", ".")).resolve()
    db = _conn(ctx)
    _require_graph(ctx, db)
    payload = _gate_payload(db, root, target_id, mode, snapshot_path)["evidence_plan"]
    db.close()
    if output_format == "md":
        text = _render_evidence_plan_markdown(payload)
    else:
        text = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    if out_path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text.rstrip() + "\n", encoding="utf-8")
        if not ctx.obj.get("json"):
            print(f"Wrote graph-ba evidence plan: {out_path}")
            return
    print(text)


# ── Code references CLI ──────────────────────────────────────────


@cli.command("code-refs")
@click.option(
    "--by-artifact", is_flag=True, help="Group by artifact instead of by file"
)
@click.option(
    "--type", "art_type", default=None, help="Filter to artifact type (e.g. F, BR_REQ)"
)
@click.pass_context
def code_refs(ctx, by_artifact, art_type):
    """Show code-to-artifact traceability links."""
    db = _conn(ctx)
    _require_graph(ctx, db)

    query = (
        "SELECT e.source_id as code_node, e.target_id as artifact_id, "
        "a.type as art_type, a.title, e.relation_type, "
        "e.source_file, e.line_number, e.context, "
        "c.title as code_title, c.source_file as code_file "
        "FROM edges e "
        "LEFT JOIN artifacts a ON e.target_id = a.id "
        "LEFT JOIN artifacts c ON e.source_id = c.id "
        "WHERE e.source_id LIKE 'CODE:%'"
    )
    params: list = []
    if art_type:
        query += " AND a.type = ?"
        params.append(art_type)
    query += " ORDER BY e.source_id, e.line_number"

    rows = db.execute(query, params).fetchall()
    db.close()

    if not rows:
        print(
            "No code references found. Add @trace comments to source files "
            "and configure [code] in graph-ba.toml."
        )
        return

    if _json_out(ctx, {"code_refs": [dict(r) for r in rows]}):
        return

    if by_artifact:
        groups: dict = {}
        for r in rows:
            groups.setdefault(r["artifact_id"], []).append(r)

        print(f"Code references by artifact ({len(groups)} artifacts):\n")
        for aid in sorted(groups):
            refs = groups[aid]
            art_type_str = refs[0]["art_type"] or "?"
            title = refs[0]["title"] or ""
            print(f"  [{art_type_str}] {aid} — {title[:50]}")
            for r in refs:
                code_source = r["code_file"] or r["source_file"]
                code_label = r["code_title"] or code_source
                print(f"    {code_label} — {code_source}:{r['line_number']}")
            print()
    else:
        groups = {}
        for r in rows:
            groups.setdefault(r["code_node"], []).append(r)

        print(f"Code references by source ({len(groups)} sources):\n")
        for code_node in sorted(groups):
            refs = groups[code_node]
            code_source = refs[0]["code_file"] or refs[0]["source_file"]
            code_label = refs[0]["code_title"] or code_source
            suffix = f" ({code_source})" if code_label != code_source else ""
            print(f"  {code_label}{suffix}")
            for r in refs:
                print(
                    f"    L{r['line_number']:>4d}  → [{r['art_type'] or '?'}] "
                    f"{r['artifact_id']} — {(r['title'] or '')[:40]}"
                )
            print()


# ── NetworkX loader (for path/impact commands) ────────────────────


@cli.command()
@click.argument("artifact_id")
@click.pass_context
def validate(ctx, artifact_id):
    """Deterministic quality gate for one artifact (exit 0=PASS, 1=FAIL)."""
    from graph_ba.config import load_config

    db = _conn(ctx)
    _require_graph(ctx, db)
    root = Path(ctx.obj.get("root", ".")).resolve()
    try:
        config = load_config(root)
    except FileNotFoundError:
        config = None
    data = run_validate(db, root, config, artifact_id)
    db.close()

    if not _json_out(ctx, data):
        symbols = {"pass": "✓", "fail": "✗", "warn": "⚠"}
        print(f"Validate: {artifact_id}")
        for c in data["checks"]:
            print(f"  {symbols[c['status']]} {c['name']} — {c['detail']}")
        print(f"\nVERDICT: {data['verdict']}")
    if data["verdict"] == "FAIL":
        ctx.exit(1)


# ── Anomaly detection ─────────────────────────────────────────────


@cli.command()
@click.option("--min-component", default=2, help="Min size of islands to report")
@click.pass_context
def anomalies(ctx, min_component):
    """Detect graph anomalies: islands, cycles, weak nodes, broken chains."""
    db = _conn(ctx)
    _require_graph(ctx, db)
    data = run_anomalies(db, min_component)
    db.close()

    if _json_out(ctx, data):
        return

    issues = [(i["type"], i["message"]) for i in data["issues"]]
    if not issues:
        print("No anomalies found.")
        return

    print(f"Graph anomalies ({data['nodes']} nodes, {data['edges']} edges):")
    print()
    current_cat = None
    for cat, msg in issues:
        if cat != current_cat:
            current_cat = cat
            print(f"── {cat} ──")
        print(f"  {msg}")
    print()
    total = sum(1 for _, msg in issues if not msg.startswith("  "))
    print(f"Total: {total} anomaly types detected")


# ── Global audit ──────────────────────────────────────────────────

# ── Lint command ──────────────────────────────────────────────────

_TODO_DEFAULT = re.compile(r"(?:TODO|TBD|FIXME|\?\?\?)", re.IGNORECASE)
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+)")
_GLOSSARY_ROW_RE = re.compile(r"^\|\s*\*\*(.+?)\*\*\s*\|\s*(.+?)\s*\|")
_CODE_FENCE_RE = re.compile(r"^```")

def _meter_should_fail(payload: dict, *, strict: bool) -> bool:
    c = payload["counts"]
    if (
        c["provider_err"] > 0
        or c["lint_err"] > 0
        or c["failed"] > 0
        or c.get("risks_failed", 0) > 0
        or c.get("flows_err", 0) > 0
        or c.get("lock_drifted", 0) > 0
    ):
        return True
    if strict and (
        c["missing"] > 0
        or c["dangling"] > 0
        or c.get("stale", 0) > 0
        or c.get("risks_unmitigated", 0) > 0
        or c.get("risks_unproved", 0) > 0
        or c.get("evidence_unaddressed", 0) > 0
        or c.get("lock_unsigned", 0) > 0
        or c.get("lock_removed", 0) > 0
    ):
        return True
    return False


@cli.command("check")
@click.option("--refresh", is_flag=True, help="Refresh stale [[providers.refresh]] outputs first")
@click.option("--force-refresh", is_flag=True, help="Always run [[providers.refresh]] commands")
@click.option("--types", "types_csv", default="", help="Comma-separated requirement types")
@click.option("--commit", default=None, help="Filter test_runs to commit SHA (supports HEAD)")
@click.option("--signoff", "signoff_path", type=click.Path(path_type=Path), default=None, help="Also write Markdown sign-off sheet to this path")
@click.option("--verbose", is_flag=True, help="Show all warnings and all missing requirement IDs")
@click.option("--strict", is_flag=True, help="Exit 1 on missing/stale proofs, dangling refs, or unproved FMEA risks")
@local_json_option
@click.pass_context
def cmd_check(ctx, refresh, force_refresh, types_csv, commit, signoff_path, verbose, strict):
    """One-command golden path: refresh providers -> import graph -> meter -> optional signoff."""
    from graph_ba.config import load_config

    root = Path(ctx.obj.get("root", ".")).resolve()
    try:
        config = load_config(root)
    except FileNotFoundError as exc:
        raise click.ClickException(str(exc)) from exc

    refresh_info = _run_refresh_if_requested(root, config, refresh=refresh, force_refresh=force_refresh)
    type_list = [t.strip() for t in types_csv.split(",") if t.strip()] or None
    with closing(_conn(ctx)) as db:
        try:
            do_import(root, db, quiet=True, force=bool(refresh_info and refresh_info.get("refreshed")))
        except ProviderGraphError as exc:
            raise click.ClickException(str(exc)) from exc
        payload = build_signoff_payload(db, root, config, types=type_list, commit=commit)
    if refresh_info is not None:
        payload["refresh"] = refresh_info

    if signoff_path is not None:
        signoff_path.parent.mkdir(parents=True, exist_ok=True)
        signoff_path.write_text(render_signoff_markdown(payload), encoding="utf-8")

    if not _json_out(ctx, payload):
        print(format_meter(payload, verbose=verbose))
        if signoff_path is not None:
            print(f"signoff:   {signoff_path}")
    if _meter_should_fail(payload, strict=strict):
        ctx.exit(1)


@cli.command("meter")
@click.option("--types", "types_csv", default="", help="Comma-separated requirement types (default: all non-tech types)")
@click.option("--commit", default=None, help="Filter test_runs to exact commit SHA (supports HEAD)")
@click.option("--refresh", is_flag=True, help="Refresh stale providers and re-import before computing meter")
@click.option("--verbose", is_flag=True, help="Show all warnings and all missing requirement IDs")
@click.option("--strict", is_flag=True, help="Exit 1 if any lint/provider error, missing/stale proof, or unproved risk exists")
@local_json_option
@click.pass_context
def cmd_meter(ctx, types_csv, commit, refresh, verbose, strict):
    """Compact Freehand-style verification meter across lint, audit, providers, risks, and test proof."""
    from graph_ba.config import load_config

    root = Path(ctx.obj.get("root", ".")).resolve()
    try:
        config = load_config(root)
    except FileNotFoundError:
        config = None
    refresh_info = _run_refresh_if_requested(root, config, refresh=refresh)
    type_list = [t.strip() for t in types_csv.split(",") if t.strip()] or None
    with closing(_conn(ctx)) as db:
        if refresh_info is not None:
            do_import(root, db, quiet=True, force=bool(refresh_info.get("refreshed")))
        else:
            _require_graph(ctx, db)
        payload = build_signoff_payload(db, root, config, types=type_list, commit=commit)
    if not _json_out(ctx, payload):
        print(format_meter(payload, verbose=verbose))
    if _meter_should_fail(payload, strict=strict):
        ctx.exit(1)


@cli.command("signoff")
@click.option("--types", "types_csv", default="", help="Comma-separated requirement types")
@click.option("--commit", default=None, help="Filter test_runs to exact commit SHA (supports HEAD)")
@click.option("--refresh", is_flag=True, help="Refresh stale providers and re-import before rendering sign-off")
@click.option("--output", "output_path", type=click.Path(path_type=Path), default=None, help="Write Markdown report to file")
@local_json_option
@click.pass_context
def cmd_signoff(ctx, types_csv, commit, refresh, output_path):
    """Render a human-readable sign-off sheet with distinguishing examples from PASSED tests."""
    from graph_ba.config import load_config

    root = Path(ctx.obj.get("root", ".")).resolve()
    try:
        config = load_config(root)
    except FileNotFoundError:
        config = None
    refresh_info = _run_refresh_if_requested(root, config, refresh=refresh)
    type_list = [t.strip() for t in types_csv.split(",") if t.strip()] or None
    with closing(_conn(ctx)) as db:
        if refresh_info is not None:
            do_import(root, db, quiet=True, force=bool(refresh_info.get("refreshed")))
        else:
            _require_graph(ctx, db)
        payload = build_signoff_payload(db, root, config, types=type_list, commit=commit)
    if _json_out(ctx, payload):
        return
    md = render_signoff_markdown(payload)
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(md, encoding="utf-8")
        print(f"Sign-off report written: {output_path}")
    else:
        print(md)


@cli.command("evidence")
@click.option("--strict", is_flag=True, help="Exit 1 if any SRC/REF evidence item is unaddressed")
@local_json_option
@click.pass_context
def cmd_evidence(ctx, strict):
    """Verify Layer -1 Discovery & Reference completeness (SRC-*/REF-* -> spec or WAIVE-*)."""
    from graph_ba.config import load_config
    from graph_ba.evidence import build_evidence_report, render_evidence_markdown
    from graph_ba.flows import load_flows

    root = Path(ctx.obj.get("root", ".")).resolve()
    config = load_config(root)
    flow_refs = {f.id: f.all_refs() for f in load_flows(root, config)}
    with closing(_conn(ctx)) as db:
        _require_graph(ctx, db)
        report = build_evidence_report(db, config, flow_refs=flow_refs)
    if not _json_out(ctx, report):
        if report["enabled"]:
            print(render_evidence_markdown(report))
        else:
            print("No [evidence] section configured in graph-ba.toml")
    if strict and report["counts"]["unaddressed"] > 0:
        ctx.exit(1)


@cli.command("flows")
@click.option("--strict", is_flag=True, help="Exit 1 if any choreography has errors or warnings")
@local_json_option
@click.pass_context
def cmd_flows(ctx, strict):
    """Validate FLOW-* choreographies and compute all-transitions + N-switch=1 covering paths."""
    from graph_ba.config import load_config
    from graph_ba.flows import build_flows_report, render_flows_markdown

    root = Path(ctx.obj.get("root", ".")).resolve()
    config = load_config(root)
    with closing(_conn(ctx)) as db:
        _require_graph(ctx, db)
        report = build_flows_report(root, config, db=db)
    if not _json_out(ctx, report):
        if report["enabled"]:
            print(render_flows_markdown(report))
        else:
            print("No [flows] section configured in graph-ba.toml")
    if report["counts"]["errors"] > 0 or (strict and report["counts"]["warnings"] > 0):
        ctx.exit(1)


@cli.command("lock")
@click.option("--signer", default="", help="Human signer name/handle (writes/updates signoff.lock.json)")
@click.option("--note", default="", help="Optional sign-off note")
@click.option("--check", "check_only", is_flag=True, help="Verify current state against signoff.lock.json without writing")
@local_json_option
@click.pass_context
def cmd_lock(ctx, signer, note, check_only):
    """Sign or verify the selective human sign-off lock (signoff.lock.json)."""
    from graph_ba.config import load_config
    from graph_ba.signoff_lock import verify_signoff_lock, write_signoff_lock

    root = Path(ctx.obj.get("root", ".")).resolve()
    config = load_config(root)
    with closing(_conn(ctx)) as db:
        _require_graph(ctx, db)
        if check_only or not signer:
            report = verify_signoff_lock(db, root, config)
            if not _json_out(ctx, report):
                lc = report["counts"]
                print(
                    f"lock ({report['lock_file']}): {lc['ok']} ok, {lc['drifted']} drifted, "
                    f"{lc['unsigned']} unsigned, {lc['removed']} removed"
                )
                for key in report["drifted_ids"]:
                    print(f"  DRIFTED:  {key}")
                for key in report["unsigned_ids"]:
                    print(f"  UNSIGNED: {key}")
                for key in report["removed_ids"]:
                    print(f"  REMOVED:  {key}")
            if (
                not report["exists"]
                or report["counts"]["drifted"] > 0
                or report["counts"]["unsigned"] > 0
                or report["counts"]["removed"] > 0
            ):
                ctx.exit(1)
            return
        doc = write_signoff_lock(db, root, config, signer=signer, note=note)
    if not _json_out(ctx, doc):
        print(f"Signed {doc['count']} critical items by {doc['signed_by']} -> {config.lock.file}")


@cli.command("digest")
@click.option("--output", "output_path", type=click.Path(path_type=Path), default=None, help="Write Human Review Digest Markdown to file")
@click.pass_context
def cmd_digest(ctx, output_path):
    """Render a compact Human Review Digest (Evidence + JDM + Flows + Contracts + Lock status)."""
    from graph_ba.config import load_config
    from graph_ba.signoff_lock import render_review_digest_markdown

    root = Path(ctx.obj.get("root", ".")).resolve()
    config = load_config(root)
    with closing(_conn(ctx)) as db:
        _require_graph(ctx, db)
        md = render_review_digest_markdown(db, root, config)
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(md, encoding="utf-8")
        print(f"Review digest written: {output_path}")
    else:
        print(md)


@cli.command("literate")
@click.option("--output", "output_path", type=click.Path(path_type=Path), default=None, help="Write unified Literate Executable Spec Markdown to file")
@click.pass_context
def cmd_literate(ctx, output_path):
    """Render a unified Literate Executable Specification (WHY + GoRules JDM + FLOW-* + Contracts + Evidence)."""
    from graph_ba.config import load_config
    from graph_ba.signoff_lock import render_literate_spec_markdown

    root = Path(ctx.obj.get("root", ".")).resolve()
    config = load_config(root)
    with closing(_conn(ctx)) as db:
        _require_graph(ctx, db)
        md = render_literate_spec_markdown(db, root, config)
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(md, encoding="utf-8")
        print(f"Literate spec written: {output_path}")
    else:
        print(md)


# Register commands split out of this composition root after `cli` and the
# shared change group have been fully defined.
from . import cli_review as _cli_review  # noqa: E402,F401


if __name__ == "__main__":
    cli()
