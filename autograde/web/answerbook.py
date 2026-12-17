"""Every student answer of a date, grouped per question by what was written.

For the course "Answers" tab: per question, the accepted answers and one group per distinct
answer text (normalized the way the grader compares), with who wrote it and how it was
graded. Wrong answers that look like the key (spelling, a variant form, the key inside a
longer answer) are marked "close", and a text graded differently for different students is
marked "mixed", so a human can spot answers that deserve credit in one pass.

`d` is the app's ExamData (duck-typed: spec, questions, answers, sub_by_id, name_of,
is_open(a)); this module does not import the app.
"""

from __future__ import annotations

import difflib
from collections import Counter, defaultdict
from typing import Any

from autograde import grading

EPS = 1e-9
CLOSE_RATIO = 0.75  # similarity to an accepted answer from which a wrong answer is "close"
CLOSE_FLAGS = {"near_miss", "typo"}  # grader flags that mean "almost the key"
KIND_ORDER = {"correct": 0, "partial": 1, "mixed": 2, "review": 3, "wrong": 4}


def _kind(a) -> str:
    if a.max_points > 0 and a.points >= a.max_points - EPS:
        return "correct"
    return "partial" if a.points > EPS else "wrong"


def similarity(norm: str, keys: list[str]) -> tuple[float, str | None]:
    """(best ratio 0..1, the accepted answer it was against). An answer that contains a
    key (or is contained in one, 3+ letters) counts as 0.9 at least."""
    best, which = 0.0, None
    for k in keys:
        if not k or not norm:
            continue
        r = difflib.SequenceMatcher(None, norm, k).ratio()
        if len(k) >= 3 and len(norm) >= 3 and (k in norm or norm in k):
            r = max(r, 0.9)
        if r > best:
            best, which = r, k
    return round(best, 3), which


def key_chips(q, file_q) -> list[dict]:
    """The accepted answers of a question, each with where it comes from: "file" (in
    answer-key.md as last synced), "here" (added in the dashboard), or "removed" (in the
    file but taken out in the dashboard). file_q is the question as last synced, or None
    when unknown (then nothing is marked)."""
    cs = q.case_sensitive
    if file_q is None:
        return [{"text": k, "origin": "file"} for k in q.answers]
    in_file = {grading.normalize_text(k, cs) for k in file_q.answers}
    now = {grading.normalize_text(k, cs) for k in q.answers}
    out = [{"text": k, "origin": "file" if grading.normalize_text(k, cs) in in_file else "here"} for k in q.answers]
    out += [{"text": k, "origin": "removed"} for k in file_q.answers if grading.normalize_text(k, cs) not in now]
    return out


def question_groups(d, q, file_q=None) -> dict[str, Any]:
    """One question: its key (with each answer's origin) and the groups of answers, in
    review order."""
    cs = q.case_sensitive
    keys = [grading.normalize_text(k, cs) for k in q.answers]
    chips = key_chips(q, file_q)
    added_here = {grading.normalize_text(c["text"], cs) for c in chips if c["origin"] == "here"}
    texty = q.type not in ("choice",)
    by: dict[str, list] = defaultdict(list)
    for a in d.answers:
        if a.question == q.id:
            by[grading.normalize_text(a.final_text or "", cs)].append(a)
    groups = []
    for norm, answers in by.items():
        rows = []
        for a in answers:
            sub = d.sub_by_id.get(a.submission_id)
            sid = sub.student_id if sub else None
            rows.append({
                "aid": a.id, "ans": a, "sub_id": a.submission_id, "student_id": sid,
                "name": d.name_of.get(sid, "?") if sid else f"Sheet {sub.sheet_index + 1}" if sub else "?",
                "kind": _kind(a), "open": d.is_open(a), "points": a.points, "max": a.max_points,
                "overridden": a.points_overridden, "text": a.final_text or "", "flags": list(a.flags),
            })
        rows.sort(key=lambda r: (KIND_ORDER[r["kind"]], r["name"]))
        kinds = Counter(r["kind"] for r in rows)
        n_open = sum(1 for r in rows if r["open"])
        verdict = next(iter(kinds)) if len(kinds) == 1 else "mixed"
        blank = norm == ""
        sim, against = similarity(norm, keys) if texty and not blank else (0.0, None)
        flagged = any(set(r["flags"]) & CLOSE_FLAGS for r in rows)
        close = (verdict in ("wrong", "mixed", "partial") and not blank and norm not in keys
                 and (sim >= CLOSE_RATIO or flagged))
        shown = Counter(r["text"].strip() for r in rows).most_common(1)[0][0] if rows else ""
        groups.append({
            "norm": norm, "text": shown, "blank": blank, "rows": rows, "n": len(rows),
            "kinds": dict(kinds), "verdict": verdict, "open": n_open, "sim": sim,
            "against": against, "close": close,
            "ids_not_correct": [r["aid"] for r in rows if r["kind"] != "correct"],
            "ids_not_wrong": [r["aid"] for r in rows if r["kind"] != "wrong"],
            "in_key": norm in keys, "added_here": norm in added_here,
        })

    def order(g):
        if g["blank"]:
            return (4, 0, 0, g["norm"])
        if g["verdict"] == "correct":
            return (0, -g["n"], 0, g["norm"])
        if g["verdict"] in ("mixed", "partial") or g["open"]:
            return (1, -g["sim"], -g["n"], g["norm"])
        return (2 if g["close"] else 3, -g["sim"], -g["n"], g["norm"])

    groups.sort(key=order)
    kinds = Counter(r["kind"] for g in groups if not g["blank"] for r in g["rows"])  # wrong: written but wrong
    return {
        "q": q, "key_answers": chips, "n_here": sum(1 for c in chips if c["origin"] != "file"),
        "groups": groups, "n": sum(g["n"] for g in groups),
        "correct": kinds.get("correct", 0), "partial": kinds.get("partial", 0),
        "wrong": kinds.get("wrong", 0), "blank": sum(g["n"] for g in groups if g["blank"]),
        "open": sum(g["open"] for g in groups),
        "close": sum(1 for g in groups if g["close"]),
        "mixed": sum(1 for g in groups if g["verdict"] == "mixed"),
    }


def exam_answerbook(d, file_spec=None) -> dict[str, Any]:
    """All questions of one exam. file_spec: the exam's questions as last synced from
    answer-key.md (marks key answers added or removed in the dashboard), or None."""
    fq = {q.id: q for q in file_spec.questions} if file_spec is not None else {}
    qs = [question_groups(d, q, fq.get(q.id) if file_spec is not None else None) for q in d.questions]
    return {"questions": qs, "close": sum(x["close"] for x in qs), "mixed": sum(x["mixed"] for x in qs),
            "open": sum(x["open"] for x in qs), "n": sum(x["n"] for x in qs),
            "n_here": sum(x["n_here"] for x in qs), "file_known": file_spec is not None}
