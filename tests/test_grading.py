import pytest

from autograde.grading import (grade_question, grade_sheet, grade_text, normalize_text,
                               parse_choice, parse_numbers, word_forms)
from autograde.models import (REVIEW_FLAGS, AnswerReading, ExamSpec, QuestionSpec,
                              SheetReading)


def W(*answers, **kw):
    return QuestionSpec(id=kw.pop("id", "1"), type="word", answers=list(answers), **kw)


def C(*answers, **kw):
    return QuestionSpec(id=kw.pop("id", "1"), type="choice", answers=list(answers), **kw)


def N(*answers, **kw):
    return QuestionSpec(id=kw.pop("id", "1"), type="number", answers=list(answers), **kw)


def AR(text, q="1", **kw):
    return AnswerReading(question=q, text=text, **kw)


# ---------------------------------------------------------------- normalization

def test_normalize_text_basics():
    assert normalize_text("  Control   Flow. ") == "control flow"
    assert normalize_text("Foo,.") == "foo"
    assert normalize_text("ＡＢＣ") == "abc"  # NFKC full-width
    assert normalize_text("Foo", case_sensitive=True) == "Foo"


def test_word_forms():
    assert word_forms("context–tool") == ("context tool", "contexttool")
    assert word_forms("a / b — c") == ("a b c", "abc")


@pytest.mark.parametrize("text", [
    "control-flow", "control flow", "Control Flow", "control–flow", "control—flow",
    "control/flow", "controlflow", " control  flow. ",
])
def test_word_separator_equivalence(text):
    g = grade_text(W("control flow"), text)
    assert g.auto_correct is True and g.status == "correct" and g.points == 1.0


@pytest.mark.parametrize("text", ["context–tool", "context-tool", "context tool"])
def test_dash_variants(text):
    assert grade_text(W("context-tool"), text).auto_correct


@pytest.mark.parametrize("text", ["intrakernel", "intra-kernel", "Intra Kernel"])
def test_separator_removed(text):
    assert grade_text(W("intra-kernel"), text).auto_correct


@pytest.mark.parametrize("text", ["4 kB", "4kB", "4KB", "4096", "4,096"])
def test_accept_list_4kb(text):
    g = grade_text(W("4 kB", "4kB", "4096"), text)
    assert g.auto_correct, text


def test_accept_list_matched_answer():
    q = W("proof-of-concept", "PoC")
    assert grade_text(q, "proof of concept").matched_answer == "proof-of-concept"
    assert grade_text(q, "POC").matched_answer == "PoC"
    assert grade_text(q, "poc.").auto_correct


def test_case_sensitive():
    q = W("PoC", case_sensitive=True)
    assert grade_text(q, "PoC").flags == []
    assert grade_text(q, "poc").flags == ["typo"]  # case-only: typo policy, full marks


def test_wrong_word():
    g = grade_text(W("privilege"), "sandbox")
    assert g.auto_correct is False and g.points == 0 and g.status == "wrong"
    assert g.flags == []


# ---------------------------------------------------------------- near miss

@pytest.mark.parametrize("text,answer", [
    ("priviledge", "privilege"),
    ("controled flow", "control flow"),
    ("control-flw", "control flow"),
])
def test_near_miss(text, answer):
    """Small spelling errors: full marks under the typo policy, flagged 'typo'."""
    g = grade_text(W(answer), text)
    assert g.auto_correct is True and g.points == 1
    assert g.flags == ["typo"] and g.status == "correct"
    assert g.matched_answer == answer


def test_near_miss_beyond_typo_budget_goes_to_review():
    g = grade_text(W("asynchronously"), "asincronosly")  # 3 edits: too many for a typo
    assert g.auto_correct is False and "near_miss" in g.flags and g.status == "review"


def test_near_miss_respects_distance():
    assert "near_miss" not in grade_text(W("asynchronously"), "asinkronosli").flags  # 5 edits
    assert "near_miss" not in grade_text(W("privilege"), "privacy").flags


def test_near_miss_not_for_short_unrelated():
    assert "near_miss" not in grade_text(W("ab"), "xy").flags


# ---------------------------------------------------------------- choice

@pytest.mark.parametrize("text", ["2", "②", "(2)", "2번", "two", "Two.", "⑵", "❷", " 2 "])
def test_choice_forms(text):
    g = grade_text(C("2"), text)
    assert g.auto_correct is True and g.normalized == "2", text


def test_choice_key_circled():
    assert grade_text(C("①"), "1").auto_correct
    assert grade_text(C("①"), "①").auto_correct
    assert not grade_text(C("①"), "③").auto_correct
    assert grade_text(C("⑫"), "12").auto_correct


