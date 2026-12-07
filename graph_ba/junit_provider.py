"""Built-in universal JUnit XML + test-example provider for graph-ba.

Lets any repository (Python, TS/JS, Go, Java, Rust, ...) turn standard JUnit XML
reports + test source files into typed `TEST` nodes (with distinguishing examples),
`VERIFIES` edges, and `test_runs` without writing a custom provider script.
"""

from __future__ import annotations

import ast
import re
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import ProjectConfig
from .provider_graph import ProviderGraph
from .scanning import normalize_id

_EXAMPLE_LINE_RE = re.compile(r"^\s*(?:Example|Пример)\s*:\s*(.+)$", re.IGNORECASE)
_JS_TEST_RE = re.compile(r"""^\s*(?:it|test)\(\s*(['"`])(.+?)\1""")
_GO_TEST_RE = re.compile(r"^\s*func\s+(Test\w+)\s*\(")
_ID_PREFIX_RE = re.compile(r"^\[[^\]]+\]\s*[-—–:]?\s*")


@dataclass(frozen=True)
class _TestCaseSpec:
    test_id: str
    qualname: str
    func_name: str
    file_stem: str
    rel_path: str
    line_number: int
    title: str
    example: str
    test_level: str
    req_ids: tuple[str, ...]


def provider_junit_files(root: Path, config: ProjectConfig | None) -> list[Path]:
    """Return sorted root-relative JUnit XML files matched by `[providers].junit_files`."""
    if not config or not getattr(config, "provider_junit_files", None):
        return []
    resolved_root = root.resolve()
    files: list[Path] = []
    seen: set[Path] = set()
    for pattern in config.provider_junit_files:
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


def _infer_test_level(rel_path: str) -> str:
    low = rel_path.lower()
    if any(tok in low for tok in ("e2e", "playwright", "cypress", "browser")):
        return "browser"
    if any(tok in low for tok in ("integration", "contract", "api")):
        return "integration"
    return "headless"


def _extract_req_ids(text: str, config: ProjectConfig, *, marker: str = "") -> list[str]:
    if not text:
        return []
    search_text = text
    if marker:
        marker_pat = re.compile(rf"{re.escape(marker)}\s*:?\s*(.+)", re.IGNORECASE)
        matched_lines = [m.group(1) for m in marker_pat.finditer(text)]
        search_text = "\n".join(matched_lines)
        if not search_text:
            return []
    found: list[str] = []
    seen: set[str] = set()
    for tdef in config.types.values():
        for match in tdef.ref_pattern.finditer(search_text):
            nid = normalize_id(match.group(1), config)
            if nid not in seen:
                seen.add(nid)
                found.append(nid)
    return found


def _extract_example_from_doc(doc: str, fallback: str) -> str:
    if not doc:
        return fallback
    lines = [line.strip() for line in doc.splitlines() if line.strip()]
    for line in lines:
        m = _EXAMPLE_LINE_RE.match(line)
        if m:
            return m.group(1).strip()
    if lines:
        cleaned = _ID_PREFIX_RE.sub("", lines[0]).strip()
        if cleaned:
            return cleaned
    return fallback


def _decorator_req_ids(node: ast.FunctionDef | ast.AsyncFunctionDef, config: ProjectConfig) -> list[str]:
    found: list[str] = []
    for dec in node.decorator_list:
        if not isinstance(dec, ast.Call):
            continue
        func = dec.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if name not in {"req", "requirement", "trace", "verifies"}:
            continue
        for arg in dec.args:
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                found.extend(_extract_req_ids(arg.value, config))
        for kw in dec.keywords:
            if isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                found.extend(_extract_req_ids(kw.value.value, config))
    return found


def _leading_comments(lines: list[str], line_no: int) -> str:
    collected: list[str] = []
    idx = line_no - 2
    while idx >= 0:
        stripped = lines[idx].strip()
        if stripped.startswith(("#", "//")):
            collected.append(stripped.lstrip("#/").strip())
            idx -= 1
            continue
        if stripped.startswith("@"):
            idx -= 1
            continue
        break
    collected.reverse()
    return "\n".join(collected)


