import random

import pytest

from autograde.matching import (MATCH_THRESHOLD, decompose_hangul, hungarian_max, id_score,
                                match_students, name_score)
from autograde.models import RosterEntry, SheetReading


def R(sid, name):
    return RosterEntry(student_id=sid, name=name)


def S(sid, name, reader="a", **kw):
    return SheetReading(reader=reader, student_id_text=sid, name_text=name, answers=[], **kw)


def by_sheet(results):
    return {r.sheet_index: r for r in results}


# ---------------------------------------------------------------- id score

@pytest.mark.parametrize("written,roster", [
    ("2025-31415", "202####415"),
    ("2026-27182", "202####182"),
    ("2020+4142", "202####142"),   # misread '-1' as '+'
    ("2026-16180", "2026-16180"),
    ("2026 16180", "2026-16180"),
    ("２０２６-１６１８０", "2026-16180"),  # full-width
])
def test_id_exact(written, roster):
    assert id_score(written, roster) == 1.0


def test_id_one_error_tolerated():
    assert id_score("2026-16181", "2026-16180") == 0.7
    assert id_score("2026-1680", "2026-16180") == 0.7   # dropped digit
    assert id_score("2026-16181", "202####180") == 0.7
    assert id_score("2036-16180", "202####180") == 0.7


def test_id_mismatch():
    assert id_score("2026-23777", "202####180") == 0.0
    assert id_score("2026-23777", "2026-16180") == 0.0
    assert id_score("", "202####180") is None
    assert id_score("--", "202####180") is None


def test_id_masked_aligns_from_right():
    # longer/shorter written ids still align the visible suffix with the end
    assert id_score("20261234567415", "202####415") == 1.0
    assert id_score("202415", "202####415") == 1.0


# ---------------------------------------------------------------- names

def test_decompose_hangul():
    assert decompose_hangul("신") == "ㅅㅣㄴ"
    assert decompose_hangul("한글a") == "ㅎㅏㄴㄱㅡㄹa"


@pytest.mark.parametrize("a,b", [("심도호", "임도호"), ("박세영", "박새영"), ("정민서", "정빈서")])
def test_name_confusable_jamo(a, b):
    assert name_score(a, b) >= 0.9


def test_name_scores():
    assert name_score("오현기", "오현기") == 1.0
    assert name_score("오 현 기", "오현기") == 1.0
    assert name_score("박도윤", "최수아") < 0.5
    assert name_score("", "오현기") is None


def test_english_names():
    assert name_score("Minji Park", "minji park") == 1.0
    assert name_score("Park, Minji", "Minji Park") == 1.0
    assert name_score("Jonh Smith", "John Smith") > 0.85
    assert name_score("Alice Wong", "Daniel Kim") < 0.5


# ---------------------------------------------------------------- hungarian

def _brute(w):
    import itertools
    n, m = len(w), len(w[0])
    best = -1
    if n <= m:
        for perm in itertools.permutations(range(m), n):
            best = max(best, sum(w[i][perm[i]] for i in range(n)))
    else:
        for perm in itertools.permutations(range(n), m):
            best = max(best, sum(w[perm[j]][j] for j in range(m)))
    return best


@pytest.mark.parametrize("n,m", [(1, 1), (3, 3), (3, 5), (5, 3), (4, 4), (2, 6)])
def test_hungarian_matches_brute_force(n, m):
    rng = random.Random(n * 10 + m)
    for _ in range(20):
        w = [[rng.random() for _ in range(m)] for _ in range(n)]
        a = hungarian_max(w)
        cols = [j for j in a if j is not None]
        assert len(cols) == len(set(cols)) == min(n, m)
        total = sum(w[i][j] for i, j in enumerate(a) if j is not None)
        assert total == pytest.approx(_brute(w))


def test_hungarian_empty():
    assert hungarian_max([]) == []
    assert hungarian_max([[], []]) == [None, None]


# ---------------------------------------------------------------- sample cases

SAMPLE_ROSTER = [
    R("202####415", "임도호"),
    R("202####182", "박새영"),
    R("202####142", "오현기"),
    R("202####415", "박서준"),   # decoy: same visible digits as 임도호
    R("202####182", "최유진"),   # decoy for 박새영
    R("202####142", "한도윤"),   # decoy for 오현기
    R("202####512", "오지민"),
]


