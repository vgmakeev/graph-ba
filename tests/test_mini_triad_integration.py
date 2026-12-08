"""Integration tests for the graph-ba <-> mini <-> mini-admin-3 triad."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from graph_ba.cli import cli
from graph_ba.config import load_config
from graph_ba.db import do_import, get_db
from graph_ba.lint import do_lint
from graph_ba.provider_graph import PROVIDER_SCHEMA, ProviderGraphError, load_provider_graph
from graph_ba.signoff import DEFAULT_NON_REQ_TYPES, build_signoff_payload


def test_cross_provider_merge_mini_and_mini_admin_3(tmp_path: Path) -> None:
    (tmp_path / "graph-ba.toml").write_text('[scan]\ndirs = ["docs"]\n', encoding="utf-8")
    cfg = load_config(tmp_path)

    p_mini = tmp_path / "mini-observed.json"
    p_mini.write_text(
        json.dumps(
            {
                "schema": PROVIDER_SCHEMA,
                "provider": "mini-observed",
                "nodes": [
                    {
                        "id": "ui:page:orders.list",
                        "type": "UI",
                        "origin": "implementation",
                        "title": "",
                        "source_file": "pyproject.toml",
                        "line_number": 1,
                    },
                    {
                        "id": "action:orders.release",
                        "type": "ACTION",
                        "origin": "implementation",
                        "title": "orders.release",
                        "source_file": "mini_app/orders.py",
                        "line_number": 42,
                    },
                ],
                "edges": [],
                "test_runs": [],
                "diagnostics": [],
            }
        ),
        encoding="utf-8",
    )

    p_ui = tmp_path / "mini-admin-observed.json"
    p_ui.write_text(
        json.dumps(
            {
                "schema": PROVIDER_SCHEMA,
                "provider": "mini-admin-3",
                "nodes": [
                    {
                        "id": "ui:page:orders.list",
                        "type": "UI",
                        "origin": "implementation",
                        "title": "Orders List",
                        "source_file": "web/src/modules/orders/list.json",
                        "line_number": 1,
                    }
                ],
                "edges": [
                    {
                        "source_id": "ui:page:orders.list",
                        "relation_type": "RENDERS",
                        "target_id": "action:orders.release",
                        "source_file": "web/src/modules/orders/list.json",
                        "line_number": 1,
                    }
                ],
                "test_runs": [],
                "diagnostics": [],
            }
        ),
        encoding="utf-8",
    )

    merged = load_provider_graph([p_mini, p_ui], tmp_path, cfg)
    ui_node = merged.nodes["ui:page:orders.list"]
    assert ui_node["source_file"] == "web/src/modules/orders/list.json"
    assert ui_node["title"] == "Orders List"

    # Real type conflict across providers still fails loudly
    p_bad = tmp_path / "bad.json"
    p_bad.write_text(
        json.dumps(
            {
                "schema": PROVIDER_SCHEMA,
                "provider": "other",
                "nodes": [
                    {
                        "id": "action:orders.release",
                        "type": "RESOURCE",
                        "origin": "implementation",
                        "title": "wrong type",
                        "source_file": "x.py",
                        "line_number": 1,
                    }
                ],
                "edges": [],
                "test_runs": [],
                "diagnostics": [],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ProviderGraphError, match="conflicting definitions of node"):
        load_provider_graph([p_mini, p_bad], tmp_path, cfg)


def test_signoff_resolves_transitive_mini_admin_ui_and_ignores_mini_impl_types(tmp_path: Path) -> None:
    for node_type in ("TRANSITION", "INVARIANT", "POLICY", "DECISION"):
        assert node_type in DEFAULT_NON_REQ_TYPES

    (tmp_path / "docs" / "ears").mkdir(parents=True)
    (tmp_path / "docs" / "ears" / "orders.md").write_text(
        "- **[R-ORD-01]** **ЕСЛИ** макет не подписан, **ТО** система обязана отказать в выпуске.\n",
        encoding="utf-8",
    )
    (tmp_path / "reports").mkdir()
    (tmp_path / "reports" / "mini-observed.json").write_text(
        json.dumps(
            {
                "schema": PROVIDER_SCHEMA,
                "provider": "mini-observed",
                "nodes": [
                    {
                        "id": "action:orders.release",
                        "type": "ACTION",
                        "origin": "implementation",
                        "title": "orders.release",
                        "source_file": "mini_app/orders.py",
                        "line_number": 10,
                    },
                    {
                        "id": "invariant:orders.positive_total",
                        "type": "INVARIANT",
                        "origin": "implementation",
                        "title": "positive_total",
                        "source_file": "mini_app/orders.py",
                        "line_number": 20,
                    },
                    {
                        "id": "ui:page:orders.list",
                        "type": "UI",
                        "origin": "implementation",
                        "title": "Orders",
                        "source_file": "web/src/modules/orders/list.json",
                        "line_number": 1,
                    },
                ],
                "edges": [
                    {
                        "source_id": "action:orders.release",
                        "relation_type": "IMPLEMENTS",
                        "target_id": "R-ORD-01",
                        "source_file": "mini_app/orders.py",
                        "line_number": 10,
                    },
                    {
                        "source_id": "ui:page:orders.list",
                        "relation_type": "RENDERS",
                        "target_id": "action:orders.release",
                        "source_file": "web/src/modules/orders/list.json",
                        "line_number": 1,
                    },
                ],
                "test_runs": [],
                "diagnostics": [],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "graph-ba.toml").write_text(
        """
