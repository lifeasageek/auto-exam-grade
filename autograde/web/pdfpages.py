"""Every page of a course's scanned PDFs, in PDF order, with what became of it.

For the course "PDF pages" tab: per source PDF (the files in <course>/pdf/ a graded date
was read from), one entry per page with its sheet, the student it was matched to, and a
status a human should look at:

- ``empty``: a blank page (almost no ink, or the reader saw no ID, no name and no answer);
- ``nostudent``: a written sheet that was not matched to anyone on the student list;
- ``match``: matched, but the match is doubtful (duplicate student, weak or conflicting ID/name);
- ``ok``.

Page numbers are 1-based positions in the source PDF file. A date read from several PDFs
was read from their combination (in name order), so its page index is split back into
(file, page) with the files' page counts.
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image
from sqlmodel import Session, select

from autograde import db as dbm
from autograde import ingest
from autograde.db import Submission

log = logging.getLogger(__name__)

MATCH_FLAGS = ("low_score", "id_name_conflict", "duplicate", "not_best_match")
MATCH_FLAG_TEXT = {
    "low_score": "weak match",
    "id_name_conflict": "ID and name point to different students",
    "duplicate": "student has another sheet",
    "not_best_match": "not the best-scoring student",
}

_ink_cache: dict[tuple[str, int], float] = {}


def page_ink(path: str) -> float | None:
    """Fraction of the page (inside the margin) that is ink, as the orientation check
    measures it; None when the image is missing. Cached by (path, mtime)."""
    p = Path(path)
    try:
        key = (str(p), p.stat().st_mtime_ns)
    except OSError:
        return None
    if key not in _ink_cache:
        try:
            with Image.open(p) as im:
                gray = np.asarray(im.convert("L"))
            mask = ingest._ink_mask(gray)
            _ink_cache[key] = float(mask.mean()) if mask.size else 0.0
        except OSError:
            return None
    return _ink_cache[key]


def _read_nothing(readings: list[dict]) -> bool:
    """Every reader saw no ID, no name and no answer on the sheet."""
    if not readings:
        return False
    for r in readings:
        if (r.get("student_id_text") or "").strip() or (r.get("name_text") or "").strip():
            return False
        for a in r.get("answers") or []:
            if not a.get("blank") and (a.get("text") or "").strip():
                return False
    return True


def _header(readings: list[dict]) -> str:
    """What the first reader read in the ID/name line."""
    if not readings:
        return ""
    r = readings[0]
    parts = [x for x in ((r.get("student_id_text") or "").strip(), (r.get("name_text") or "").strip()) if x]
    return " · ".join(parts)


def _source_files(s: Session, exam_id: str, course_dir: Path | None) -> list[dict]:
    """[{"name", "pages"}] of the PDFs an exam was last read from, in the order they were
    combined; pages is None when unknown."""
    src = s.get(dbm.ExamSource, exam_id)
    try:
        files = json.loads(src.sources_json) if src and src.sources_json else []
    except ValueError:
        files = []
    out = []
    for f in sorted(files, key=lambda f: f.get("name", "")):
        pages = None
        sha = f.get("sha256")
        if sha:
            row = s.exec(select(dbm.PdfHash).where(dbm.PdfHash.sha256 == sha)).first()
            if row and row.pages > 0:
                pages = row.pages
        if pages is None and course_dir is not None:
            p = course_dir / "pdf" / f.get("name", "")
            try:
                import pymupdf
                with pymupdf.open(str(p)) as doc:
                    pages = len(doc)
            except Exception:  # noqa: BLE001 - unknown page count
                pages = None
        out.append({"name": f.get("name", "?"), "pages": pages})
    return out


def _locate(files: list[dict], idx: int) -> tuple[int, int]:
    """(file index, 1-based page in that file) of page idx (0-based) of the combined PDF."""
    off = 0
    for i, f in enumerate(files):
        n = f["pages"]
        if n is None:
            return (i, idx - off + 1) if i == len(files) - 1 else (len(files) - 1, idx + 1)
        if idx < off + n:
            return i, idx - off + 1
        off += n
    return len(files) - 1, idx - off + 1 + (files[-1]["pages"] or 0)


def exam_pages(s: Session, exam: dbm.Exam, session_name: str, course_dir: Path | None,
               names: dict[str, str]) -> list[dict]:
    """The source PDFs of one graded date, each with its pages in order."""
    subs = list(s.exec(select(Submission).where(Submission.exam_id == exam.id).order_by(Submission.sheet_index)))
    count = defaultdict(int)
    for sub in subs:
        if sub.student_id:
            count[sub.student_id] += 1
    files = _source_files(s, exam.id, course_dir)
    if not files:
        files = [{"name": Path(exam.pdf_path).name if exam.pdf_path else "PDF", "pages": None}]
    out = [{"name": f["name"], "session": session_name, "exam_id": exam.id, "pages": []} for f in files]
    for sub in subs:
        try:
            pages = json.loads(sub.pages_json or "[]")
            readings = json.loads(sub.readings_json or "[]")
            match = json.loads(sub.match_json or "{}") or {}
        except ValueError:
            pages, readings, match = [], [], {}
        nothing = _read_nothing(readings)
        for k, pg in enumerate(pages):
            ink = pg.get("ink")
            if ink is None:
                ink = page_ink(pg.get("path", ""))
            blank_ink = ink is not None and ink < ingest.MIN_INK_FRAC
            reasons: list[str] = []
            if k == 0:
                if blank_ink or nothing:
                    status = "empty"
                    reasons.append("almost no ink on the page" if blank_ink else "nothing written was read")
                elif not sub.student_id:
                    status = "nostudent"
                    h = _header(readings)
                    reasons.append(f"read “{h}”, which matches no one on the list" if h
                                   else "no student ID or name was read")
                else:
                    flags = set()
                    if count[sub.student_id] > 1:
                        flags.add("duplicate")
                    if match.get("method") != "manual":
                        flags |= {f for f in MATCH_FLAGS if f in (match.get("flags") or [])}
                    status = "match" if flags else "ok"
                    reasons += [MATCH_FLAG_TEXT[f] for f in MATCH_FLAGS if f in flags]
            else:  # a later page of a multi-page sheet
                status = "empty" if blank_ink else "ok"
                if blank_ink:
                    reasons.append("almost no ink on the page")
            fi, page_no = _locate(files, int(pg.get("pdf_page", 0)))
            sid = sub.student_id
            out[fi]["pages"].append({
                "page": page_no, "sub_id": sub.id, "sheet": sub.sheet_index + 1, "sheet_page": k,
                "of_sheet": len(pages), "student_id": sid, "name": names.get(sid, "") if sid else "",
                "status": status, "reasons": reasons, "header": _header(readings), "ink": ink,
                "reviewed": sub.reviewed,
            })
    for f in out:
        f["pages"].sort(key=lambda p: p["page"])
        f["count"] = f["pages"][-1]["page"] if f["pages"] else 0
    return out


def course_pages(s: Session, sessions: list[Any], course_dir: Path | None) -> dict[str, Any]:
    """All graded dates' source PDFs with their pages, and the pages to look at."""
    pdfs: list[dict] = []
    for st in sessions:
        if not (st.graded and st.exam_id):
            continue
        exam = s.get(dbm.Exam, st.exam_id)
        if exam is None:
            continue
        names = {x.student_id: x.name for x in s.exec(select(dbm.Student).where(dbm.Student.exam_id == exam.id))}
        pdfs += exam_pages(s, exam, st.session, course_dir, names)
    issues = [dict(p, pdf=f["name"], session=f["session"], exam_id=f["exam_id"])
              for f in pdfs for p in f["pages"] if p["status"] != "ok"]
    counts = {k: sum(1 for p in issues if p["status"] == k) for k in ("empty", "nostudent", "match")}
    return {"pdfs": pdfs, "issues": issues, "counts": counts,
            "total": sum(len(f["pages"]) for f in pdfs)}


def warm_ink_cache(db_path: str | Path) -> None:
    """Measure the ink of every page image that has no stored measure (older runs), so the
    first page view after a restart doesn't wait for it. Meant for a background thread."""
    try:
        engine = dbm.get_engine(db_path)
        with Session(engine) as s:
            paths = [pg.get("path", "") for pj in s.exec(select(Submission.pages_json)).all()
                     for pg in (json.loads(pj or "[]") or []) if pg.get("ink") is None]
        for path in paths:
            page_ink(path)
    except Exception:  # noqa: BLE001 - only a warm-up
        log.exception("warming the page ink cache failed")
