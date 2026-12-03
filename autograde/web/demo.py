"""Invented demo data for the review dashboard (used by tests and for demos).

    uv run python -m autograde.web.demo /tmp/demo.db      # seed, then serve
    uv run python -m autograde.web.demo /tmp/demo.db --seed-only

All names, IDs and answers are made up. Seeding uses `demo_grade`, a tiny
built-in grader, so it works even before `autograde.grading` is implemented.
"""

from __future__ import annotations

import json
import random
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
from sqlmodel import Session

from autograde import db as dbm
from autograde.models import (
    REVIEW_FLAGS, AnswerReading, ExamSpec, GradeResult, MatchResult, PageImage, QuestionSpec,
)

EXAM_ID = "demo-quiz-3"

ROSTER = [
    ("2026-12101", "김하늘"), ("2026-12118", "이도윤"), ("2026-12127", "박서연"),
    ("2026-12135", "최민준"), ("2026-12142", "정지우"), ("2026-12159", "강예린"),
    ("2026-12163", "조현우"), ("2026-12171", "윤수아"), ("2026-12188", "장태오"),
    ("2026-12194", "임나래"), ("2026-12206", "한결"), ("2026-12213", "오세린"),
    ("2026-12229", "Mina Park"), ("2026-12237", "서주원"),
]

QUESTIONS = [
    QuestionSpec(id="1", type="word", points=1, answers=["asynchronously"],
                 prompt="Spectre-style gadgets leak data because the CPU executes instructions **____** "
                        "ahead of the branch resolution.", paper="Speculation Primer"),
    QuestionSpec(id="2", type="choice", points=1, answers=["2"],
                 prompt="Which mitigation flushes the branch predictor on context switch?",
                 options=["① SMEP", "② IBPB", "③ KPTI", "④ CET"], paper="Speculation Primer"),
    QuestionSpec(id="3", type="number", points=2, answers=["64"],
                 prompt="Cache line size in bytes on the target machine?", paper="Cache Side Channels"),
    QuestionSpec(id="4", type="word", points=1, answers=["speculative execution", "speculation"],
                 prompt="Name the CPU feature exploited by Spectre.", paper="Cache Side Channels"),
    # deliberately "wrong" key: most students write "canary"
    QuestionSpec(id="5", type="word", points=1, answers=["stack cookie"],
                 prompt="The random value placed before the return address is called a stack ____.",
                 paper="Memory Safety"),
]

# what each sheet's students wrote, per question (None = blank). Two readers per sheet;
# a tuple (a, b) means the readers disagreed.
_GOOD = ["asynchronously", "2", "64", "speculative execution", "canary"]


def demo_spec() -> ExamSpec:
    return ExamSpec(id=EXAM_ID, title="Quiz 3: Microarchitectural attacks", kind="quiz",
                    session="2026-11-17", questions=[q.model_copy(deep=True) for q in QUESTIONS])


def _norm(s: str) -> str:
    return " ".join(s.strip().lower().split())


