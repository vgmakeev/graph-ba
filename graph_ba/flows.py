"""Machine-readable cross-workspace process choreographies (FLOW-*).

Parses *.toml / *.json choreography files configured under `[flows]`, validates
state-graph integrity, detects cross-role handovers, and computes deterministic
covering paths (all-transitions + N-switch=1 transition pairs) without any LLM.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import ProjectConfig

if sys.version_info >= (3, 11):
    import tomllib
else:
    try:
        import tomllib
    except ImportError:
        import tomli as tomllib


@dataclass(frozen=True)
class FlowStep:
    id: str
    from_state: str
    to_state: str
    role: str
    action: str
    kind: str = "happy"  # happy | alternate | compensation
    view: str = ""
    guard: str = ""
    dev: str = ""
    external_int: str = ""
    invariants: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "from": self.from_state,
            "to": self.to_state,
            "role": self.role,
            "action": self.action,
            "kind": self.kind,
            "view": self.view,
            "guard": self.guard,
            "dev": self.dev,
            "external_int": self.external_int,
            "invariants": sorted(self.invariants),
            "evidence": sorted(self.evidence),
        }


@dataclass(frozen=True)
class FlowSpec:
    id: str
    title: str
    domain: str
    initial: str
    terminal: tuple[str, ...]
    steps: tuple[FlowStep, ...]
    traces: tuple[str, ...] = ()
    source_file: str = ""

    def all_states(self) -> set[str]:
        states = {self.initial, *self.terminal}
        for s in self.steps:
            states.add(s.from_state)
            states.add(s.to_state)
        return states

    def all_refs(self) -> set[str]:
        refs = set(self.traces)
        for s in self.steps:
            if s.view:
                refs.add(s.view)
            if s.dev:
                refs.add(s.dev)
            if s.external_int:
                refs.add(s.external_int)
            refs.update(s.invariants)
            refs.update(s.evidence)
        return refs

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "domain": self.domain,
            "initial": self.initial,
            "terminal": sorted(self.terminal),
            "traces": sorted(self.traces),
            "steps": [s.to_canonical_dict() for s in self.steps],
        }


def _load_raw_file(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        return json.loads(text)
    return tomllib.loads(text)


def load_flows(root: Path, config: ProjectConfig | None) -> list[FlowSpec]:
    """Load all choreography files matched by `[flows].files`."""
    if not config or not config.flows or not config.flows.files:
        return []

    seen: set[Path] = set()
    flows: list[FlowSpec] = []
    for pattern in config.flows.files:
        for path in sorted(root.glob(pattern)):
            if not path.is_file() or path in seen:
                continue
            seen.add(path)
            raw = _load_raw_file(path)
            rel = str(path.relative_to(root))
            steps_raw = raw.get("steps") or []
            steps = tuple(
                FlowStep(
                    id=str(s["id"]),
                    from_state=str(s["from"]),
                    to_state=str(s["to"]),
                    role=str(s.get("role", "")),
                    action=str(s.get("action", "")),
                    kind=str(s.get("kind", "happy")),
                    view=str(s.get("view", "")),
                    guard=str(s.get("guard", "")),
                    dev=str(s.get("dev", "")),
                    external_int=str(s.get("external_int", "")),
                    invariants=tuple(str(x) for x in (s.get("invariants") or ())),
                    evidence=tuple(str(x) for x in (s.get("evidence") or ())),
                )
                for s in steps_raw
            )
            flows.append(
                FlowSpec(
                    id=str(raw["id"]),
                    title=str(raw.get("title", raw["id"])),
                    domain=str(raw.get("domain", "")),
                    initial=str(raw["initial"]),
                    terminal=tuple(str(x) for x in (raw.get("terminal") or ())),
                    steps=steps,
                    traces=tuple(str(x) for x in (raw.get("traces") or ())),
                    source_file=rel,
                )
            )
    flows.sort(key=lambda f: f.id)
    return flows


def _shortest_prefix(flow: FlowSpec) -> dict[str, list[str]]:
    """BFS shortest step-id path from `flow.initial` to every reachable state."""
    adj: dict[str, list[FlowStep]] = {}
    for step in flow.steps:
        adj.setdefault(step.from_state, []).append(step)

    prefixes: dict[str, list[str]] = {flow.initial: []}
    queue: deque[str] = deque([flow.initial])
    while queue:
        state = queue.popleft()
        for step in adj.get(state, ()):
            if step.to_state not in prefixes:
                prefixes[step.to_state] = [*prefixes[state], step.id]
                queue.append(step.to_state)
    return prefixes


def _shortest_suffix_to_terminal(flow: FlowSpec, start: str) -> list[str]:
    """BFS shortest step-id path from `start` to any terminal state."""
    terminals = set(flow.terminal)
    if start in terminals:
        return []
    adj: dict[str, list[FlowStep]] = {}
    for step in flow.steps:
        adj.setdefault(step.from_state, []).append(step)
    visited = {start}
    queue: deque[tuple[str, list[str]]] = deque([(start, [])])
    while queue:
        state, path = queue.popleft()
        for step in adj.get(state, ()):
            nxt = [*path, step.id]
            if step.to_state in terminals:
                return nxt
            if step.to_state not in visited:
                visited.add(step.to_state)
                queue.append((step.to_state, nxt))
    return []


def analyze_flow(
    flow: FlowSpec,
    *,
    known_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Validate a choreography and compute deterministic all-transition + N-switch=1 paths."""
    diagnostics: list[dict[str, Any]] = []
    step_ids = [s.id for s in flow.steps]
    if len(step_ids) != len(set(step_ids)):
        diagnostics.append(
            {
                "severity": "ERR",
                "rule": "FLOW_DUPLICATE_STEP",
                "flow_id": flow.id,
                "message": f"Duplicate step IDs in {flow.id}",
            }
        )

    outgoing: dict[str, list[FlowStep]] = {}
    for s in flow.steps:
        outgoing.setdefault(s.from_state, []).append(s)

    prefixes = _shortest_prefix(flow)
    reachable_states = set(prefixes.keys())
    terminals = set(flow.terminal)

    # Dead-end non-terminal states
    for state in sorted(reachable_states - terminals):
        if not outgoing.get(state):
            diagnostics.append(
                {
                    "severity": "ERR",
                    "rule": "FLOW_DEAD_END",
                    "flow_id": flow.id,
                    "message": f"Non-terminal state {state!r} has no outgoing transitions",
                }
            )

    # Unreachable terminal states
    for term in sorted(terminals - reachable_states):
        diagnostics.append(
            {
                "severity": "ERR",
                "rule": "FLOW_UNREACHABLE_TERMINAL",
                "flow_id": flow.id,
                "message": f"Terminal state {term!r} is unreachable from {flow.initial!r}",
            }
        )

    # Unreachable steps + compensation checks
    for step in flow.steps:
        if step.from_state not in reachable_states:
            diagnostics.append(
                {
                    "severity": "ERR",
                    "rule": "FLOW_UNREACHABLE_STEP",
                    "flow_id": flow.id,
                    "message": f"Step {step.id!r} starts from unreachable state {step.from_state!r}",
                }
            )
        if step.kind == "compensation" and not step.dev:
            diagnostics.append(
                {
                    "severity": "WARN",
                    "rule": "FLOW_COMPENSATION_NO_DEV",
                    "flow_id": flow.id,
                    "message": f"Compensation step {step.id!r} does not cite a FMEA DEV-* risk",
                }
            )

    # Cross-check references against graph-ba DB when available
    if known_ids is not None:
        for ref in sorted(flow.all_refs()):
            if ref not in known_ids:
                diagnostics.append(
                    {
                        "severity": "ERR",
                        "rule": "FLOW_DANGLING_REF",
                        "flow_id": flow.id,
                        "message": f"Flow {flow.id} references undefined artifact {ref!r}",
                    }
                )

    # Deterministic all-transitions covering paths (initial -> step -> terminal)
    all_transition_paths: list[dict[str, Any]] = []
    covered_steps: set[str] = set()
    for step in flow.steps:
        if step.id in covered_steps or step.from_state not in prefixes:
            continue
        path = [*prefixes[step.from_state], step.id, *_shortest_suffix_to_terminal(flow, step.to_state)]
        covered_steps.update(path)
        all_transition_paths.append(
            {
                "target_step": step.id,
                "kind": step.kind,
                "steps": path,
            }
        )

    # N-switch=1 (all reachable adjacent transition pairs) & cross-role handovers
    transition_pairs: list[dict[str, Any]] = []
    handovers: list[dict[str, Any]] = []
    for a in flow.steps:
        if a.from_state not in prefixes:
            continue
        for b in outgoing.get(a.to_state, ()):
            is_handover = bool(a.role and b.role and a.role != b.role)
            pair = {
                "first": a.id,
                "second": b.id,
                "at_state": a.to_state,
                "from_role": a.role,
                "to_role": b.role,
                "handover": is_handover,
                "path": [*prefixes[a.from_state], a.id, b.id, *_shortest_suffix_to_terminal(flow, b.to_state)],
            }
            transition_pairs.append(pair)
            if is_handover:
                handovers.append(
                    {
                        "at_state": a.to_state,
                        "from_step": a.id,
                        "to_step": b.id,
                        "from_role": a.role,
                        "to_role": b.role,
                    }
                )

    roles = sorted({s.role for s in flow.steps if s.role})
    external_ints = sorted({s.external_int for s in flow.steps if s.external_int})
    devs = sorted({s.dev for s in flow.steps if s.dev})

    return {
        "id": flow.id,
        "title": flow.title,
        "domain": flow.domain,
        "source_file": flow.source_file,
        "initial": flow.initial,
        "terminal": list(flow.terminal),
        "roles": roles,
        "external_integrations": external_ints,
        "compensations_dev": devs,
        "counts": {
            "states": len(flow.all_states()),
            "steps": len(flow.steps),
            "all_transition_paths": len(all_transition_paths),
            "transition_pairs": len(transition_pairs),
            "handovers": len(handovers),
            "errors": sum(1 for d in diagnostics if d["severity"] == "ERR"),
            "warnings": sum(1 for d in diagnostics if d["severity"] == "WARN"),
        },
        "handovers": handovers,
        "all_transition_paths": all_transition_paths,
        "transition_pairs": transition_pairs,
        "diagnostics": diagnostics,
        "mermaid": render_flow_mermaid(flow),
    }


