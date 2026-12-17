"""Review dashboard: inspect and correct OCR readings, grades and roster matches.

Server-rendered Jinja2 pages plus a small vanilla-JS layer (static/app.js) that
POSTs JSON to /api/... for keyboard-driven actions. Works fully offline.

Every manual change goes through `_set` / `_regrade`, which call
`db.record_change` with the old and new value.
"""

from __future__ import annotations

import csv
import difflib
import importlib
import io
import json
import logging
import re
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from PIL import Image, ImageDraw
from sqlmodel import Session, select
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from autograde import db as dbm
from autograde import grading, ingest
from autograde.db import Answer, ChangeLog, Exam, Student, Submission
from autograde.models import FLAGS, AnswerReading, ExamSpec, PageImage, QuestionSpec

from .auth import install as install_auth
from .jobs import JobBusy, JobRunner, job_label
from .answerbook import exam_answerbook
from .pdfpages import course_pages, warm_ink_cache

HERE = Path(__file__).parent
log = logging.getLogger(__name__)
DEFAULT_INPUT_ROOT = "input-data"  # same as autograde.sources.DEFAULT_ROOT (relative to the cwd)
EPS = 1e-9

STATUS_ICON = {"correct": "✓", "partial": "◐", "wrong": "✗", "review": "?"}
STATUS_LABEL = {"correct": "Correct", "partial": "Partial", "wrong": "Wrong", "review": "Needs check"}

# The one flag -> plain-words mapping. `describe_flag` adds specifics (which answer
# was nearly matched, what the hedge said) to these base labels.
FLAG_LABEL = {
    "reader_disagree": "readers disagree",
    "low_confidence": "low confidence",
    "blank": "blank",
    "near_miss": "near-miss",
    "hedged": "hedged",
    "crossed_out": "crossed out",
    "multiple_answers": "several answers written",
    "unparseable": "can't be read as an answer",
    "missing": "not found on the sheet",
    "other_language": "answered in another language: possible translation",
    "typo": "small misspelling, counted correct",
    "reread_changed": "reading changed after re-read; previous correction not carried over",
    # student-match problems (sheet level)
    "unmatched": "no matching student",
    "low_score": "unclear match to student",
    "id_name_conflict": "ID and name disagree",
    "not_best_match": "sheet not given its best-matching student",
    "duplicate": "two sheets for one student",
}
MATCH_FLAGS = ("low_score", "id_name_conflict", "duplicate", "not_best_match")
# Answer flags set outside the grader (by a re-read). A bulk regrade (key change,
# "Regrade all") recomputes flags from the readings, so these are carried over
# and keep the answer in "needs check" until a person acts on it.
STICKY_FLAGS = ("reread_changed",)
# flags offered in the review filter: the grader's vocabulary plus the sticky ones
UI_FLAGS = [*FLAGS, *(f for f in STICKY_FLAGS if f not in FLAGS)]

MAX_UPLOAD = 200 * 1024 * 1024  # bytes
PDF_MAGIC = b"%PDF-"


# ------------------------------------------------------------------ helpers

def fmt_pts(v: float | None) -> str:
    if v is None:
        return ""
    return str(int(round(v))) if abs(v - round(v)) < 1e-6 else f"{v:.2f}".rstrip("0").rstrip(".")


def points_kind(a: Answer) -> str:
    if a.max_points > 0 and a.points >= a.max_points - EPS:
        return "correct"
    return "partial" if a.points > EPS else "wrong"


def describe_flag(flag: str, q: QuestionSpec | None, a: Answer, readings: list[dict]) -> str:
    base = FLAG_LABEL.get(flag, flag.replace("_", " "))
    if flag == "near_miss":
        auto = a.auto
        if auto and auto.matched_answer:
            return f"near-miss of ‘{auto.matched_answer}’"
    elif flag == "hedged":
        hs = [h for r in readings for h in (r.get("hedges") or [])]
        if hs:
            return "hedged: " + ", ".join(dict.fromkeys(hs))
    elif flag == "crossed_out":
        xs = [x for r in readings for x in (r.get("crossed_out") or [])]
        if xs:
            return "crossed out: " + ", ".join(dict.fromkeys(xs))
    elif flag == "multiple_answers" and q is not None and q.type == "choice":
        return "several choices circled"
    elif flag == "unparseable" and q is not None:
        return {"number": "can't be read as a number", "choice": "can't be read as a choice"}.get(q.type, base)
    elif flag == "typo":
        auto = a.auto
        if auto and auto.matched_answer:
            return f"small misspelling, counted as \u2018{auto.matched_answer}\u2019"
    elif flag == "other_language":
        lang = "Korean" if re.search(r"[\uac00-\ud7a3\u3131-\u318e]", a.final_text or "") else "another language"
        return f"answered in {lang}: possible translation"
    elif flag == "low_confidence":
        low = [r.get("reader") for r in readings if r.get("confidence") == "low" and r.get("reader")]
        if low:
            return "low confidence (" + ", ".join(low) + ")"
    return base


_CIRCLED = "①②③④⑤⑥⑦⑧⑨⑩"


def choice_option(q: QuestionSpec | None, answer: str) -> str | None:
    """Option text for a choice answer like "2", "(2)" or "②", when the question lists options."""
    if q is None or q.type != "choice" or not q.options:
        return None
    a = (answer or "").strip()
    idx = None
    if a and a[0] in _CIRCLED:
        idx = _CIRCLED.index(a[0])
    else:
        m = re.fullmatch(r"\(?\s*(\d+)\s*\)?\.?", a)
        if m:
            idx = int(m.group(1)) - 1
    if idx is None:
        return None
    marker = _CIRCLED[idx] if idx < len(_CIRCLED) else None
    for o in q.options:  # prefer an option that starts with the same circled number
        if marker and o.strip().startswith(marker):
            return o.strip()
    return q.options[idx].strip() if 0 <= idx < len(q.options) else None


def matched_answer(a: Answer) -> str | None:
    """The accepted answer the student's answer matched, if it was graded correct."""
    auto = a.auto
    if auto and auto.auto_correct and auto.matched_answer:
        return auto.matched_answer
    return None


def typo_target(a: Answer) -> str | None:
    """The accepted answer a typo-tolerant grade matched, when the answer carries the typo flag."""
    if "typo" not in a.flags:
        return None
    auto = a.auto
    return auto.matched_answer if auto and auto.matched_answer else None


def typo_diff(text: str, target: str) -> Markup:
    """Student text and matched answer with the differing letters wrapped in <mark>."""
    text, target = text or "", target or ""
    fold = text.lower() != target.lower()  # case-only typos compare case-sensitively
    sm = difflib.SequenceMatcher(None, text.lower() if fold else text, target.lower() if fold else target,
                                 autojunk=False)
    left, right = [], []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        a_seg, b_seg = str(escape(text[i1:i2])), str(escape(target[j1:j2]))
        if tag == "equal":
            left.append(a_seg)
            right.append(b_seg)
            continue
        left.append(f"<mark>{a_seg}</mark>" if a_seg else '<mark class="gap" title="missing letter">\u2038</mark>')
        if b_seg:
            right.append(f"<mark>{b_seg}</mark>")
    return Markup(f'<span class="diff-student">{"".join(left)}</span> <span class="diff-arrow">\u2192</span> '
                  f'<span class="diff-key">{"".join(right)}</span>')


def render_md(text: str | None) -> Markup:
    """Very small markdown subset: paragraphs, line breaks, **bold**, *italic*, `code`."""
    if not text:
        return Markup("")
    out = []
    for para in re.split(r"\n\s*\n", str(escape(text))):
        para = re.sub(r"`([^`]+)`", r"<code>\1</code>", para)
        para = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", para)
        para = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<em>\1</em>", para)
        out.append("<p>" + para.replace("\n", "<br>") + "</p>")
    return Markup("".join(out))


def _norm(s: str) -> str:
    return " ".join((s or "").strip().lower().split())


def pages_of(sub: Submission) -> list[PageImage]:
    return [PageImage.model_validate(p) for p in json.loads(sub.pages_json or "[]")]


def answer_readings(a: Answer) -> list[dict]:
    try:
        rs = json.loads(a.readings_json or "[]")
    except json.JSONDecodeError:
        return []
    return [r for r in rs if isinstance(r, dict)]


X_PAD = 0.015  # margin around the reader's horizontal extent; positions are approximate
X_MIN = 0.06   # never draw a box narrower than this (fraction of page width)


def answer_x(a: Answer) -> tuple[float, float] | None:
    """Horizontal extent of an answer (fractions of page width), padded, from the first
    reading on the answer's page that gives one; None: draw the whole line."""
    for r in answer_readings(a):
        x0, x1 = r.get("x_left"), r.get("x_right")
        if not (isinstance(x0, (int, float)) and isinstance(x1, (int, float))) or r.get("page", a.page) != a.page:
            continue
        x0, x1 = sorted((max(0.0, min(1.0, x0)), max(0.0, min(1.0, x1))))
        x0, x1 = max(0.0, x0 - X_PAD), min(1.0, x1 + X_PAD)
        if x1 - x0 < X_MIN:
            grow = (X_MIN - (x1 - x0)) / 2
            x0, x1 = max(0.0, x0 - grow), min(1.0, x1 + grow)
        return x0, x1
    return None


def xstyle(a: Answer) -> str:
    """CSS for an overlay's horizontal extent ("" = full width), appended to its top/height."""
    x = answer_x(a)
    return f";left:{x[0] * 100:.2f}%;width:{(x[1] - x[0]) * 100:.2f}%" if x else ""


FOCUS_CTX = 0.2   # page width kept on each side of the answer in a focused thumbnail
FOCUS_MIN = 0.5   # a focused thumbnail shows at least this much of the page width


def focus_view(a: Answer) -> dict[str, Any] | None:
    """A thumbnail around one answer (course Answers tab): the vertical crop, cut sideways
    to the answer plus some context, and where the answer's box sits in it (percent).
    None: the answer has no position, the thumbnail is the whole page and has no box."""
    b = crop_bounds(a)
    if b is None:
        return None
    y0, y1 = b
    top, bot = sorted((max(0.0, min(1.0, a.y_top)), max(0.0, min(1.0, a.y_bottom))))
    x = answer_x(a)
    ax0, ax1 = x if x else (0.0, 1.0)
    cx0, cx1 = max(0.0, ax0 - FOCUS_CTX), min(1.0, ax1 + FOCUS_CTX)
    if cx1 - cx0 < FOCUS_MIN:
        grow = FOCUS_MIN - (cx1 - cx0)
        cx0 = max(0.0, cx0 - grow / 2)
        cx1 = min(1.0, cx0 + FOCUS_MIN)
        cx0 = max(0.0, cx1 - FOCUS_MIN)
    q = f"&x0={cx0:.4f}&x1={cx1:.4f}" if x and (cx0 > 0 or cx1 < 1) else ""
    if not q:
        cx0, cx1 = 0.0, 1.0
    pc = lambda v, lo, hi: (v - lo) / (hi - lo) * 100  # noqa: E731
    style = (f"top:{pc(top, y0, y1):.2f}%;height:{(bot - top) / (y1 - y0) * 100:.2f}%"
             + (f";left:{pc(ax0, cx0, cx1):.2f}%;width:{(ax1 - ax0) / (cx1 - cx0) * 100:.2f}%" if x else ""))
    return {"q": q, "style": style, "box": bool(x)}


def crop_bounds(a: Answer) -> tuple[float, float] | None:
    """Vertical crop (fractions of page height) around an answer, with generous margin."""
    if a.y_top is None or a.y_bottom is None:
        return None
    top, bot = sorted((max(0.0, min(1.0, a.y_top)), max(0.0, min(1.0, a.y_bottom))))
    span = bot - top
    pad = max(0.04, span * 0.6)
    y0, y1 = max(0.0, top - pad), min(1.0, bot + pad)
    if y1 - y0 < 0.14:  # never show a sliver; positions are approximate
        grow = (0.14 - (y1 - y0)) / 2
        y0, y1 = max(0.0, y0 - grow), min(1.0, y1 + grow)
    return y0, y1


def accepted_answers(s: Session, exam_id: str) -> dict[int, bool]:
    """Latest "accepted" marker per answer id, from the ChangeLog."""
    rows = s.exec(select(ChangeLog.entity_id, ChangeLog.new).where(
        ChangeLog.exam_id == exam_id, ChangeLog.entity == "answer", ChangeLog.field == "accepted")
        .order_by(ChangeLog.id)).all()
    out: dict[int, bool] = {}
    for eid, new in rows:
        try:
            out[int(eid)] = new == "true"
        except ValueError:
            pass
    return out


def is_resolved(a: Answer, accepted: dict[int, bool]) -> bool:
    return bool(a.points_overridden or a.text_overridden or accepted.get(a.id))