def _lev(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _typo_budget(s: str) -> int:
    n = len(s.replace(" ", ""))
    return 0 if n <= 4 else (1 if n <= 7 else 2)


def demo_grade(q: QuestionSpec, text: str, near_miss_distance: int = 2) -> GradeResult:
    """Minimal stand-in for grading.grade_text (exact match after normalization)."""
    n = _norm(text)
    flags: list[str] = []
    if not n:
        return GradeResult(question=q.id, final_text=text, normalized=n, auto_correct=False, points=0,
                           max_points=q.points, status="wrong", flags=["blank"])
    for a in q.answers:
        if _norm(a) == n:
            return GradeResult(question=q.id, final_text=text, normalized=n, auto_correct=True,
                               points=q.points, max_points=q.points, status="correct", matched_answer=a)
    if any("\uac00" <= ch <= "\ud7a3" for ch in n) and not any(
            "\uac00" <= ch <= "\ud7a3" for a in q.answers for ch in a):
        flags.append("other_language")
    closest = min(q.answers, key=lambda a: _lev(_norm(a), n)) if q.answers else None
    if q.type == "word" and closest:
        dist = _lev(_norm(closest), n)
        budget = _typo_budget(_norm(closest)) if not any(ch.isdigit() for ch in n + closest) else 0
        if 0 < dist <= budget:  # small misspelling: full marks, marked "typo"
            return GradeResult(question=q.id, final_text=text, normalized=n, auto_correct=True,
                               points=q.points, max_points=q.points, status="correct",
                               flags=flags + ["typo"], matched_answer=closest)
        if dist == budget + 1:
            flags.append("near_miss")
    status = "review" if REVIEW_FLAGS & set(flags) else "wrong"
    return GradeResult(question=q.id, final_text=text, normalized=n, auto_correct=False, points=0,
                       max_points=q.points, status=status, flags=flags, matched_answer=closest)


def demo_grade_question(q: QuestionSpec, readings: list[AnswerReading | None],
                        near_miss_distance: int = 2) -> GradeResult:
    """Minimal stand-in for grading.grade_question."""
    texts = [r.text for r in readings if r is not None]
    if not texts:
        g = demo_grade(q, "", near_miss_distance)
        g.flags = ["missing"]
        return g
    g = demo_grade(q, texts[0], near_miss_distance)
    extra: list[str] = []
    if len({_norm(t) for t in texts}) > 1:
        extra.append("reader_disagree")
    if any(r is not None and r.crossed_out for r in readings):
        extra.append("crossed_out")
    if any(r is not None and r.hedges for r in readings):
        extra.append("hedged")
    if any(r is not None and r.confidence == "low" for r in readings):
        extra.append("low_confidence")
    g.flags = sorted(set(g.flags) | set(extra))
    if REVIEW_FLAGS & set(g.flags):
        g.status = "review"
    return g


_CJK_FONTS = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/nanum/NanumGothic.ttf",
    "/System/Library/Fonts/AppleSDGothicNeo.ttc",
    "C:/Windows/Fonts/malgun.ttf",
]


def _font(size: int):
    for path in _CJK_FONTS:  # so Korean demo text renders instead of boxes
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # very old Pillow
        return ImageFont.load_default()


def _draw_page(path: Path, header: str, answers: list[str | None], rnd: random.Random) -> PageImage:
    w, h = 1000, 1400
    img = Image.new("RGB", (w, h), "white")
    d = ImageDraw.Draw(img)
    d.text((60, 50), "Quiz 3   " + header, fill=(40, 40, 60), font=_font(34))
    d.line((60, 120, w - 60, 120), fill=(180, 180, 190), width=2)
    for i, ans in enumerate(answers):
        y = int(h * (0.16 + i * 0.15))
        d.text((60, y), f"Q{i + 1}.", fill=(90, 90, 100), font=_font(30))
        d.line((160, y + 60, w - 80, y + 60), fill=(215, 215, 222), width=1)
        if ans:
            jitter = rnd.randint(-6, 6)
            d.text((180 + jitter, y + 8), ans, fill=(20, 40, 120), font=_font(44))
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path)
    return PageImage(pdf_page=0, path=str(path), rotation=0, width=w, height=h)