def test_choice_multiple_answers():
    for text in ["①②", "1, 3", "2 or 4", "② 3번"]:
        g = grade_text(C("2"), text)
        assert "multiple_answers" in g.flags and g.status == "review", text
        assert g.auto_correct is None and g.points == 0


def test_choice_same_digit_twice_is_not_multiple():
    g = grade_text(C("2"), "② (2)")
    assert g.auto_correct and "multiple_answers" not in g.flags


def test_choice_unparseable():
    g = grade_text(C("2"), "the second")
    assert g.flags == ["unparseable"] and g.status == "review" and g.auto_correct is None


def test_choice_wrong():
    g = grade_text(C("2"), "3")
    assert g.status == "wrong" and g.auto_correct is False


def test_parse_choice():
    assert parse_choice("①②") == [1, 2]
    assert parse_choice("⑳") == [20]
    assert parse_choice("three") == [3]


# ---------------------------------------------------------------- number

@pytest.mark.parametrize("text,answer", [
    ("1000", "1000"), ("1,000", "1000"), ("1,000,000", "1e6"), ("0.75", "3/4"),
    ("3/4", "0.75"), ("-2", "-2"), ("4.0", "4"), ("½", "0.5"), ("42.", "42"),
    ("about 42 cycles", "42"),
])
def test_number_parse(text, answer):
    assert grade_text(N(answer), text).auto_correct, (text, answer)


def test_number_tolerance():
    q = N("3.14", tolerance=0.01)
    assert grade_text(q, "3.145").auto_correct
    assert not grade_text(q, "3.2").auto_correct
    assert not grade_text(N("3.14"), "3.145").auto_correct


def test_number_word_fallback():
    assert grade_text(N("4 kB", "4096"), "4kB").auto_correct
    assert grade_text(N("4 kB", "4096"), "4,096").auto_correct


def test_word_key_with_leading_zero_is_text():
    q = QuestionSpec(id="1", type="word", answers=["01"])
    assert grade_text(q, "01").auto_correct
    assert not grade_text(q, "1").auto_correct
    assert grade_text(QuestionSpec(id="2", type="word", answers=["20000"]), "20,000").auto_correct

def test_exact_word_has_no_typo_or_separator_allowance():
    q = QuestionSpec(id="1", type="word", answers=["flag.txt"], case_sensitive=True, exact=True)
    assert grade_text(q, "flag.txt").auto_correct and grade_text(q, " flag.txt ").auto_correct
    for wrong in ("./flag.txt", "/flag.txt", "FLAG.TXT", "flag_txt", "flag.tx"):
        assert not grade_text(q, wrong).auto_correct, wrong
    assert grade_text(q, "flag.tx").status == "review"

def test_number_unparseable_and_multiple():
    assert grade_text(N("5"), "five-ish").flags == ["unparseable"]
    g = grade_text(N("5"), "5 or 6")
    assert "multiple_answers" in g.flags and g.status == "review"


def test_parse_numbers():
    assert parse_numbers("1,234.5") == [1234.5]
    assert parse_numbers("1/0") == []


# ---------------------------------------------------------------- blank, points

@pytest.mark.parametrize("q", [W("x"), C("2"), N("5")])
def test_blank_text(q):
    g = grade_text(q, "  ")
    assert g.flags == ["blank"] and g.status == "wrong" and g.auto_correct is False
    assert g.points == 0


def test_points_and_max_points():
    q = W("x", points=2.5)
    assert grade_text(q, "x").points == 2.5
    assert grade_text(q, "y").points == 0 and grade_text(q, "y").max_points == 2.5


def test_no_answer_key_is_review():
    g = grade_text(W(), "anything")
    assert g.auto_correct is None and g.status == "review"


# ---------------------------------------------------------------- grade_question

def test_question_single_reader_correct():
    g = grade_question(W("control flow"), [AR("control-flow")])
    assert g.status == "correct" and g.flags == []


def test_question_readers_agree_after_normalization():
    g = grade_question(W("control flow"), [AR("Control-Flow"), AR("control flow.")])
    assert g.status == "correct" and "reader_disagree" not in g.flags


def test_question_readers_disagree_grades_first():
    g = grade_question(W("privilege"), [AR("privilege"), AR("privileges")])
    assert "reader_disagree" in g.flags and g.status == "review"
    assert g.auto_correct is True and g.final_text == "privilege" and g.points == 1


def test_question_choice_readers_agree_on_form():
    g = grade_question(C("2"), [AR("②"), AR("(2)")])
    assert g.status == "correct"