def build_flows_report(
    root: Path,
    config: ProjectConfig | None,
    *,
    db: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Analyze all configured FLOW-* choreographies."""
    flows = load_flows(root, config)
    if not flows:
        return {
            "enabled": False,
            "counts": {
                "flows": 0,
                "steps": 0,
                "transition_pairs": 0,
                "handovers": 0,
                "errors": 0,
                "warnings": 0,
            },
            "flows": [],
            "diagnostics": [],
        }

    known_ids: set[str] | None = None
    if db is not None:
        known_ids = {
            r["id"]
            for r in db.execute("SELECT id FROM artifacts WHERE defined = 1").fetchall()
        }

    analyzed = [analyze_flow(f, known_ids=known_ids) for f in flows]
    all_diags = [d for item in analyzed for d in item["diagnostics"]]

    return {
        "enabled": True,
        "counts": {
            "flows": len(analyzed),
            "steps": sum(item["counts"]["steps"] for item in analyzed),
            "transition_pairs": sum(item["counts"]["transition_pairs"] for item in analyzed),
            "handovers": sum(item["counts"]["handovers"] for item in analyzed),
            "errors": sum(item["counts"]["errors"] for item in analyzed),
            "warnings": sum(item["counts"]["warnings"] for item in analyzed),
        },
        "flows": analyzed,
        "diagnostics": all_diags,
    }


def render_flow_mermaid(flow: FlowSpec) -> str:
    """Render a flow choreography as a clean Mermaid stateDiagram-v2."""
    lines = ["```mermaid", "stateDiagram-v2", f"    [*] --> {flow.initial}"]
    for step in flow.steps:
        tag = f"[{step.role}] " if step.role else ""
        suffix = f" ({step.dev})" if step.dev else (f" [{step.external_int}]" if step.external_int else "")
        label = f"{tag}{step.action or step.id}{suffix}".replace(":", " -")
        lines.append(f"    {step.from_state} --> {step.to_state}: {label}")
    for term in flow.terminal:
        lines.append(f"    {term} --> [*]")
    lines.append("```")
    return "\n".join(lines)


def render_flows_markdown(report: dict[str, Any]) -> str:
    """Render all choreographies, handovers, and N-switch=1 test coverage summary."""
    if not report.get("enabled"):
        return ""
    c = report["counts"]
    lines = [
        "## Cross-Workspace Process Choreographies (`FLOW-*`)",
        "",
        f"**Summary:** **{c['flows']}** flows · **{c['steps']}** steps · "
        f"**{c['handovers']}** role handovers · **{c['transition_pairs']}** N-switch=1 transition pairs · "
        f"**{c['errors']}** err / **{c['warnings']}** warn",
        "",
    ]
    for f in report["flows"]:
        fc = f["counts"]
        lines.extend(
            [
                f"### `{f['id']}` — {f['title']}",
                f"*Source:* `{f['source_file']}` · *Roles:* {', '.join(f'`{r}`' for r in f['roles']) or '—'} · "
                f"*Covering paths:* {fc['all_transition_paths']} (all-transitions), {fc['transition_pairs']} (N-switch=1 pairs), "
                f"{fc['handovers']} handovers",
                "",
                f["mermaid"],
                "",
            ]
        )
        if f["handovers"]:
            lines.extend(
                [
                    "| Handover State | From Role (`step`) | To Role (`step`) |",
                    "|---|---|---|",
                ]
            )
            for h in f["handovers"]:
                lines.append(
                    f"| `{h['at_state']}` | `{h['from_role']}` (`{h['from_step']}`) | `{h['to_role']}` (`{h['to_step']}`) |"
                )
            lines.append("")
    return "\n".join(lines)
