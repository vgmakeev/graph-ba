"""Content quality lint checks for graph-ba artifacts."""
from __future__ import annotations

import re
import sqlite3
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Optional, Tuple

from graph_ba.db import _FileCache, _resolve_file
from graph_ba.scanning import canonical_ownership_findings

_TODO_DEFAULT = re.compile(
    r'(?:TODO|TBD|FIXME|\?\?\?)', re.IGNORECASE
)
_HEADING_RE = re.compile(r'^(#{1,6})\s+(.+)')
_GLOSSARY_ROW_RE = re.compile(
    r'^\|\s*\*\*(.+?)\*\*\s*\|\s*(.+?)\s*\|'
)
_CODE_FENCE_RE = re.compile(r'^```')

def _artifact_line_range(lines: List[str], start: int, heading_level: int) -> Tuple[int, int]:
    """Return (start, end) line indices for an artifact section.

    From `start` until the next heading of same or higher level, or EOF.
    start is 1-based line number, returns 0-based (start_idx, end_idx).
    """
    start_idx = max(start - 1, 0)
    end_idx = len(lines)
    for i in range(start_idx + 1, len(lines)):
        m = _HEADING_RE.match(lines[i])
        if m and len(m.group(1)) <= heading_level:
            end_idx = i
            break
    return start_idx, end_idx


def _lint_todo_markers(db, fcache: _FileCache, todo_re: re.Pattern,
                       node_id: Optional[str] = None) -> list:
    """Check 1: find TODO/TBD/FIXME markers in artifact source files."""
    findings = []
    query = ("SELECT id, type, source_file, line_number FROM artifacts "
             "WHERE defined = 1 AND type NOT IN ('FILE', 'CODE', 'TEST')")
    params: list = []
    if node_id:
        query += " AND id = ?"
        params.append(node_id)

    for row in db.execute(query, params).fetchall():
        fname = row["source_file"]
        full_path = _resolve_file(db, fname)
        if not full_path:
            continue
        lines = fcache.get_lines(full_path)
        if not lines:
            continue

        art_line = row["line_number"] or 1
        # Determine heading level from the definition line
        m = _HEADING_RE.match(lines[art_line - 1]) if art_line <= len(lines) else None
        hlevel = len(m.group(1)) if m else 2
        start_idx, end_idx = _artifact_line_range(lines, art_line, hlevel)

        for i in range(start_idx, end_idx):
            match = todo_re.search(lines[i])
            if match:
                snippet = lines[i].strip()[:80]
                findings.append({
                    "severity": "WARN", "category": "TODO_TBD",
                    "artifact_id": row["id"], "file": fname,
                    "line": i + 1, "message": snippet,
                })
    return findings


def _lint_empty_sections(db, fcache: _FileCache,
                         node_id: Optional[str] = None) -> list:
    """Check 2: detect markdown headings with no content below them."""
    findings = []
    # Collect unique source files for defined artifacts
    query = ("SELECT DISTINCT source_file FROM artifacts "
             "WHERE defined = 1 AND type NOT IN ('FILE', 'CODE', 'TEST')")
    if node_id:
        query = ("SELECT source_file FROM artifacts "
                 "WHERE id = ? AND defined = 1 AND type NOT IN ('FILE', 'CODE', 'TEST')")

    params = [node_id] if node_id else []
    files_seen: set = set()

    for row in db.execute(query, params).fetchall():
        fname = row["source_file"]
        if fname in files_seen:
            continue
        files_seen.add(fname)
        full_path = _resolve_file(db, fname)
        if not full_path:
            continue
        lines = fcache.get_lines(full_path)
        if not lines:
            continue

        # Walk headings, check for empty content between consecutive headings
        headings: list = []  # (line_idx, level, text)
        for i, line in enumerate(lines):
            m = _HEADING_RE.match(line)
            if m:
                headings.append((i, len(m.group(1)), m.group(2).strip()))

        for idx, (line_idx, level, text) in enumerate(headings):
            # Determine end of section
            if idx + 1 < len(headings):
                next_idx = headings[idx + 1][0]
            else:
                next_idx = len(lines)

            # Check if section body is empty (only blank lines or nothing)
            body = lines[line_idx + 1:next_idx]
            has_content = any(l.strip() for l in body)
            if not has_content and level >= 2:
                # Find which artifact owns this section
                owner = db.execute(
                    "SELECT id FROM artifacts WHERE source_file = ? "
                    "AND line_number <= ? AND defined = 1 "
                    "AND type NOT IN ('FILE', 'CODE', 'TEST') "
                    "ORDER BY line_number DESC LIMIT 1",
                    (fname, line_idx + 1)
                ).fetchone()
                aid = owner["id"] if owner else "?"
                findings.append({
                    "severity": "WARN", "category": "EMPTY_SECTION",
                    "artifact_id": aid, "file": fname,
                    "line": line_idx + 1,
                    "message": f"empty section \"{text}\"",
                })
    return findings


