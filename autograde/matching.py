"""Assign sheets to roster students.

score(sheet, student) = ID_WEIGHT * id_score + NAME_WEIGHT * name_score
(max over readers). If one side was not written at all, the other side alone is
used, scaled by MISSING_SIDE_FACTOR. The assignment is one-to-one, maximizing
the total score (Hungarian algorithm); pairs below MATCH_THRESHOLD are never
assigned.

An exact ID match (the written ID matches exactly one roster ID digit for digit,
and the written name does not point to a different student) is binding: such
pairs are fixed before the optimizer runs on the remaining sheets, so it never
trades one away to raise the total. A sheet that does not end up with its own top
candidate is flagged "not_best_match".
"""
from __future__ import annotations

import re
import unicodedata

from rapidfuzz import fuzz
from rapidfuzz.distance import Levenshtein

from .models import MatchResult, RosterEntry, SheetReading

ID_WEIGHT = 0.55
NAME_WEIGHT = 0.45
MISSING_SIDE_FACTOR = 0.85
MATCH_THRESHOLD = 0.45  # below this a sheet stays unmatched
LOW_SCORE = 0.70  # matched but below this -> "low_score"
STRONG = 0.70  # two sheets both preferring one student at >= this -> "duplicate"
ID_UNIQUE = 0.70  # id score that "points to" a student (for id_name_conflict)
NAME_UNIQUE = 0.85  # name score that "points to" a student

# digit errors (substitutions, or edits for unmasked ids) -> id score.
# One error is tolerated as a likely OCR misread.
_ID_ERR_SCORE = {0: 1.0, 1: 0.7, 2: 0.35}

# ---------------------------------------------------------------- student id


def _digits(s: str) -> str:
    return re.sub(r"\D", "", unicodedata.normalize("NFKC", s or ""))


def id_score(written: str, roster_id: str) -> float | None:
    """0..1 agreement of a written ID with a roster ID; None if nothing was written.

    Masked roster IDs ("202####180") keep their visible prefix and suffix; '#'
    may hide digits and dashes, so the visible prefix is aligned to the start
    and the visible suffix to the end of the written digits (substitutions only).
    Unmasked IDs are compared digit-for-digit with Levenshtein distance.
    """
    w = _digits(written)
    if not w:
        return None
    rid = unicodedata.normalize("NFKC", roster_id).strip()
    if "#" in rid:
        prefix = _digits(rid[: rid.index("#")])
        suffix = _digits(rid[rid.rindex("#") + 1:])
        errors = 0
        for i, c in enumerate(prefix):
            errors += i >= len(w) or w[i] != c
        for i, c in enumerate(reversed(suffix)):
            errors += i >= len(w) or w[-1 - i] != c
    else:
        errors = Levenshtein.distance(w, _digits(rid))
    return _ID_ERR_SCORE.get(errors, 0.0)


# ---------------------------------------------------------------- names

_L = "ㄱㄲㄴㄷㄸㄹㅁㅂㅃㅅㅆㅇㅈㅉㅊㅋㅌㅍㅎ"
_V = "ㅏㅐㅑㅒㅓㅔㅕㅖㅗㅘㅙㅚㅛㅜㅝㅞㅟㅠㅡㅢㅣ"
_T = ["", "ㄱ", "ㄲ", "ㄳ", "ㄴ", "ㄵ", "ㄶ", "ㄷ", "ㄹ", "ㄺ", "ㄻ", "ㄼ", "ㄽ", "ㄾ",
      "ㄿ", "ㅀ", "ㅁ", "ㅂ", "ㅄ", "ㅅ", "ㅆ", "ㅇ", "ㅈ", "ㅊ", "ㅋ", "ㅌ", "ㅍ", "ㅎ"]


