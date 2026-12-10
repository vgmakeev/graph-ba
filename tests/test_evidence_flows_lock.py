"""Tests for Layer -1 Evidence (SRC/REF), FLOW-* choreographies, and selective signoff.lock."""

from __future__ import annotations

import json
from pathlib import Path

from click.testing import CliRunner

from graph_ba.cli import cli


def _make_project(tmp_path: Path) -> Path:
    (tmp_path / "docs" / "spec" / "domains").mkdir(parents=True)
    (tmp_path / "docs" / "spec" / "evidence").mkdir(parents=True)
    (tmp_path / "docs" / "spec" / "flows").mkdir(parents=True)
    (tmp_path / "reports" / "graphba").mkdir(parents=True)

    (tmp_path / "graph-ba.toml").write_text(
        """
[scan]
dirs = ["docs/spec"]

[types.INV]
label = "Invariants"
origin = "canonical"
ref = '(?<![A-Za-z0-9-])(INV-[A-Z]+-\\d{2})(?![A-Za-z0-9-])'
classify = 'INV-[A-Z]+-\\d{2}'

[types.DEV]
label = "Risks"
origin = "canonical"
ref = '(?<![A-Za-z0-9-])(DEV-[A-Z]+-\\d{2})(?![A-Za-z0-9-])'
classify = 'DEV-[A-Z]+-\\d{2}'

[types.SRC]
label = "Client Evidence"
origin = "human"
ref = '(?<![A-Za-z0-9-])(SRC-[A-Z]+-\\d{2})(?![A-Za-z0-9-])'
classify = 'SRC-[A-Z]+-\\d{2}'

[types.WAIVE]
label = "Waivers"
origin = "human"
ref = '(?<![A-Za-z0-9-])(WAIVE-[A-Z]+-\\d{2})(?![A-Za-z0-9-])'
classify = 'WAIVE-[A-Z]+-\\d{2}'

[[definitions]]
type = "INV"
file = "docs/spec/domains/*.md"
mode = "heading"
pattern = '^-\\s+\\*\\*`?(INV-[A-Z]+-\\d{2})`?\\*\\*:?\\s*(.+)'

[[definitions]]
type = "DEV"
file = "docs/spec/domains/*.md"
mode = "table"
pattern = '^\\|\\s*\\*\\*`?(DEV-[A-Z]+-\\d{2})`?\\*\\*\\s*\\|\\s*([^|]+)'

[[definitions]]
type = "SRC"
file = "docs/spec/evidence/*.md"
mode = "table"
pattern = '^\\|\\s*\\*\\*`?(SRC-[A-Z]+-\\d{2})`?\\*\\*\\s*\\|\\s*([^|]+)'

[[definitions]]
type = "WAIVE"
file = "docs/spec/evidence/*.md"
mode = "heading"
pattern = '^-\\s+\\*\\*`?(WAIVE-[A-Z]+-\\d{2})`?\\*\\*:?\\s*(.+)'

[signoff]
requirement_types = ["INV"]
risk_types = ["DEV"]

[evidence]
evidence_types = ["SRC"]
waiver_types = ["WAIVE"]

[flows]
files = ["docs/spec/flows/*.toml"]

[lock]
file = "docs/spec/signoff.lock.json"
artifact_types = ["INV", "WAIVE"]
include_flows = true
contract_digest_files = ["reports/graphba/mini-contract-digest.json"]
""".strip()
        + "\n",
        encoding="utf-8",
    )

    (tmp_path / "docs" / "spec" / "domains" / "shift.md").write_text(
        """# Shift Execution

- **`INV-EX-01`** Recorded production output is immutable; fixes use storno.
- **`INV-EX-02`** Readiness checks must pass before starting a job.

| Code | Risk | Mitigation |
|---|---|---|
| **`DEV-EX-01`** | Start without readiness | `INV-EX-02` |
""",
        encoding="utf-8",
    )

    (tmp_path / "docs" / "spec" / "evidence" / "sources.md").write_text(
        """# Client Evidence

| ID | Fact from interview | Mapped to |
|---|---|---|
| **`SRC-MTG-01`** | Operator cannot edit submitted shift facts | `INV-EX-01` |
| **`SRC-MTG-02`** | Paper shift journal stays outside v1 | `WAIVE-EX-01` |
| **`SRC-MTG-03`** | Forgotten printer label requirement | — |

- **`WAIVE-EX-01`** Paper archive journal deferred to phase 2 (owner: Chief Engineer).
""",
        encoding="utf-8",
    )

    (tmp_path / "docs" / "spec" / "flows" / "shift_flow.toml").write_text(
        """
id = "FLOW-EX-01"
title = "Shift job release, run, storno"
domain = "execution"
initial = "pending"
terminal = ["completed", "aborted"]
traces = ["INV-EX-01", "INV-EX-02"]

[[steps]]
id = "release"
from = "pending"
to = "ready"
role = "shift_master"
action = "isa95.job_order.release"
invariants = ["INV-EX-02"]

[[steps]]
id = "begin"
from = "ready"
to = "running"
role = "operator"
action = "isa95.job_order.begin"
invariants = ["INV-EX-02"]

[[steps]]
id = "complete"
from = "running"
to = "completed"
role = "operator"
action = "isa95.job_order.complete"
invariants = ["INV-EX-01"]

[[steps]]
id = "abort_job"
from = "running"
to = "aborted"
role = "shift_master"
action = "isa95.job_order.abort"
kind = "compensation"
dev = "DEV-EX-01"
""".strip()
        + "\n",
        encoding="utf-8",
    )

    (tmp_path / "reports" / "graphba" / "mini-contract-digest.json").write_text(
        json.dumps(
            {
                "schema": "mini.contract-digest.v1",
                "commands": [
                    {
                        "code": "isa95.job_order.begin",
                        "permission": "b2mml.execution",
                        "writes": ["b2mml_job_order"],
                        "external": [],
                        "trace": ["INV-EX-02"],
                        "input_fields": [
                            {"name": "job_order_id", "type": "int", "required": True, "bounds": "gt=0"}
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return tmp_path


def test_evidence_completeness_detects_covered_waived_and_unaddressed(tmp_path: Path) -> None:
    root = _make_project(tmp_path)
    runner = CliRunner()
    assert runner.invoke(cli, ["--root", str(root), "import"]).exit_code == 0
    res = runner.invoke(cli, ["--root", str(root), "evidence", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["counts"] == {"total": 3, "covered": 1, "waived": 1, "unaddressed": 1}
    assert data["unaddressed_ids"] == ["SRC-MTG-03"]

    strict_res = runner.invoke(cli, ["--root", str(root), "evidence", "--strict"])
    assert strict_res.exit_code == 1


def test_flows_compute_handovers_and_transition_pairs(tmp_path: Path) -> None:
    root = _make_project(tmp_path)
    runner = CliRunner()
    assert runner.invoke(cli, ["--root", str(root), "import"]).exit_code == 0
    res = runner.invoke(cli, ["--root", str(root), "flows", "--strict", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["counts"]["flows"] == 1
    assert data["counts"]["errors"] == 0
    flow = data["flows"][0]
    assert flow["id"] == "FLOW-EX-01"
    # release->begin (shift_master->operator), begin->complete, begin->abort_job (operator->shift_master)
    assert flow["counts"]["transition_pairs"] == 3
    assert flow["counts"]["handovers"] == 2
    assert "stateDiagram-v2" in flow["mermaid"]


def test_signoff_lock_detects_contract_and_spec_drift(tmp_path: Path) -> None:
    root = _make_project(tmp_path)
    runner = CliRunner()

    # Before signing, --check fails
    before = runner.invoke(cli, ["--root", str(root), "lock", "--check"])
    assert before.exit_code == 1

    # Human signs critical artifacts + flow + backend contract digest
    sign = runner.invoke(cli, ["--root", str(root), "lock", "--signer", "vladimir", "--note", "initial"])
    assert sign.exit_code == 0, sign.output

    # Clean check passes
    clean = runner.invoke(cli, ["--root", str(root), "lock", "--check", "--json"])
    assert clean.exit_code == 0, clean.output
    clean_data = json.loads(clean.output)
    assert clean_data["counts"]["drifted"] == 0
    assert clean_data["counts"]["ok"] == 5  # 2 INV + 1 WAIVE + 1 FLOW + 1 CONTRACT

    # Simulate silent agent weakening Pydantic bound gt=0 -> ge=0
    digest_path = root / "reports" / "graphba" / "mini-contract-digest.json"
    digest_path.write_text(
        digest_path.read_text(encoding="utf-8").replace("gt=0", "ge=0"),
        encoding="utf-8",
    )
    drift = runner.invoke(cli, ["--root", str(root), "lock", "--check", "--json"])
    assert drift.exit_code == 1
    drift_data = json.loads(drift.output)
    assert drift_data["drifted_ids"] == ["contract:isa95.job_order.begin"]

    # Digest renders compact Markdown with all sections
    out_md = root / "reports" / "review-digest.md"
    dig = runner.invoke(cli, ["--root", str(root), "digest", "--output", str(out_md)])
    assert dig.exit_code == 0, dig.output
    text = out_md.read_text(encoding="utf-8")
    assert "Human Review Digest" in text
    assert "contract:isa95.job_order.begin" in text
    assert "FLOW-EX-01" in text
    assert "SRC-MTG-03" in text


def test_jdm_signoff_lock_layout_invariance_drift_and_literate_render(tmp_path: Path) -> None:
    root = _make_project(tmp_path)
    (root / "rules").mkdir(parents=True)
    jdm_path = root / "rules" / "readiness_guard.jdm.json"
    jdm_doc = {
        "contentType": "application/vnd.gorules.decision",
        "metadata": {
            "id": "RULE-EX-01",
            "title": "Readiness gate before shift start",
            "owner": "Shift Lead",
            "why": "Starting a line before tool verification wastes an entire tinplate batch.",
            "traces": ["INV-EX-02", "DEV-EX-01", "SRC-MTG-01"],
        },
        "nodes": [
            {"id": "in", "type": "inputNode", "name": "Input", "position": {"x": 10, "y": 20}},
            {
                "id": "dt",
                "type": "decisionTableNode",
                "name": "Readiness table",
                "position": {"x": 200, "y": 20},
                "content": {
                    "hitPolicy": "collect",
                    "inputs": [{"id": "i1", "name": "Ready", "field": "is_ready"}],
                    "outputs": [{"id": "o1", "name": "Action", "field": "decision"}],
                    "rules": [
                        {
                            "_id": "block_unready",
                            "_description": "Block start until checklist passes.",
                            "i1": "false",
                            "o1": '"block"',
                        }
                    ],
                },
            },
            {"id": "out", "type": "outputNode", "name": "Output", "position": {"x": 400, "y": 20}},
        ],
        "edges": [
            {"id": "e1", "sourceId": "in", "targetId": "dt"},
            {"id": "e2", "sourceId": "dt", "targetId": "out"},
        ],
        "testCases": [
            {
                "id": "EX-JDM-01",
                "name": "Unready machine is blocked",
                "input": {"is_ready": False},
                "expectedRuleIds": ["block_unready"],
                "expectedBlockerCodes": ["unready"],
            }
        ],
    }
    jdm_path.write_text(json.dumps(jdm_doc, indent=2), encoding="utf-8")

    # Enable JDM provider in graph-ba.toml
    toml_path = root / "graph-ba.toml"
    toml_path.write_text(
        toml_path.read_text(encoding="utf-8") + '\n[providers]\njdm_files = ["rules/*.jdm.json"]\n',
        encoding="utf-8",
    )

    runner = CliRunner()
    assert runner.invoke(cli, ["--root", str(root), "import", "--force"]).exit_code == 0
    assert runner.invoke(cli, ["--root", str(root), "lock", "--signer", "vladimir"]).exit_code == 0

    clean = runner.invoke(cli, ["--root", str(root), "lock", "--check", "--json"])
    assert clean.exit_code == 0, clean.output
    assert json.loads(clean.output)["counts"]["ok"] == 6  # +1 jdm:RULE-EX-01

    # Moving a box visually (position change only) must NOT break signoff.lock
    jdm_doc["nodes"][1]["position"] = {"x": 999, "y": 500}
    jdm_path.write_text(json.dumps(jdm_doc, indent=2), encoding="utf-8")
    assert runner.invoke(cli, ["--root", str(root), "import"]).exit_code == 0
    still_clean = runner.invoke(cli, ["--root", str(root), "lock", "--check", "--json"])
    assert still_clean.exit_code == 0, still_clean.output

    # Changing human WHY or rule logic MUST trigger drift
    jdm_doc["metadata"]["why"] = "Weakened rationale without approval."
    jdm_path.write_text(json.dumps(jdm_doc, indent=2), encoding="utf-8")
    assert runner.invoke(cli, ["--root", str(root), "import"]).exit_code == 0
    drifted = runner.invoke(cli, ["--root", str(root), "lock", "--check", "--json"])
    assert drifted.exit_code == 1
    assert json.loads(drifted.output)["drifted_ids"] == ["jdm:RULE-EX-01"]

    # Literate spec command renders unified human-readable book
    lit_out = root / "reports" / "literate-spec.md"
    lit = runner.invoke(cli, ["--root", str(root), "literate", "--output", str(lit_out)])
    assert lit.exit_code == 0, lit.output
    lit_text = lit_out.read_text(encoding="utf-8")
    assert "Literate Executable Specification" in lit_text
    assert "RULE-EX-01" in lit_text
    assert "Почему / Здравый смысл" in lit_text
    assert "Block start until checklist passes." in lit_text
    assert "EX-JDM-01" in lit_text
    assert "FLOW-EX-01" in lit_text
    assert "isa95.job_order.begin" in lit_text