def _parse_glossary(glossary_path: str) -> List[Tuple[str, str]]:
    """Parse glossary.md, return list of (canonical, foreign_term) pairs."""
    pairs: list = []
    try:
        text = Path(glossary_path).read_text(encoding="utf-8")
    except Exception:
        return pairs
    for line in text.splitlines():
        m = _GLOSSARY_ROW_RE.match(line)
        if m:
            ru = m.group(1).strip()
            raw_aliases = m.group(2).strip()
            if '|' in raw_aliases:
                continue
            for alias in raw_aliases.split(","):
                en = alias.strip().strip("`")
                # Skip short all-caps abbreviations (KDS, ETA, etc.) —
                # they are typically used as-is in Russian text
                if not en or (en.isupper() and len(en) <= 6):
                    continue
                if en != ru:
                    pairs.append((ru, en))
    return pairs


def _lint_terminology(db, fcache: _FileCache, root: Path, config,
                      node_id: Optional[str] = None) -> list:
    """Check 3: flag non-canonical terms based on glossary."""
    findings = []

    # Find glossary file
    lint_cfg = config.lint if config else None
    glossary_path = None
    if lint_cfg and lint_cfg.glossary_file:
        candidate = root / lint_cfg.glossary_file
        if candidate.exists():
            glossary_path = str(candidate)
    if not glossary_path:
        # Auto-discover in scan dirs
        for sd in (config.scan_dirs if config else []):
            candidate = root / sd / "glossary.md"
            if candidate.exists():
                glossary_path = str(candidate)
                break
    if not glossary_path:
        return findings

    pairs = _parse_glossary(glossary_path)
    if not pairs:
        return findings

    # Build regex: search for EN terms in artifact files
    # We match whole words using word boundaries
    en_to_ru = {}
    patterns = []
    for ru, en in pairs:
        # Skip if EN term is a common short word
        if len(en) < 3:
            continue
        en_to_ru[en.lower()] = ru
        patterns.append(re.escape(en))

    if not patterns:
        return findings
    term_re = re.compile(r'\b(' + '|'.join(patterns) + r')\b', re.IGNORECASE)

    ignore_types = {"FILE", "CODE", "TEST"}
    if lint_cfg and lint_cfg.terminology_ignore_types:
        ignore_types.update(str(item) for item in lint_cfg.terminology_ignore_types)

    # Scan artifacts
    placeholders = ",".join("?" for _ in sorted(ignore_types))
    query = ("SELECT id, source_file, line_number FROM artifacts "
             f"WHERE defined = 1 AND type NOT IN ({placeholders})")
    params: list = sorted(ignore_types)
    if node_id:
        query += " AND id = ?"
        params.append(node_id)

    seen: set = set()  # (artifact_id, en_term) — one finding per term per artifact
    for row in db.execute(query, params).fetchall():
        fname = row["source_file"]
        full_path = _resolve_file(db, fname)
        if not full_path or full_path == glossary_path:
            continue
        lines = fcache.get_lines(full_path)
        if not lines:
            continue

        art_line = row["line_number"] or 1
        m = _HEADING_RE.match(lines[art_line - 1]) if art_line <= len(lines) else None
        hlevel = len(m.group(1)) if m else 2
        start_idx, end_idx = _artifact_line_range(lines, art_line, hlevel)

        in_code_fence = False
        for i in range(start_idx, end_idx):
            line = lines[i]
            if _CODE_FENCE_RE.match(line):
                in_code_fence = not in_code_fence
                continue
            if in_code_fence:
                continue
            # Skip inline code
            clean = re.sub(r'`[^`]+`', '', line)
            for match in term_re.finditer(clean):
                en_term = match.group(1)
                canonical = en_to_ru.get(en_term.lower(), "?")
                key = (row["id"], en_term.lower())
                if key in seen:
                    continue
                seen.add(key)
                findings.append({
                    "severity": "INFO", "category": "TERMINOLOGY",
                    "artifact_id": row["id"], "file": fname,
                    "line": i + 1,
                    "message": f"\"{en_term}\" → canonical \"{canonical}\"",
                })
    return findings


