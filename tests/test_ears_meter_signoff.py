"""Tests for EARS lint, provider diagnostics + TEST.example, `graph-ba meter`, and `graph-ba signoff`."""

from __future__ import annotations

import json
from pathlib import Path

from click.testing import CliRunner

from graph_ba.cli import cli


def _setup_ears_project(tmp_path: Path, *, bad_ears: bool = False, with_diag: bool = False) -> Path:
    (tmp_path / "docs").mkdir()
    (tmp_path / "reports").mkdir()
    (tmp_path / "tests").mkdir()

    (tmp_path / "graph-ba.toml").write_text(
        """
[scan]
dirs = ["docs"]

[types.R]
label = "EARS Rules"
origin = "canonical"
ref = '(?<![A-Za-z])(R-[A-Z0-9-]+)(?![A-Za-z0-9-])'
classify = 'R-[A-Z0-9-]+'

[[definitions]]
type = "R"
file = "docs/*.md"
mode = "heading"
pattern = '^-\\s+\\*\\*\\[(R-[A-Z0-9-]+)\\]\\*\\*\\s+(.+)'

[providers]
graph_files = ["reports/provider.json"]

[lint.ears]
types = ["R"]
""",
        encoding="utf-8",
    )

    bad_line = (
        "- **[R-02]** Система должна работать быстро и удобно.\n"
        if bad_ears
        else "- **[R-02]** **ВСЕГДА** система обязана запрещать правку факта смены.\n"
    )
    (tmp_path / "docs" / "rules.md").write_text(
        "# Rules\n\n"
        "- **[R-01]** **ЕСЛИ** задана термообработка на Yuan, **ТО** система обязана отказать в старте.\n"
        + bad_line,
        encoding="utf-8",
    )

    provider_doc: dict = {
        "schema": "graph-ba.provider.v1",
        "provider": "mini-observed",
        "nodes": [
            {
                "id": "action:job_order.begin",
                "type": "ACTION",
                "origin": "implementation",
                "title": "isa95.job_order.begin",
                "source_file": "docs/rules.md",
                "line_number": 1,
            },
            {
                "id": "test:test_inline_lacquer",
                "type": "TEST",
                "origin": "evidence",
                "test_level": "headless",
                "title": "test_inline_lacquer",
                "example": "Yuan + термообработка -> ОТКАЗ; Sprint + термообработка -> РАЗРЕШЕНО.",
                "source_file": "tests/test_rules.py",
                "line_number": 10,
            },
        ],
        "edges": [
            {
                "source_id": "action:job_order.begin",
                "relation_type": "IMPLEMENTS",
                "target_id": "R-01",
            },
            {
                "source_id": "test:test_inline_lacquer",
                "relation_type": "VERIFIES",
                "target_id": "R-01",
            },
        ],
        "test_runs": [
            {
                "test_id": "test:test_inline_lacquer",
                "run_id": "ci/1",
                "commit": "abcdef123456",
                "status": "passed",
                "finished_at": "2026-12-07T20:00:00+00:00",
                "evidence": "reports/junit.xml",
            }
        ],
        "diagnostics": (
            [
                {
                    "gate": "rjsf-parity",
                    "rule": "orphan_field",
                    "node_id": "action:job_order.begin",
                    "severity": "ERR",
                    "message": "commands.json labels unknown field 'foo'",
                }
            ]
            if with_diag
            else []
        ),
    }
    (tmp_path / "tests" / "test_rules.py").write_text("# placeholder\n", encoding="utf-8")
    (tmp_path / "reports" / "provider.json").write_text(
        json.dumps(provider_doc, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return tmp_path


def test_ears_lint_meter_and_signoff_happy_path(tmp_path: Path) -> None:
    proj = _setup_ears_project(tmp_path)
    runner = CliRunner()

    res_imp = runner.invoke(cli, ["--root", str(proj), "import", "--force"])
    assert res_imp.exit_code == 0, res_imp.output

    # Non-strict meter passes when 0 lint/provider errors, reports 1/2 proved + missing R-02
    res_meter = runner.invoke(cli, ["--root", str(proj), "meter", "--commit", "abcdef123456"])
    assert res_meter.exit_code == 0, res_meter.output
    assert "proof:     1/2 passed (50.0%) [commit abcdef12]" in res_meter.output
    assert "missing: R-02" in res_meter.output

    # Strict meter fails when proof is incomplete
    res_strict = runner.invoke(cli, ["--root", str(proj), "meter", "--strict"])
    assert res_strict.exit_code == 1

    # Sign-off report includes the distinguishing example from TEST.example
    out_md = proj / "reports" / "signoff.md"
    res_signoff = runner.invoke(cli, ["--root", str(proj), "signoff", "--output", str(out_md)])
    assert res_signoff.exit_code == 0, res_signoff.output
    text = out_md.read_text(encoding="utf-8")
    assert "✅ Verified" in text
    assert "Yuan + термообработка -> ОТКАЗ; Sprint + термообработка -> РАЗРЕШЕНО." in text
    assert "### `R-02` — ⬜ Missing proof" in text


def test_ears_lint_catches_missing_keyword_obligation_and_weasel_words(tmp_path: Path) -> None:
    proj = _setup_ears_project(tmp_path, bad_ears=True)
    runner = CliRunner()
    assert runner.invoke(cli, ["--root", str(proj), "import", "--force"]).exit_code == 0

    res = runner.invoke(cli, ["--root", str(proj), "meter", "--json"])
    assert res.exit_code == 1
    data = json.loads(res.output)
    cats = {f["category"] for f in data["lint_findings"]}
    assert "EARS_SYNTAX" in cats
    assert "EARS_OBLIGATION" in cats
    assert "EARS_WEASEL" in cats


def test_provider_diagnostics_fail_meter_and_appear_in_signoff(tmp_path: Path) -> None:
    proj = _setup_ears_project(tmp_path, with_diag=True)
    runner = CliRunner()
    assert runner.invoke(cli, ["--root", str(proj), "import", "--force"]).exit_code == 0

    res = runner.invoke(cli, ["--root", str(proj), "meter"])
    assert res.exit_code == 1
    assert "providers: 1 err, 0 warn" in res.output
    assert "rjsf-parity:orphan_field" in res.output

    res_signoff = runner.invoke(cli, ["--root", str(proj), "signoff"])
    assert res_signoff.exit_code == 0
    assert "## Provider Diagnostics" in res_signoff.output
    assert "orphan_field" in res_signoff.output


def test_multiline_ears_body_and_ru_to_word_boundary(tmp_path: Path) -> None:
    """Multi-line EARS section body passes; `ЕСЛИ ... только ...` without standalone `ТО` fails."""
    (tmp_path / "docs").mkdir()
    (tmp_path / "graph-ba.toml").write_text(
        """
[scan]
dirs = ["docs"]

[types.R]
label = "EARS"
origin = "canonical"
ref = '(?<![A-Za-z])(R-\\d{2})(?!\\d)'
classify = 'R-\\d{2}'

[[definitions]]
type = "R"
file = "docs/*.md"
mode = "heading"
pattern = '^###\\s+(R-\\d{2})\\s*[—–\\-:]?\\s*(.*)'

[lint.ears]
types = ["R"]
""",
        encoding="utf-8",
    )
    (tmp_path / "docs" / "spec.md").write_text(
        "# Spec\n\n"
        "### R-01 Запрет запуска без наладки\n"
        "ЕСЛИ переналадка не подтверждена,\n"
        "ТО система обязана отклонить команду старта.\n\n"
        "### R-02 Сломанное условие\n"
        "ЕСЛИ заказ отменён, только система обязана его скрыть.\n",
        encoding="utf-8",
    )
    runner = CliRunner()
    assert runner.invoke(cli, ["--root", str(tmp_path), "import", "--force"]).exit_code == 0
    res = runner.invoke(cli, ["--root", str(tmp_path), "meter", "--json"])
    assert res.exit_code == 1
    data = json.loads(res.output)
    # R-01 passed via multi-line body; R-02 failed because `только` is not standalone `ТО`
    ears_errs = [f for f in data["lint_findings"] if f["category"].startswith("EARS_")]
    assert len(ears_errs) == 1
    assert ears_errs[0]["artifact_id"] == "R-02"
    assert "ЕСЛИ without matching ТО" in ears_errs[0]["message"]


def test_native_junit_provider_fmea_risks_and_check_command(tmp_path: Path) -> None:
    """Zero-custom-code JUnit XML + Python test examples + FMEA risk chain + `graph-ba check`."""
    runner = CliRunner()

    # 1. `graph-ba init --preset ears-fmea` creates a working config
    res_init = runner.invoke(cli, ["--root", str(tmp_path), "init", "--preset", "ears-fmea"])
    assert res_init.exit_code == 0, res_init.output
    assert (tmp_path / "graph-ba.toml").is_file()

    (tmp_path / "docs").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "reports" / "junit").mkdir(parents=True)

    (tmp_path / "docs" / "shift.md").write_text(
        "# Shift Spec\n\n"
        "### FM-P3-01 Брак смешан с годной продукцией\n"
        "Mitigated by R-P3-01.\n\n"
        "### FM-P3-02 Непокрытый риск без требования\n"
        "Пока не закрыт.\n\n"
        "### R-P3-01 Изоляция брака\n"
        "КОГДА оператор фиксирует брак, система обязана создать партию со статусом Restricted.\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_shift.py").write_text(
        '''import pytest

@pytest.mark.req("R-P3-01")
def test_scrap_isolated():
    """Проверка изоляции брака.

    Пример: 100 годных + 5 брака -> 5 шт попадают в отдельную партию Restricted.
    """
    assert True
''',
        encoding="utf-8",
    )
    (tmp_path / "reports" / "junit" / "pytest.xml").write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<testsuites>
  <testsuite name="pytest" tests="2" timestamp="2026-12-07T23:55:00Z">
    <testcase classname="tests.test_shift" name="test_scrap_isolated" time="0.01"/>
    <testcase classname="tests.test_prop" name="test_via_property" time="0.01">
      <properties>
        <property name="req" value="R-P3-01"/>
        <property name="example" value="JUnit property example: 3 defects -> Restricted lot"/>
      </properties>
    </testcase>
  </testsuite>
</testsuites>
""",
        encoding="utf-8",
    )

    signoff_out = tmp_path / "reports" / "signoff.md"
    res_check = runner.invoke(
        cli,
        ["--root", str(tmp_path), "check", "--signoff", str(signoff_out)],
    )
    assert res_check.exit_code == 0, res_check.output
    assert "proof:     1/1 passed (100.0%)" in res_check.output
    assert "risks:     1/2 mitigated & proved (1 unmitigated)" in res_check.output
    assert "unmitigated risks: FM-P3-02" in res_check.output

    # Strict mode fails because FM-P3-02 is unmitigated!
    res_strict = runner.invoke(cli, ["--root", str(tmp_path), "check", "--strict"])
    assert res_strict.exit_code == 1

    md = signoff_out.read_text(encoding="utf-8")
    assert "## Risks (FMEA) & Mitigations" in md
    assert "| `FM-P3-01` | Брак смешан с годной продукцией | `R-P3-01` | ✅ Mitigated & proved |" in md
    assert "| `FM-P3-02` | Непокрытый риск без требования | *none* | 🔴 Unmitigated |" in md
    assert "100 годных + 5 брака -> 5 шт попадают в отдельную партию Restricted." in md
    assert "JUnit property example: 3 defects -> Restricted lot" in md


def test_check_refresh_runs_provider_and_signoff_shows_implements(tmp_path: Path) -> None:
    """`graph-ba check --refresh` materializes provider outputs and links IMPLEMENTS in signoff."""
    import sys

    (tmp_path / "docs").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "reports").mkdir()

    provider_script = tmp_path / "scripts" / "emit_provider.py"
    provider_script.write_text(
        """import json
from pathlib import Path
out = Path("reports/provider.json")
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(json.dumps({
    "schema": "graph-ba.provider.v1",
    "provider": "obs",
    "nodes": [
        {"id": "action:orders.pay", "type": "ACTION", "origin": "implementation", "source_file": "docs/r.md", "line_number": 1},
        {"id": "test:pay", "type": "TEST", "origin": "evidence", "example": "paid twice -> rejected with 409", "source_file": "docs/r.md", "line_number": 1}
    ],
    "edges": [
        {"source_id": "action:orders.pay", "relation_type": "IMPLEMENTS", "target_id": "R-01"},
        {"source_id": "test:pay", "relation_type": "VERIFIES", "target_id": "R-01"}
    ],
    "test_runs": [
        {"test_id": "test:pay", "run_id": "r1", "commit": "1111111", "status": "passed", "finished_at": "2026-12-07T23:00:00Z"}
    ]
}), encoding="utf-8")
""",
        encoding="utf-8",
    )
    (tmp_path / "docs" / "r.md").write_text(
        "### R-01 Idempotent pay\nALWAYS system shall reject duplicate payment.\n",
        encoding="utf-8",
    )
    (tmp_path / "graph-ba.toml").write_text(
        f"""
[scan]
dirs = ["docs"]

[types.R]
label = "Req"
origin = "canonical"
ref = '(?<![A-Za-z])(R-\\d{{2}})(?!\\d)'
classify = 'R-\\d{{2}}'

[[definitions]]
type = "R"
file = "docs/*.md"
mode = "heading"
pattern = '^###\\s+(R-\\d{{2}})\\s+(.*)'

[providers]
graph_files = ["reports/provider.json"]

[[providers.refresh]]
name = "obs"
command = ["{sys.executable}", "scripts/emit_provider.py"]
inputs = ["docs"]
outputs = ["reports/provider.json"]

[lint.ears]
types = ["R"]
""",
        encoding="utf-8",
    )
    runner = CliRunner()
    signoff_md = tmp_path / "reports" / "signoff.md"
    res = runner.invoke(
        cli,
        ["--root", str(tmp_path), "check", "--refresh", "--strict", "--signoff", str(signoff_md)],
    )
    assert res.exit_code == 0, res.output
    assert "proof:     1/1 passed (100.0%)" in res.output
    md = signoff_md.read_text(encoding="utf-8")
    assert "*Implements:* `action:orders.pay`" in md
    assert "paid twice -> rejected with 409" in md


def test_stale_commit_detection_and_head_resolution(tmp_path: Path) -> None:
    """Runs from an older commit than git HEAD are flagged stale; `--commit HEAD` filters them out."""
    import subprocess

    proj = _setup_ears_project(tmp_path)
    subprocess.run(["git", "init", "-q"], cwd=proj, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=proj, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=proj, check=True)
    subprocess.run(["git", "add", "."], cwd=proj, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=proj, check=True)

    runner = CliRunner()
    assert runner.invoke(cli, ["--root", str(proj), "import", "--force"]).exit_code == 0

    # Provider run has commit "abcdef123456" which != real git HEAD -> flagged as stale
    res_meter = runner.invoke(cli, ["--root", str(proj), "meter"])
    assert res_meter.exit_code == 0, res_meter.output
    assert "1 stale" in res_meter.output
    assert "stale:   R-01" in res_meter.output

    # Signoff marks the stale commit explicitly
    res_signoff = runner.invoke(cli, ["--root", str(proj), "signoff"])
    assert "stale: abcdef1" in res_signoff.output

    # `--commit HEAD` resolves to real git HEAD, so the old run no longer counts as current proof
    res_head = runner.invoke(cli, ["--root", str(proj), "meter", "--commit", "HEAD"])
    assert "proof:     0/2 passed (0.0%)" in res_head.output