def _scan_python_tests(path: Path, rel_path: str, config: ProjectConfig) -> list[_TestCaseSpec]:
    try:
        src = path.read_text(encoding="utf-8", errors="ignore")
        tree = ast.parse(src, filename=str(path))
    except SyntaxError:
        return []
    lines = src.splitlines()
    marker = config.tests.marker if config.tests else ""
    level = _infer_test_level(rel_path)
    specs: list[_TestCaseSpec] = []

    def _visit_fn(fn: ast.FunctionDef | ast.AsyncFunctionDef, cls_name: str = "") -> None:
        if not fn.name.startswith("test_"):
            return
        doc = ast.get_docstring(fn) or ""
        comments = _leading_comments(lines, fn.lineno)
        req_ids: list[str] = []
        seen: set[str] = set()
        for rid in (
            _decorator_req_ids(fn, config)
            + _extract_req_ids(doc, config, marker=marker)
            + _extract_req_ids(comments, config, marker=marker)
        ):
            if rid not in seen:
                seen.add(rid)
                req_ids.append(rid)
        if not req_ids:
            return
        qualname = f"{cls_name}.{fn.name}" if cls_name else fn.name
        example = _extract_example_from_doc(
            f"{doc}\n{comments}".strip(),
            fallback=fn.name.removeprefix("test_").replace("_", " "),
        )
        specs.append(
            _TestCaseSpec(
                test_id=f"TEST:{rel_path}::{qualname}",
                qualname=qualname,
                func_name=fn.name,
                file_stem=path.stem,
                rel_path=rel_path,
                line_number=fn.lineno,
                title=example,
                example=example,
                test_level=level,
                req_ids=tuple(req_ids),
            )
        )

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _visit_fn(node)
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    _visit_fn(item, cls_name=node.name)
    return specs


def _scan_generic_tests(path: Path, rel_path: str, config: ProjectConfig) -> list[_TestCaseSpec]:
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return []
    marker = config.tests.marker if config.tests else ""
    level = _infer_test_level(rel_path)
    specs: list[_TestCaseSpec] = []
    for line_no, line in enumerate(lines, 1):
        m_js = _JS_TEST_RE.match(line)
        m_go = _GO_TEST_RE.match(line) if not m_js else None
        if not m_js and not m_go:
            continue
        name = m_js.group(2) if m_js else m_go.group(1)  # type: ignore[union-attr]
        comments = _leading_comments(lines, line_no)
        req_ids = _extract_req_ids(f"{comments}\n{name}", config, marker=marker)
        if not req_ids:
            continue
        example = _extract_example_from_doc(comments, fallback=_ID_PREFIX_RE.sub("", name).strip() or name)
        specs.append(
            _TestCaseSpec(
                test_id=f"TEST:{rel_path}::{name}",
                qualname=name,
                func_name=name,
                file_stem=path.stem,
                rel_path=rel_path,
                line_number=line_no,
                title=example,
                example=example,
                test_level=level,
                req_ids=tuple(req_ids),
            )
        )
    return specs


def _iter_test_files(root: Path, config: ProjectConfig) -> list[Path]:
    if not config.tests:
        return []
    seen: set[Path] = set()
    files: list[Path] = []
    for d in config.tests.dirs:
        base = root / d
        if not base.exists():
            continue
        for ext in config.tests.extensions:
            for candidate in sorted(base.rglob(f"*.{ext.lstrip('.')}")):
                if candidate.is_file():
                    res = candidate.resolve()
                    if res not in seen:
                        seen.add(res)
                        files.append(res)
    for pattern in config.tests.files:
        for candidate in sorted(root.glob(pattern)):
            if candidate.is_file():
                res = candidate.resolve()
                if res not in seen:
                    seen.add(res)
                    files.append(res)
    return files


def _parse_timestamp(raw: str | None, fallback_path: Path) -> str:
    if raw:
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).isoformat(timespec="microseconds")
        except ValueError:
            pass
    mtime = datetime.fromtimestamp(fallback_path.stat().st_mtime, tz=timezone.utc)
    return mtime.isoformat(timespec="microseconds")


def _parse_junit_cases(junit_files: list[Path], root: Path) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    for path in junit_files:
        try:
            tree = ET.parse(path)
        except (ET.ParseError, OSError):
            continue
        try:
            rel_evidence = str(path.resolve().relative_to(root.resolve()))
        except ValueError:
            rel_evidence = path.name
        xml_root = tree.getroot()
        suites = (
            [xml_root]
            if xml_root.tag == "testsuite"
            else list(xml_root.findall(".//testsuite"))
        )
        for suite in suites:
            ts = _parse_timestamp(suite.attrib.get("timestamp"), path)
            for tc in suite.findall("testcase"):
                name = tc.attrib.get("name", "")
                classname = tc.attrib.get("classname", "")
                if tc.find("failure") is not None:
                    status = "failed"
                elif tc.find("error") is not None:
                    status = "error"
                elif tc.find("skipped") is not None:
                    status = "skipped"
                else:
                    status = "passed"
                props: dict[str, list[str]] = {}
                for prop in tc.findall("./properties/property"):
                    pname = (prop.attrib.get("name") or "").strip().lower()
                    pval = (prop.attrib.get("value") or "").strip()
                    if pname and pval:
                        props.setdefault(pname, []).append(pval)
                cases.append(
                    {
                        "classname": classname,
                        "name": name,
                        "base_name": name.split("[", 1)[0],
                        "status": status,
                        "finished_at": ts,
                        "evidence": rel_evidence,
                        "properties": props,
                    }
                )
    return cases