def _lint_stale(db, root: Path, config,
                node_id: Optional[str] = None) -> list:
    """Check 4: find artifacts whose source file hasn't been updated since the latest meeting."""
    findings = []
    lint_cfg = config.lint if config else None
    meetings_dir = root / (lint_cfg.meetings_dir if lint_cfg else "00_Inputs/meetings_refined")
    threshold_days = lint_cfg.stale_threshold_days if lint_cfg else 30

    if not meetings_dir.exists():
        return findings

    # Extract meeting dates from filenames
    date_re = re.compile(r'(\d{4}-\d{2}-\d{2})')
    meeting_dates: list = []
    for f in meetings_dir.iterdir():
        m = date_re.search(f.name)
        if m:
            try:
                meeting_dates.append(datetime.strptime(m.group(1), "%Y-%m-%d"))
            except ValueError:
                pass
    if not meeting_dates:
        return findings
    latest_meeting = max(meeting_dates)
    cutoff = latest_meeting - timedelta(days=threshold_days)

    # Get unique source files for artifacts
    query = ("SELECT id, source_file FROM artifacts "
             "WHERE defined = 1 AND type NOT IN ('FILE', 'CODE', 'TEST')")
    params: list = []
    if node_id:
        query += " AND id = ?"
        params.append(node_id)

    file_to_arts: dict = {}
    for row in db.execute(query, params).fetchall():
        fname = row["source_file"]
        full_path = _resolve_file(db, fname)
        if full_path:
            file_to_arts.setdefault(full_path, []).append(row["id"])

    # Get git last-modified date for each file
    for full_path, art_ids in file_to_arts.items():
        try:
            result = subprocess.run(
                ["git", "log", "-1", "--format=%aI", "--", full_path],
                capture_output=True, text=True, cwd=str(root), timeout=10,
            )
            if result.returncode != 0 or not result.stdout.strip():
                continue
            # Parse ISO date (e.g. 2026-03-10T14:30:00+03:00)
            date_str = result.stdout.strip()[:10]
            file_date = datetime.strptime(date_str, "%Y-%m-%d")
        except Exception:
            continue

        if file_date < cutoff:
            days_ago = (latest_meeting - file_date).days
            for aid in art_ids:
                findings.append({
                    "severity": "WARN", "category": "STALE",
                    "artifact_id": aid, "file": Path(full_path).name,
                    "line": 0,
                    "message": (f"git: {file_date.strftime('%Y-%m-%d')}, "
                                f"latest meeting: {latest_meeting.strftime('%Y-%m-%d')} "
                                f"({days_ago}d behind)"),
                })
    return findings


def _lint_code_coverage(db, config,
                        node_id: Optional[str] = None) -> list:
    """Check 5: find artifacts with no @trace references from code."""
    findings = []
    if not config or not config.code or not config.code.coverage_types:
        return findings

    for art_type in config.code.coverage_types:
        query = ("SELECT a.id, a.title FROM artifacts a "
                 "WHERE a.type = ? AND a.defined = 1 "
                 "AND NOT EXISTS ("
                 "  SELECT 1 FROM edges e "
                 "  WHERE e.target_id = a.id AND e.source_id LIKE 'CODE:%'"
                 ")")
        params: list = [art_type]
        if node_id:
            query += " AND a.id = ?"
            params.append(node_id)

        for row in db.execute(query, params).fetchall():
            findings.append({
                "severity": "INFO", "category": "CODE_COVERAGE",
                "artifact_id": row["id"], "file": "",
                "line": 0,
                "message": "no @trace references from code",
            })
    return findings