[scan]
dirs = ["docs/ears"]

[types.R]
origin = "canonical"
ref = '(?<![A-Za-z0-9-])(R-[A-Z0-9]+-\\d{2,4})(?![A-Za-z0-9-])'

[[definitions]]
type = "R"
file = "docs/ears/*.md"
mode = "heading"
pattern = '^-\\s+\\*\\*\\[(R-[A-Z0-9]+-\\d{2,4})\\]\\*\\*\\s+(.+)'

[providers]
graph_files = ["reports/mini-observed.json"]
""".strip()
        + "\n",
        encoding="utf-8",
    )

    cfg = load_config(tmp_path)
    db = get_db(tmp_path / ".graph-ba.db")
    do_import(tmp_path, db, quiet=True)

    report = build_signoff_payload(db, tmp_path, cfg)
    req_ids = [r["id"] for r in report["requirements"]]
    assert req_ids == ["R-ORD-01"]
    impl_ids = {imp["id"] for imp in report["requirements"][0]["implementations"]}
    assert "action:orders.release" in impl_ids
    assert "ui:page:orders.list" in impl_ids


def test_init_mini_preset_produces_valid_config_and_hygiene_lints(tmp_path: Path) -> None:
    runner = CliRunner()
    res = runner.invoke(cli, ["--root", str(tmp_path), "init", "--preset", "mini"])
    assert res.exit_code == 0, res.output
    cfg = load_config(tmp_path)
    for t in ("INV", "INT", "VIEW", "FLOW", "DEV", "OPT", "OQ"):
        assert t in cfg.types
    assert cfg.scan_dirs == ["docs/spec"]
    assert cfg.lint is not None
    assert cfg.lint.ears is None
    assert cfg.lint.ste is None
    assert cfg.lint.spec_hygiene is not None and cfg.lint.spec_hygiene.enabled
    assert "reports/graphba/mini-observed.json" in cfg.provider_graph_files
    assert "reports/graphba/mini-admin-observed.json" in cfg.provider_graph_files

    # Verify canonical docs/spec/ scanning + OPEN_QUESTION + SPEC_TECH_LEAK
    (tmp_path / "docs" / "spec" / "domains").mkdir(parents=True)
    (tmp_path / "docs" / "spec" / "domains" / "orders.md").write_text(
        """# Заказы

- **`INV-ORD-01`** Запрещено отгружать заказ без утверждённого макета.
- **`INV-ORD-02`** При чтении /api/v1/orders нужно фильтровать через ListReport.
- **`OQ-ORD-01`** Нужно ли требовать вторую подпись для повторного тиража?
- [x] **`OQ-ORD-02`** Валюта отгрузки — всегда рубли (Решено).

| Код | Риск | Последствие | Закрыто |
|---|---|---|---|
| **DEV-ORD-01** | Отгрузка без подписи | Брак тиража | INV-ORD-01 |
""",
        encoding="utf-8",
    )
    db = get_db(tmp_path / ".graph-ba.db")
    do_import(tmp_path, db, quiet=True)
    findings = do_lint(db, tmp_path, cfg, quick=True)
    cats = {(f["category"], f["artifact_id"]) for f in findings}
    assert ("OPEN_QUESTION", "OQ-ORD-01") in cats
    assert ("OPEN_QUESTION", "OQ-ORD-02") not in cats
    assert ("SPEC_TECH_LEAK", "INV-ORD-02") in cats
    assert ("SPEC_TECH_LEAK", "INV-ORD-01") not in cats
