"""Static test-proof quality analyzer for graph-ba.

Prevents hollow tests (zero assertions, `assert True` tautologies, missing
distinguishing examples, or refusal requirements without any negative check)
from silently turning requirements green in `graph-ba check` / `signoff`.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

_ASSERT_HELPER_RE = re.compile(r"^(?:assert|check|expect|verify|raises)\w*", re.IGNORECASE)
_JS_ASSERT_RE = re.compile(r"\b(?:expect|assert|should)\s*\(")
_JS_TAUTOLOGY_RE = re.compile(
    r"expect\(\s*(?:true|false|1|0)\s*\)\s*\.\s*to(?:Be|Equal)\(\s*(?:true|false|1|0)\s*\)"
)
_REFUSAL_REQ_RE = re.compile(
    r"(?:запре[щт]|отказ|отклон|не\s+допуска|forbid|reject|refuse|deny|prohibit|shall\s+not|must\s+not)",
    re.IGNORECASE,
)
_NEGATIVE_TEST_RE = re.compile(
    r"(?:raises|refus|reject|deny|denied|forbid|error|err|block|invalid|fail|403|409|422|400|false|not\s+in|!=|is\s+not|assert_not|toThrow|rejects)",
    re.IGNORECASE,
)


def _is_constant_tautology(test_expr: ast.expr) -> bool:
    """Return True if an `assert <expr>` is trivially always true (e.g. `assert True`, `assert 1 == 1`)."""
    if isinstance(test_expr, ast.Constant):
        return bool(test_expr.value)
    if isinstance(test_expr, ast.UnaryOp) and isinstance(test_expr.op, ast.Not):
        if isinstance(test_expr.operand, ast.Constant):
            return not bool(test_expr.operand.value)
    if (
        isinstance(test_expr, ast.Compare)
        and len(test_expr.ops) == 1
        and len(test_expr.comparators) == 1
        and isinstance(test_expr.ops[0], ast.Eq)
        and isinstance(test_expr.left, ast.Constant)
        and isinstance(test_expr.comparators[0], ast.Constant)
    ):
        return test_expr.left.value == test_expr.comparators[0].value
    return False


def _find_python_func(tree: ast.Module, line_number: int, qualname: str) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    target_name = qualname.split(".")[-1].split("::")[-1]
    candidates: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if line_number > 0 and node.lineno == line_number:
                return node
            if target_name and node.name == target_name:
                candidates.append(node)
    return candidates[0] if candidates else None


def inspect_test_source(
    path: Path,
    line_number: int,
    test_id: str,
) -> dict[str, Any]:
    """Inspect a test function body and classify its proof strength."""
    result: dict[str, Any] = {
        "inspected": False,
        "assertions": 0,
        "real_assertions": 0,
        "tautology_only": False,
        "hollow": False,
        "has_negative_signal": False,
    }
    if not path.is_file():
        return result

    try:
        src = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return result

    if path.suffix == ".py":
        try:
            tree = ast.parse(src, filename=str(path))
        except SyntaxError:
            return result
        fn = _find_python_func(tree, line_number, test_id)
        if fn is None:
            return result
        result["inspected"] = True

        total_asserts = 0
        real_asserts = 0
        for node in ast.walk(fn):
            if isinstance(node, ast.Assert):
                total_asserts += 1
                if not _is_constant_tautology(node.test):
                    real_asserts += 1
            elif isinstance(node, ast.Call):
                call_name = ""
                if isinstance(node.func, ast.Attribute):
                    call_name = node.func.attr
                elif isinstance(node.func, ast.Name):
                    call_name = node.func.id
                if call_name and _ASSERT_HELPER_RE.match(call_name):
                    total_asserts += 1
                    real_asserts += 1

        seg = ast.get_source_segment(src, fn) or ""
        result["assertions"] = total_asserts
        result["real_assertions"] = real_asserts
        result["tautology_only"] = total_asserts > 0 and real_asserts == 0
        result["hollow"] = real_asserts == 0
        result["has_negative_signal"] = bool(_NEGATIVE_TEST_RE.search(seg))
        return result

    # Lightweight JS/TS/Go fallback: inspect 40 lines starting at line_number
    if line_number > 0 and path.suffix in {".ts", ".tsx", ".js", ".jsx", ".go"}:
        lines = src.splitlines()
        snippet = "\n".join(lines[max(0, line_number - 1) : line_number + 40])
        result["inspected"] = True
        matches = _JS_ASSERT_RE.findall(snippet)
        tautologies = _JS_TAUTOLOGY_RE.findall(snippet)
        real_count = max(0, len(matches) - len(tautologies))
        if path.suffix == ".go" and re.search(r"\bt\.(?:Error|Fatal|Fail)\w*\s*\(", snippet):
            real_count += 1
        result["assertions"] = len(matches)
        result["real_assertions"] = real_count
        result["tautology_only"] = len(matches) > 0 and real_count == 0
        result["hollow"] = real_count == 0
        result["has_negative_signal"] = bool(_NEGATIVE_TEST_RE.search(snippet))
        return result

    return result


def audit_test_proof_quality(
    db,
    root: Path,
    *,
    req_texts: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], set[str]]:
    """Audit all `VERIFIES`-linked `TEST` nodes; return `(findings, hollow_test_ids)`."""
    resolved_root = root.resolve()
    rows = db.execute(
        "SELECT DISTINCT a.id, a.title, a.example, a.source_file, a.line_number, e.target_id, "
        "t.title AS target_title "
        "FROM edges e "
        "JOIN artifacts a ON a.id = e.source_id "
        "LEFT JOIN artifacts t ON t.id = e.target_id "
        "WHERE e.relation_type = 'VERIFIES' AND a.type = 'TEST' AND a.defined = 1 "
        "ORDER BY a.id, e.target_id"
    ).fetchall()

    findings: list[dict[str, Any]] = []
    hollow_ids: set[str] = set()
    inspected_cache: dict[tuple[str, int, str], dict[str, Any]] = {}
    reported_test: set[tuple[str, str]] = set()

    for row in rows:
        tid = row["id"]
        src_file = row["source_file"] or ""
        line_no = int(row["line_number"] or 0)
        if not src_file or line_no <= 0:
            continue

        cache_key = (src_file, line_no, tid)
        if cache_key not in inspected_cache:
            full_path = resolved_root / src_file
            inspected_cache[cache_key] = inspect_test_source(full_path, line_no, tid)
        info = inspected_cache[cache_key]
        if not info["inspected"]:
            continue

        if info["hollow"]:
            hollow_ids.add(tid)
            if (tid, "TEST_HOLLOW") not in reported_test:
                reported_test.add((tid, "TEST_HOLLOW"))
                reason = (
                    "contains only tautological assertion (e.g. `assert True`)"
                    if info["tautology_only"]
                    else "contains zero assertions"
                )
                findings.append(
                    {
                        "severity": "ERR",
                        "category": "TEST_HOLLOW",
                        "artifact_id": tid,
                        "file": src_file,
                        "line": line_no,
                        "message": f"hollow proof test {reason} — cannot verify '{row['target_id']}'",
                    }
                )
            continue

        # Check distinguishing example quality
        example = (row["example"] or "").strip()
        raw_fn = tid.split("::")[-1].split(".")[-1]
        if not example or example == raw_fn or example == raw_fn.removeprefix("test_").replace("_", " "):
            if (tid, "TEST_NO_EXAMPLE") not in reported_test:
                reported_test.add((tid, "TEST_NO_EXAMPLE"))
                findings.append(
                    {
                        "severity": "WARN",
                        "category": "TEST_NO_EXAMPLE",
                        "artifact_id": tid,
                        "file": src_file,
                        "line": line_no,
                        "message": "test has no human-readable distinguishing example (add docstring / `Пример:` / `Example:`)",
                    }
                )

        # Semantic check: refusal/prohibition requirement should exercise a negative/error signal
        target_id = row["target_id"]
        req_text = (req_texts or {}).get(target_id) or (row["target_title"] or "")
        if req_text and _REFUSAL_REQ_RE.search(req_text) and not info["has_negative_signal"]:
            key = (tid, f"NEG:{target_id}")
            if key not in reported_test:
                reported_test.add(key)
                findings.append(
                    {
                        "severity": "WARN",
                        "category": "TEST_WEAK_PROOF",
                        "artifact_id": target_id,
                        "file": src_file,
                        "line": line_no,
                        "message": (
                            f"prohibition/refusal requirement '{target_id}' is verified by '{raw_fn}' "
                            "which shows no refusal/error/negative check"
                        ),
                    }
                )

    return findings, hollow_ids