def _artifact_section_text(lines: list[str], line_no: int) -> str:
    """Return heading + body text (or bullet/table line) for an artifact, skipping code fences."""
    if not lines or not (1 <= line_no <= len(lines)):
        return ""
    idx = line_no - 1
    first = lines[idx]
    heading_match = _HEADING_RE.match(first)
    if not heading_match:
        # Table row or list item: include indented continuation lines for list items
        collected = [first.strip()]
        if re.match(r"^\s*[-*+]\s+", first):
            for nxt in lines[idx + 1:]:
                if not nxt.strip():
                    break
                if re.match(r"^\s{2,}\S", nxt):
                    collected.append(nxt.strip())
                else:
                    break
        return " ".join(collected)

    start_level = len(heading_match.group(1))
    collected = [first.strip()]
    in_fence = False
    for nxt in lines[idx + 1:]:
        stripped = nxt.strip()
        if _CODE_FENCE_RE.match(stripped):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        hm = _HEADING_RE.match(nxt)
        if hm and len(hm.group(1)) <= start_level:
            break
        if stripped:
            collected.append(stripped)
    return " ".join(collected)


def _has_keyword(text: str, keyword: str) -> bool:
    escaped = re.escape(keyword)
    return bool(re.search(rf"(?<!\w){escaped}(?!\w)", text))


def _lint_ears(db, fcache: _FileCache, config,
               node_id: Optional[str] = None) -> list:
    """Check 6: validate EARS syntax, obligation verbs, and ban weasel words."""
    findings = []
    if not config or not config.lint or not config.lint.ears or not config.lint.ears.types:
        return findings

    ears = config.lint.ears
    placeholders = ",".join("?" for _ in ears.types)
    query = (
        f"SELECT id, type, title, source_file, line_number FROM artifacts "
        f"WHERE defined = 1 AND type IN ({placeholders})"
    )
    params: list = list(ears.types)
    if node_id:
        query += " AND id = ?"
        params.append(node_id)

    for row in db.execute(query, params).fetchall():
        fname = row["source_file"]
        line_no = row["line_number"] or 1
        text = row["title"] or ""
        full_path = _resolve_file(db, fname)
        if full_path:
            lines = fcache.get_lines(full_path)
            section = _artifact_section_text(lines, line_no)
            if section:
                text = f"{section} {text}"

        if not any(_has_keyword(text, kw) for kw in ears.keywords):
            findings.append({
                "severity": ears.severity, "category": "EARS_SYNTAX",
                "artifact_id": row["id"], "file": fname, "line": line_no,
                "message": "missing EARS pattern keyword (WHEN/WHILE/IF/WHERE/ALWAYS or RU equivalent)",
            })
        if _has_keyword(text, "ЕСЛИ") and not _has_keyword(text, "ТО"):
            findings.append({
                "severity": ears.severity, "category": "EARS_SYNTAX",
                "artifact_id": row["id"], "file": fname, "line": line_no,
                "message": "uses ЕСЛИ without matching ТО clause",
            })
        if _has_keyword(text, "IF") and not _has_keyword(text, "THEN"):
            findings.append({
                "severity": ears.severity, "category": "EARS_SYNTAX",
                "artifact_id": row["id"], "file": fname, "line": line_no,
                "message": "uses IF without matching THEN clause",
            })
        low = text.lower()
        if ears.obligations and not any(ob.lower() in low for ob in ears.obligations):
            findings.append({
                "severity": ears.severity, "category": "EARS_OBLIGATION",
                "artifact_id": row["id"], "file": fname, "line": line_no,
                "message": "missing explicit obligation verb (shall/must/обязана/запрещено)",
            })
        for weasel in ears.weasel_words:
            if re.search(rf"(?<!\w){re.escape(weasel.lower())}(?!\w)", low):
                findings.append({
                    "severity": "WARN", "category": "EARS_WEASEL",
                    "artifact_id": row["id"], "file": fname, "line": line_no,
                    "message": f"ambiguous weasel term '{weasel}'",
                })
    return findings


