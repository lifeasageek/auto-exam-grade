"""Normalize and grade answers; combine readers into flags."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

from rapidfuzz.distance import Levenshtein

from .models import (REVIEW_FLAGS, AnswerReading, ExamSpec, GradeResult,
                     QuestionSpec, SheetReading)

# ---------------------------------------------------------------- normalization

_WS = re.compile(r"\s+")
# hyphen-minus, hyphen, non-breaking hyphen, figure dash, en/em dash, horizontal
# bar, minus sign, slash, underscore, whitespace: equivalent word separators
# between words, but signs / fraction bars / ranges next to a digit
_SEP = re.compile(r"[\s\-‐‑‒–—―−/_]+")
_DASHES = str.maketrans({c: "-" for c in "‐‑‒–—―−"})


def normalize_text(text: str, case_sensitive: bool = False) -> str:
    """Common normalization: NFKC, collapse whitespace, trim, strip trailing . and ,"""
    t = unicodedata.normalize("NFKC", text or "")
    t = _WS.sub(" ", t).strip()
    t = re.sub(r"[\s.,]+$", "", t)
    return t if case_sensitive else t.casefold()


def word_forms(text: str, case_sensitive: bool = False) -> tuple[str, str]:
    """(spaced, compact): separators unified to one space, and removed entirely.

    A separator run is only a word boundary when it is not next to a digit:
    "control-flow" / "context/tool" -> "control flow", but "-1", "1/2", "1e-3",
    "10-3" keep their sign or slash (dash variants unified to "-"). Plain spaces
    are always boundaries ("4 kB" -> "4kb" compact), except that a space between
    two digits is kept in the compact form, so "1 2" never equals "12"."""
    t = normalize_text(text, case_sensitive)
    spaced: list[str] = []
    compact: list[str] = []
    pos = 0
    for m in _SEP.finditer(t):
        word = t[pos:m.start()]
        spaced.append(word)
        compact.append(word)
        pos = m.end()
        prev = t[m.start() - 1] if m.start() > 0 else ""
        nxt = t[m.end()] if m.end() < len(t) else ""
        punct = _WS.sub("", m.group()).translate(_DASHES)
        if punct and (prev.isdigit() or nxt.isdigit()):
            spaced.append(punct)
            compact.append(punct)
        elif prev and nxt:  # an inner word boundary; leading/trailing ones are dropped
            spaced.append(" ")
            compact.append(" " if prev.isdigit() and nxt.isdigit() else "")
    spaced.append(t[pos:])
    compact.append(t[pos:])
    return "".join(spaced), "".join(compact)


# circled / dingbat digits -> plain numbers. Mapped before NFKC so that "①②"
# becomes two numbers ("1 2"), not "12".
_CIRCLED: dict[str, int] = {}
for _i in range(20):
    _CIRCLED[chr(0x2460 + _i)] = _i + 1  # ① .. ⑳
    _CIRCLED[chr(0x2474 + _i)] = _i + 1  # ⑴ .. ⒇
    _CIRCLED[chr(0x2488 + _i)] = _i + 1  # ⒈ .. ⒛
for _i in range(10):
    _CIRCLED[chr(0x2776 + _i)] = _i + 1  # ❶ .. ❿
    _CIRCLED[chr(0x2780 + _i)] = _i + 1  # ➀ .. ➉
    _CIRCLED[chr(0x278A + _i)] = _i + 1  # ➊ .. ➓
_CIRCLED["⓪"] = 0  # ⓪

_NUM_WORDS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen "
    "fourteen fifteen sixteen seventeen eighteen nineteen twenty".split())}
_NUM_WORD_RE = re.compile(r"\b(" + "|".join(_NUM_WORDS) + r")\b")


def parse_choice(text: str) -> list[int]:
    """Distinct option numbers in order of appearance: "2", "②", "(2)", "2번", "two"."""
    t = "".join(f" {_CIRCLED[c]} " if c in _CIRCLED else c for c in text or "")
    t = unicodedata.normalize("NFKC", t).casefold()
    found: list[tuple[int, int]] = [(m.start(), int(m.group())) for m in re.finditer(r"\d+", t)]
    found += [(m.start(), _NUM_WORDS[m.group(1)]) for m in _NUM_WORD_RE.finditer(t)]
    out: list[int] = []
    for _, n in sorted(found):
        if n not in out:
            out.append(n)
    return out


_NUMBER_RE = re.compile(
    r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?(?:\s*/\s*\d+(?:\.\d+)?)?")


def parse_numbers(text: str) -> list[float]:
    """Distinct numeric values in text: ints, floats, fractions, thousands separators."""
    t = unicodedata.normalize("NFKC", text or "")
    t = t.replace("−", "-").replace("⁄", "/")
    t = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", t)  # 1,000,000 -> 1000000
    out: list[float] = []
    for m in _NUMBER_RE.finditer(t):
        s = m.group().replace(" ", "")
        try:
            if "/" in s:
                num, den = s.split("/")
                if float(den) == 0:
                    continue
                v = float(num) / float(den)
            else:
                v = float(s)
        except ValueError:
            continue
        if not any(abs(v - o) <= 1e-12 * max(1.0, abs(o)) for o in out):
            out.append(v)
    return out


def _fmt_num(v: float) -> str:
    return str(int(v)) if float(v).is_integer() and abs(v) < 1e15 else repr(v)


def _num_eq(a: float, b: float, tol: float) -> bool:
    return abs(a - b) <= tol + 1e-9 * max(1.0, abs(a), abs(b))


def _plain_number(text: str) -> float | None:
    """Value if text is just one number (no other words), else None."""
    t = normalize_text(text)
    t = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", t)
    if not re.fullmatch(_NUMBER_RE, t):
        return None
    vals = parse_numbers(t)
    return vals[0] if len(vals) == 1 else None


# ---------------------------------------------------------------- grading core

@dataclass
class _Analysis:
    normalized: str
    key: object  # what readers must agree on
    correct: bool | None
    matched: str | None = None
    flags: list[str] = field(default_factory=list)


def _word_match(q: QuestionSpec, text: str) -> str | None:
    if q.exact:  # whitespace collapsed, nothing else
        norm = normalize_text(text, q.case_sensitive)
        return next((a for a in q.answers if normalize_text(a, q.case_sensitive) == norm), None)
    spaced, compact = word_forms(text, q.case_sensitive)
    num = _plain_number(text)
    for a in q.answers:
        a_sp, a_cp = word_forms(a, q.case_sensitive)
        if spaced == a_sp or compact == a_cp:
            return a
        # a key written with a leading zero ("01", printed output) is compared as text
        if num is not None and not re.match(r"^\s*[-+]?0\d", a):
            a_num = _plain_number(a)
            if a_num is not None and _num_eq(num, a_num, q.tolerance):
                return a
    return None


def typo_budget(answer: str) -> int:
    """Edits still counted as a typo of `answer`: 0 up to 4 letters, 1 up to 7, else 2.
    Never applied when digits are involved ("CVE-2023" vs "CVE-2024")."""
    n = len(word_forms(answer, False)[1])
    return 0 if n <= 4 else 1 if n <= 7 else 2


def _closest_word(q: QuestionSpec, text: str) -> tuple[str | None, int]:
    spaced, compact = word_forms(text, q.case_sensitive)
    best, best_d = None, 10**9
    for a in q.answers:
        a_sp, a_cp = word_forms(a, q.case_sensitive)
        d = min(Levenshtein.distance(spaced, a_sp), Levenshtein.distance(compact, a_cp))
        # a guess sharing nothing with a very short answer is not a "near miss"
        if d >= len(a_cp):
            continue
        if d < best_d:
            best, best_d = a, d
    return best, best_d


def _analyze(q: QuestionSpec, text: str, near_miss_distance: int) -> _Analysis:
    norm = normalize_text(text, q.case_sensitive)
    if not norm:
        return _Analysis("", "", False, flags=["blank"])

    if q.type == "choice":
        nums = parse_choice(text)
        if not nums:
            return _Analysis(norm, norm, None, flags=["unparseable"])
        normalized = ",".join(str(n) for n in nums)
        if len(nums) > 1:
            return _Analysis(normalized, tuple(sorted(nums)), None, flags=["multiple_answers"])
        for a in q.answers:
            if parse_choice(a)[:1] == nums:
                return _Analysis(normalized, nums[0], True, a)
        return _Analysis(normalized, nums[0], False)

    if q.type == "number":
        # Compared by value ("4kB" = "4 kB" = 4). The only text comparison is exact
        # (after normalize_text): never separator-collapsed, which would turn
        # "-5" into "5", "1/2" into "12", "1e-3" into "1e3".
        vals = parse_numbers(text)
        exact = next((a for a in q.answers if normalize_text(a, q.case_sensitive) == norm), None)
        if len(vals) != 1 and exact is not None:  # e.g. key "10-3" written "10-3"
            return _Analysis(norm, norm, True, exact)
        if not vals:
            return _Analysis(norm, norm, None, flags=["unparseable"])
        if len(vals) > 1:
            return _Analysis(",".join(_fmt_num(v) for v in vals), tuple(vals), None,
                             flags=["multiple_answers"])
        v = vals[0]
        best, best_diff = None, float("inf")
        for a in q.answers:
            a_vals = parse_numbers(a)
            if len(a_vals) != 1:
                continue
            if _num_eq(v, a_vals[0], q.tolerance):
                return _Analysis(_fmt_num(v), v, True, a)
            if abs(v - a_vals[0]) < best_diff:
                best, best_diff = a, abs(v - a_vals[0])
        if exact is not None:  # one number, but the key is not a single number
            return _Analysis(_fmt_num(v), v, True, exact)
        return _Analysis(_fmt_num(v), v, False, best)

    # word
    spaced, compact = word_forms(text, q.case_sensitive)
    matched = _word_match(q, text)
    if matched is not None:
        return _Analysis(spaced, compact, True, matched)
    closest, d = _closest_word(q, text)
    # Small spelling errors get full marks, marked "typo" so the dashboard shows it
    # (course policy). The budget grows with the answer's length so a short answer
    # cannot turn into a different word: "late" vs "fate" is not a typo.
    has_digit = any(c.isdigit() for c in text + (closest or ""))
    if closest is not None and not has_digit and not q.exact and d <= typo_budget(closest):
        return _Analysis(spaced, compact, True, closest, ["typo"])
    if q.case_sensitive and not q.exact:
        # differs only in case from a case-sensitive key ("spd" for "SPD")
        ci = _word_match(q.model_copy(update={"case_sensitive": False}), text)
        if ci is not None:
            return _Analysis(spaced, compact, True, ci, ["typo"])
    # just past the typo budget: a human decides (one edit more than a typo allows)
    near = closest is not None and d <= max(near_miss_distance, typo_budget(closest) + 1)
    flags = ["near_miss"] if near else []
    if _other_language(q, text):
        flags.append("other_language")
    return _Analysis(spaced, compact, False, closest, flags)


def _has_hangul(s: str) -> bool:
    return any("\uac00" <= c <= "\ud7a3" or "\u3131" <= c <= "\u318e" for c in s)


def _has_latin(s: str) -> bool:
    return any(c.isascii() and c.isalpha() for c in s)


def _other_language(q: QuestionSpec, text: str) -> bool:
    """A wrong answer written in another script than every accepted answer,
    e.g. Korean "비동기적으로" for "asynchronously": maybe a correct translation,
    so a human decides."""
    if _has_hangul(text) and not any(_has_hangul(a) for a in q.answers):
        return True
    return _has_latin(text) and not _has_hangul(text) and q.answers != [] and all(
        _has_hangul(a) and not _has_latin(a) for a in q.answers)


def award_points(q: QuestionSpec, correct: bool | None, matched: str | None = None) -> float:
    """Points for an auto-graded answer. Partial credit (e.g. per accepted answer,
    or for near misses) would go here; for now it is all-or-nothing."""
    return q.points if correct else 0.0


# "missing" (no reader found the question) is not in models.REVIEW_FLAGS but must
# not be silently marked wrong: the reader may have skipped a real answer
_EXTRA_REVIEW_FLAGS = {"missing"}


def _status(flags: list[str], correct: bool | None) -> str:
    if any(f in REVIEW_FLAGS or f in _EXTRA_REVIEW_FLAGS for f in flags) or correct is None:
        return "review"
    return "correct" if correct else "wrong"


def _result(q: QuestionSpec, text: str, a: _Analysis, flags: list[str]) -> GradeResult:
    flags = [f for f in dict.fromkeys(flags)]  # dedupe, keep order
    return GradeResult(
        question=q.id, final_text=text, normalized=a.normalized, auto_correct=a.correct,
        points=award_points(q, a.correct, a.matched), max_points=q.points,
        status=_status(flags, a.correct), flags=flags, matched_answer=a.matched,
    )


def _no_key(q: QuestionSpec, text: str) -> _Analysis:
    return _Analysis(normalize_text(text, q.case_sensitive), None, None)


# ---------------------------------------------------------------- public API

def grade_text(q: QuestionSpec, text: str, near_miss_distance: int = 2) -> GradeResult:
    """Grade one answer string (used for manual text corrections and key edits)."""
    a = _analyze(q, text, near_miss_distance) if q.answers else _no_key(q, text)
    return _result(q, text, a, list(a.flags))


def grade_question(q: QuestionSpec, readings: list[AnswerReading | None],
                   near_miss_distance: int = 2) -> GradeResult:
    """Grade one question from all readers' readings (None = reader did not find it)."""
    present = [r for r in readings if r is not None]
    if not present:
        return GradeResult(question=q.id, final_text="", normalized="", auto_correct=False,
                           points=0.0, max_points=q.points, status=_status(["missing"], False),
                           flags=["missing"])

    def text_of(r: AnswerReading) -> str:
        return "" if r.blank else r.text

    def analyze(r: AnswerReading | None) -> _Analysis:
        if r is None:  # not found: counts as "nothing written" for agreement
            return _Analysis("", "", False)
        if not q.answers:
            return _no_key(q, text_of(r))
        return _analyze(q, text_of(r), near_miss_distance)

    primary = present[0]
    a = analyze(primary)
    flags = list(a.flags)
    if len(readings) > 1 and len({repr(analyze(r).key) for r in readings}) > 1:
        flags.append("reader_disagree")
    if any(r.hedges for r in present):
        flags.append("hedged")
    if any(r.crossed_out for r in present):
        flags.append("crossed_out")
    if any(r.confidence == "low" for r in present):
        flags.append("low_confidence")
    return _result(q, text_of(primary), a, flags)


def _label(s: str) -> str:
    """Lenient question-label normalization: "Question 1" / "Q1." / "#1" / "1)" / "1번" -> "1"."""
    t = normalize_text(s).replace(" ", "")
    # longest alternatives first: "q" before "question" would leave "uestion1"
    t = re.sub(r"^(question|문제|문항|문|q|#)", "", t)
    return re.sub(r"[.)\]:번]+$", "", t)


def grade_sheet(spec: ExamSpec, readings: list[SheetReading]) -> list[GradeResult]:
    """One GradeResult per question in spec order."""
    results: list[GradeResult] = []
    for q in spec.questions:
        per_reader: list[AnswerReading | None] = []
        dup_conflict = False
        for sr in readings:
            hits = [ar for ar in sr.answers if _label(ar.question) == _label(q.id)]
            per_reader.append(hits[0] if hits else None)
            # the same reader reporting two different answers for one question
            if len({normalize_text("" if h.blank else h.text, q.case_sensitive)
                    for h in hits}) > 1:
                dup_conflict = True
        g = grade_question(q, per_reader, spec.near_miss_distance)
        if dup_conflict and "multiple_answers" not in g.flags:
            g.flags.append("multiple_answers")
            g.status = "review"
        results.append(g)
    return results
