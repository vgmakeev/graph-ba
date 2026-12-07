"""Tests for built-in GoRules JDM provider & static decision-table analyzer."""

from __future__ import annotations

import json
from pathlib import Path

from click.testing import CliRunner

from graph_ba.cli import cli


def _setup_jdm_project(tmp_path: Path, jdm_doc: dict) -> Path:
    runner = CliRunner()
    assert runner.invoke(cli, ["--root", str(tmp_path), "init", "--preset", "ears-fmea"]).exit_code == 0
    (tmp_path / "docs").mkdir()
    (tmp_path / "rules").mkdir()
    (tmp_path / "docs" / "spec.md").write_text(
        "# Spec\n\n"
        "### DT-01 Changeover matrix\n"
        "Setup matrix implemented in GoRules.\n\n"
        "### R-01 Reject incompatible heat treatment\n"
        "IF heat treatment is required on Yuan, THEN system shall reject start.\n",
        encoding="utf-8",
    )
    (tmp_path / "rules" / "changeover.json").write_text(
        json.dumps(jdm_doc, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return tmp_path


def test_gorules_jdm_happy_path_links_implements_and_zero_errors(tmp_path: Path) -> None:
    jdm = {
        "contentType": "application/vnd.gorules.decision",
        "nodes": [
            {"id": "in1", "type": "inputNode", "name": "request"},
            {
                "id": "dt_setup",
                "type": "decisionTableNode",
                "name": "DT-01 Setup Changeover",
                "content": {
                    "hitPolicy": "first",
                    "inputs": [
                        {"id": "i_press", "field": "press", "name": "Press"},
                        {"id": "i_heat", "field": "heat", "name": "Heat"},
                    ],
                    "outputs": [
                        {"id": "o_allowed", "field": "allowed", "name": "Allowed"},
                    ],
                    "rules": [
                        {
                            "_id": "r1",
                            "_description": "R-01 block heat on Yuan",
                            "i_press": '"yuan"',
                            "i_heat": "true",
                            "o_allowed": "false",
                        },
                        {
                            "_id": "r2",
                            "_description": "default fallback",
                            "i_press": "",
                            "i_heat": "",
                            "o_allowed": "true",
                        },
                    ],
                },
            },
            {"id": "out1", "type": "outputNode", "name": "response"},
        ],
        "edges": [
            {"id": "e1", "sourceId": "in1", "targetId": "dt_setup"},
            {"id": "e2", "sourceId": "dt_setup", "targetId": "out1"},
        ],
    }
    proj = _setup_jdm_project(tmp_path, jdm)
    runner = CliRunner()
    signoff_md = proj / "reports" / "signoff.md"
    res = runner.invoke(cli, ["--root", str(proj), "check", "--signoff", str(signoff_md)])
    assert res.exit_code == 0, res.output
    assert "providers: 0 err, 0 warn" in res.output
    assert "1 impl" in res.output

    text = signoff_md.read_text(encoding="utf-8")
    assert "*Implements:* `JDM:rules/changeover.json::dt_setup`" in text


def test_gorules_jdm_catches_unreachable_duplicate_dangling_and_orphan_defects(tmp_path: Path) -> None:
    jdm = {
        "contentType": "application/vnd.gorules.decision",
        "nodes": [
            {"id": "in1", "type": "inputNode", "name": "request"},
            {
                "id": "dt_bad",
                "type": "decisionTableNode",
                "name": "DT-01 Broken Table",
                "content": {
                    "hitPolicy": "first",
                    "inputs": [{"id": "i1", "field": "tier"}],
                    "outputs": [{"id": "o1", "field": "discount"}],
                    "rules": [
                        {"_id": "r1", "i1": '"gold"', "o1": "10"},
                        {"_id": "r2", "i1": '"gold"', "o1": "15"},  # duplicate-inputs ERR
                        {"_id": "r3", "i1": "", "o1": "0"},          # catch-all
                        {"_id": "r4", "i1": '"vip"', "o1": "20"},   # unreachable-rule ERR
                    ],
                },
            },
            {
                "id": "dt_orphan",
                "type": "decisionTableNode",
                "name": "Orphan Table",
                "content": {
                    "hitPolicy": "first",
                    "inputs": [{"id": "i1", "field": "x"}],
                    "outputs": [{"id": "o1", "field": "y"}],
                    "rules": [{"_id": "r1", "i1": '"a"', "o1": "1"}],  # missing-fallback WARN
                },
            },
        ],
        "edges": [
            {"id": "e1", "sourceId": "in1", "targetId": "dt_bad"},
            {"id": "e2", "sourceId": "dt_bad", "targetId": "missing_node"},  # dangling-edge ERR
        ],
    }
    proj = _setup_jdm_project(tmp_path, jdm)
    runner = CliRunner()
    res = runner.invoke(cli, ["--root", str(proj), "check", "--json"])
    assert res.exit_code == 1
    data = json.loads(res.output)
    rules_found = {d["rule"] for d in data["diagnostics"]}
    assert "duplicate-inputs" in rules_found
    assert "unreachable-rule" in rules_found
    assert "dangling-edge" in rules_found
    assert "orphan-node" in rules_found
    assert "missing-fallback" in rules_found