def decompose_hangul(s: str) -> str:
    """Split Hangul syllables (U+AC00-U+D7A3) into compatibility jamo."""
    out = []
    for ch in s:
        code = ord(ch) - 0xAC00
        if 0 <= code < 11172:
            out.append(_L[code // 588] + _V[(code % 588) // 28] + _T[code % 28])
        else:
            out.append(ch)
    return "".join(out)


# jamo that handwriting OCR commonly confuses (신/임, 혜/해, 민/빈, ...)
_CONFUSABLE = [
    "ㅅㅇㅈㅊ", "ㄴㅁㅂ", "ㄱㅋ", "ㄷㅌㄹ", "ㅐㅔㅒㅖ", "ㅓㅕ", "ㅏㅑ",
    "ㅗㅛ", "ㅜㅠ", "ㅡㅢ", "ㅚㅙㅞ",
]
_CLASS = {}
for _grp in _CONFUSABLE:
    for _j in _grp:
        _CLASS.setdefault(_j, _grp[0])
_CONFUSABLE_DISCOUNT = 0.95  # an all-confusable match is a little weaker than exact


def _has_hangul(s: str) -> bool:
    return any("가" <= c <= "힣" or "ㄱ" <= c <= "ㆎ" for c in s)


def name_score(written: str, roster_name: str) -> float | None:
    """0..1 name similarity; None if no name was written."""
    w = unicodedata.normalize("NFKC", written or "").strip()
    r = unicodedata.normalize("NFKC", roster_name or "").strip()
    if not w:
        return None
    if not r:
        return 0.0
    if _has_hangul(w) and _has_hangul(r):
        wj = decompose_hangul(re.sub(r"[^가-힣ㄱ-ㆎ]", "", w))
        rj = decompose_hangul(re.sub(r"[^가-힣ㄱ-ㆎ]", "", r))
        plain = fuzz.ratio(wj, rj) / 100
        wc = "".join(_CLASS.get(c, c) for c in wj)
        rc = "".join(_CLASS.get(c, c) for c in rj)
        return max(plain, fuzz.ratio(wc, rc) / 100 * _CONFUSABLE_DISCOUNT)
    tok = lambda s: " ".join(re.findall(r"\w+", s.casefold()))  # noqa: E731
    return fuzz.token_sort_ratio(tok(w), tok(r)) / 100


# ---------------------------------------------------------------- scoring


def combine(ids: float | None, names: float | None) -> float:
    if ids is None and names is None:
        return 0.0
    if ids is None:
        return MISSING_SIDE_FACTOR * names
    if names is None:
        return MISSING_SIDE_FACTOR * ids
    return ID_WEIGHT * ids + NAME_WEIGHT * names


def _pair(readings: list[SheetReading], entry: RosterEntry) -> tuple[float, float, float]:
    """(combined, id, name) for one sheet vs one student, best over readers."""
    best_c, best_i, best_n = 0.0, 0.0, 0.0
    for sr in readings:
        i = id_score(sr.student_id_text, entry.student_id)
        n = name_score(sr.name_text, entry.name)
        best_c = max(best_c, combine(i, n))
        best_i = max(best_i, i or 0.0)
        best_n = max(best_n, n or 0.0)
    return best_c, best_i, best_n


# ---------------------------------------------------------------- assignment


def hungarian_max(w: list[list[float]]) -> list[int | None]:
    """Maximum-weight assignment for an n x m matrix. Returns, per row, the
    assigned column (or None when there are more rows than columns)."""
    n = len(w)
    m = len(w[0]) if n else 0
    if n == 0 or m == 0:
        return [None] * n
    if n > m:  # solve the transpose, so rows <= columns
        cols = hungarian_max([[w[i][j] for i in range(n)] for j in range(m)])
        out: list[int | None] = [None] * n
        for j, i in enumerate(cols):
            if i is not None:
                out[i] = j
        return out
    # classic O(n^2 m) potentials version, minimizing cost = -weight (1-indexed)
    INF = float("inf")
    u = [0.0] * (n + 1)
    v = [0.0] * (m + 1)
    p = [0] * (m + 1)  # p[j] = row assigned to column j
    way = [0] * (m + 1)
    for i in range(1, n + 1):
        p[0] = i
        j0 = 0
        minv = [INF] * (m + 1)
        used = [False] * (m + 1)
        while True:
            used[j0] = True
            i0, delta, j1 = p[j0], INF, 0
            for j in range(1, m + 1):
                if not used[j]:
                    cur = -w[i0 - 1][j - 1] - u[i0] - v[j]
                    if cur < minv[j]:
                        minv[j], way[j] = cur, j0
                    if minv[j] < delta:
                        delta, j1 = minv[j], j
            for j in range(m + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break
    res: list[int | None] = [None] * n
    for j in range(1, m + 1):
        if p[j]:
            res[p[j] - 1] = j - 1
    return res


def _unique_top(vals: list[float], floor: float) -> int | None:
    """Index of the single best value if it is >= floor and strictly best."""
    if not vals:
        return None
    best = max(vals)
    if best < floor:
        return None
    tops = [k for k, x in enumerate(vals) if abs(x - best) < 1e-9]
    return tops[0] if len(tops) == 1 else None


def match_students(sheet_readings: list[list[SheetReading]],
                   roster: list[RosterEntry]) -> list[MatchResult]:
    """sheet_readings[i] = all readers' readings of sheet i. One-to-one assignment."""
    n, m = len(sheet_readings), len(roster)
    pairs = [[_pair(sheet_readings[i], roster[j]) for j in range(m)] for i in range(n)]
    score = [[pairs[i][j][0] for j in range(m)] for i in range(n)]
    id_tops = [_unique_top([pairs[i][k][1] for k in range(m)], ID_UNIQUE) for i in range(n)]
    name_tops = [_unique_top([pairs[i][k][2] for k in range(m)], NAME_UNIQUE) for i in range(n)]

    # exact_id[i] = the one student whose full ID sheet i wrote exactly, if any
    exact_id: list[int | None] = []
    for i in range(n):
        j = id_tops[i]
        exact_id.append(j if j is not None and pairs[i][j][1] >= 1.0 else None)
    exact_fans: dict[int, list[int]] = {}
    for i, j in enumerate(exact_id):
        if j is not None:
            exact_fans.setdefault(j, []).append(i)

    # pairs below threshold contribute nothing, so the optimizer never trades a
    # good match away to collect several weak ones
    weights = [[s if s >= MATCH_THRESHOLD else 0.0 for s in row] for row in score]
    # an exact ID whose name does not point elsewhere is assigned first (to the
    # best-scoring such sheet when several claim the same student); the optimizer
    # only distributes the remaining sheets and students
    assign: list[int | None] = [None] * n
    for j, fans in exact_fans.items():
        bindable = [i for i in fans if name_tops[i] in (None, j)]
        if bindable:
            assign[max(bindable, key=lambda i: (score[i][j], -i))] = j
    rest_rows = [i for i in range(n) if assign[i] is None]
    taken = set(a for a in assign if a is not None)
    rest_cols = [j for j in range(m) if j not in taken]
    sub = hungarian_max([[weights[i][j] for j in rest_cols] for i in rest_rows])
    for i, k in zip(rest_rows, sub):
        if k is not None:
            assign[i] = rest_cols[k]

    # sheets that strongly prefer the same student
    top_of = [max(range(m), key=lambda j: score[i][j]) if m else None for i in range(n)]
    strong_fans: dict[int, list[int]] = {}
    for i, j in enumerate(top_of):
        if j is not None and score[i][j] >= STRONG:
            strong_fans.setdefault(j, []).append(i)

    results: list[MatchResult] = []
    for i in range(n):
        ranked = sorted(range(m), key=lambda j: -score[i][j])
        candidates = [(roster[j].student_id, round(score[i][j], 4)) for j in ranked[:3]]
        j = assign[i]
        flags: list[str] = []
        contested = ((top_of[i] is not None and len(strong_fans.get(top_of[i], [])) > 1)
                     or (exact_id[i] is not None and len(exact_fans[exact_id[i]]) > 1))
        best = score[i][ranked[0]] if ranked else 0.0
        if j is None or score[i][j] < MATCH_THRESHOLD:
            if ranked and best > 0:
                flags.append("low_score")
            if contested:
                flags.append("duplicate")
            # the sheet's top candidate went to another sheet
            if ranked and best >= MATCH_THRESHOLD:
                flags.append("not_best_match")
            results.append(MatchResult(sheet_index=i, student_id=None, score=round(best, 4),
                                       method="unmatched", candidates=candidates, flags=flags))
            continue

        s, ids, names = pairs[i][j]
        id_top, name_top = id_tops[i], name_tops[i]
        if id_top is not None and name_top is not None and id_top != name_top:
            flags.append("id_name_conflict")
        if s < LOW_SCORE:
            flags.append("low_score")
        if contested or len(strong_fans.get(j, [])) > 1 or len(exact_fans.get(j, [])) > 1:
            flags.append("duplicate")
        # assigned student is not the sheet's own top candidate (ties count as top)
        if s < best - 1e-9:
            flags.append("not_best_match")

        if ids >= 1.0 and id_top == j:
            method = "id_exact"
        elif ids > 0:
            method = "id_fuzzy+name"
        else:
            method = "name_only"
        results.append(MatchResult(sheet_index=i, student_id=roster[j].student_id,
                                   score=round(s, 4), method=method,
                                   candidates=candidates, flags=flags))
    return results
