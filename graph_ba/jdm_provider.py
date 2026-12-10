"""Built-in GoRules JDM (JSON Decision Model) provider & static analyzer for graph-ba.

Parses standard GoRules / zen-engine JDM `.json` files (`nodes` + `edges` with
`decisionTableNode`), emits `RULE` implementation nodes + `IMPLEMENTS` edges to
referenced requirements/decision-table IDs, and reports real static defects
(unreachable rules, duplicate inputs, missing fallbacks, broken/orphan nodes)
as `provider_diagnostics`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .config import ProjectConfig
from .provider_graph import ProviderGraph
from .scanning import normalize_id


def provider_jdm_files(root: Path, config: ProjectConfig | None) -> list[Path]:
    """Return sorted root-relative GoRules JDM `.json` files matched by `[providers].jdm_files`."""
    if not config or not getattr(config, "provider_jdm_files", None):
        return []
    resolved_root = root.resolve()
    files: list[Path] = []
    seen: set[Path] = set()
    for pattern in config.provider_jdm_files:
        for candidate in sorted(resolved_root.glob(pattern)):
            if not candidate.is_file():
                continue
            resolved = candidate.resolve()
            if not resolved.is_relative_to(resolved_root):
                continue
            if resolved not in seen:
                seen.add(resolved)
                files.append(resolved)
    return files


def _extract_ids(text: str, config: ProjectConfig) -> list[str]:
    if not text:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for tdef in config.types.values():
        for match in tdef.ref_pattern.finditer(text):
            nid = normalize_id(match.group(1), config)
            if nid not in seen:
                seen.add(nid)
                found.append(nid)
    return found


def _is_jdm_document(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    if data.get("contentType") == "application/vnd.gorules.decision":
        return True
    nodes = data.get("nodes")
    return isinstance(nodes, list) and any(
        isinstance(n, dict) and n.get("type") in {"decisionTableNode", "inputNode", "outputNode"}
        for n in nodes
    )


def _reachable_from_inputs(nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> set[str]:
    adj: dict[str, list[str]] = {}
    for edge in edges:
        src = edge.get("sourceId")
        dst = edge.get("targetId")
        if isinstance(src, str) and isinstance(dst, str):
            adj.setdefault(src, []).append(dst)
    starts = [n["id"] for n in nodes if isinstance(n.get("id"), str) and n.get("type") == "inputNode"]
    if not starts:
        return {n["id"] for n in nodes if isinstance(n.get("id"), str)}
    visited: set[str] = set()
    stack = list(starts)
    while stack:
        cur = stack.pop()
        if cur in visited:
            continue
        visited.add(cur)
        stack.extend(adj.get(cur, []))
    return visited


def _analyze_decision_table(
    *,
    graph: ProviderGraph,
    node_id: str,
    table_name: str,
    content: dict[str, Any],
) -> tuple[int, list[str], list[str]]:
    inputs = content.get("inputs") or []
    outputs = content.get("outputs") or []
    rules = content.get("rules") or []
    hit_policy = str(content.get("hitPolicy") or "first").lower()

    input_ids = [inp["id"] for inp in inputs if isinstance(inp, dict) and isinstance(inp.get("id"), str)]
    input_names = [
        str(inp.get("field") or inp.get("name") or inp.get("id") or "")
        for inp in inputs
        if isinstance(inp, dict)
    ]
    output_names = [
        str(out.get("field") or out.get("name") or out.get("id") or "")
        for out in outputs
        if isinstance(out, dict)
    ]

    if not rules:
        graph.diagnostics.append(
            {
                "provider": "gorules-jdm",
                "gate": "jdm",
                "rule": "empty-table",
                "node_id": node_id,
                "severity": "WARN",
                "message": f"Decision table '{table_name}' has 0 rules",
            }
        )
        return 0, input_names, output_names

    seen_signatures: dict[tuple[str, ...], int] = {}
    first_catch_all_idx: int | None = None

    for idx, rule in enumerate(rules, 1):
        if not isinstance(rule, dict):
            continue
        sig = tuple(str(rule.get(iid, "") or "").strip() for iid in input_ids)
        is_catch_all = bool(input_ids) and all(cell == "" for cell in sig)

        if hit_policy == "first" and first_catch_all_idx is not None:
            graph.diagnostics.append(
                {
                    "provider": "gorules-jdm",
                    "gate": "jdm",
                    "rule": "unreachable-rule",
                    "node_id": node_id,
                    "severity": "ERR",
                    "message": (
                        f"Rule #{idx} in '{table_name}' is unreachable after catch-all "
                        f"rule #{first_catch_all_idx} (hitPolicy=first)"
                    ),
                }
            )
        elif sig in seen_signatures:
            prev_idx = seen_signatures[sig]
            sev = "ERR" if hit_policy == "first" else "WARN"
            graph.diagnostics.append(
                {
                    "provider": "gorules-jdm",
                    "gate": "jdm",
                    "rule": "duplicate-inputs",
                    "node_id": node_id,
                    "severity": sev,
                    "message": (
                        f"Rule #{idx} in '{table_name}' duplicates input conditions of "
                        f"rule #{prev_idx} (hitPolicy={hit_policy})"
                    ),
                }
            )
        else:
            seen_signatures[sig] = idx

        if is_catch_all and first_catch_all_idx is None:
            first_catch_all_idx = idx

    if hit_policy == "first" and input_ids and first_catch_all_idx is None:
        graph.diagnostics.append(
            {
                "provider": "gorules-jdm",
                "gate": "jdm",
                "rule": "missing-fallback",
                "node_id": node_id,
                "severity": "WARN",
                "message": (
                    f"Decision table '{table_name}' (hitPolicy=first) has no catch-all fallback row; "
                    "unmatched inputs will return empty output"
                ),
            }
        )

    return len(rules), input_names, output_names


def load_jdm_provider_graph(
    root: Path,
    config: ProjectConfig | None,
) -> ProviderGraph:
    """Parse GoRules JDM `.json` files into `RULE` nodes, `IMPLEMENTS` edges, and static diagnostics."""
    merged = ProviderGraph()
    if not config:
        return merged
    files = provider_jdm_files(root, config)
    if not files:
        return merged

    resolved_root = root.resolve()
    for path in files:
        try:
            rel_path = str(path.relative_to(resolved_root))
        except ValueError:
            rel_path = str(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            merged.diagnostics.append(
                {
                    "provider": "gorules-jdm",
                    "gate": "jdm",
                    "rule": "invalid-json",
                    "node_id": f"JDM:{rel_path}",
                    "severity": "ERR",
                    "message": f"Invalid JDM JSON: {exc}",
                }
            )
            continue

        if not _is_jdm_document(data):
            continue

        nodes = [n for n in (data.get("nodes") or []) if isinstance(n, dict) and isinstance(n.get("id"), str)]
        edges = [e for e in (data.get("edges") or []) if isinstance(e, dict)]
        node_ids = {n["id"] for n in nodes}

        # Validate JDM internal wiring
        for edge in edges:
            src = edge.get("sourceId")
            dst = edge.get("targetId")
            if src not in node_ids or dst not in node_ids:
                merged.diagnostics.append(
                    {
                        "provider": "gorules-jdm",
                        "gate": "jdm",
                        "rule": "dangling-edge",
                        "node_id": f"JDM:{rel_path}",
                        "severity": "ERR",
                        "message": f"JDM edge references missing node ({src!r} -> {dst!r})",
                    }
                )

        reachable = _reachable_from_inputs(nodes, edges)
        file_meta_text = " ".join(
            str(v)
            for v in (
                data.get("name", ""),
                data.get("description", ""),
                json.dumps(data.get("metadata", ""), ensure_ascii=False),
            )
            if v
        )
        file_refs = _extract_ids(file_meta_text, config)

        for node in nodes:
            if node.get("type") != "decisionTableNode":
                continue
            raw_nid = node["id"]
            table_name = str(node.get("name") or raw_nid)
            graph_node_id = f"JDM:{rel_path}::{raw_nid}"
            content = node.get("content") if isinstance(node.get("content"), dict) else {}

            if raw_nid not in reachable:
                merged.diagnostics.append(
                    {
                        "provider": "gorules-jdm",
                        "gate": "jdm",
                        "rule": "orphan-node",
                        "node_id": graph_node_id,
                        "severity": "WARN",
                        "message": f"Decision table '{table_name}' is not reachable from any inputNode",
                    }
                )

            rule_count, in_names, out_names = _analyze_decision_table(
                graph=merged,
                node_id=graph_node_id,
                table_name=table_name,
                content=content,
            )
            hit_policy = str(content.get("hitPolicy") or "first")
            summary = (
                f"{table_name} ({rule_count} rules, hitPolicy={hit_policy}: "
                f"{', '.join(in_names) or '?'} -> {', '.join(out_names) or '?'})"
            )
            merged.nodes[graph_node_id] = {
                "id": graph_node_id,
                "type": "RULE",
                "origin": "implementation",
                "title": summary,
                "source_file": rel_path,
                "line_number": 1,
                "defined": True,
                "provider": "gorules-jdm",
            }

            # Collect artifact IDs mentioned on the node, its rules, or document metadata
            rule_descs = " ".join(
                str(r.get("_description") or r.get("description") or "")
                for r in (content.get("rules") or [])
                if isinstance(r, dict)
            )
            node_text = f"{table_name} {node.get('description', '')} {rule_descs}"
            target_ids = list(dict.fromkeys(_extract_ids(node_text, config) + file_refs))
            for tid in target_ids:
                merged.edges.append(
                    (
                        graph_node_id,
                        tid,
                        {
                            "relation_type": "IMPLEMENTS",
                            "source_file": rel_path,
                            "line_number": 1,
                            "context": f"provider:gorules-jdm:{table_name}",
                        },
                    )
                )

    return merged


def _strip_jdm_layout(data: dict[str, Any]) -> dict[str, Any]:
    """Return a layout-independent canonical projection of a JDM document for stable hashing.

    Visual node coordinates (`position`) are stripped so rearranging boxes in GoRules Editor
    never causes false sign-off drift, while any change to `metadata` (including `why` / `traces`),
    conditions, outputs, `_description`, wiring, or `testCases` changes the SHA-256 hash.
    """
    clean_nodes = []
    for node in data.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        copy = {k: v for k, v in node.items() if k != "position"}
        clean_nodes.append(copy)
    return {
        "contentType": data.get("contentType", ""),
        "metadata": data.get("metadata") or {},
        "nodes": clean_nodes,
        "edges": data.get("edges") or [],
        "testCases": data.get("testCases") or [],
    }


def load_jdm_documents(root: Path, config: ProjectConfig | None) -> list[dict[str, Any]]:
    """Load configured GoRules JDM files with metadata, decision tables, and embedded testCases."""
    if not config:
        return []
    resolved_root = root.resolve()
    docs: list[dict[str, Any]] = []
    for path in provider_jdm_files(root, config):
        try:
            rel_path = str(path.relative_to(resolved_root))
        except ValueError:
            rel_path = str(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not _is_jdm_document(data):
            continue
        meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
        doc_id = str(meta.get("id") or path.stem.replace(".jdm", "")).strip()
        title = str(meta.get("title") or data.get("name") or doc_id).strip()
        tables = []
        for node in data.get("nodes") or []:
            if isinstance(node, dict) and node.get("type") == "decisionTableNode":
                content = node.get("content") if isinstance(node.get("content"), dict) else {}
                tables.append(
                    {
                        "id": str(node.get("id") or ""),
                        "name": str(node.get("name") or node.get("id") or ""),
                        "hit_policy": str(content.get("hitPolicy") or "first"),
                        "inputs": content.get("inputs") or [],
                        "outputs": content.get("outputs") or [],
                        "rules": content.get("rules") or [],
                    }
                )
        docs.append(
            {
                "id": doc_id,
                "title": title,
                "rel_path": rel_path,
                "domain": str(meta.get("domain") or ""),
                "owner": str(meta.get("owner") or ""),
                "effective_date": str(meta.get("effective_date") or ""),
                "why": str(meta.get("why") or data.get("description") or "").strip(),
                "traces": [str(t) for t in (meta.get("traces") or []) if t],
                "tables": tables,
                "test_cases": [tc for tc in (data.get("testCases") or []) if isinstance(tc, dict)],
                "canonical": _strip_jdm_layout(data),
            }
        )
    return docs


def _fmt_jdm_cell(val: Any) -> str:
    raw = str(val or "").strip()
    if not raw or raw == '""':
        return "—"
    if len(raw) >= 2 and raw.startswith('"') and raw.endswith('"'):
        raw = raw[1:-1]
    return raw.replace("|", "\\|").replace("\n", " ")


def render_jdm_literate_markdown(root: Path, config: ProjectConfig | None) -> str:
    """Render GoRules JDM files as human-readable literate decision specs (WHY + Tables + Examples)."""
    docs = load_jdm_documents(root, config)
    if not docs:
        return ""

    lines = [
        "## Executable Decision Tables (GoRules JDM = Spec + Code + Tests)",
        "",
        f"**JDM decision models:** {len(docs)} · "
        f"**Rules:** {sum(len(t['rules']) for d in docs for t in d['tables'])} · "
        f"**Embedded examples (`testCases`):** {sum(len(d['test_cases']) for d in docs)}",
        "",
    ]

    for doc in docs:
        lines.append(f"### {doc['title']} (`{doc['id']}`)")
        lines.append("")
        meta_bits = [f"**Source:** `{doc['rel_path']}`"]
        if doc["owner"]:
            meta_bits.append(f"**Owner:** {doc['owner']}")
        if doc["effective_date"]:
            meta_bits.append(f"**Effective:** {doc['effective_date']}")
        lines.append("- " + " · ".join(meta_bits))
        if doc["traces"]:
            lines.append("- **Traces:** " + ", ".join(f"`{t}`" for t in doc["traces"]))
        lines.append("")

        if doc["why"]:
            lines.append(f"> **Почему / Здравый смысл:** {doc['why']}")
            lines.append("")

        for table in doc["tables"]:
            inputs = [i for i in table["inputs"] if isinstance(i, dict)]
            outputs = [o for o in table["outputs"] if isinstance(o, dict)]
            rules = [r for r in table["rules"] if isinstance(r, dict)]
            lines.append(
                f"#### {table['name']} (`hitPolicy={table['hit_policy']}`, {len(rules)} rules)"
            )
            lines.append("")
            lines.append("| Rule ID | Условия (WHEN / IF) | Решение / Эффект (THEN) | Физический смысл / Rationale |")
            lines.append("|---|---|---|---|")
            for idx, rule in enumerate(rules, 1):
                rid = str(rule.get("_id") or f"row_{idx}")
                cond_bits = []
                for inp in inputs:
                    iid = inp.get("id")
                    val = _fmt_jdm_cell(rule.get(iid))
                    if val != "—":
                        label = str(inp.get("name") or inp.get("field") or iid)
                        cond_bits.append(f"{label} = `{val}`")
                cond_str = "; ".join(cond_bits) or "*(always)*"

                out_bits = []
                for out in outputs:
                    oid = out.get("id")
                    val = _fmt_jdm_cell(rule.get(oid))
                    if val in ("—", "0"):
                        continue
                    label = str(out.get("name") or out.get("field") or oid)
                    out_bits.append(f"**{label}**: {val}")
                out_str = "; ".join(out_bits) or "—"

                rationale = _fmt_jdm_cell(rule.get("_description") or rule.get("description") or "")
                lines.append(f"| `{rid}` | {cond_str} | {out_str} | {rationale} |")
            lines.append("")

        if doc["test_cases"]:
            lines.append("#### Исполняемые примеры (`testCases`)")
            lines.append("")
            lines.append("| Example | Сценарий | Ожидаемые правила | Ожидаемый исход |")
            lines.append("|---|---|---|---|")
            for tc in doc["test_cases"]:
                tc_id = str(tc.get("id") or "—")
                tc_name = _fmt_jdm_cell(tc.get("name") or "")
                exp_rules = ", ".join(f"`{r}`" for r in (tc.get("expectedRuleIds") or ())) or "—"
                outcome_bits = []
                if tc.get("expectedBlockerCodes"):
                    outcome_bits.append(
                        "blockers: " + ", ".join(f"`{c}`" for c in tc["expectedBlockerCodes"])
                    )
                if tc.get("expectedWarningCodes"):
                    outcome_bits.append(
                        "warnings: " + ", ".join(f"`{c}`" for c in tc["expectedWarningCodes"])
                    )
                if "expectedPrintDelta" in tc or "expectedLacquerDelta" in tc:
                    pd = tc.get("expectedPrintDelta", 0)
                    ld = tc.get("expectedLacquerDelta", 0)
                    outcome_bits.append(f"Δпечать={pd:+d}, Δлак={ld:+d}")
                outcome_str = "; ".join(outcome_bits) or "allowed"
                lines.append(f"| `{tc_id}` | {tc_name} | {exp_rules} | {outcome_str} |")
            lines.append("")

    return "\n".join(lines)