def _match_case_status(spec: _TestCaseSpec, cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Match JUnit `<testcase>` records to a scanned test spec."""
    matched: list[dict[str, Any]] = []
    for case in cases:
        if case["base_name"] != spec.func_name and case["name"] != spec.qualname:
            continue
        classname = case["classname"]
        if not classname or spec.file_stem in classname or spec.qualname in f"{classname}.{case['base_name']}":
            matched.append(case)
    return matched


def load_junit_provider_graph(
    root: Path,
    config: ProjectConfig | None,
) -> ProviderGraph:
    """Build a `ProviderGraph` natively from JUnit XML + configured test files."""
    merged = ProviderGraph()
    if not config:
        return merged
    junit_files = provider_junit_files(root, config)
    if not junit_files:
        return merged

    resolved_root = root.resolve()
    cases = _parse_junit_cases(junit_files, resolved_root)
    commit_sha = _git_head_sha(resolved_root)

    # 1. Scan configured test source files for individual test cases + distinguishing examples
    specs: list[_TestCaseSpec] = []
    for path in _iter_test_files(resolved_root, config):
        try:
            rel_path = str(path.relative_to(resolved_root))
        except ValueError:
            rel_path = str(path)
        if path.suffix == ".py":
            specs.extend(_scan_python_tests(path, rel_path, config))
        else:
            specs.extend(_scan_generic_tests(path, rel_path, config))

    used_case_indices: set[int] = set()
    for spec in specs:
        merged.nodes[spec.test_id] = {
            "id": spec.test_id,
            "type": "TEST",
            "origin": "evidence",
            "title": spec.title,
            "example": spec.example,
            "source_file": spec.rel_path,
            "line_number": spec.line_number,
            "defined": True,
            "provider": "junit",
            "test_level": spec.test_level,
        }
        for rid in spec.req_ids:
            merged.edges.append(
                (
                    spec.test_id,
                    rid,
                    {
                        "relation_type": "VERIFIES",
                        "source_file": spec.rel_path,
                        "line_number": spec.line_number,
                        "context": "provider:junit",
                    },
                )
            )
        matched = _match_case_status(spec, cases)
        for idx, case in enumerate(cases):
            if case in matched:
                used_case_indices.add(idx)
        if matched:
            # Aggregate parameterized runs: failed/error > skipped > passed
            statuses = [m["status"] for m in matched]
            if "failed" in statuses:
                agg_status = "failed"
            elif "error" in statuses:
                agg_status = "error"
            elif all(s == "skipped" for s in statuses):
                agg_status = "skipped"
            else:
                agg_status = "passed"
            latest = max(matched, key=lambda m: m["finished_at"])
            run_key = ("junit", spec.test_id, f"junit:{latest['evidence']}")
            merged.test_runs[run_key] = {
                "provider": "junit",
                "test_id": spec.test_id,
                "run_id": f"junit:{latest['evidence']}",
                "commit": commit_sha,
                "status": agg_status,
                "finished_at": latest["finished_at"],
                "evidence": latest["evidence"],
            }

    # 2. Also ingest JUnit cases carrying `<property name="req" value="..."/>` directly
    for idx, case in enumerate(cases):
        if idx in used_case_indices:
            continue
        props = case["properties"]
        raw_reqs = " ".join(
            props.get("req", []) + props.get("reqs", []) + props.get("verifies", [])
        )
        req_ids = _extract_req_ids(raw_reqs, config)
        if not req_ids:
            continue
        test_id = f"TEST:{case['classname']}::{case['name']}" if case["classname"] else f"TEST:{case['name']}"
        example = (props.get("example") or props.get("пример") or [case["name"]])[0]
        merged.nodes[test_id] = {
            "id": test_id,
            "type": "TEST",
            "origin": "evidence",
            "title": example,
            "example": example,
            "source_file": case["evidence"],
            "line_number": 0,
            "defined": True,
            "provider": "junit",
            "test_level": "headless",
        }
        for rid in req_ids:
            merged.edges.append(
                (
                    test_id,
                    rid,
                    {
                        "relation_type": "VERIFIES",
                        "source_file": case["evidence"],
                        "line_number": 0,
                        "context": "provider:junit",
                    },
                )
            )
        run_key = ("junit", test_id, f"junit:{case['evidence']}")
        merged.test_runs[run_key] = {
            "provider": "junit",
            "test_id": test_id,
            "run_id": f"junit:{case['evidence']}",
            "commit": commit_sha,
            "status": case["status"],
            "finished_at": case["finished_at"],
            "evidence": case["evidence"],
        }

    return merged