_STE_PASSIVE_PATTERNS = (
    re.compile(r"(?<!\w)должн[аоы]\s+быть\s+\S+", re.IGNORECASE),
    re.compile(r"(?<!\w)(?:should|must|shall)\s+be\s+\w+ed\b", re.IGNORECASE),
)
_MD_DECOR_RE = re.compile(r"`[^`]*`|\*\*\[[^\]]+\]\*\*|\*\([^)]*\)\*|[#*>`_[\]()]")


def _clean_ste_sentences(text: str) -> list[str]:
    cleaned = _MD_DECOR_RE.sub(" ", text)
    parts = re.split(r"[.!?;]+", cleaned)
    return [p.strip() for p in parts if p.strip()]


def _lint_ste(db, fcache: _FileCache, config,
              node_id: Optional[str] = None) -> list:
    """Check 7: ASD-STE100-inspired controlled-language checks (RU + EN)."""
    findings = []
    if not config or not config.lint or not config.lint.ste or not config.lint.ste.types:
        return findings

    ste = config.lint.ste
    placeholders = ",".join("?" for _ in ste.types)
    query = (
        f"SELECT id, type, title, source_file, line_number FROM artifacts "
        f"WHERE defined = 1 AND type IN ({placeholders})"
    )
    params: list = list(ste.types)
    if node_id:
        query += " AND id = ?"
        params.append(node_id)

    for row in db.execute(query, params).fetchall():
        fname = row["source_file"]
        line_no = row["line_number"] or 1
        text = row["title"] or ""
        full_path = _resolve_file(db, fname)
        if full_path:
            lines = fcache.get_lines(full_path)
            section = _artifact_section_text(lines, line_no)
            if section:
                text = section

        # 1. Sentence word-count budget
        if ste.max_sentence_words > 0:
            for sentence in _clean_ste_sentences(text):
                words = [w for w in re.findall(r"[A-Za-zА-Яа-яЁё0-9_-]+", sentence) if len(w) > 1 or w.isalnum()]
                if len(words) > ste.max_sentence_words:
                    findings.append({
                        "severity": ste.severity, "category": "STE_LENGTH",
                        "artifact_id": row["id"], "file": fname, "line": line_no,
                        "message": (
                            f"sentence has {len(words)} words (STE limit: {ste.max_sentence_words}); "
                            "split into shorter active sentences"
                        ),
                    })
                    break

        # 2. Passive / agentless voice
        if ste.ban_passive:
            for pat in _STE_PASSIVE_PATTERNS:
                m = pat.search(text)
                if m:
                    findings.append({
                        "severity": ste.severity, "category": "STE_PASSIVE",
                        "artifact_id": row["id"], "file": fname, "line": line_no,
                        "message": f"passive/agentless wording '{m.group(0)}' — use active voice with explicit actor",
                    })
                    break

        # 3. Banned bureaucratic / ambiguous phrases
        low = text.lower()
        for phrase in ste.banned_phrases:
            if re.search(rf"(?<!\w){re.escape(phrase.lower())}(?!\w)", low):
                findings.append({
                    "severity": ste.severity, "category": "STE_PHRASE",
                    "artifact_id": row["id"], "file": fname, "line": line_no,
                    "message": f"non-STE bureaucratic/ambiguous phrase '{phrase}'",
                })
    return findings