class ExamData:
    """Everything about one exam, loaded once per request."""

    def __init__(self, s: Session, exam: Exam):
        self.exam = exam
        self.spec: ExamSpec = exam.spec
        self.questions = self.spec.questions
        self.qmap = {q.id: q for q in self.questions}
        self.qorder = {q.id: i for i, q in enumerate(self.questions)}
        self.students = list(s.exec(select(Student).where(Student.exam_id == exam.id)
                                    .order_by(Student.student_id)))
        self.name_of = {st.student_id: st.name for st in self.students}
        self.subs = dbm.submissions_for(s, exam.id)
        self.sub_by_id = {sub.id: sub for sub in self.subs}
        ids = [sub.id for sub in self.subs]
        answers = list(s.exec(select(Answer).where(Answer.submission_id.in_(ids)))) if ids else []
        self.answers_by_sub: dict[int, list[Answer]] = defaultdict(list)
        for a in answers:
            self.answers_by_sub[a.submission_id].append(a)
        for lst in self.answers_by_sub.values():
            lst.sort(key=lambda a: (self.qorder.get(a.question, 999), a.question))
        self.answers = answers
        self.subs_of_student: dict[str, list[Submission]] = defaultdict(list)
        for sub in self.subs:
            if sub.student_id:
                self.subs_of_student[sub.student_id].append(sub)
        self.max_total = sum(q.points for q in self.questions)
        self.accepted = accepted_answers(s, exam.id)

    # An answer is open ("needs check") when the auto-grade said review and no human
    # has acted on it yet. Acting = an override (text or points) or an "accepted" log
    # row. Answer.status itself stays the grade outcome.
    def resolved(self, a: Answer) -> bool:
        return is_resolved(a, self.accepted)

    def is_open(self, a: Answer) -> bool:
        return a.status == "review" and not self.resolved(a)

    def kind(self, a: Answer) -> str:
        return "review" if self.is_open(a) else points_kind(a)

    def reasons(self, a: Answer) -> list[str]:
        """Flags in plain words. "typo" is left out: it is shown as its own calm marker."""
        rs = answer_readings(a)
        return [describe_flag(f, self.qmap.get(a.question), a, rs) for f in a.flags if f != "typo"]

    def typo_count(self, sub: Submission) -> int:
        return sum(1 for a in self.answers_by_sub.get(sub.id, []) if typo_target(a))

    def match_issues(self, sub: Submission) -> list[str]:
        """Student-match problems on a sheet that still need a human look."""
        if not sub.student_id:
            return [FLAG_LABEL["unmatched"]]
        out = []
        if len(self.subs_of_student.get(sub.student_id, [])) > 1:
            out.append(FLAG_LABEL["duplicate"])
        m = sub.match
        if m and m.method != "manual":
            out += [FLAG_LABEL[f] for f in MATCH_FLAGS if f in m.flags and FLAG_LABEL[f] not in out]
        return out

    def total(self, sub: Submission) -> float:
        return sum(a.points for a in self.answers_by_sub.get(sub.id, []))

    def open_count(self, sub: Submission) -> int:
        return sum(1 for a in self.answers_by_sub.get(sub.id, []) if self.is_open(a))

    def checks(self, sub: Submission) -> int:
        """Open answers plus student-match problems on one sheet."""
        return self.open_count(sub) + len(self.match_issues(sub))

    def sub_label(self, sub: Submission) -> str:
        if sub.student_id:
            return f"{self.name_of.get(sub.student_id, '?')} ({sub.student_id})"
        return f"Unmatched sheet {sub.sheet_index + 1}"

    def primary_sub(self, student_id: str) -> Submission | None:
        subs = self.subs_of_student.get(student_id) or []
        return subs[0] if subs else None


def histogram_svg(values: list[float], max_total: float, width: int = 260, height: int = 70) -> Markup:
    if max_total <= 0:
        return Markup("")
    if max_total <= 25 and all(abs(v - round(v)) < 1e-6 for v in values):
        edges = [float(i) for i in range(int(round(max_total)) + 1)]
        labels = [fmt_pts(e) for e in edges]
        counts = Counter(int(round(v)) for v in values)
        bins = [counts.get(i, 0) for i in range(len(edges))]
    else:
        n = 10
        step = max_total / n
        bins = [0] * n
        for v in values:
            bins[min(n - 1, max(0, int(v / step)))] += 1
        labels = [f"{fmt_pts(i * step)}–{fmt_pts((i + 1) * step)}" for i in range(n)]
    top = max(bins) or 1
    nb = len(bins)
    gap = 2
    plot_h = height - 16
    bw = (width - gap * (nb - 1)) / nb
    parts = [f'<svg class="hist" viewBox="0 0 {width} {height}" width="{width}" height="{height}" '
             f'role="img" aria-label="Score distribution">']
    for i, c in enumerate(bins):
        h = (c / top) * (plot_h - 2) if c else 0
        x = i * (bw + gap)
        parts.append(f'<rect x="{x:.1f}" y="{plot_h - h:.1f}" width="{bw:.1f}" height="{max(h, 1):.1f}" '
                     f'class="{"bar" if c else "bar0"}"><title>{escape(labels[i])} pts: {c}</title></rect>')
    parts.append(f'<line x1="0" x2="{width}" y1="{plot_h + .5}" y2="{plot_h + .5}" class="axis"/>')
    parts.append(f'<text x="0" y="{height - 2}" class="tick">0</text>')
    parts.append(f'<text x="{width}" y="{height - 2}" class="tick" text-anchor="end">{fmt_pts(max_total)}</text>')
    parts.append("</svg>")
    return Markup("".join(parts))


def exam_stats(d: ExamData) -> dict[str, Any]:
    totals = [d.total(sub) for sub in d.subs]
    qstats = []
    for q in d.questions:
        ans = [a for a in d.answers if a.question == q.id]
        n = len(ans)
        kinds = Counter(d.kind(a) for a in ans)
        # accuracy counts only decided answers; open checks are shown separately
        decided = [a for a in ans if not d.is_open(a) and a.max_points > 0]
        acc = (sum(a.points / a.max_points for a in decided) / len(decided)) if decided else None
        wrong = Counter(_norm(a.final_text) for a in ans if d.kind(a) == "wrong" and _norm(a.final_text))
        qstats.append({
            "q": q, "n": n, "decided": len(decided), "acc": acc, "kinds": kinds,
            "top_wrong": wrong.most_common(3), "open": kinds.get("review", 0),
            "typos": sum(1 for a in ans if typo_target(a)),
            "suspect": len(decided) >= 3 and acc is not None and acc < 0.4,
        })
    open_subs = [sub for sub in d.subs if d.open_count(sub)]
    match_subs = [sub for sub in d.subs if d.match_issues(sub)]
    return {
        "sheets": len(d.subs),
        "reviewed": sum(1 for sub in d.subs if sub.reviewed),
        "open": sum(1 for a in d.answers if d.is_open(a)),
        "open_sheets": len(open_subs),
        "match_issues": len(match_subs),
        "unmatched": sum(1 for sub in d.subs if not sub.student_id),
        "missing": sum(1 for st in d.students if st.student_id not in d.subs_of_student),
        "roster": len(d.students),
        "mean": statistics.fmean(totals) if totals else None,
        "median": statistics.median(totals) if totals else None,
        "max_total": d.max_total,
        "hist": histogram_svg(totals, d.max_total),
        "qstats": qstats,
    }


# ------------------------------------------------------------------ students workspace data

STATUS_RANK = {"check": 0, "done": 1, "missing": 2}


def student_row(d: ExamData, st: Student) -> dict[str, Any]:
    subs = d.subs_of_student.get(st.student_id, [])
    sub = subs[0] if subs else None
    open_n = sum(d.open_count(x) for x in subs)
    issues = list(dict.fromkeys(i for x in subs for i in d.match_issues(x)))
    checks = open_n + len(issues)
    return {"key": f"st:{st.student_id}", "query": urlencode({"sid": st.student_id}),
            "st": st, "name": st.name, "ident": st.student_id, "subs": subs, "sub": sub,
            "score": d.total(sub) if sub else None, "open": open_n, "issues": issues, "checks": checks,
            "typos": sum(d.typo_count(x) for x in subs),
            "status": "missing" if not sub else ("check" if checks else "done"),
            "reviewed": bool(subs) and all(x.reviewed for x in subs), "unmatched": False}


def unmatched_row(d: ExamData, sub: Submission) -> dict[str, Any]:
    m = sub.match
    open_n = d.open_count(sub)
    header = sub.readings[0] if sub.readings else None
    return {"key": f"sub:{sub.id}", "query": urlencode({"s": sub.id}), "st": None,
            "name": f"Sheet {sub.sheet_index + 1}", "ident": (header.name_text + " " + header.student_id_text).strip()
            if header else "", "subs": [sub], "sub": sub, "score": d.total(sub), "open": open_n,
            "issues": [FLAG_LABEL["unmatched"]], "checks": open_n + 1, "status": "check",
            "typos": d.typo_count(sub),
            "reviewed": sub.reviewed, "unmatched": True,
            "cands": [(cid, sc, d.name_of.get(cid, "?")) for cid, sc in (m.candidates if m else [])],
            "headers": [(r.reader, r.student_id_text, r.name_text) for r in sub.readings]}


def workspace_rows(d: ExamData) -> tuple[list[dict], list[dict]]:
    rows = [student_row(d, st) for st in d.students]
    rows.sort(key=lambda r: (STATUS_RANK[r["status"]], r["ident"]))
    return rows, [unmatched_row(d, sub) for sub in d.subs if not sub.student_id]


def row_counts(rows: list[dict], unmatched: list[dict]) -> dict[str, int]:
    c = Counter(r["status"] for r in rows + unmatched)
    return {"all": len(rows) + len(unmatched), "check": c.get("check", 0), "done": c.get("done", 0),
            "missing": c.get("missing", 0), "typo": sum(1 for r in rows + unmatched if r["typos"])}


# ------------------------------------------------------------------ course gradebook

def _pct(num: float, den: float) -> float | None:
    return 100.0 * num / den if den > EPS else None


def course_roster(folder: Path) -> list[tuple[str, str]]:
    """(student_id, name) of the course folder's student-list.md in list order, first
    occurrence of an ID wins; [] when the file is missing or unreadable."""
    try:
        from autograde.course import STUDENT_LIST_NAME, parse_student_list
        path = next((p for p in folder.iterdir() if p.is_file() and p.name.lower() == STUDENT_LIST_NAME), None)
        if path is None:
            return []
        entries = parse_student_list(path.read_text(encoding="utf-8"))
    except (ImportError, OSError, UnicodeDecodeError, ValueError):
        return []
    out: dict[str, str] = {}
    for e in entries:
        out.setdefault(e.student_id, e.name)
    return list(out.items())