def test_question_missing():
    g = grade_question(W("x"), [None, None])
    assert g.flags == ["missing"] and g.status == "review" and g.points == 0
    assert grade_question(W("x"), []).flags == ["missing"]


def test_question_partly_missing_is_disagreement():
    g = grade_question(W("x"), [None, AR("x")])
    assert g.final_text == "x" and g.auto_correct
    assert "reader_disagree" in g.flags and g.status == "review"


def test_question_missing_vs_blank_agree():
    g = grade_question(W("x"), [AR("", blank=True), None])
    assert g.flags == ["blank"] and g.status == "wrong"


def test_question_blank_flag_uses_text_or_blank():
    g = grade_question(W("x"), [AR("x", blank=True)])
    assert "blank" in g.flags and g.final_text == ""


def test_question_blank_disagreement():
    g = grade_question(W("x"), [AR("", blank=True), AR("x")])
    assert set(g.flags) >= {"blank", "reader_disagree"} and g.status == "review"


def test_question_hedged():
    g = grade_question(W("dependently"), [AR("dependently", hedges=["(independently?)"])])
    assert "hedged" in g.flags and g.status == "review" and g.auto_correct


def test_question_crossed_out_informational():
    g = grade_question(W("x"), [AR("x", crossed_out=["y"])])
    assert g.flags == ["crossed_out"] and g.status == "correct"


def test_question_low_confidence_any_reader():
    g = grade_question(W("x"), [AR("x"), AR("x", confidence="low")])
    assert "low_confidence" in g.flags and g.status == "review"


def test_question_typo_full_marks():
    g = grade_question(W("privilege"), [AR("priviledge")])
    assert g.flags == ["typo"] and g.status == "correct" and g.points == 1


def test_flags_are_known_vocabulary():
    from autograde.models import FLAGS
    g = grade_question(W("x"), [AR("y", hedges=["z"], crossed_out=["w"], confidence="low"),
                                AR("q")])
    assert set(g.flags) <= set(FLAGS)
    assert any(f in REVIEW_FLAGS for f in g.flags)


# ---------------------------------------------------------------- grade_sheet

def _spec():
    return ExamSpec(id="e", title="Quiz", kind="quiz", questions=[
        W("control flow", id="1"), C("②", id="2"), N("4096", id="3"), W("PoC", id="4"),
    ])


def test_grade_sheet_order_and_labels():
    r1 = SheetReading(reader="a", student_id_text="", name_text="", answers=[
        AR("4,096", q="3"), AR("control-flow", q="Q1."), AR("2", q="2"),
    ])
    r2 = SheetReading(reader="b", student_id_text="", name_text="", answers=[
        AR("Control Flow", q="1"), AR("②", q="2"), AR("4096", q="3"),
    ])
    res = grade_sheet(_spec(), [r1, r2])
    assert [g.question for g in res] == ["1", "2", "3", "4"]
    assert [g.status for g in res[:3]] == ["correct"] * 3
    assert res[3].flags == ["missing"]
    assert sum(g.points for g in res) == 3


def test_grade_sheet_uses_near_miss_distance():
    spec = _spec()
    spec.near_miss_distance = 0
    r = SheetReading(reader="a", student_id_text="", name_text="",
                     answers=[AR("controled flow", q="1")])
    assert "near_miss" not in grade_sheet(spec, [r])[0].flags


def test_grade_sheet_reader_disagree():
    r1 = SheetReading(reader="a", student_id_text="", name_text="", answers=[AR("2", q="2")])
    r2 = SheetReading(reader="b", student_id_text="", name_text="", answers=[AR("3", q="2")])
    g = grade_sheet(_spec(), [r1, r2])[1]
    assert g.status == "review" and "reader_disagree" in g.flags and g.auto_correct


def test_grade_sheet_duplicate_question_from_one_reader():
    r = SheetReading(reader="a", student_id_text="", name_text="",
                     answers=[AR("2", q="2"), AR("3", q="2")])
    g = grade_sheet(_spec(), [r])[1]
    assert "multiple_answers" in g.flags and g.status == "review"


def test_answer_in_other_language_goes_to_review():
    from autograde.grading import grade_text
    from autograde.models import QuestionSpec
    q = QuestionSpec(id="1", type="word", answers=["asynchronously", "async"])
    g = grade_text(q, "비동기적으로")
    assert "other_language" in g.flags and g.status == "review" and g.points == 0
    assert "other_language" not in grade_text(q, "synchronously").flags


# ---------------------------------------------------------------- regressions: signs, slashes, hyphens