def _parse_okf_frontmatter(lines: list[str]) -> dict[str, str] | None:
    """Parse lightweight top-level YAML frontmatter (`--- ... ---`) without PyYAML."""
    if not lines or lines[0].strip() != "---":
        return None
    end_idx = None
    for idx in range(1, min(len(lines), 80)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return None
    fields: dict[str, str] = {}
    for raw in lines[1:end_idx]:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" in raw and not raw.startswith((" ", "\t", "-")):
            key, _, val = raw.partition(":")
            cleaned = val.strip().strip('"').strip("'")
            fields[key.strip()] = cleaned
    return fields


def _lint_okf(db, fcache: _FileCache, root: Path, config,
              node_id: Optional[str] = None) -> list:
    """Check 8: validate Open Knowledge Format (OKF v0.3) frontmatter & trust_tier boundaries."""
    findings = []
    if not config or not config.lint or not config.lint.okf or not config.lint.okf.enabled:
        return findings

    okf = config.lint.okf
    if node_id:
        row = db.execute(
            "SELECT source_file FROM artifacts WHERE id = ? AND defined = 1",
            (node_id,),
        ).fetchone()
        if not row or not row["source_file"]:
            return findings
        full = _resolve_file(db, row["source_file"])
        md_files = [Path(full)] if full and Path(full).is_file() else []
    else:
        seen: set[Path] = set()
        md_files = []
        for sd in config.scan_dirs:
            base = root / sd
            if not base.exists():
                continue
            for p in sorted(base.rglob("*.md")):
                res = p.resolve()
                if res not in seen and p.is_file():
                    seen.add(res)
                    md_files.append(res)

    file_trust: dict[str, str] = {}
    for md_path in md_files:
        try:
            rel = md_path.relative_to(root.resolve()).as_posix()
        except ValueError:
            rel = md_path.name
        lines = fcache.get_lines(str(md_path))
        fm = _parse_okf_frontmatter(lines)
        if fm is None:
            findings.append({
                "severity": okf.severity, "category": "OKF_FRONTMATTER",
                "artifact_id": f"FILE:{rel}", "file": rel, "line": 1,
                "message": "missing Open Knowledge Format YAML frontmatter (`---` with `type:`)",
            })
            continue

        for req_field in okf.required_fields:
            if not fm.get(req_field):
                findings.append({
                    "severity": okf.severity, "category": "OKF_FRONTMATTER",
                    "artifact_id": f"FILE:{rel}", "file": rel, "line": 1,
                    "message": f"OKF frontmatter missing required field '{req_field}'",
                })

        for rec_field in okf.recommended_fields:
            if rec_field not in okf.required_fields and not fm.get(rec_field):
                findings.append({
                    "severity": "WARN", "category": "OKF_FRONTMATTER",
                    "artifact_id": f"FILE:{rel}", "file": rel, "line": 1,
                    "message": f"OKF frontmatter missing recommended field '{rec_field}'",
                })

        tier = fm.get("trust_tier", "").strip().lower()
        if tier:
            file_trust[rel] = tier
            file_trust[md_path.name] = tier
            if okf.allowed_trust_tiers and tier not in okf.allowed_trust_tiers:
                findings.append({
                    "severity": okf.severity, "category": "OKF_TRUST_TIER",
                    "artifact_id": f"FILE:{rel}", "file": rel, "line": 1,
                    "message": (
                        f"invalid OKF trust_tier '{tier}' "
                        f"(allowed: {', '.join(okf.allowed_trust_tiers)})"
                    ),
                })

    # Optional cross-tier check: verified docs must not link to raw artifacts
    if okf.forbid_verified_linking_raw and not node_id and file_trust:
        rows = db.execute(
            "SELECT e.source_id, e.target_id, a1.source_file AS src_file, a2.source_file AS dst_file, e.line_number "
            "FROM edges e "
            "JOIN artifacts a1 ON a1.id = e.source_id "
            "JOIN artifacts a2 ON a2.id = e.target_id "
            "WHERE a1.defined = 1 AND a2.defined = 1 AND e.relation_type != 'MENTIONS'"
        ).fetchall()
        for r in rows:
            src_tier = file_trust.get(r["src_file"], "")
            dst_tier = file_trust.get(r["dst_file"], "")
            if src_tier == "verified" and dst_tier == "raw":
                findings.append({
                    "severity": okf.severity, "category": "OKF_TRUST_TIER",
                    "artifact_id": r["source_id"], "file": r["src_file"], "line": r["line_number"] or 1,
                    "message": (
                        f"verified artifact '{r['source_id']}' links to raw artifact "
                        f"'{r['target_id']}' ({r['dst_file']})"
                    ),
                })

    return findings


_RESOLVED_OQ_RE = re.compile(
    r"(?:\[x\]|\b(?:resolved|closed|decided|решено|закрыто)\b)",
    re.IGNORECASE,
)


def _lint_spec_hygiene(db, fcache: _FileCache, config, node_id: Optional[str] = None) -> list:
    """Check spec hygiene: unresolved open questions (OQ-*) and technical leaks in canonical specs."""
    hygiene = config.lint.spec_hygiene if (config and config.lint) else None
    if not hygiene or not hygiene.enabled:
        return []

    findings: list = []
    oq_types = set(hygiene.open_question_types or [])
    ignore_types = set(hygiene.ignore_types or []) | oq_types
    compiled_leaks = [re.compile(pat) for pat in (hygiene.forbid_patterns or [])]

    query = "SELECT id, type, origin, title, source_file, line_number FROM artifacts WHERE defined = 1"
    params: list = []
    if node_id:
        query += " AND id = ?"
        params.append(node_id)

    for row in db.execute(query, params).fetchall():
        art_id = row["id"]
        art_type = row["type"]
        fname = row["source_file"]
        art_line = row["line_number"] or 1
        full_path = _resolve_file(db, fname)
        lines = fcache.get_lines(full_path) if full_path else []
        line_text = lines[art_line - 1] if (lines and 1 <= art_line <= len(lines)) else (row["title"] or "")

        if art_type in oq_types:
            if not _RESOLVED_OQ_RE.search(line_text):
                findings.append({
                    "severity": hygiene.severity,
                    "category": "OPEN_QUESTION",
                    "artifact_id": art_id,
                    "file": fname,
                    "line": art_line,
                    "message": f"unresolved open question '{art_id}' — do not guess; clarify or mark [x]/Решено",
                })
            continue

        if art_type in ignore_types or row["origin"] in ("implementation", "evidence", "container"):
            continue
        if not compiled_leaks:
            continue

        section_text = _artifact_section_text(lines, art_line) if lines else line_text
        for pat in compiled_leaks:
            m = pat.search(section_text)
            if m:
                findings.append({
                    "severity": hygiene.severity,
                    "category": "SPEC_TECH_LEAK",
                    "artifact_id": art_id,
                    "file": fname,
                    "line": art_line,
                    "message": (
                        f"implementation detail '{m.group(0)}' leaked into spec '{art_id}' "
                        "(keep specs free of API paths, SQL, Python modules, and UI component names)"
                    ),
                })
                break

    return findings


def do_lint(db, root: Path, config, node_id: Optional[str] = None,
            quick: bool = False) -> list:
    """Run all lint checks and return a list of findings."""
    fcache = _FileCache()
    findings: list = []

    # Build TODO regex from config
    lint_cfg = config.lint if config else None
    patterns = lint_cfg.todo_patterns if lint_cfg else _TODO_DEFAULT.pattern
    if isinstance(patterns, list):
        todo_re = re.compile(r'(?:' + '|'.join(re.escape(p) for p in patterns) + r')',
                             re.IGNORECASE)
    else:
        todo_re = _TODO_DEFAULT

    findings.extend(_lint_todo_markers(db, fcache, todo_re, node_id))
    findings.extend(_lint_empty_sections(db, fcache, node_id))
    findings.extend(_lint_terminology(db, fcache, root, config, node_id))

    if not quick:
        findings.extend(_lint_stale(db, root, config, node_id))

    findings.extend(_lint_code_coverage(db, config, node_id))
    findings.extend(_lint_ears(db, fcache, config, node_id))
    findings.extend(_lint_ste(db, fcache, config, node_id))
    findings.extend(_lint_okf(db, fcache, root, config, node_id))
    findings.extend(_lint_spec_hygiene(db, fcache, config, node_id))
    if config:
        findings.extend(
            canonical_ownership_findings(
                root,
                config,
                {node_id} if node_id else None,
            )
        )

    # Sort: ERR first, then WARN, then INFO; within same severity — by artifact
    sev_order = {"ERR": 0, "WARN": 1, "INFO": 2}
    findings.sort(key=lambda f: (sev_order.get(f["severity"], 9),
                                 f["category"], f["artifact_id"]))
    return findings