def course_gradebook(s: Session, sessions: list[Any], course_list: list[tuple[str, str]] | None = None
                     ) -> dict[str, Any]:
    """One row per student, one column per graded date of a course.

    `sessions` are the course's SessionStates in answer-key order; graded ones become
    columns. `course_list` is the course folder's student-list.md as (student_id, name)
    (course_roster). Rows: the students of course_list in list order, then those on the
    last graded date's list (in list order), then anyone else with a sheet on some date;
    with no graded date, just course_list. "off list" is "not on the current list":
    course_list when there is one, else the last graded date's list. Everything is loaded
    with a handful of queries over all the course's exams (no per-exam or per-cell queries).

    A cell is "sheet" (points of the student's first sheet; checks = open answers plus
    student-match problems, as in the students workspace), "missing" (on that date's
    list, no sheet: counts as 0 in pct_all) or "na" (not on that date's list, no sheet:
    not counted at all)."""
    wanted = [x for x in sessions if getattr(x, "graded", False) and getattr(x, "exam_id", None)]
    ids = [x.exam_id for x in wanted]
    exams = {e.id: e for e in s.exec(select(Exam).where(Exam.id.in_(ids)))} if ids else {}
    cols = []
    for x in wanted:
        e = exams.get(x.exam_id)
        if e is None:
            continue
        try:
            spec = e.spec
            mx = sum(q.points for q in spec.questions)
        except ValueError:
            mx = 0.0
        cols.append({"session": x.session, "label": short_date(x.session), "exam_id": e.id,
                     "kind": (e.kind or getattr(x, "kind", "") or "").capitalize(),
                     "title": e.title, "max": mx, "i": len(cols)})
    ids = [c["exam_id"] for c in cols]
    course_list = course_list or []
    if not ids:  # nothing graded: the student list alone
        rows = [{"i": i, "sid": sid, "name": name, "off_list": False, "cells": [], "total": 0.0, "max_all": 0.0,
                 "max_taken": 0.0, "taken": 0, "avg_taken": None, "pct_all": None, "missing": 0, "checks": 0}
                for i, (sid, name) in enumerate(course_list)]
        return {"cols": cols, "rows": rows, "unmatched": [], "stats": {}, "n_open": 0, "n_missing": 0}

    roster: dict[str, dict[str, str]] = {eid: {} for eid in ids}
    for eid, sid, name in s.exec(select(Student.exam_id, Student.student_id, Student.name)
                                 .where(Student.exam_id.in_(ids)).order_by(Student.id)):
        roster[eid].setdefault(sid, name)
    subs = list(s.exec(select(Submission.id, Submission.exam_id, Submission.student_id,
                              Submission.sheet_index, Submission.match_json)
                       .where(Submission.exam_id.in_(ids))
                       .order_by(Submission.exam_id, Submission.sheet_index, Submission.id)))
    accepted: dict[int, bool] = {}
    for eid, new in s.exec(select(ChangeLog.entity_id, ChangeLog.new).where(
            ChangeLog.exam_id.in_(ids), ChangeLog.entity == "answer", ChangeLog.field == "accepted")
            .order_by(ChangeLog.id)):
        try:
            accepted[int(eid)] = new == "true"
        except ValueError:
            pass
    points: dict[int, float] = defaultdict(float)
    open_n: dict[int, int] = defaultdict(int)
    for aid, sub_id, pts, status, p_ov, t_ov in s.exec(
            select(Answer.id, Answer.submission_id, Answer.points, Answer.status,
                   Answer.points_overridden, Answer.text_overridden)
            .join(Submission, Submission.id == Answer.submission_id)
            .where(Submission.exam_id.in_(ids))):
        points[sub_id] += pts or 0.0
        if status == "review" and not (p_ov or t_ov or accepted.get(aid)):
            open_n[sub_id] += 1

    by_student: dict[tuple[str, str], list] = defaultdict(list)  # (exam, sid) -> subs in sheet order
    unmatched: dict[str, list] = defaultdict(list)
    for sub in subs:
        if sub.student_id:
            by_student[(sub.exam_id, sub.student_id)].append(sub)
        else:
            unmatched[sub.exam_id].append(sub)

    def match_issues(sub, n_subs: int) -> set[str]:
        """As ExamData.match_issues (by flag name)."""
        out = {"duplicate"} if n_subs > 1 else set()
        try:
            m = json.loads(sub.match_json or "{}") or {}
        except ValueError:
            m = {}
        if m.get("method") != "manual":
            out |= {f for f in MATCH_FLAGS if f in (m.get("flags") or [])}
        return out

    current = dict(course_list) or roster[ids[-1]]  # the list "off list" is measured against
    order = list(dict.fromkeys([sid for sid, _ in course_list] + list(roster[ids[-1]])))
    seen = set(order)
    extra = sorted({sid for (_, sid) in by_student} - seen)
    names: dict[str, str] = {}
    for eid in ids:  # the latest list a student is on gives the name
        names.update(roster[eid])
    names.update(course_list)

    rows = []
    for i, sid in enumerate(order + extra):
        cells = []
        total = max_all = max_taken = 0.0
        missing = checks = taken = 0
        for c in cols:
            eid = c["exam_id"]
            mine = by_student.get((eid, sid), [])
            if mine:
                sub = mine[0]
                pts = points.get(sub.id, 0.0)
                o = sum(open_n.get(x.id, 0) for x in mine)
                ch = o + len(set().union(*(match_issues(x, len(mine)) for x in mine)))
                cells.append({"state": "sheet", "exam_id": eid, "points": pts, "max": c["max"], "open": o,
                              "checks": ch, "sheets": len(mine)})
                total += pts
                max_all += c["max"]
                max_taken += c["max"]
                checks += ch
                taken += 1
            elif sid in roster[eid]:
                cells.append({"state": "missing", "exam_id": eid, "max": c["max"]})
                max_all += c["max"]
                missing += 1
            else:
                cells.append({"state": "na", "exam_id": eid, "max": c["max"]})
        rows.append({"i": i, "sid": sid, "name": names.get(sid, "?"), "off_list": sid not in current,
                     "cells": cells, "total": total, "max_all": max_all, "max_taken": max_taken,
                     "taken": taken, "avg_taken": _pct(total, max_taken) if taken else None,
                     "pct_all": _pct(total, max_all), "missing": missing, "checks": checks})

    def mean_median(vals: list[float]) -> tuple[float | None, float | None]:
        return (statistics.fmean(vals), statistics.median(vals)) if vals else (None, None)

    for c in cols:
        vals = [r["cells"][c["i"]]["points"] for r in rows if r["cells"][c["i"]]["state"] == "sheet"]
        c["n"] = len(vals)
        c["mean"], c["median"] = mean_median(vals)
    stats = {}
    for k in ("total", "avg_taken", "pct_all"):
        vals = [r[k] for r in rows if r[k] is not None and (k != "total" or r["taken"])]
        stats[k] = mean_median(vals)
    um = [{"col": c, "sheets": [{"id": sub.id, "sheet": sub.sheet_index + 1, "points": points.get(sub.id, 0.0),
                                 "open": open_n.get(sub.id, 0)} for sub in unmatched.get(c["exam_id"], [])]}
          for c in cols if unmatched.get(c["exam_id"])]
    return {"cols": cols, "rows": rows, "unmatched": um, "stats": stats,
            "n_open": sum(1 for r in rows if r["checks"]), "n_missing": sum(1 for r in rows if r["missing"])}


def gradebook_csv(gb: dict[str, Any]) -> bytes:
    """The gradebook as CSV (UTF-8 with BOM, for Excel): the page's columns."""
    buf = io.StringIO()
    w = csv.writer(buf)
    pct = lambda v: "" if v is None else f"{v:.1f}"  # noqa: E731
    w.writerow(["student_id", "name"]
               + [f"{c['session']} ({c['kind'].lower() or 'quiz'}, max {fmt_pts(c['max'])})" for c in gb["cols"]]
               + ["total", "max_total", "avg_pct_taken", "pct_of_all_graded", "missing_sheets", "open_checks"])
    for r in gb["rows"]:
        w.writerow([r["sid"], r["name"]]
                   + [fmt_pts(x["points"]) if x["state"] == "sheet" else "" for x in r["cells"]]
                   + ([fmt_pts(r["total"]), fmt_pts(r["max_all"]), pct(r["avg_taken"]), pct(r["pct_all"]),
                       r["missing"], r["checks"]] if gb["cols"] else ["", "", "", "", "", ""]))
    return ("﻿" + buf.getvalue()).encode("utf-8")


def answer_view(d: ExamData, a: Answer) -> dict[str, Any]:
    bounds = crop_bounds(a)
    band = None
    if bounds:
        y0, y1 = bounds
        band = {"top": (a.y_top - y0) / (y1 - y0) * 100, "height": (a.y_bottom - a.y_top) / (y1 - y0) * 100}
    return {"a": a, "q": d.qmap.get(a.question), "kind": d.kind(a), "open": d.is_open(a),
            "resolved": d.resolved(a), "reasons": d.reasons(a), "readers": answer_readings(a),
            "band": band, "accept_kind": points_kind(a) if d.is_open(a) else None, "verdict": points_kind(a),
            "typo_target": typo_target(a)}


def student_detail(d: ExamData, sid: str | None = None, sub_id: int | None = None) -> dict[str, Any]:
    """Everything the workspace main pane shows for one roster student or one sheet."""
    sub = None
    if sub_id is not None:
        sub = d.sub_by_id.get(sub_id)
        if sub is None:
            raise HTTPException(404, "sheet not found")
        sid = sub.student_id
    student = next((st for st in d.students if st.student_id == sid), None) if sid else None
    if sid and student is None and sub is None:
        raise HTTPException(404, f"student {sid} is not on the roster")
    subs = d.subs_of_student.get(sid, []) if sid else ([sub] if sub else [])
    if sub is None and subs:
        sub = subs[0]
    row = student_row(d, student) if student else (unmatched_row(d, sub) if sub else None)
    pages = pages_of(sub) if sub else []
    return {
        "key": row["key"] if row else "", "row": row, "student": student, "sub": sub, "subs": subs,
        "pages": pages, "page_v": [_page_version(pg.path) for pg in pages],
        "answers": [answer_view(d, a) for a in d.answers_by_sub.get(sub.id, [])] if sub else [],
        "total": d.total(sub) if sub else None, "match": sub.match if sub else None,
        "readings": sub.readings if sub else [], "match_issues": d.match_issues(sub) if sub else [],
        "open_n": d.open_count(sub) if sub else 0,
        "free_sheets": [unmatched_row(d, x) for x in d.subs if not x.student_id] if not sub else [],
        "taken": set(d.subs_of_student),
    }


# ------------------------------------------------------------------ mutations (all logged)

def _set(s: Session, exam_id: str, entity: str, obj: Any, field: str, new: Any, note: str = "") -> bool:
    old = getattr(obj, field)
    if old == new:
        return False
    dbm.record_change(s, exam_id=exam_id, entity=entity, entity_id=obj.id, field=field,
                      old=old, new=new, note=note)
    setattr(obj, field, new)
    s.add(obj)
    return True


def _grade(a: Answer, q: QuestionSpec, nmd: int):
    """Regrade from the readers' readings, or from the corrected text if a human edited it."""
    if not a.text_overridden:
        rs = []
        for r in answer_readings(a):
            try:
                rs.append(AnswerReading.model_validate({**r, "question": r.get("question") or q.id}))
            except Exception:
                rs = []
                break
        if rs:
            return grading.grade_question(q, rs, nmd)
    return grading.grade_text(q, a.final_text, nmd)


_GRADE_FIELDS = ("final_text", "points", "status", "flags_json", "max_points")


def _regrade(s: Session, exam_id: str, a: Answer, q: QuestionSpec, nmd: int, note: str,
             sticky: bool = False) -> bool:
    """Regrade one answer via db.apply_grade (which keeps human overrides); log what changed.

    sticky=True (bulk regrades) keeps STICKY_FLAGS and their "review" status."""
    before = {f: getattr(a, f) for f in _GRADE_FIELDS}
    keep = [f for f in a.flags if f in STICKY_FLAGS] if sticky else []
    dbm.apply_grade(a, _grade(a, q, nmd))
    if keep and not a.points_overridden:
        a.flags_json = json.dumps([*a.flags, *(f for f in keep if f not in a.flags)])
        a.status = "review"
    changed = False
    for f in _GRADE_FIELDS:
        if getattr(a, f) != before[f]:
            dbm.record_change(s, exam_id=exam_id, entity="answer", entity_id=a.id, field=f,
                              old=before[f], new=getattr(a, f), note=note)
            changed = True
    s.add(a)
    return changed


def regrade_question(s: Session, exam: Exam, spec: ExamSpec, qid: str, note: str) -> tuple[int, int]:
    q = next(q for q in spec.questions if q.id == qid)
    sub_ids = [sub.id for sub in dbm.submissions_for(s, exam.id)]
    if not sub_ids:
        return 0, 0
    answers = s.exec(select(Answer).where(Answer.submission_id.in_(sub_ids), Answer.question == qid)).all()
    changed = sum(_regrade(s, exam.id, a, q, spec.near_miss_distance, note, sticky=True) for a in answers)
    return len(answers), changed


def regrade_exam(s: Session, exam: Exam, note: str = "regrade all") -> tuple[int, int]:
    """Regrade every question from the stored readings against the current key (keeps manual scores)."""
    spec = exam.spec
    n = changed = 0
    for qid in dict.fromkeys(q.id for q in spec.questions):
        a, c = regrade_question(s, exam, spec, qid, note=note)
        n += a
        changed += c
    return n, changed


# ------------------------------------------------------------------ source PDF and re-read

def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _local(dt: datetime | None) -> str:
    return dt.astimezone().strftime("%Y-%m-%d %H:%M %Z").strip() if dt else ""


def pdf_status(s: Session, exam: Exam, subs: list[Submission]) -> dict[str, Any]:
    """The exam's PDF and whether it changed since the sheets were last read.

    "Last read" is the newest of: exam creation, the last finished re-read job in
    the ChangeLog, and the newest page image (re-written by every ingest)."""
    path = exam.pdf_path or ""
    p = Path(path) if path else None
    mtime = None
    if p is not None:
        try:
            if p.is_file():
                mtime = datetime.fromtimestamp(p.stat().st_mtime, timezone.utc)
        except OSError:
            pass
    seen: list[datetime] = [_utc(exam.created_at)] if exam.created_at else []
    ts = s.exec(select(ChangeLog.ts).where(
        ChangeLog.exam_id == exam.id, ChangeLog.entity == "exam", ChangeLog.field == "reread_job",
        ChangeLog.new == "done").order_by(ChangeLog.id.desc())).first()
    if ts:
        seen.append(_utc(ts))
    for sub in subs:
        for pg in pages_of(sub):
            try:
                seen.append(datetime.fromtimestamp(Path(pg.path).stat().st_mtime, timezone.utc))
            except OSError:
                pass
    last = max(seen) if seen else None
    return {"path": path, "name": p.name if p else "", "exists": mtime is not None,
            "mtime": _local(mtime), "last_read": _local(last),
            "changed": bool(mtime and last and mtime > last + timedelta(seconds=1))}