@pytest.mark.parametrize("answer,text", [
    ("-5", "5"), ("5", "-5"), ("1/2", "12"), ("1e-3", "1e3"), ("2/3", "23"), ("10-3", "103"),
])
def test_number_sign_slash_hyphen_not_collapsed(answer, text):
    g = grade_text(N(answer), text)
    assert g.auto_correct is not True and g.status != "correct", (answer, text)


@pytest.mark.parametrize("answer,text", [
    ("-5", "−5"), ("1/2", "1 / 2"), ("1/2", "0.5"), ("1e-3", "0.001"), ("4 kB", "4kB"),
])
def test_number_equal_values_still_correct(answer, text):
    assert grade_text(N(answer), text).auto_correct is True, (answer, text)


@pytest.mark.parametrize("answer,text", [
    ("-1", "1"), ("1", "-1"), ("1/2", "12"), ("1e-3", "1e3"), ("10-3", "103"), ("12", "1 2"),
    ("SHA-256", "SHA256"),
])
def test_word_digit_tokens_keep_signs_and_slashes(answer, text):
    g = grade_text(W(answer), text)
    assert g.auto_correct is not True and g.status != "correct", (answer, text)


@pytest.mark.parametrize("answer,text", [
    ("control-flow", "control flow"), ("intra-kernel", "intrakernel"),
    ("context/tool", "context tool"), ("4 kB", "4kb"), ("-1", "−1"), ("1/2", "1 / 2"),
    ("10-3", "10-3"), ("x86-64", "x86-64"),
])
def test_word_separators_between_letters_still_collapse(answer, text):
    assert grade_text(W(answer), text).auto_correct, (answer, text)


def test_number_exact_text_match_with_several_numbers():
    g = grade_text(N("10-3"), "10-3")
    assert g.auto_correct is True and g.status == "correct"


def test_word_forms_keep_digit_signs():
    assert word_forms("-1") == ("-1", "-1")
    assert word_forms("1e-3") == ("1e-3", "1e-3")
    assert word_forms("1 / 2") == ("1/2", "1/2")
    assert word_forms("4 kB") == ("4 kb", "4kb")
    assert word_forms("1 2")[1] != "12"


# ---------------------------------------------------------------- regressions: missing, labels, case

def test_missing_question_goes_to_review():
    g = grade_question(W("x"), [None])
    assert "missing" in g.flags and g.status == "review" and g.points == 0


@pytest.mark.parametrize("label", ["Question 1", "Q1.", "#1", "1)", "문제 1", "1번", "q 1", "QUESTION 1"])
def test_grade_sheet_label_forms(label):
    r = SheetReading(reader="a", student_id_text="", name_text="",
                     answers=[AR("control flow", q=label)])
    g = grade_sheet(_spec(), [r])[0]
    assert g.status == "correct" and "missing" not in g.flags, label


def test_case_sensitive_case_only_difference_is_typo():
    g = grade_text(W("SPD", case_sensitive=True), "spd")
    assert g.auto_correct is True and g.points == 1
    assert g.flags == ["typo"] and g.status == "correct" and g.matched_answer == "SPD"
    assert "near_miss" not in grade_text(W("SPD", case_sensitive=True), "xyz").flags


def test_small_typo_gets_full_marks_with_typo_flag():
    from autograde.grading import grade_text
    from autograde.models import QuestionSpec
    q = QuestionSpec(id="1", type="word", points=2, answers=["privilege"])
    g = grade_text(q, "priviledge")
    assert g.auto_correct and g.points == 2 and g.status == "correct" and g.flags == ["typo"]
    q2 = QuestionSpec(id="2", type="word", answers=["control flow"])
    assert grade_text(q2, "controll flow").flags == ["typo"]
    assert grade_text(q2, "control flow").flags == []


def test_short_answers_and_different_words_are_not_typos():
    from autograde.grading import grade_text
    from autograde.models import QuestionSpec
    q = QuestionSpec(id="1", type="word", answers=["late", "asynchronously"])
    assert not grade_text(q, "fate").auto_correct  # 4 letters: no typo budget
    q2 = QuestionSpec(id="2", type="word", answers=["control flow"])
    g = grade_text(q2, "context flow")  # 3 edits: a different answer
    assert not g.auto_correct and "typo" not in g.flags


def test_case_only_difference_on_case_sensitive_key_is_a_typo():
    from autograde.grading import grade_text
    from autograde.models import QuestionSpec
    q = QuestionSpec(id="1", type="word", answers=["SPD"], case_sensitive=True)
    g = grade_text(q, "spd")
    assert g.auto_correct and g.flags == ["typo"]