def seed_demo(db_path: str | Path, img_dir: str | Path | None = None, seed: int = 7) -> str:
    """Create (or extend) a SQLite DB with one invented quiz. Returns the exam id."""
    db_path = Path(db_path)
    img_dir = Path(img_dir) if img_dir else db_path.parent / f"{db_path.stem}_pages"
    rnd = random.Random(seed)
    spec = demo_spec()
    engine = dbm.get_engine(db_path)
    with Session(engine) as s:
        if s.get(dbm.Exam, EXAM_ID):
            return EXAM_ID
        s.add(dbm.Exam(id=spec.id, title=spec.title, kind=spec.kind, spec_json=spec.model_dump_json()))
        for sid, name in ROSTER:
            s.add(dbm.Student(exam_id=spec.id, student_id=sid, name=name))
        s.flush()

        # 11 matched sheets (3 roster students absent), plus 1 sheet that matched no one
        present = ROSTER[:11]
        sheets: list[tuple[str | None, str, str]] = [(sid, name, sid) for sid, name in present]
        sheets.append((None, "?", "2026-1?9"))
        for idx, (sid, name, written_id) in enumerate(sheets):
            per_q: list[str | tuple[str, str] | None] = []
            for qi, good in enumerate(_GOOD):
                r = rnd.random()
                if qi == 4:  # most write "canary", a few "cookie"
                    per_q.append("canary" if r < 0.8 else "stack cookie")
                elif r < 0.62:
                    per_q.append(good)
                elif r < 0.72:
                    per_q.append(None)
                elif r < 0.85 and qi in (0, 3):
                    per_q.append(good[:-2] + good[-1])  # misspelling -> near miss
                elif r < 0.93:
                    per_q.append((good, {"2": "3", "64": "61"}.get(good, good.upper()[:4])))
                else:
                    per_q.append({"2": "4", "64": "32"}.get(good, "branch prediction"))
            if idx == 8:
                per_q[0] = "비동기적으로"  # Korean answer to an English key
            if idx == 2:
                per_q[0] = "asynchronosly"  # one letter off -> typo, full marks
            if idx == 9:
                per_q[0] = "asyncronsly"  # three letters off -> near miss, needs a check
            shown = [p[0] if isinstance(p, tuple) else p for p in per_q]
            page = _draw_page(img_dir / f"sheet{idx:02d}.png", f"ID {written_id}   {name}", shown, rnd)
            readings = []
            for reader_i, reader in enumerate(("claude-code:sonnet", "claude-code:opus")):
                ans = []
                for qi, p in enumerate(per_q):
                    text = (p[reader_i] if isinstance(p, tuple) else p) or ""
                    yt = None if (idx == 3 and qi == 2) else round(0.16 + qi * 0.15, 3)
                    ans.append(AnswerReading(
                        question=str(qi + 1), text=text, blank=not text,
                        crossed_out=["kpti"] if (qi == 1 and idx == 2) else [],
                        hedges=["(cache?)"] if (qi == 3 and idx == 5 and reader_i == 0) else [],
                        extra_text="because the predictor is shared" if (qi == 1 and idx == 4) else "",
                        confidence="low" if (idx == 6 and qi == 0) else "medium",
                        y_top=yt, y_bottom=None if yt is None else round(yt + 0.07, 3)))
                readings.append({"reader": reader, "student_id_text": written_id, "name_text": name,
                                 "header_confidence": "medium", "answers": [a.model_dump() for a in ans],
                                 "other_text": "", "warnings": []})
            if sid and idx == 7:
                match = MatchResult(sheet_index=idx, student_id=sid, score=0.58, method="name_only",
                                    candidates=[(ROSTER[11][0], 0.41)], flags=["low_score"])
            elif sid:
                match = MatchResult(sheet_index=idx, student_id=sid, score=0.97, method="id_fuzzy+name")
            else:
                match = MatchResult(sheet_index=idx, student_id=None, score=0.31, method="unmatched",
                                    candidates=[(ROSTER[12][0], 0.31), (ROSTER[13][0], 0.22)],
                                    flags=["low_score"])
            sub = dbm.Submission(exam_id=spec.id, sheet_index=idx, pages_json=json.dumps([page.model_dump()]),
                                 readings_json=json.dumps(readings, ensure_ascii=False), student_id=sid,
                                 match_json=match.model_dump_json(), reviewed=idx in (0, 1))
            s.add(sub)
            s.flush()
            for qi, q in enumerate(spec.questions):
                ars = [AnswerReading.model_validate(r["answers"][qi]) for r in readings]
                g = demo_grade_question(q, ars, spec.near_miss_distance)
                a = dbm.Answer(submission_id=sub.id, question=q.id,
                               readings_json=json.dumps([{"reader": r["reader"], **r["answers"][qi]}
                                                         for r in readings], ensure_ascii=False),
                               y_top=ars[0].y_top, y_bottom=ars[0].y_bottom, page=0)
                dbm.apply_grade(a, g)
                s.add(a)
        s.commit()
    return EXAM_ID


def install_demo_grader() -> None:
    """Point autograde.grading at the demo grader (for demos before grading is implemented)."""
    from autograde import grading
    grading.grade_text = demo_grade
    grading.grade_question = demo_grade_question


if __name__ == "__main__":
    import argparse

    p = argparse.ArgumentParser(description="Seed an invented demo exam and serve the dashboard")
    p.add_argument("db")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--seed-only", action="store_true")
    p.add_argument("--demo-grader", action="store_true", help="use the built-in demo grader")
    a = p.parse_args()
    print("seeded", seed_demo(a.db))
    if not a.seed_only:
        if a.demo_grader:
            install_demo_grader()
        from autograde.web.app import serve
        serve(a.db, a.host, a.port)