def upload_dir(db_path: str | Path, exam_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", exam_id).lstrip(".") or "exam"
    return Path(db_path).parent / "uploads" / safe


async def save_pdf_upload(request: Request, dest_dir: Path) -> Path | None:
    """Stream an optional multipart "pdf" file to dest_dir/<UTC timestamp>.pdf (see receive_pdf_upload)."""
    return (await receive_pdf_upload(request, dest_dir))[0]


async def receive_pdf_upload(request: Request, dest_dir: Path) -> tuple[Path | None, dict[str, str]]:
    """Stream an optional multipart "pdf" file to dest_dir/<UTC timestamp>.pdf.

    Returns (path or None when no file was sent, the form's text fields). Rejects
    non-PDFs (400) and files over MAX_UPLOAD (413), aborting the transfer once the
    limit is passed. The client's filename is never used."""
    ctype = request.headers.get("content-type", "")
    if ctype.startswith("application/x-www-form-urlencoded"):  # text fields only (e.g. force=1)
        form = await request.form()
        return None, {k: v for k, v in form.multi_items() if isinstance(v, str)}
    if not ctype.startswith("multipart/form-data"):
        return None, {}
    slack = 1024 * 1024  # multipart headers and boundaries
    clen = request.headers.get("content-length", "")
    if clen.isdigit() and int(clen) > MAX_UPLOAD + slack:
        raise HTTPException(413, f"The PDF is larger than {MAX_UPLOAD // (1024 * 1024)} MB")

    async def limited():
        n = 0
        async for chunk in request.stream():
            n += len(chunk)
            if n > MAX_UPLOAD + slack:
                raise HTTPException(413, f"The PDF is larger than {MAX_UPLOAD // (1024 * 1024)} MB")
            yield chunk

    try:
        form = await MultiPartParser(request.headers, limited(), max_files=1, max_fields=10).parse()
    except MultiPartException as e:
        raise HTTPException(400, f"Could not read the upload: {e.message}")
    tmp: Path | None = None
    fields = {k: v for k, v in form.multi_items() if isinstance(v, str)}
    try:
        up = form.get("pdf")
        if not isinstance(up, UploadFile):
            return None, fields
        head = await up.read(len(PDF_MAGIC))
        if not head and not up.filename:
            return None, fields  # empty file field: nothing chosen
        if head != PDF_MAGIC:
            raise HTTPException(400, "That file is not a PDF")
        dest_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        dest = dest_dir / f"{stamp}.pdf"
        tmp = dest_dir / f".{stamp}.part"
        size = len(head)
        with open(tmp, "wb") as f:
            f.write(head)
            while chunk := await up.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_UPLOAD:
                    raise HTTPException(413, f"The PDF is larger than {MAX_UPLOAD // (1024 * 1024)} MB")
                f.write(chunk)
        tmp.replace(dest)
        tmp = None
        return dest, fields
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
        await form.close()


def describe_job_error(e: BaseException) -> str:
    if isinstance(e, FileNotFoundError):
        return f"PDF not found: {e.filename or e}"
    if type(e) is LookupError:
        return str(e) or "exam not found"
    return f"{type(e).__name__}: {e}"


# ------------------------------------------------------------------ courses (input-data/<course>/)

def load_sources():
    """autograde.sources, imported late: looked up in sys.modules so tests can swap it."""
    return importlib.import_module("autograde.sources")


def short_date(session: str | None) -> str:
    """"2026-11-17" -> "11-17"; anything else unchanged."""
    m = re.fullmatch(r"\d{4}-(\d{2}-\d{2})", session or "")
    return m.group(1) if m else (session or "")


def how_label(pdf: Any) -> str:
    """How a PDF got its date, in plain words."""
    how = getattr(pdf, "how", "none")
    if how == "filename":
        return "from file name"
    if how == "assigned":
        return "set by hand"
    if how == "only":
        return "only exam"
    if how == "detected":
        sc = getattr(pdf, "score", None)
        return f"detected {round(sc * 100)}%" if isinstance(sc, (int, float)) else "detected"
    return "no date"


def plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


# What a sync of one date would do: key -> (button word, short word for a combined label,
# the step in plain words for the tooltip). Listed in the order the button names them.
SYNC_STEPS = {
    "grade": ("Grade", "grade", "read the PDF with Claude and grade every sheet (a few minutes)"),
    "reread": ("Re-read PDF", "re-read",
               "read the PDF again with Claude (a few minutes); corrections are kept unless "
               "the reading of that answer changed"),
    "key": ("Apply key change", "apply key",
            "apply the answer-key.md change for this date and regrade (re-read if questions were added or removed)"),
    "roster": ("Re-match students", "re-match", "re-match the sheets to the changed student-list.md"),
}


def pending_steps(x: Any) -> list[str]:
    """SYNC_STEPS keys a sync of this date would carry out; [] when it is up to date."""
    if not getattr(x, "graded", False):
        return ["grade"] if getattr(x, "pdfs", None) else []
    out = []
    if getattr(x, "pdf_changed", False) or getattr(x, "needs_reread", False):
        out.append("reread")
    if getattr(x, "key_changed", False):
        out.append("key")
    if getattr(x, "roster_changed", False):
        out.append("roster")
    return out


def sync_button(x: Any) -> dict[str, str] | None:
    """Label and tooltip of a date's sync button, or None when there is nothing to do."""
    steps = pending_steps(x)
    if not steps:
        return None
    if len(steps) == 1:
        label = SYNC_STEPS[steps[0]][0]
    else:
        label = "Sync: " + " + ".join(SYNC_STEPS[k][1] for k in steps)
    title = f"Sync {x.session}: " + "; ".join(SYNC_STEPS[k][2] for k in steps)
    return {"label": label, "title": title, "steps": " ".join(steps)}


def course_summary(state: Any) -> dict[str, Any]:
    """Counts and attention pills for a course card / the course page head."""
    sessions = list(state.sessions)
    graded = [x for x in sessions if x.graded]
    waiting = [x for x in sessions if x.pdfs and not x.graded]
    attn: list[tuple[str, str]] = []  # (pill kind, text)
    if state.errors:
        attn.append(("bad", plural(len(state.errors), "problem") + " with the files"))
    if state.unassigned:
        n = len(state.unassigned)
        attn.append(("warn", f"{plural(n, 'PDF')} need{'s' if n == 1 else ''} a date"))
    if waiting:
        attn.append(("warn", f"{plural(len(waiting), 'date')} not graded yet"))
    changed = [x for x in sessions if x.graded and x.pdf_changed]
    if changed:
        attn.append(("warn", "PDF changed: " + ", ".join(short_date(x.session) for x in changed)))
    keyed = [x for x in sessions if x.key_changed]
    if keyed:
        attn.append(("warn", "answer key changed: " + ", ".join(short_date(x.session) for x in keyed)))
    reread = [x for x in sessions if x.graded and getattr(x, "needs_reread", False)]
    if reread:
        attn.append(("warn", "needs re-read: " + ", ".join(short_date(x.session) for x in reread)))
    if state.roster_changed or any(x.roster_changed for x in sessions):
        attn.append(("warn", "student list changed"))
    pending = bool(state.unassigned or waiting or changed or keyed or reread or state.roster_changed
                   or any(x.roster_changed for x in sessions))
    return {"sessions": len(sessions), "graded": len(graded), "with_pdf": sum(1 for x in sessions if x.pdfs),
            "checks": sum(x.needs_check or 0 for x in graded), "sheets": sum(x.sheets or 0 for x in graded),
            "roster": state.roster_size, "attention": attn, "pending": pending}


_ACTION_WORDS = {
    "graded": "graded", "grade": "graded", "ingest": "graded", "new": "graded", "run": "graded",
    "reread": "re-read", "re_read": "re-read", "rerun": "re-read",
    "adopt_key": "key recorded", "key_synced": "key already matched", "adopt_pdf": "PDF recorded",
    "key": "key updated", "key_updated": "key updated", "key_merged": "key updated", "merge_key": "key updated",
    "regrade": "regraded", "regraded": "regraded",
    "rematch": "students re-matched", "rematched": "students re-matched", "roster": "students re-matched",
    "roster_updated": "student list updated", "unchanged": "up to date", "noop": "up to date",
    "skipped": "skipped", "no_pdf": "no PDF",
}
_STAT_WORDS = (("sheets", "sheet"), ("carried", "correction kept", "corrections kept"),
               ("reopened", "sent back to check", "sent back to check"),
               ("changed", "answer changed", "answers changed"), ("dropped", "dropped", "dropped"),
               ("unmatched", "sheet matched no student", "sheets matched no student"),
               ("key_questions_changed", "question changed in the key", "questions changed in the key"),
               ("regrade_changed", "answer regraded", "answers regraded"))


def _action_text(a: Any) -> str:
    if isinstance(a, dict):
        name = a.get("action") or a.get("kind") or a.get("type") or ""
        detail = a.get("detail") or a.get("note") or ""
        t = _action_text(name) if name else ""
        return f"{t} ({detail})" if t and detail else (t or str(detail))
    s = str(a).strip()
    return _ACTION_WORDS.get(re.sub(r"[\s-]+", "_", s.lower()), s.replace("_", " "))


def describe_sync(result: dict | None) -> list[str]:
    """One short line per session that changed, e.g. "11-17: re-read, 2 corrections kept"."""
    result = result if isinstance(result, dict) else {}
    lines: list[str] = []
    for name, (sess, score) in _detected_items(result.get("detected")):
        lines.append(f"{name} → {short_date(sess)}" + (f" ({round(score * 100)}%)" if isinstance(score, (int, float)) else "")
                     if sess else f"{name}: no date found")
    for session, info in (result.get("sessions") or {}).items():
        info = info if isinstance(info, dict) else {}
        day = short_date(session)
        if info.get("error"):
            lines.append(f"{day}: failed ({info['error']})")
            continue
        acts = [x for x in (_action_text(a) for a in (info.get("actions") or [])) if x and x != "up to date"]
        if not acts:
            continue
        stats = info.get("stats") if isinstance(info.get("stats"), dict) else {}
        parts = list(dict.fromkeys(acts))
        used = set()
        if parts[0] in ("graded", "re-read") and isinstance(stats.get("sheets"), int) and stats["sheets"]:
            parts[0] = f"{parts[0]} {plural(stats['sheets'], 'sheet')}"
            used.add("sheets")
        for k, one, *many in _STAT_WORDS:
            v = stats.get(k)
            if k not in used and isinstance(v, int) and not isinstance(v, bool) and v > 0:
                parts.append(plural(v, one, many[0] if many else None))
        lines.append(f"{day}: " + ", ".join(parts))
    lines += [str(e) for e in (result.get("errors") or [])]
    return lines or ["Everything was already up to date."]


def _detected_items(detected: Any) -> list[tuple[str, tuple[str | None, float | None]]]:
    out = []
    for name, v in (detected or {}).items() if isinstance(detected, dict) else []:
        if isinstance(v, dict):
            out.append((str(name), (v.get("session"), v.get("score"))))
        elif isinstance(v, (list, tuple)) and len(v) == 2:
            out.append((str(name), (v[0], v[1])))
        else:
            out.append((str(name), (v if isinstance(v, str) else None, None)))
    return out


def describe_detected(detected: Any) -> list[str]:
    lines = describe_sync({"detected": detected, "sessions": {}})
    return lines if detected else ["No PDFs needed a date."]


def sync_action(v: str | None) -> str:
    """A sync ChangeLog row's action ("run", "key_merged", ...) in plain words."""
    return _action_text(v) if v else ""


def iso_local(v: Any) -> str:
    """ISO 8601 (UTC) -> local "YYYY-MM-DD HH:MM"; anything else as is."""
    if not v:
        return ""
    try:
        return _utc(datetime.fromisoformat(str(v).replace("Z", "+00:00"))).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return str(v)


def log_value(v: str | None) -> str:
    """A ChangeLog value in plain words: JSON lists and objects are spelled out."""
    if not v:
        return ""
    try:
        x = json.loads(v)
    except (TypeError, ValueError):
        return v
    if isinstance(x, list):
        return "; ".join(log_value(json.dumps(i)) if isinstance(i, (dict, list)) else str(i) for i in x)
    if isinstance(x, dict):
        return ", ".join(f"{str(k).replace('_', ' ')} {log_value(json.dumps(val)) if isinstance(val, (dict, list)) else val}"
                         for k, val in x.items())
    return str(x)


def update_question(s: Session, exam: Exam, qid: str, *, answers: list[str] | None = None,
                    points: float | None = None, note: str = "") -> tuple[int, int, bool]:
    """Change a question's key and/or points, then regrade every answer to it."""
    spec = exam.spec
    q = next((q for q in spec.questions if q.id == qid), None)
    if q is None:
        raise HTTPException(404, f"question {qid} not found")
    modified = False
    if answers is not None and answers != q.answers:
        dbm.record_change(s, exam_id=exam.id, entity="exam", entity_id=exam.id,
                          field=f"q{qid}.answers", old=q.answers, new=answers, note=note)
        q.answers = answers
        modified = True
    if points is not None and abs(points - q.points) > EPS:
        dbm.record_change(s, exam_id=exam.id, entity="exam", entity_id=exam.id,
                          field=f"q{qid}.points", old=q.points, new=points, note=note)
        q.points = points
        modified = True
    if not modified:
        return 0, 0, False
    exam.spec_json = spec.model_dump_json()
    s.add(exam)
    n, changed = regrade_question(s, exam, spec, qid, note=f"regrade after key change for Q{qid}")
    return n, changed, True


# ------------------------------------------------------------------ images

def _placeholder(msg: str, w: int = 900, h: int = 300) -> bytes:
    img = Image.new("RGB", (w, h), (238, 240, 243))
    ImageDraw.Draw(img).text((20, h // 2 - 10), msg, fill=(90, 96, 110))
    return _png(img)


def _png(img: Image.Image, max_w: int | None = None) -> bytes:
    if max_w and img.width > max_w:
        img = img.resize((max_w, round(img.height * max_w / img.width)), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "PNG", compress_level=3)
    return buf.getvalue()


def _img_response(path: str, y0: float | None, y1: float | None, max_w: int | None,
                  x0: float | None = None, x1: float | None = None) -> Response:
    p = Path(path)
    if not p.is_file():
        return Response(_placeholder(f"Page image not found: {p.name}"), status_code=404, media_type="image/png")
    with Image.open(p) as im:
        im = im.convert("RGB") if im.mode not in ("RGB", "L") else im.copy()
    if y0 is not None and y1 is not None and 0 <= y0 < y1 <= 1:
        im = im.crop((0, int(y0 * im.height), im.width, max(int(y0 * im.height) + 1, int(y1 * im.height))))
    if x0 is not None and x1 is not None and 0 <= x0 < x1 <= 1:
        im = im.crop((int(x0 * im.width), 0, max(int(x0 * im.width) + 1, int(x1 * im.width)), im.height))
    return Response(_png(im, max_w), media_type="image/png", headers={"Cache-Control": "no-cache"})


def _page_version(path: str) -> int:
    try:
        return int(Path(path).stat().st_mtime_ns // 1_000_000)
    except OSError:
        return 0


# ------------------------------------------------------------------ app

def create_app(db_path: str | Path, input_root: str | Path | None = None) -> FastAPI:
    """The dashboard app. `input_root` holds one folder per course (default "input-data",
    relative to the working directory): <course>/answer-key.md, student-list.md, pdf/."""
    engine = dbm.get_engine(db_path)
    root = Path(input_root if input_root is not None else DEFAULT_INPUT_ROOT)
    app = FastAPI(title="autograde review")
    install_auth(app, str(db_path))  # no-op unless a dashboard password is configured
    import threading
    threading.Thread(target=warm_ink_cache, args=(db_path,), name="ink-warmup", daemon=True).start()
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    env = templates.env
    env.filters["pts"] = fmt_pts
    env.filters["md"] = render_md
    env.filters["logval"] = log_value
    env.filters["syncaction"] = sync_action
    env.filters["iso"] = iso_local
    env.filters["ts"] = lambda v: datetime.fromtimestamp(v).astimezone().strftime("%Y-%m-%d %H:%M") \
        if isinstance(v, (int, float)) else ""
    env.filters["mb"] = lambda n: (f"{n / 1048576:.1f} MB" if n >= 1048576 else f"{max(1, round(n / 1024))} KB") \
        if isinstance(n, (int, float)) else ""
    env.globals.update(STATUS_ICON=STATUS_ICON, STATUS_LABEL=STATUS_LABEL, FLAG_LABEL=FLAG_LABEL,
                       FLAGS=UI_FLAGS, choice_option=choice_option, matched_answer=matched_answer,
                       typo_target=typo_target, typo_diff=typo_diff, how_label=how_label, xstyle=xstyle, focus_view=focus_view,
                       short_date=short_date, plural=plural, points_kind=points_kind,
                       sync_button=sync_button, pending_steps=pending_steps,
                       asset_v=int(max(f.stat().st_mtime for f in (HERE / "static").iterdir())))

    jobs = JobRunner()
    app.state.jobs = jobs
    app.state.input_root = root

    # ---------------------------------------------------------- courses: helpers

    def sources_or_none():
        try:
            return load_sources()
        except ModuleNotFoundError as e:
            if e.name in ("autograde.sources", "autograde"):
                return None
            raise

    def need_sources():
        S = sources_or_none()
        if S is None:
            raise HTTPException(503, "Course support is not installed (autograde.sources is missing)")
        return S

    def course_dirs() -> list[str]:
        """Every visible subdirectory of the input root, newest name first."""
        try:
            return sorted((p.name for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")),
                          reverse=True)
        except OSError:
            return []

    def valid_course_id(cid: str) -> bool:
        return bool(cid) and not cid.startswith(".") and "/" not in cid and "\\" not in cid \
            and (root / cid).is_dir()

    def course_path(cid: str) -> Path:
        if not valid_course_id(cid):
            raise HTTPException(404, f"course {cid!r} not found in {root}")
        return root / cid

    def missing_files(p: Path) -> list[str]:
        out = [n for n in ("answer-key.md", "student-list.md") if not (p / n).is_file()]
        if not (p / "pdf").is_dir():
            out.append("pdf/")
        return out

    def exam_course(exam_id: str) -> dict | None:
        """{"id", "session", "exists"} when the exam belongs to a course, else None."""
        S = sources_or_none()
        if S is None:
            return None
        try:
            got = S.course_of(db_path, exam_id, root=root)
        except Exception:  # noqa: BLE001 - a broken lookup must not break exam pages
            log.exception("course_of(%s) failed", exam_id)
            return None
        if not got:
            return None
        cid, session = got
        return {"id": cid, "session": session, "exists": valid_course_id(cid)}

    env.globals["exam_course"] = exam_course

    def course_state(cid: str):
        """CourseState, or HTTP 400 when the folder has no answer key."""
        p = course_path(cid)
        S = need_sources()
        if not (p / "answer-key.md").is_file():
            raise HTTPException(400, f"{cid} has no answer-key.md")
        return S.course_state(db_path, root, cid)

    def course_job_key(cid: str) -> str:
        return f"course:{cid}"

    def course_busy(cid: str) -> dict | None:
        r = jobs.running()
        return r if r and r.get("course") == cid else None

    def course_answerbook(s: Session, sessions: list[Any], date: str | None) -> dict[str, Any] | None:
        """The Answers tab: every graded date (with its counts, for the date chips) and the
        grouped answers of one date (`date`, else the latest graded one)."""
        dates = []
        for st in sessions:
            if not (st.graded and st.exam_id):
                continue
            exam = s.get(Exam, st.exam_id)
            if exam is None:
                continue
            src = s.get(dbm.ExamSource, exam.id)
            try:
                file_spec = ExamSpec.model_validate_json(src.key_json) if src and src.key_json else None
            except ValueError:
                file_spec = None
            ab = exam_answerbook(ExamData(s, exam), file_spec)
            dates.append({"session": st.session, "exam_id": exam.id, "kind": st.kind, "ab": ab,
                          "close": ab["close"], "mixed": ab["mixed"], "open": ab["open"]})
        if not dates:
            return None
        latest = next((x for x in reversed(dates) if x["ab"]["n"]), dates[-1])  # the newest with answers
        cur = next((x for x in dates if x["session"] == date), latest)
        return {"dates": dates, "cur": cur}

    def load_course(cid: str, ctab: str = "dates", date: str | None = None) -> dict[str, Any]:
        """Template context for the course page (and its in-place fragment). ctab: "dates"
        (the sessions table), "students" (the gradebook) or "pages" (every PDF page)."""
        p = course_path(cid)
        missing = missing_files(p)
        ctx: dict[str, Any] = {"course_id": cid, "course_dir": p, "missing": missing, "cs": None,
                               "error": None, "summary": None, "session_names": [], "ctab": ctab, "gb": None, "pp": None, "ab": None}
        if "answer-key.md" not in missing:
            try:
                cs = course_state(cid)
                ctx.update(cs=cs, summary=course_summary(cs), session_names=[x.session for x in cs.sessions])
                with session() as s:
                    if ctab == "students":
                        ctx["gb"] = course_gradebook(s, cs.sessions, course_roster(p))
                    elif ctab == "answers":
                        ctx["ab"] = course_answerbook(s, cs.sessions, date)
                    try:  # problem pages are listed on every tab
                        ctx["pp"] = course_pages(s, cs.sessions, p)
                    except Exception:  # noqa: BLE001 - the page list is extra; keep the page usable
                        log.exception("course_pages(%s) failed", cid)
            except HTTPException as e:
                ctx["error"] = e.detail
            except Exception as e:  # noqa: BLE001 - show it on the page
                log.exception("course_state(%s) failed", cid)
                ctx["error"] = f"{type(e).__name__}: {e}"
        key = course_job_key(cid)
        base = f"/api/course/{cid}"
        ctx["job"] = {"key": key, "mode": "course", "course": cid, "state": job_state(key), "max_mb": MAX_UPLOAD >> 20,
                      "urls": {"job": f"{base}/job", "sync": f"{base}/sync", "upload": f"{base}/upload",
                               "assign": f"{base}/assign", "detect": f"{base}/detect",
                               "body": f"/course/{cid}/body" + (f"?tab={ctab}" if ctab != "dates" else "")
                               + (f"&date={ctx['ab']['cur']['session']}" if ctx.get("ab") else "")}}
        return ctx

    def start_course_job(cid: str, kind: str, work, sessions: list[str] | None = None,
                         force: bool = False) -> dict:
        label = {"sync": f"{'a re-read' if force else 'a sync'} of {cid}" + (f" ({', '.join(sessions)})" if sessions else ""),
                 "detect": f"finding the dates of PDFs in {cid}"}[kind]
        info = {"kind": kind, "course": cid, "label": label, "sessions": sessions or [], "force": force}
        try:
            return jobs.start(course_job_key(cid), work, info=info, describe_error=describe_job_error)
        except JobBusy as e:
            raise HTTPException(409, busy_detail(e.job))

    def jsonable(x: Any) -> Any:
        return json.loads(json.dumps(x, default=str))

    def start_sync(cid: str, sessions: list[str] | None, force: bool = False) -> dict:
        """A course sync job; force=True re-reads the dates' PDFs even when unchanged."""
        S = need_sources()
        extra = {"force_reread": True} if force else {}

        def work(progress):
            res = S.sync(db_path, root, cid, sessions=sessions, work_dir=Path(db_path).parent / "runs",
                         progress=progress, detect=sessions is None, **extra)
            res = jsonable(res) if isinstance(res, dict) else {}
            res["summary"] = describe_sync(res)
            return res

        return start_course_job(cid, "sync", work, sessions, force=force)

    def session() -> Session:
        return Session(engine, expire_on_commit=False)

    def page(request: Request, name: str, **ctx) -> HTMLResponse:
        return templates.TemplateResponse(request, name, ctx)

    def get_exam(s: Session, exam_id: str) -> Exam:
        exam = s.get(Exam, exam_id)
        if exam is None:
            raise HTTPException(404, f"exam {exam_id!r} not found")
        return exam

    def load_answer(s: Session, aid: int) -> tuple[Answer, Submission, Exam, ExamSpec, QuestionSpec]:
        a = s.get(Answer, aid)
        if a is None:
            raise HTTPException(404, "answer not found")
        sub = s.get(Submission, a.submission_id)
        exam = get_exam(s, sub.exam_id)
        spec = exam.spec
        q = next((q for q in spec.questions if q.id == a.question), None)
        if q is None:
            raise HTTPException(409, f"question {a.question} is not in the answer key")
        return a, sub, exam, spec, q

    def answer_json(s: Session, exam_id: str, a: Answer) -> dict:
        resolved = is_resolved(a, accepted_answers(s, exam_id))
        return {"id": a.id, "final_text": a.final_text, "points": a.points, "max_points": a.max_points,
                "status": a.status, "flags": a.flags, "resolved": resolved,
                "kind": points_kind(a) if resolved or a.status != "review" else "review",
                "text_overridden": a.text_overridden, "points_overridden": a.points_overridden}

    def job_state(key: str) -> dict:
        """The latest job for `key` (exam id or "course:<id>"), or {"state": "idle"};
        `busy` names a job running for something else."""
        out = jobs.get(key) or {"state": "idle"}
        other = jobs.running()
        if other and other["key"] != key:
            out["busy"] = job_label(other)
        return out

    def job_ctx(s: Session, exam: Exam, d: ExamData) -> dict:
        """Template context for the regrade / re-read (or, for a course exam, sync) controls."""
        base = f"/api/exam/{exam.id}"
        urls = {"job": f"{base}/job", "regrade": f"{base}/regrade", "reread": f"{base}/reread"}
        cc = exam_course(exam.id)
        if not (cc and cc["exists"]):
            return {"mode": "exam", "key": exam.id, "pdf": pdf_status(s, exam, d.subs), "state": job_state(exam.id),
                    "max_mb": MAX_UPLOAD >> 20, "urls": urls}
        key = course_job_key(cc["id"])
        sess, dates, error = None, [], None
        try:
            cs = course_state(cc["id"])
            sess = next((x for x in cs.sessions if x.session == cc["session"]), None)
            dates = [x for x in cs.sessions if x.exam_id and (x.graded or x.exam_id == exam.id)]
        except HTTPException as e:
            error = e.detail
        except Exception as e:  # noqa: BLE001
            log.exception("course_state(%s) failed", cc["id"])
            error = f"{type(e).__name__}: {e}"
        urls["job"] = f"/api/course/{cc['id']}/job"
        return {"mode": "course", "key": key, "course": cc, "sess": sess, "dates": dates, "error": error,
                "pdf": {"changed": bool(sess and sess.pdf_changed)}, "state": job_state(key),
                "max_mb": MAX_UPLOAD >> 20, "urls": urls}

    async def body(request: Request) -> dict:
        try:
            data = await request.json()
        except Exception:
            data = {}
        return data if isinstance(data, dict) else {}

    # ---------------------------------------------------------- pages

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        """Class/semester picker: one card per folder in the input root; exams that belong
        to no course are listed below."""
        S = sources_or_none()
        courses, in_course = [], set()
        for cid in course_dirs():
            p = root / cid
            card: dict[str, Any] = {"id": cid, "missing": missing_files(p), "cs": None, "error": None,
                                    "summary": None}
            if "answer-key.md" not in card["missing"]:
                if S is None:
                    card["error"] = "course support is not installed (autograde.sources is missing)"
                else:
                    try:
                        cs = S.course_state(db_path, root, cid)
                        card.update(cs=cs, summary=course_summary(cs))
                        in_course |= {x.exam_id for x in cs.sessions if x.exam_id}
                    except Exception as e:  # noqa: BLE001 - show it on the card
                        log.exception("course_state(%s) failed", cid)
                        card["error"] = f"{type(e).__name__}: {e}"
            courses.append(card)
        with session() as s:
            exams = list(s.exec(select(Exam).order_by(Exam.created_at.desc())))
            rows = []
            for e in exams:
                if e.id in in_course or exam_course(e.id):
                    continue
                d = ExamData(s, e)
                rows.append({"exam": e, "spec": d.spec, "st": exam_stats(d)})
        return page(request, "index.html", courses=courses, rows=rows, root=root, exam=None, tab=None)

    # ---------------------------------------------------------- course hub

    @app.get("/course/{course_id}", response_class=HTMLResponse)
    def course_page(request: Request, course_id: str):
        ctx = load_course(course_id)
        return page(request, "course.html", exam=None, tab=None, **ctx)

    @app.get("/course/{course_id}/students", response_class=HTMLResponse)
    def course_students(request: Request, course_id: str):
        """The course's Students tab: a gradebook, one row per student, one column per graded date."""
        ctx = load_course(course_id, "students")
        return page(request, "course.html", exam=None, tab=None, **ctx)

    @app.get("/course/{course_id}/pages", response_class=HTMLResponse)
    def course_pdf_pages(request: Request, course_id: str):
        """The course's PDF pages tab: every page of the graded PDFs in order, with empty
        pages and pages without a student marked, and a viewer to step through them."""
        ctx = load_course(course_id, "pages")
        return page(request, "course.html", exam=None, tab=None, **ctx)

    @app.get("/course/{course_id}/answers", response_class=HTMLResponse)
    def course_answers(request: Request, course_id: str, date: str | None = None):
        """The course's Answers tab: per question of one date, the key and every distinct
        student answer with who wrote it and its grade; wrong answers close to the key first."""
        ctx = load_course(course_id, "answers", date)
        return page(request, "course.html", exam=None, tab=None, **ctx)

    @app.get("/course/{course_id}/body")
    def course_body(course_id: str, tab: str = "dates", date: str | None = None):
        """The course page's main content, for in-place refreshes."""
        ctx = load_course(course_id, tab if tab in ("students", "pages", "answers") else "dates", date)
        return {"html": env.get_template("_course_body.html").render(ctx), "state": ctx["job"]["state"]}

    @app.get("/course/{course_id}/export.csv")
    def course_export_csv(course_id: str):
        """The gradebook as CSV: one row per student, points per graded date, totals."""
        cs = course_state(course_id)
        with session() as s:
            gb = course_gradebook(s, cs.sessions, course_roster(course_path(course_id)))
        fname = re.sub(r"[^A-Za-z0-9._-]+", "_", course_id) + "_gradebook.csv"
        return Response(gradebook_csv(gb), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{fname}"'})

    @app.get("/api/course/{course_id}/job")
    def course_job(course_id: str):
        course_path(course_id)
        return job_state(course_job_key(course_id))

    @app.post("/api/course/{course_id}/sync")
    async def course_sync(course_id: str, request: Request):
        """Bring the course up to date with its folder (background job): find the dates of
        undated PDFs, grade new dates, re-read changed PDFs, apply answer-key.md and
        student-list.md changes. JSON {"sessions": [...]} limits it to those dates."""
        data = await body(request)
        cs = course_state(course_id)
        sessions = data.get("sessions")
        if sessions is not None:
            names = {x.session for x in cs.sessions}
            if not isinstance(sessions, list) or not sessions or \
                    not all(isinstance(x, str) and x in names for x in sessions):
                raise HTTPException(400, "sessions must be a list of dates from the answer key")
            sessions = list(dict.fromkeys(sessions))
        return {"ok": True, "job": start_sync(course_id, sessions)}

    @app.post("/api/course/{course_id}/detect")
    async def course_detect(course_id: str, request: Request):
        """Find the dates of PDFs (default: those without one) by reading two sheets each (background job)."""
        data = await body(request)
        cs = course_state(course_id)
        S = need_sources()
        names = data.get("pdfs")
        if names is not None:
            known = {p.name for x in cs.sessions for p in x.pdfs} | {p.name for p in cs.unassigned}
            if not isinstance(names, list) or not all(isinstance(n, str) and n in known for n in names):
                raise HTTPException(400, "pdfs must be a list of PDF names in the course's pdf/ folder")
        elif not cs.unassigned:
            raise HTTPException(400, "Every PDF already has a date")

        def work(progress):
            errors: list[str] = []
            got = S.detect_sessions(db_path, root, course_id, names, progress=progress, errors=errors)
            got = jsonable(got) if isinstance(got, dict) else {}
            return {"detected": got, "errors": errors, "summary": describe_detected(got) + errors}

        return {"ok": True, "job": start_course_job(course_id, "detect", work)}

    @app.post("/api/course/{course_id}/assign")
    async def course_assign(course_id: str, request: Request):
        """Set (or clear, with "session": null) the date of a PDF in the course's pdf/ folder."""
        data = await body(request)
        cs = course_state(course_id)
        name = data.get("pdf")
        session_ = data.get("session") or None
        known = {p.name for x in cs.sessions for p in x.pdfs} | {p.name for p in cs.unassigned}
        if not isinstance(name, str) or name not in known:
            raise HTTPException(404, f"No PDF named {name!r} in {course_id}/pdf")
        if session_ is not None and (not isinstance(session_, str)
                                     or session_ not in {x.session for x in cs.sessions}):
            raise HTTPException(400, f"{session_!r} is not a date in the answer key")
        busy = course_busy(course_id)
        if busy:
            raise HTTPException(409, busy_detail(busy))
        need_sources().assign_pdf(db_path, root, course_id, name, session_)
        return {"ok": True, "pdf": name, "session": session_}

    async def course_upload_flow(request: Request, cid: str, *, fixed_session: str | None = None) -> dict:
        """Save an uploaded PDF into <course>/pdf/ and optionally start a sync.

        Fields: pdf (file), session (date or empty), replace ("1": replace that date's
        PDFs), sync ("1": sync right after). With fixed_session (an exam page's "Re-read
        PDF") the date is fixed, the file is optional, replace defaults to on, the sync
        always runs, and force ("1") re-reads the date's PDF even when it did not change."""
        cs = course_state(cid)
        S = need_sources()
        running = jobs.running()
        if running:  # refuse before receiving a large upload
            raise HTTPException(409, busy_detail(running))
        upload, fields = await receive_pdf_upload(request, Path(db_path).parent / "uploads" / ".incoming")
        yes = ("1", "true", "on", "yes")
        saved = None
        try:
            if fixed_session is None and upload is None:
                raise HTTPException(400, "Choose a PDF file to upload")
            sess = fixed_session if fixed_session is not None else (fields.get("session") or "").strip() or None
            if sess is not None and sess not in {x.session for x in cs.sessions}:
                raise HTTPException(400, f"{sess!r} is not a date in the answer key")
            replace = fields.get("replace", "1" if fixed_session else "0").strip().lower() in yes
            if replace and sess is None:
                raise HTTPException(400, "Choose the date whose PDF this replaces")
            do_sync = fixed_session is not None or fields.get("sync", "").strip().lower() in yes
            force = fixed_session is not None and fields.get("force", "").strip().lower() in yes
            if upload is not None:
                try:
                    saved = S.save_upload(root, cid, upload, session=sess, replace=replace, db_path=db_path)
                except ValueError as e:
                    raise HTTPException(400, str(e) or "That file is not a PDF")
        finally:
            if upload is not None:
                upload.unlink(missing_ok=True)
        job = start_sync(cid, [sess] if sess else None, force=force) if do_sync else None
        return {"ok": True, "saved": Path(saved).name if saved else None, "session": sess,
                "replace": replace, "force": force, "job": job}

    @app.post("/api/course/{course_id}/upload")
    async def course_upload(course_id: str, request: Request):
        return await course_upload_flow(request, course_id)

    @app.get("/exam/{exam_id}", response_class=HTMLResponse)
    def overview(request: Request, exam_id: str):
        with session() as s:
            exam = get_exam(s, exam_id)
            d = ExamData(s, exam)
            st = exam_stats(d)
            job = job_ctx(s, exam, d)
        return page(request, "exam.html", exam=exam, spec=d.spec, st=st, job=job, tab="overview")

    def _pick(rows: list[dict], unmatched: list[dict], show: str) -> dict | None:
        pool = rows + unmatched
        ok = (lambda r: r["typos"] > 0) if show == "typo" else (lambda r: not show or r["status"] == show)
        return next((r for r in pool if ok(r)), pool[0] if pool else None)

    @app.get("/exam/{exam_id}/students", response_class=HTMLResponse)
    def students(request: Request, exam_id: str, s: int | None = None, sid: str | None = None,
                 show: str = ""):
        """Two-pane workspace: roster sidebar plus the selected student's sheet, checked in place."""
        note = ""
        with session() as ses:
            exam = get_exam(ses, exam_id)
            d = ExamData(ses, exam)
            rows, unmatched = workspace_rows(d)
            if s is None and sid and sid not in d.name_of:  # e.g. switched from another date
                note = f"{sid} is not on the roster for {exam.title}"
                sid = None
            if s is None and not sid:
                first = _pick(rows, unmatched, show)
                if first is not None:
                    s, sid = (first["sub"].id, None) if first["unmatched"] else (None, first["ident"])
            sel = student_detail(d, sid=sid, sub_id=s) if (s is not None or sid) else None
            job = job_ctx(ses, exam, d)
        return page(request, "students.html", exam=exam, spec=d.spec, d=d, rows=rows, unmatched=unmatched,
                    counts=row_counts(rows, unmatched), sel=sel, show=show, job=job, tab="students", note=note)

    @app.get("/exam/{exam_id}/ws")
    def workspace_fragment(exam_id: str, s: int | None = None, sid: str | None = None, sidebar: int = 0):
        """HTML fragments for in-place updates: the main pane, the selected sidebar row, chip counts,
        and (sidebar=1) the whole sidebar list."""
        with session() as ses:
            exam = get_exam(ses, exam_id)
            d = ExamData(ses, exam)
            if s is None and not sid:
                raise HTTPException(400, "give s (sheet id) or sid (student id)")
            sel = student_detail(d, sid=sid, sub_id=s)
            rows, unmatched = workspace_rows(d)
            ctx = dict(exam=exam, spec=d.spec, d=d, sel=sel, rows=rows, unmatched=unmatched)
            out = {
                "key": sel["key"], "query": sel["row"]["query"] if sel["row"] else "",
                "title": (sel["row"]["name"] if sel["row"] else "Students") + " | " + exam.title,
                "main": env.get_template("_ws_main.html").render(ctx),
                "row": env.get_template("_ws_row.html").render(dict(ctx, r=sel["row"])) if sel["row"] else "",
                "counts": row_counts(rows, unmatched),
                "open": sel["open_n"], "checks": sel["row"]["checks"] if sel["row"] else 0,
            }
            if sidebar:
                out["sidebar"] = env.get_template("_ws_list.html").render(ctx)
        return out

    @app.get("/exam/{exam_id}/review", response_class=HTMLResponse)
    def review(request: Request, exam_id: str, flag: str = "", q: str = "", unresolved: int = 1,
               order: str = "question", aid: int | None = None, after: int | None = None,
               before: int | None = None):
        with session() as s:
            exam = get_exam(s, exam_id)
            d = ExamData(s, exam)
            sindex = {sub.id: sub.sheet_index for sub in d.subs}

            def key(a: Answer):
                qo = d.qorder.get(a.question, 999)
                si = sindex.get(a.submission_id, 0)
                return (qo, si, a.id) if order != "sheet" else (si, qo, a.id)

            scope = [a for a in d.answers if (not q or a.question == q) and (not flag or flag in a.flags)]
            scope.sort(key=key)
            queue = [a for a in scope if not unresolved or d.is_open(a)]
            # progress counts only answers that needed a human check
            needing = [a for a in scope if a.status == "review" or d.resolved(a)]
            by_id = {a.id: a for a in d.answers}
            cur: Answer | None = None
            if aid is not None and aid in by_id:
                cur = by_id[aid]
            elif queue and after is not None and after in by_id:
                k = key(by_id[after])
                cur = next((a for a in queue if key(a) > k), queue[0])
            elif queue and before is not None and before in by_id:
                k = key(by_id[before])
                cur = next((a for a in reversed(queue) if key(a) < k), queue[-1])
            elif queue:
                cur = queue[0]
            filters = {"flag": flag, "q": q, "unresolved": unresolved, "order": order}

            def qs(**kw) -> str:
                return urlencode({**filters, **kw})

            ctx: dict[str, Any] = dict(exam=exam, spec=d.spec, d=d, tab="review", filters=filters,
                                       queue_len=len(queue), scope_len=len(needing),
                                       scope_resolved=sum(1 for a in needing if not d.is_open(a)),
                                       a=None, qs=qs)
            if cur is not None:
                sub = d.sub_by_id[cur.submission_id]
                qspec = d.qmap.get(cur.question)
                pos = next((i for i, a in enumerate(queue) if a.id == cur.id), None)
                if pos is not None:
                    nxt = queue[(pos + 1) % len(queue)] if len(queue) > 1 else None
                    prv = queue[pos - 1] if len(queue) > 1 else None
                else:
                    k = key(cur)
                    nxt = next((a for a in queue if key(a) > k), queue[0] if queue else None)
                    prv = next((a for a in reversed(queue) if key(a) < k), queue[-1] if queue else None)
                bounds = crop_bounds(cur)
                band = None
                if bounds:
                    y0, y1 = bounds
                    band = {"top": (cur.y_top - y0) / (y1 - y0) * 100,
                            "height": (cur.y_bottom - cur.y_top) / (y1 - y0) * 100}
                full_band = None
                if cur.y_top is not None and cur.y_bottom is not None:
                    full_band = {"top": cur.y_top * 100, "height": (cur.y_bottom - cur.y_top) * 100}
                pages = pages_of(sub)
                pg = pages[cur.page] if 0 <= cur.page < len(pages) else None
                is_open = d.is_open(cur)
                accept_kind = points_kind(cur) if is_open else None
                readers = answer_readings(cur)
                header = sub.readings[0] if sub.readings else None
                ctx.update(a=cur, sub=sub, qspec=qspec, pos=pos, nxt=nxt, prv=prv, band=band,
                           full_band=full_band, cropped=bounds is not None, readers=readers,
                           auto=cur.auto, kind=d.kind(cur), accept_kind=accept_kind, verdict=points_kind(cur), is_open=is_open,
                           reasons=d.reasons(cur), resolved=d.resolved(cur),
                           match_issues=d.match_issues(sub),
                           student_name=d.name_of.get(sub.student_id) if sub.student_id else None,
                           header=header, img_v=_page_version(pg.path) if pg else 0,
                           norm_final=_norm(cur.final_text), norm=_norm)
        return page(request, "review.html", **ctx)

    @app.get("/exam/{exam_id}/sheet/{submission_id}", response_class=HTMLResponse)
    def sheet(request: Request, exam_id: str, submission_id: int):
        with session() as s:
            exam = get_exam(s, exam_id)
            d = ExamData(s, exam)
            sub = d.sub_by_id.get(submission_id)
            if sub is None:
                raise HTTPException(404, "sheet not found")
            pages = pages_of(sub)
            answers = d.answers_by_sub.get(sub.id, [])
            idx = d.subs.index(sub)
            prev_sub = d.subs[idx - 1] if idx > 0 else None
            next_sub = d.subs[idx + 1] if idx + 1 < len(d.subs) else None
        return page(request, "sheet.html", exam=exam, spec=d.spec, d=d, sub=sub, pages=pages,
                    page_v=[_page_version(p.path) for p in pages], answers=answers,
                    total=d.total(sub), match=sub.match, readings=sub.readings,
                    open_n=d.open_count(sub), match_issues=d.match_issues(sub),
                    prev_sub=prev_sub, next_sub=next_sub, tab="students")

    @app.get("/exam/{exam_id}/key", response_class=HTMLResponse)
    def key_page(request: Request, exam_id: str, saved: int | None = None, changed: int | None = None):
        with session() as s:
            exam = get_exam(s, exam_id)
            d = ExamData(s, exam)
            st = exam_stats(d)
        return page(request, "key.html", exam=exam, spec=d.spec, st=st, saved=saved, changed=changed,
                    tab="key")

    @app.post("/exam/{exam_id}/key")
    async def key_save(request: Request, exam_id: str):
        form = await request.form()
        with session() as s:
            exam = get_exam(s, exam_id)
            spec = exam.spec
            n_q = n_changed = 0
            for i, q in enumerate(spec.questions):
                raw = form.get(f"answers_{i}")
                pts = form.get(f"points_{i}")
                answers = None
                if raw is not None:
                    answers = [ln.strip() for ln in str(raw).splitlines() if ln.strip()]
                    if not answers:
                        raise HTTPException(400, f"Q{q.id} needs at least one accepted answer")
                points = None
                if pts not in (None, ""):
                    try:
                        points = float(str(pts))
                    except ValueError:
                        raise HTTPException(400, f"Q{q.id}: points must be a number")
                _, ch, mod = update_question(s, exam, q.id, answers=answers, points=points, note="key editor")
                n_q += mod
                n_changed += ch
            s.commit()
        return RedirectResponse(f"/exam/{exam_id}/key?saved={n_q}&changed={n_changed}", status_code=303)

    @app.get("/exam/{exam_id}/log", response_class=HTMLResponse)
    def log(request: Request, exam_id: str, limit: int = 1000):
        with session() as s:
            exam = get_exam(s, exam_id)
            rows = list(s.exec(select(ChangeLog).where(ChangeLog.exam_id == exam_id)
                               .order_by(ChangeLog.id.desc()).limit(limit)))
            d = ExamData(s, exam)
            ans_sub = {a.id: a.submission_id for a in d.answers}
        return page(request, "log.html", exam=exam, spec=d.spec, rows=rows, d=d, ans_sub=ans_sub, tab="log")

    @app.get("/exam/{exam_id}/export.csv")
    def export_csv(exam_id: str):
        with session() as s:
            exam = get_exam(s, exam_id)
            d = ExamData(s, exam)
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(["student_id", "name", "sheet", "total", "max_total", "open_flags", "reviewed"]
                       + [f"Q{q.id}" for q in d.questions])
            for st in d.students:
                sub = d.primary_sub(st.student_id)
                if sub is None:
                    w.writerow([st.student_id, st.name, "", "", fmt_pts(d.max_total), "", ""]
                               + [""] * len(d.questions))
                    continue
                by_q = {a.question: a for a in d.answers_by_sub.get(sub.id, [])}
                w.writerow([st.student_id, st.name, sub.sheet_index + 1, fmt_pts(d.total(sub)),
                            fmt_pts(d.max_total), d.open_count(sub), "yes" if sub.reviewed else "no"]
                           + [fmt_pts(by_q[q.id].points) if q.id in by_q else "" for q in d.questions])
        data = ("﻿" + buf.getvalue()).encode("utf-8")
        fname = re.sub(r"[^A-Za-z0-9._-]+", "_", exam_id) + "_scores.csv"
        return Response(data, media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{fname}"'})

    # ---------------------------------------------------------- images

    @app.get("/img/sheet/{submission_id}/{page_no}")
    def img_sheet(submission_id: int, page_no: int, y0: float | None = None, y1: float | None = None,
                  w: int | None = 1600):
        with session() as s:
            sub = s.get(Submission, submission_id)
            if sub is None:
                raise HTTPException(404, "sheet not found")
            pages = pages_of(sub)
        if not 0 <= page_no < len(pages):
            raise HTTPException(404, "page not found")
        return _img_response(pages[page_no].path, y0, y1, w)

    @app.get("/img/answer/{aid}")
    def img_answer(aid: int, full: int = 0, w: int | None = 1600,
                   x0: float | None = None, x1: float | None = None):
        with session() as s:
            a = s.get(Answer, aid)
            if a is None:
                raise HTTPException(404, "answer not found")
            pages = pages_of(s.get(Submission, a.submission_id))
        if not pages:
            return Response(_placeholder("This sheet has no page images"), status_code=404,
                            media_type="image/png")
        pg = pages[a.page] if 0 <= a.page < len(pages) else pages[0]
        b = None if full else crop_bounds(a)
        return _img_response(pg.path, b[0] if b else None, b[1] if b else None, w,
                             x0 if b else None, x1 if b else None)

    # ---------------------------------------------------------- answer actions

    def _resolve(s: Session, exam: Exam, a: Answer, points: float, note: str) -> None:
        status = "correct" if a.max_points > 0 and points >= a.max_points - EPS else "wrong"
        _set(s, exam.id, "answer", a, "points", points, note)
        _set(s, exam.id, "answer", a, "status", status, note)
        _set(s, exam.id, "answer", a, "points_overridden", True, note)

    def _mark_accepted(s: Session, exam_id: str, a: Answer, value: bool, note: str) -> bool:
        was = accepted_answers(s, exam_id).get(a.id, False)
        if was == value:
            return False
        dbm.record_change(s, exam_id=exam_id, entity="answer", entity_id=a.id, field="accepted",
                          old=was, new=value, note=note)
        return True

    @app.post("/api/answer/{aid}/accept")
    def act_accept(aid: int):
        """Confirm the grade as shown. Keeps points and status; only marks the answer checked,
        so a later key change can still regrade it."""
        with session() as s:
            a, sub, exam, spec, q = load_answer(s, aid)
            changed = _mark_accepted(s, exam.id, a, True, f"accepted {fmt_pts(a.points)}/{fmt_pts(a.max_points)}")
            s.commit()
            return {"ok": True, "changed": changed, "answer": answer_json(s, exam.id, a)}

    @app.post("/api/answer/{aid}/mark")
    async def act_mark(aid: int, request: Request):
        data = await body(request)
        status = data.get("status")
        if status not in ("correct", "wrong"):
            raise HTTPException(400, "status must be 'correct' or 'wrong'")
        with session() as s:
            a, exam = mark_answer(s, aid, status)
            s.commit()
            return {"ok": True, "answer": answer_json(s, exam.id, a)}

    def mark_answer(s: Session, aid: int, status: str, note: str = "") -> tuple[Answer, Exam]:
        a, sub, exam, spec, q = load_answer(s, aid)
        if status == points_kind(a) and not a.points_overridden:
            # agrees with the auto-grade: mark it checked without pinning the score,
            # so a later key change can still regrade it
            if a.status == "review":
                _mark_accepted(s, exam.id, a, True, f"confirmed {status}{note}")
        else:
            _resolve(s, exam, a, a.max_points if status == "correct" else 0.0, f"marked {status}{note}")
        return a, exam

    @app.post("/api/answers/mark")
    async def act_mark_many(request: Request):
        """Mark several answers correct or wrong at once (the Answers tab's group buttons).
        JSON {"ids": [...], "status": "correct" | "wrong"}; all of one exam."""
        data = await body(request)
        status, ids = data.get("status"), data.get("ids")
        if status not in ("correct", "wrong"):
            raise HTTPException(400, "status must be 'correct' or 'wrong'")
        if not isinstance(ids, list) or not ids or len(ids) > 2000 or \
                not all(isinstance(x, int) and not isinstance(x, bool) for x in ids):
            raise HTTPException(400, "ids must be a non-empty list of answer ids")
        ids = list(dict.fromkeys(ids))
        with session() as s:
            exams = set()
            for aid in ids:
                a, exam = mark_answer(s, aid, status, f" (with {len(ids) - 1} other{'s' if len(ids) != 2 else ''})"
                                      if len(ids) > 1 else "")
                exams.add(exam.id)
            if len(exams) > 1:
                s.rollback()
                raise HTTPException(400, "answers of more than one exam")
            s.commit()
        return {"ok": True, "marked": len(ids), "status": status}

    @app.post("/api/answer/{aid}/points")
    async def act_points(aid: int, request: Request):
        data = await body(request)
        try:
            pts = float(data.get("points"))
        except (TypeError, ValueError):
            raise HTTPException(400, "points must be a number")
        with session() as s:
            a, sub, exam, spec, q = load_answer(s, aid)
            if pts < 0 or pts > a.max_points + EPS:
                raise HTTPException(400, f"points must be between 0 and {fmt_pts(a.max_points)}")
            _resolve(s, exam, a, pts, "points set manually")
            s.commit()
            return {"ok": True, "answer": answer_json(s, exam.id, a)}

    @app.post("/api/answer/{aid}/text")
    async def act_text(aid: int, request: Request):
        data = await body(request)
        text = str(data.get("text", "")).strip()
        with session() as s:
            a, sub, exam, spec, q = load_answer(s, aid)
            note = "text corrected"
            _set(s, exam.id, "answer", a, "final_text", text, note)
            _set(s, exam.id, "answer", a, "text_overridden", True, note)
            # a corrected reading should be regraded, so drop a manual score
            _set(s, exam.id, "answer", a, "points_overridden", False, note)
            _regrade(s, exam.id, a, q, spec.near_miss_distance, "regrade after text correction")
            s.commit()
            return {"ok": True, "answer": answer_json(s, exam.id, a)}

    @app.post("/api/answer/{aid}/reset")
    def act_reset(aid: int):
        with session() as s:
            a, sub, exam, spec, q = load_answer(s, aid)
            note = "reset to auto-grade"
            _set(s, exam.id, "answer", a, "text_overridden", False, note)
            _set(s, exam.id, "answer", a, "points_overridden", False, note)
            _mark_accepted(s, exam.id, a, False, note)
            _regrade(s, exam.id, a, q, spec.near_miss_distance, note)
            s.commit()
            return {"ok": True, "answer": answer_json(s, exam.id, a)}

    @app.post("/api/answer/{aid}/add-to-key")
    async def act_add_to_key(aid: int, request: Request):
        data = await body(request)
        with session() as s:
            a, sub, exam, spec, q = load_answer(s, aid)
            text = str(data.get("text") or a.final_text).strip()
            if not text:
                raise HTTPException(400, "Nothing to add: the answer is blank")
            same = (lambda x: x.strip() == text) if q.case_sensitive else (lambda x: _norm(x) == _norm(text))
            added = not any(same(x) for x in q.answers)
            n = changed = 0
            if added:
                n, changed, _ = update_question(s, exam, q.id, answers=[*q.answers, text],
                                                note=f"added from answer {a.id}")
            s.commit()
            return {"ok": True, "added": added, "question": q.id, "text": text,
                    "regraded": n, "changed": changed, "answer": answer_json(s, exam.id, a)}

    # ---------------------------------------------------------- submission actions

    @app.post("/api/submission/{sid}/assign")
    async def act_assign(sid: int, request: Request):
        data = await body(request)
        new = (str(data.get("student_id") or "").strip()) or None
        with session() as s:
            sub = s.get(Submission, sid)
            if sub is None:
                raise HTTPException(404, "sheet not found")
            if new is not None:
                ok = s.exec(select(Student).where(Student.exam_id == sub.exam_id,
                                                  Student.student_id == new)).first()
                if ok is None:
                    raise HTTPException(400, f"{new} is not on the roster for this exam")
            if _set(s, sub.exam_id, "submission", sub, "student_id", new, "manual assignment"):
                m = json.loads(sub.match_json or "{}") or {"sheet_index": sub.sheet_index, "candidates": [],
                                                          "flags": []}
                m.update(student_id=new, method="manual" if new else "unmatched", score=1.0 if new else 0.0)
                sub.match_json = json.dumps(m, ensure_ascii=False)
            s.commit()
            return {"ok": True, "student_id": sub.student_id}

    @app.post("/api/submission/{sid}/confirm-match")
    def act_confirm_match(sid: int):
        """A human checked the roster match and agrees with it."""
        with session() as s:
            sub = s.get(Submission, sid)
            if sub is None:
                raise HTTPException(404, "sheet not found")
            if not sub.student_id:
                raise HTTPException(400, "This sheet has no student to confirm; assign one instead")
            m = json.loads(sub.match_json or "{}") or {"sheet_index": sub.sheet_index, "score": 1.0,
                                                      "candidates": [], "flags": []}
            old = m.get("method", "")
            if old != "manual":
                dbm.record_change(s, exam_id=sub.exam_id, entity="submission", entity_id=sub.id,
                                  field="match.method", old=old, new="manual",
                                  note=f"match to {sub.student_id} confirmed")
                m.update(student_id=sub.student_id, method="manual")
                sub.match_json = json.dumps(m, ensure_ascii=False)
                s.add(sub)
            s.commit()
            return {"ok": True, "student_id": sub.student_id}

    @app.post("/api/submission/{sid}/reviewed")
    async def act_reviewed(sid: int, request: Request):
        data = await body(request)
        with session() as s:
            sub = s.get(Submission, sid)
            if sub is None:
                raise HTTPException(404, "sheet not found")
            _set(s, sub.exam_id, "submission", sub, "reviewed", bool(data.get("reviewed", True)))
            s.commit()
            return {"ok": True, "reviewed": sub.reviewed}

    @app.post("/api/submission/{sid}/rotate")
    async def act_rotate(sid: int, request: Request):
        data = await body(request)
        try:
            page_no, deg = int(data.get("page", 0)), int(data.get("degrees", 90)) % 360
        except (TypeError, ValueError):
            raise HTTPException(400, "page and degrees must be integers")
        if deg not in (90, 180, 270):
            raise HTTPException(400, "degrees must be 90, 180 or 270")
        with session() as s:
            sub = s.get(Submission, sid)
            if sub is None:
                raise HTTPException(404, "sheet not found")
            pages = json.loads(sub.pages_json)
            if not 0 <= page_no < len(pages):
                raise HTTPException(404, "page not found")
            pg = pages[page_no]
            ingest.rotate_page_file(pg["path"], deg)
            old_rot = pg.get("rotation", 0)
            pg["rotation"] = (old_rot + deg) % 360
            if deg in (90, 270):
                pg["width"], pg["height"] = pg.get("height"), pg.get("width")
            dbm.record_change(s, exam_id=sub.exam_id, entity="submission", entity_id=sub.id,
                              field=f"page{page_no}.rotation", old=old_rot, new=pg["rotation"],
                              note=f"rotated {deg}° clockwise")
            sub.pages_json = json.dumps(pages, ensure_ascii=False)
            s.add(sub)
            # answer positions were measured on the old orientation
            for a in dbm.answers_for(s, sub.id):
                if a.page != page_no or a.y_top is None or a.y_bottom is None:
                    continue
                if deg == 180:
                    a.y_top, a.y_bottom = 1 - a.y_bottom, 1 - a.y_top
                    rs = answer_readings(a)
                    for r in rs:
                        if isinstance(r.get("x_left"), (int, float)) and isinstance(r.get("x_right"), (int, float)):
                            r["x_left"], r["x_right"] = 1 - r["x_right"], 1 - r["x_left"]
                    a.readings_json = json.dumps(rs, ensure_ascii=False)
                else:
                    a.y_top = a.y_bottom = None
                s.add(a)
            s.commit()
            return {"ok": True, "rotation": pg["rotation"]}

    # ---------------------------------------------------------- exam actions: regrade, re-read

    def busy_detail(job: dict) -> str:
        label = job_label(job)
        return f"{label[:1].upper()}{label[1:]} is still running; try again when it finishes"

    @app.post("/api/exam/{exam_id}/regrade")
    def act_regrade(exam_id: str):
        """Regrade every answer from the stored readings against the current key; manual scores stay."""
        if jobs.is_running(exam_id):
            raise HTTPException(409, "This exam is being re-read; regrade when it finishes")
        running = jobs.running()
        if running and running.get("course"):
            cc = exam_course(exam_id)
            if cc and cc["id"] == running["course"]:
                raise HTTPException(409, "This course is being synced; regrade when it finishes")
        with session() as s:
            exam = get_exam(s, exam_id)
            n, changed = regrade_exam(s, exam)
            dbm.record_change(s, exam_id=exam_id, entity="exam", entity_id=exam_id, field="regrade",
                              old="", new=f"{changed} of {n} answers changed",
                              note="regrade all against the current key")
            s.commit()
        return {"ok": True, "regraded": n, "changed": changed}

    @app.get("/api/exam/{exam_id}/job")
    def job_status(exam_id: str):
        with session() as s:
            get_exam(s, exam_id)
        cc = exam_course(exam_id)
        return job_state(course_job_key(cc["id"]) if cc and cc["exists"] else exam_id)

    @app.post("/api/exam/{exam_id}/reread")
    async def act_reread(exam_id: str, request: Request):
        """Start a background re-read (OCR with Claude) of the exam's PDF, or of an uploaded
        replacement (multipart field "pdf"). Poll GET /api/exam/{exam_id}/job for progress.

        For an exam of a course an uploaded PDF goes into the course's pdf/ folder (field
        "replace": "1" replaces the date's PDFs, "0" adds one) and a course sync of that
        date runs; field "force": "1" (no file) re-reads the date's PDF even when nothing
        changed. Poll GET /api/course/{id}/job."""
        with session() as s:
            current_pdf = get_exam(s, exam_id).pdf_path or ""
        cc = exam_course(exam_id)
        if cc and cc["exists"]:
            return await course_upload_flow(request, cc["id"], fixed_session=cc["session"])
        running = jobs.running()
        if running:  # refuse before receiving a large upload
            raise HTTPException(409, busy_detail(running))
        upload = await save_pdf_upload(request, upload_dir(db_path, exam_id))
        if upload is None:
            if not current_pdf:
                raise HTTPException(400, "No PDF is recorded for this exam; choose a PDF file to upload")
            if not Path(current_pdf).is_file():
                raise HTTPException(400, f"The exam's PDF is missing ({current_pdf}); choose a PDF file to upload")
        pdf_label = str(upload) if upload else current_pdf

        def work(progress):
            from autograde import pipeline  # imported late: the app must start without it
            rerun = getattr(pipeline, "rerun", None)
            if rerun is None:
                raise RuntimeError("re-reading is not available: autograde.pipeline.rerun is missing")
            return rerun(db_path=db_path, exam_id=exam_id, readers=list(pipeline.DEFAULT_READERS),
                         work_dir=Path(db_path).parent / "runs", pdf=upload, progress=progress)

        def log_job(new: str, note: str) -> None:
            with session() as s:
                dbm.record_change(s, exam_id=exam_id, entity="exam", entity_id=exam_id,
                                  field="reread_job", old="running" if new != "running" else "",
                                  new=new, note=note)
                s.commit()

        def on_start(job: dict) -> None:
            log_job("running", f"re-read started: {pdf_label}" + (" (uploaded)" if upload else ""))

        def on_end(job: dict) -> None:
            if job["state"] == "done":
                st = job["stats"] or {}
                note = ", ".join(f"{k} {st[k]}" for k in
                                 ("sheets", "matched", "unmatched", "review", "carried", "reopened", "dropped")
                                 if k in st)
                log_job("done", f"re-read finished: {note}" if note else "re-read finished")
            else:
                log_job("failed", f"re-read failed: {job['error']}")

        try:
            job = jobs.start(exam_id, work, pdf=pdf_label, on_start=on_start, on_end=on_end,
                             info={"kind": "reread", "exam_id": exam_id, "label": f"a re-read of exam {exam_id}"},
                             describe_error=describe_job_error)
        except JobBusy as e:
            if upload:
                upload.unlink(missing_ok=True)
            raise HTTPException(409, busy_detail(e.job))
        return {"ok": True, "job": job}

    return app


def serve(db_path: str | Path, host: str = "127.0.0.1", port: int = 8000,
          input_root: str | Path = DEFAULT_INPUT_ROOT) -> None:
    """Run the dashboard. Refuses to run without a password when it could be
    reachable from outside: a non-loopback host, or AUTOGRADE_REQUIRE_PASSWORD=1
    (set by the systemd unit, since the Cloudflare tunnel exposes localhost)."""
    import os

    import uvicorn

    from .auth import load_password
    exposed = host not in ("127.0.0.1", "localhost", "::1") or os.environ.get("AUTOGRADE_REQUIRE_PASSWORD") == "1"
    if exposed and not load_password(db_path):
        raise SystemExit("refusing to serve without a password: set AUTOGRADE_PASSWORD or "
                         "write it to data/.dashboard-password")
    uvicorn.run(create_app(db_path, input_root), host=host, port=port, log_level="info", proxy_headers=True,
                forwarded_allow_ips="127.0.0.1")


if __name__ == "__main__":
    import argparse

    p = argparse.ArgumentParser(description="Serve the autograde review dashboard")
    p.add_argument("db", help="path to the SQLite database")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--input", default=DEFAULT_INPUT_ROOT, help="folder with one subfolder per course")
    args = p.parse_args()
    serve(args.db, args.host, args.port, args.input)