def test_sample_cases_with_decoys():
    sheets = [
        [S("2025-31415", "심도호")],
        [S("2026-27182", "박세영")],
        [S("2020+4142", "오현기")],
    ]
    res = by_sheet(match_students(sheets, SAMPLE_ROSTER))
    assert (res[0].student_id, SAMPLE_ROSTER[0].name) == ("202####415", "임도호")
    assert res[0].candidates[0] == ("202####415", res[0].score)
    # candidates hold the true one first, then the same-id decoy
    assert [c[0] for c in res[0].candidates[:2]] == ["202####415", "202####415"]
    assert res[1].student_id == "202####182"
    assert res[2].student_id == "202####142"
    for r in res.values():
        assert r.method == "id_fuzzy+name"  # id ambiguous because of decoys
        assert r.score >= 0.9
        assert r.flags == []
        assert len(r.candidates) == 3


def test_sample_decoy_picked_correctly_by_name():
    # identical masked ids: the true student scores ~0.98, the decoy only ~0.7,
    # and the decoy's own sheet must still go to the decoy
    sheets = [
        [S("2026-21415", "박서준")],
        [S("2025-31415", "심도호")],
    ]
    res = by_sheet(match_students(sheets, SAMPLE_ROSTER))
    assert res[0].student_id == res[1].student_id == "202####415"
    assert res[0].score >= 0.95 and res[1].score >= 0.95
    # the decoy is a clearly weaker candidate for the 심도호 sheet
    assert res[1].candidates[1][1] < res[1].score - 0.15


def test_sample_decoy_distinguishable_ids():
    # decoys with the same last 3 digits but a different visible prefix
    roster = [
        R("201####415", "박서준"), R("202####415", "임도호"),
        R("201####182", "최유진"), R("202####182", "박새영"),
        R("201####277", "한도윤"), R("202####142", "오현기"),
    ]
    sheets = [[S("2020+4142", "오현기")], [S("2025-31415", "심도호")],
              [S("2026-27182", "박세영")]]
    res = by_sheet(match_students(sheets, roster))
    assert res[0].student_id == "202####142"
    assert res[1].student_id == "202####415"
    assert res[2].student_id == "202####182"
    assert all(r.flags == [] for r in res.values())


def test_sample_unique_id_is_exact():
    roster = [R("202####415", "임도호"), R("202####182", "박새영"), R("202####142", "오현기")]
    res = match_students([[S("2025-31415", "심도호")], [S("2020+4142", "오현기")]], roster)
    assert res[0].student_id == "202####415" and res[0].method == "id_exact"
    assert res[1].student_id == "202####142" and res[1].method == "id_exact"


# ---------------------------------------------------------------- invented cases

ROSTER = [
    R("2026-11111", "강민서"),
    R("2026-22222", "윤하늘"),
    R("2026-33333", "Daniel Moore"),
    R("2026-44444", "서지우"),
    R("2026-55555", "장예린"),
]


def test_unmasked_exact():
    res = match_students([[S("2026-22222", "윤하늘")], [S("2026 33333", "daniel moore")]], ROSTER)
    assert res[0].student_id == "2026-22222" and res[0].method == "id_exact"
    assert res[1].student_id == "2026-33333" and res[1].score == 1.0


def test_strong_name_plus_partial_id_wins():
    # id has one wrong digit; name matches: should beat entries matching on id alone
    roster = [R("2026-12345", "문채원"), R("2026-12346", "백승현")]
    res = match_students([[S("2026-12346", "문채원")]], roster)
    assert res[0].student_id == "2026-12345"
    assert res[0].method == "id_fuzzy+name"
    assert "id_name_conflict" in res[0].flags


def test_name_only_when_id_missing():
    res = match_students([[S("", "서지우")]], ROSTER)
    assert res[0].student_id == "2026-44444" and res[0].method == "name_only"


def test_name_only_when_id_garbage():
    res = match_students([[S("9999-00000", "장예린")]], ROSTER)
    assert res[0].student_id == "2026-55555" and res[0].method == "name_only"
    assert "low_score" in res[0].flags


def test_id_only_when_name_missing():
    res = match_students([[S("2026-11111", "")]], ROSTER)
    assert res[0].student_id == "2026-11111" and res[0].method == "id_exact"


def test_unmatched_below_threshold():
    res = match_students([[S("1234-56789", "Zed Quinn")]], ROSTER)
    assert res[0].student_id is None and res[0].method == "unmatched"
    assert res[0].score < MATCH_THRESHOLD
    assert len(res[0].candidates) == 3


def test_nothing_written_is_unmatched():
    res = match_students([[S("", "")]], ROSTER)
    assert res[0].student_id is None and res[0].method == "unmatched" and res[0].score == 0


def test_one_to_one_and_duplicate_flag():
    # two sheets both claim the same student strongly
    res = by_sheet(match_students([[S("2026-11111", "강민서")], [S("2026-11111", "강민서")]],
                                  ROSTER))
    assigned = [r.student_id for r in res.values() if r.student_id]
    assert assigned == ["2026-11111"]
    assert all("duplicate" in r.flags for r in res.values())
    loser = next(r for r in res.values() if r.student_id is None)
    assert loser.method == "unmatched"


