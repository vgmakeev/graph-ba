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