def test_assignment_resolves_competition_globally():
    # sheet 0 is slightly closer to Kang by id, but sheet 1 can only be Kang;
    # optimal assignment gives sheet 0 to Yoon
    roster = [R("2026-11111", "강민서"), R("2026-11112", "윤하늘")]
    sheets = [[S("2026-11111", "윤하늘")], [S("2026-11111", "강민서")]]
    res = by_sheet(match_students(sheets, roster))
    assert res[0].student_id == "2026-11112"
    assert res[1].student_id == "2026-11111"


def test_multiple_readers_best_reading_counts():
    sheets = [[S("2026-9999", "흐림", reader="a"), S("2026-55555", "장예린", reader="b")]]
    res = match_students(sheets, ROSTER)
    assert res[0].student_id == "2026-55555" and res[0].score == 1.0


def test_more_sheets_than_roster():
    roster = ROSTER[:2]
    sheets = [[S("2026-11111", "강민서")], [S("2026-22222", "윤하늘")], [S("2026-44444", "서지우")]]
    res = by_sheet(match_students(sheets, roster))
    assert res[0].student_id == "2026-11111"
    assert res[1].student_id == "2026-22222"
    assert res[2].student_id is None


def test_empty_inputs():
    assert match_students([], ROSTER) == []
    res = match_students([[S("2026-11111", "강민서")]], [])
    assert res[0].student_id is None and res[0].candidates == []


def test_student_number_without_hyphen_matches_full_roster_id():
    """Students may skip the hyphen in the middle of their student number."""
    from autograde.matching import match_students
    from autograde.models import RosterEntry, SheetReading

    roster = [RosterEntry(student_id="2025-12345", name="가나다"),
              RosterEntry(student_id="2025-12354", name="라마바")]
    def sheet(sid, name):
        return [SheetReading(reader="t", student_id_text=sid, name_text=name, answers=[])]
    res = match_students([sheet("202512345", "가나다"), sheet("2025 12354", "라마바")], roster)
    assert [m.student_id for m in res] == ["2025-12345", "2025-12354"]
    assert all(m.method == "id_exact" for m in res)


# ---------------------------------------------------------------- exact ids are near-binding

CLOSE_ROSTER = [R("2026-11111", "김민준"), R("2026-11112", "김민주")]


def test_exact_id_and_name_not_traded_away_for_total_score():
    # sheet 0 matches student 0 exactly; giving it to student 1 would raise the
    # total score by letting sheet 1 (one wrong digit, no name) take student 0
    sheets = [[S("2026-11111", "김민준")], [S("2026-11171", "")]]
    res = by_sheet(match_students(sheets, CLOSE_ROSTER))
    assert res[0].student_id == "2026-11111"
    assert res[0].method == "id_exact" and res[0].score == 1.0
    assert res[0].flags == []
    # sheet 1's top candidate went to sheet 0: it must not pass silently
    assert res[1].student_id != "2026-11111"
    assert res[1].flags and "not_best_match" in res[1].flags


def test_two_sheets_same_exact_id_flagged_duplicate():
    sheets = [[S("2026-11111", "김민준")], [S("2026-11111", "")]]
    res = by_sheet(match_students(sheets, CLOSE_ROSTER))
    assert res[0].student_id == "2026-11111"
    assert "duplicate" in res[0].flags
    assert "duplicate" in res[1].flags
    assert res[1].student_id != "2026-11111"


def test_top_candidate_taken_by_exact_match_elsewhere_is_flagged():
    # sheet 1's id is one digit off both students and its name points to student 0,
    # who belongs to sheet 0 by exact id; sheet 1 lands on student 1 with a
    # decent score, so only not_best_match tells the reviewer
    sheets = [[S("2026-11111", "김민준")], [S("2026-11113", "김민준")]]
    res = by_sheet(match_students(sheets, CLOSE_ROSTER))
    assert res[0].student_id == "2026-11111"
    assert res[1].candidates[0][0] == "2026-11111"
    assert res[1].student_id == "2026-11112"
    assert "not_best_match" in res[1].flags


def test_exact_id_with_conflicting_name_is_not_binding():
    # the id is exact for student 1 but the name clearly says student 0, who has
    # no other claimant: the name side may still win (flagged as a conflict)
    roster = [R("2026-12345", "문채원"), R("2026-12346", "백승현")]
    res = match_students([[S("2026-12346", "문채원")], [S("2026-12346", "백승현")]], roster)
    assert res[1].student_id == "2026-12346" and res[1].method == "id_exact"
    assert res[0].student_id == "2026-12345"
    assert "id_name_conflict" in res[0].flags
