"""Review dashboard tests: every page renders, actions write the DB and the ChangeLog.

Uses the invented demo exam from autograde.web.demo (no real student data).
"""

from __future__ import annotations

import csv
import io
import json
import os
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlmodel import Session, select

from autograde import db as dbm
from autograde import grading, ingest
from autograde.web import demo
from autograde.web.app import create_app

EID = demo.EXAM_ID


@pytest.fixture()
def env(tmp_path, monkeypatch):
    # dashboard password off for tests
    monkeypatch.delenv("AUTOGRADE_PASSWORD", raising=False)
    monkeypatch.setenv("AUTOGRADE_PASSWORD_FILE", str(tmp_path / "no-password"))
    # grading/ingest are developed separately: use the demo stand-ins
    monkeypatch.setattr(grading, "grade_text", demo.demo_grade)
    monkeypatch.setattr(grading, "grade_question", demo.demo_grade_question)
    db_path = tmp_path / "t.db"
    demo.seed_demo(db_path, tmp_path / "pages")
    engine = dbm.get_engine(db_path)
    client = TestClient(create_app(db_path, input_root=tmp_path / "input"))  # never the real input-data/
    return client, engine


def _session(engine):
    return Session(engine, expire_on_commit=False)


def _answers(engine, question=None, status=None):
    with _session(engine) as s:
        q = select(dbm.Answer)
        if question:
            q = q.where(dbm.Answer.question == question)
        if status:
            q = q.where(dbm.Answer.status == status)
        return list(s.exec(q.order_by(dbm.Answer.id)))


def _log(engine, **where):
    with _session(engine) as s:
        q = select(dbm.ChangeLog)
        for k, v in where.items():
            q = q.where(getattr(dbm.ChangeLog, k) == v)
        return list(s.exec(q.order_by(dbm.ChangeLog.id)))


def _subs(engine):
    with _session(engine) as s:
        return dbm.submissions_for(s, EID)


# ------------------------------------------------------------------ pages

def test_every_page_renders(env):
    client, engine = env
    sub = _subs(engine)[0]
    a = _answers(engine)[0]
    for url in ["/", f"/exam/{EID}", f"/exam/{EID}/students", f"/exam/{EID}/review",
                f"/exam/{EID}/review?unresolved=0&order=sheet", f"/exam/{EID}/review?flag=near_miss",
                f"/exam/{EID}/review?q=3&unresolved=0", f"/exam/{EID}/review?aid={a.id}",
                f"/exam/{EID}/review?after={a.id}", f"/exam/{EID}/review?before={a.id}",
                f"/exam/{EID}/sheet/{sub.id}", f"/exam/{EID}/key", f"/exam/{EID}/log"]:
        r = client.get(url)
        assert r.status_code == 200, url
        assert "<html" in r.text
    assert client.get("/exam/nope").status_code == 404
    assert client.get("/static/app.css").status_code == 200
    assert client.get("/static/app.js").status_code == 200


def test_overview_shows_counts_and_suspect_key(env):
    client, engine = env
    r = client.get(f"/exam/{EID}")
    assert "need checking across" in r.text or "need checking across" in r.text.replace("needs", "need")
    assert "Check the key" in r.text  # Q5's key ("stack cookie") is wrong for most students
    assert "<svg" in r.text  # histogram
    assert "Start checking" in r.text


def test_review_shows_key_reasons_and_student(env):
    client, engine = env
    a = next(x for x in _answers(engine, question="1") if "near_miss" in x.flags)
    r = client.get(f"/exam/{EID}/review?aid={a.id}")
    assert "asynchronously" in r.text  # the key
    assert "near-miss of" in r.text  # plain-words reason
    assert "Needs check" in r.text
    assert "claude-code:sonnet" in r.text  # reader transcriptions
    q4 = _answers(engine, question="4")[0]
    r = client.get(f"/exam/{EID}/review?aid={q4.id}&unresolved=0")
    assert "Also accepted" in r.text and "speculation" in r.text


def test_other_language_reason(env):
    client, engine = env
    a = next(x for x in _answers(engine, question="1") if x.final_text == "비동기적으로")
    assert "other_language" in a.flags
    r = client.get(f"/exam/{EID}/review?aid={a.id}")
    assert "answered in Korean: possible translation" in r.text


# ------------------------------------------------------------------ images

def test_crop_endpoint_returns_png(env):
    client, engine = env
    with_pos = next(a for a in _answers(engine) if a.y_top is not None)
    without = next(a for a in _answers(engine) if a.y_top is None)
    full_h = Image.open(io.BytesIO(client.get(f"/img/answer/{with_pos.id}?full=1").content)).height
    r = client.get(f"/img/answer/{with_pos.id}")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert r.content[:8] == b"\x89PNG\r\n\x1a\n"
    crop_h = Image.open(io.BytesIO(r.content)).height
    assert crop_h < full_h * 0.3
    r = client.get(f"/img/answer/{without.id}")  # no position: whole page
    assert r.status_code == 200
    assert Image.open(io.BytesIO(r.content)).height == full_h
    sub = _subs(engine)[0]
    r = client.get(f"/img/sheet/{sub.id}/0?y0=0&y1=0.2")
    assert r.status_code == 200 and r.content[:4] == b"\x89PNG"
    assert client.get(f"/img/sheet/{sub.id}/5").status_code == 404


# ------------------------------------------------------------------ answer actions

def test_mark_points_text_actions_update_db_and_log(env):
    client, engine = env
    canon = {q.id: q.answers[0] for q in demo.demo_spec().questions}
    review = _answers(engine, status="review")
    c = next(x for x in review if x.final_text != canon[x.question])
    a = next(x for x in review if x.id != c.id and x.points == 0)
    b = next(x for x in review if x.id not in (a.id, c.id))

    r = client.post(f"/api/answer/{a.id}/mark", json={"status": "correct"})
    assert r.status_code == 200 and r.json()["answer"]["resolved"]
    got = next(x for x in _answers(engine) if x.id == a.id)
    assert got.status == "correct" and got.points == got.max_points and got.points_overridden
    fields = {row.field for row in _log(engine, entity="answer", entity_id=str(a.id))}
    assert {"points", "status", "points_overridden"} <= fields

    r = client.post(f"/api/answer/{b.id}/points", json={"points": 0.5})
    assert r.status_code == 200
    got = next(x for x in _answers(engine) if x.id == b.id)
    assert got.points == 0.5 and got.points_overridden
    row = [x for x in _log(engine, entity_id=str(b.id)) if x.field == "points"][-1]
    assert row.new == "0.5"
    assert client.post(f"/api/answer/{b.id}/points", json={"points": 99}).status_code == 400

    # edit text: regraded with grade_text, logged with old and new value
    q = next(q for q in demo.demo_spec().questions if q.id == c.question)
    r = client.post(f"/api/answer/{c.id}/text", json={"text": q.answers[0]})
    assert r.status_code == 200
    got = next(x for x in _answers(engine) if x.id == c.id)
    assert got.final_text == q.answers[0] and got.text_overridden
    assert got.status == "correct" and got.points == q.points
    row = [x for x in _log(engine, entity_id=str(c.id)) if x.field == "final_text"][0]
    assert row.old == c.final_text and row.new == q.answers[0]


def test_accept_marks_checked_without_changing_grade(env):
    client, engine = env
    a = _answers(engine, status="review")[0]
    before = client.get(f"/exam/{EID}").text
    r = client.post(f"/api/answer/{a.id}/accept")
    assert r.status_code == 200 and r.json()["changed"] and r.json()["answer"]["resolved"]
    got = next(x for x in _answers(engine) if x.id == a.id)
    assert (got.points, got.status, got.points_overridden) == (a.points, a.status, False)
    rows = _log(engine, entity_id=str(a.id), field="accepted")
    assert rows and rows[-1].new == "true"
    # no longer in the "needs check" queue
    r = client.get(f"/exam/{EID}/review?after={a.id}")
    assert f'"aid": {a.id},' not in r.text
    assert client.get(f"/exam/{EID}").text != before
    # reset re-opens it
    client.post(f"/api/answer/{a.id}/reset")
    assert _log(engine, entity_id=str(a.id), field="accepted")[-1].new == "false"


def test_mark_agreeing_with_auto_grade_checks_without_pinning(env):
    client, engine = env
    a = _answers(engine, status="review")[0]
    agree = "correct" if a.max_points > 0 and a.points >= a.max_points else "wrong"
    disagree = "wrong" if agree == "correct" else "correct"
    # the agreeing verdict is the highlighted one, and there is no separate Accept button
    main = client.get(f"/exam/{EID}/ws?s={a.submission_id}", headers={"accept": "application/json"}).json()["main"]
    assert "data-suggested" in main and "/accept" not in main
    r = client.post(f"/api/answer/{a.id}/mark", json={"status": agree})
    assert r.status_code == 200 and r.json()["answer"]["resolved"]
    got = next(x for x in _answers(engine) if x.id == a.id)
    assert (got.points, got.points_overridden) == (a.points, False)  # a key change can still regrade it
    assert _log(engine, entity_id=str(a.id), field="accepted")[-1].new == "true"
    # the other verdict pins a manual score
    client.post(f"/api/answer/{a.id}/mark", json={"status": disagree})
    got = next(x for x in _answers(engine) if x.id == a.id)
    assert got.points_overridden and got.status == disagree


def test_add_to_key_regrades_other_answers_keeping_overrides(env):
    client, engine = env
    q5 = _answers(engine, question="5")
    canary = [a for a in q5 if a.final_text == "canary"]
    assert len(canary) >= 3 and all(a.status == "wrong" for a in canary)
    pinned = canary[1]
    client.post(f"/api/answer/{pinned.id}/points", json={"points": 0.25})

    r = client.post(f"/api/answer/{canary[0].id}/add-to-key")
    j = r.json()
    assert r.status_code == 200 and j["added"] and j["regraded"] == len(q5)
    with _session(engine) as s:
        spec = s.get(dbm.Exam, EID).spec
    assert next(q for q in spec.questions if q.id == "5").answers == ["stack cookie", "canary"]
    for a in _answers(engine, question="5"):
        if a.id == pinned.id:
            assert a.points == 0.25 and a.points_overridden  # human override kept
        elif a.final_text == "canary":
            assert a.status == "correct" and a.points == 1
    assert _log(engine, entity="exam", field="q5.answers")
    assert any(r.note.startswith("regrade after key change") for r in _log(engine, entity="answer"))
    # adding it twice is a no-op
    assert client.post(f"/api/answer/{canary[2].id}/add-to-key").json()["added"] is False


def test_key_editor_saves_and_regrades(env):
    client, engine = env
    spec = demo.demo_spec()
    form = {}
    for i, q in enumerate(spec.questions):
        form[f"answers_{i}"] = "\n".join(q.answers)
        form[f"points_{i}"] = str(q.points)
    form["answers_4"] = "stack cookie\ncanary"
    form["points_2"] = "3"
    r = client.post(f"/exam/{EID}/key", data=form, follow_redirects=False)
    assert r.status_code == 303 and "saved=2" in r.headers["location"]
    for a in _answers(engine, question="5"):
        if a.final_text == "canary":
            assert a.status == "correct"
    assert all(a.max_points == 3 for a in _answers(engine, question="3"))
    assert _log(engine, field="q3.points")[0].new == "3.0"
    assert client.get(r.headers["location"]).status_code == 200


# ------------------------------------------------------------------ sheets and students

def test_answer_with_x_extent_is_drawn_as_a_box(env):
    client, engine = env
    a = next(x for x in _answers(engine) if x.y_top is not None)
    with _session(engine) as s:
        row = s.get(dbm.Answer, a.id)
        rs = json.loads(row.readings_json)
        rs[0].update(x_left=0.30, x_right=0.40, page=row.page)
        row.readings_json = json.dumps(rs)
        s.add(row)
        s.commit()
        sub = s.get(dbm.Submission, row.submission_id)
    page = client.get(f"/exam/{EID}/students?s={sub.id}").text
    assert f'data-aid="{a.id}"' in page
    assert "left:28.50%;width:13.00%" in page  # padded by 1.5% on each side
    assert 'class="region r-' in page and ' box"' in page
    review = client.get(f"/exam/{EID}/review?aid={a.id}").text
    assert 'class="band box"' in review and "left:28.50%" in review

def test_assign_student_and_confirm_match(env):
    client, engine = env
    unmatched = next(s for s in _subs(engine) if s.student_id is None)
    taken = {s.student_id for s in _subs(engine)}
    free_id = next(sid for sid, _ in demo.ROSTER if sid not in taken)
    page = client.get(f"/exam/{EID}/students?s={unmatched.id}").text
    assert "Sheets with no student" in page and "no matching student" in page

    assert client.post(f"/api/submission/{unmatched.id}/assign", json={"student_id": "9999-00000"}).status_code == 400
    r = client.post(f"/api/submission/{unmatched.id}/assign", json={"student_id": free_id})
    assert r.status_code == 200
    got = next(s for s in _subs(engine) if s.id == unmatched.id)
    assert got.student_id == free_id and json.loads(got.match_json)["method"] == "manual"
    row = _log(engine, entity="submission", field="student_id")[-1]
    assert row.old == "null" and row.new == free_id

    flagged = next(s for s in _subs(engine) if "low_score" in json.loads(s.match_json).get("flags", [])
                   and s.student_id)
    assert "unclear match to student" in client.get(f"/exam/{EID}/sheet/{flagged.id}").text
    client.post(f"/api/submission/{flagged.id}/confirm-match")
    assert "unclear match to student" not in client.get(f"/exam/{EID}/sheet/{flagged.id}").text
    assert _log(engine, field="match.method")


def test_student_list_needs_check_first(env):
    client, engine = env
    html = client.get(f"/exam/{EID}/students").text
    roster = html.split('id="ws-roster"')[1].split('id="ws-unmatched"')[0]
    statuses = [chunk.split('"')[0] for chunk in roster.split('data-status="')[1:]]
    assert len(statuses) == len(demo.ROSTER)
    assert statuses == sorted(statuses, key=lambda s: {"check": 0, "done": 1, "missing": 2}[s])
    assert "No sheet" in html and "Needs check" in html and "Missing sheet" in html
    for name, _ in [(n, i) for i, n in demo.ROSTER]:
        assert name in html


# ------------------------------------------------------------------ students workspace

def _ws(client, **params):
    r = client.get(f"/exam/{EID}/ws", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_workspace_lands_on_first_student_needing_check(env):
    client, engine = env
    html = client.get(f"/exam/{EID}/students?show=check").text
    data = json.loads(html.split('<script id="ws-data" type="application/json">')[1].split("</script>")[0])
    assert data["show"] == "check" and data["key"].startswith(("st:", "sub:"))
    assert 'class="ws-detail"' in html and 'class="card' in html  # main pane rendered in place
    assert client.get(f"/exam/{EID}").text.count(f"/exam/{EID}/students?show=check") >= 1


def test_workspace_fragment_shows_student_detail_and_all_keys(env):
    client, engine = env
    sid, name = demo.ROSTER[0]
    j = _ws(client, sid=sid)
    assert j["key"] == f"st:{sid}" and j["query"] == f"sid={sid}"
    assert set(j) >= {"main", "row", "counts", "title", "open", "checks"}
    assert name in j["main"] and name in j["row"] and 'data-sel="st:' in j["row"]
    # every accepted answer is shown, canonical first
    assert "speculative execution" in j["main"] and "speculation" in j["main"]
    assert "/img/answer/" in j["main"] and "/img/sheet/" in j["main"]
    assert "Also accepted" in j["main"]
    assert "sidebar" not in j and "ws-roster" in _ws(client, sid=sid, sidebar=1)["sidebar"]
    # choice questions show the option text of the correct choice
    assert "② IBPB" in j["main"]
    assert client.get(f"/exam/{EID}/ws", params={"sid": "0000-00000"}).status_code == 404
    assert client.get(f"/exam/{EID}/ws").status_code == 400


def test_workspace_in_place_update_after_action(env):
    client, engine = env
    a = _answers(engine, status="review")[0]
    sub = next(x for x in _subs(engine) if x.id == a.submission_id)
    before = _ws(client, s=sub.id)
    assert f'id="card-{a.id}"' in before["main"] and 'data-open="1"' in before["main"]
    # the verdict that disagrees with the auto-grade sets a manual score
    disagree = "wrong" if a.max_points > 0 and a.points >= a.max_points else "correct"
    client.post(f"/api/answer/{a.id}/mark", json={"status": disagree})
    after = _ws(client, s=sub.id)
    assert after["open"] == before["open"] - 1
    assert after["checks"] == before["checks"] - 1
    card = after["main"].split(f'id="card-{a.id}"')[1].split("</article>")[0]
    assert 'data-open="0"' in card and "✎ manual" in card
    if after["checks"] == 0:
        assert after["counts"]["check"] == before["counts"]["check"] - 1


def test_workspace_student_without_sheet_can_take_unmatched_sheet(env):
    client, engine = env
    taken = {x.student_id for x in _subs(engine)}
    sid, name = next((i, n) for i, n in demo.ROSTER if i not in taken)
    unmatched = next(x for x in _subs(engine) if x.student_id is None)
    j = _ws(client, sid=sid)
    assert "No sheet" in j["main"] and f"/api/submission/{unmatched.id}/assign" in j["main"]
    assert f"Assign this sheet to {name}" in j["main"]
    client.post(f"/api/submission/{unmatched.id}/assign", json={"student_id": sid})
    j2 = _ws(client, s=unmatched.id, sidebar=1)
    assert j2["key"] == f"st:{sid}"  # the sheet now belongs to the student
    assert "ws-unmatched" not in j2["sidebar"]
    assert j2["counts"]["missing"] == j["counts"]["missing"] - 1


def test_overview_wrong_answers_exclude_open_checks(env):
    client, engine = env
    html = client.get(f"/exam/{EID}").text
    q1 = html.split(">Q1<")[1].split("</tr>")[0]
    open_q1 = [a for a in _answers(engine, question="1") if a.status == "review"]
    for a in open_q1:
        if a.final_text and not any(b.final_text == a.final_text and b.status == "wrong"
                                    for b in _answers(engine, question="1")):
            assert f'{a.final_text} <b>' not in q1
    assert "need" in q1 and "check" in q1


def test_sheet_reviewed_and_rotate(env, monkeypatch):
    client, engine = env
    sub = _subs(engine)[3]
    html = client.get(f"/exam/{EID}/sheet/{sub.id}").text
    assert "need" in html and "checking" in html

    r = client.post(f"/api/submission/{sub.id}/reviewed", json={"reviewed": True})
    assert r.status_code == 200
    assert next(s for s in _subs(engine) if s.id == sub.id).reviewed
    assert _log(engine, entity="submission", field="reviewed")[-1].new == "true"

    calls = []
    monkeypatch.setattr(ingest, "rotate_page_file", lambda path, deg: calls.append((path, deg)))
    r = client.post(f"/api/submission/{sub.id}/rotate", json={"page": 0, "degrees": 180})
    assert r.status_code == 200 and r.json()["rotation"] == 180
    assert calls and calls[0][1] == 180
    assert _log(engine, field="page0.rotation")[-1].new == "180"
    assert client.post(f"/api/submission/{sub.id}/rotate", json={"page": 0, "degrees": 45}).status_code == 400


# ------------------------------------------------------------------ export

def test_csv_export_has_bom_korean_and_blank_missing(env):
    client, engine = env
    r = client.get(f"/exam/{EID}/export.csv")
    assert r.status_code == 200
    assert r.content.startswith(b"\xef\xbb\xbf")
    assert "attachment" in r.headers["content-disposition"]
    text = r.content.decode("utf-8-sig")
    rows = list(csv.DictReader(io.StringIO(text)))
    assert len(rows) == len(demo.ROSTER)
    names = {row["name"] for row in rows}
    assert "김하늘" in names and "서주원" in names
    missing = next(row for row in rows if row["name"] == "서주원")  # no sheet in the demo
    assert missing["total"] == "" and missing["Q1"] == ""
    present = next(row for row in rows if row["name"] == "김하늘")
    assert present["total"] != "" and present["Q5"] != ""


def test_typo_counted_correct_with_marker_not_a_check(env):
    client, engine = env
    a = next(x for x in _answers(engine, question="1") if x.final_text == "asynchronosly")
    assert a.status == "correct" and "typo" in a.flags and a.points == a.max_points
    sub = next(x for x in _subs(engine) if x.id == a.submission_id)
    j = _ws(client, s=sub.id)
    card = j["main"].split(f'id="card-{a.id}"')[1].split("</article>")[0]
    assert "✎ typo" in card and "counted as ‘asynchronously’" in card
    assert "<mark" in card and 'data-open="0"' in card and "Needs check" not in card
    assert "✎1" in j["row"]
    r = client.get(f"/exam/{EID}/review?aid={a.id}&unresolved=0").text
    assert "✎ typo" in r
    assert "✎ typo" in client.get(f"/exam/{EID}/sheet/{sub.id}").text
    # overview count links to a typo-filtered review queue
    ov = client.get(f"/exam/{EID}").text
    assert "flag=typo" in ov
    q = client.get(f"/exam/{EID}/review?q=1&flag=typo&unresolved=0").text
    assert "asynchronosly" in q
    # workspace typo chip
    ws = client.get(f"/exam/{EID}/students?show=typo").text
    assert 'data-show="typo"' in ws


def test_typo_diff_marks_letters():
    from autograde.web.app import typo_diff
    html = str(typo_diff("priviledge", "privilege"))
    assert "<mark>d</mark>" in html and "privilege" in html.replace("<mark>", "").replace("</mark>", "")
    assert "gap" in str(typo_diff("privlege", "privilege"))  # missing letter shown


# ------------------------------------------------------------------ regrade all

def _set_key(engine, qid, answers):
    """Change the stored answer key without regrading (as if edited elsewhere)."""
    with _session(engine) as s:
        exam = s.get(dbm.Exam, EID)
        spec = exam.spec
        next(q for q in spec.questions if q.id == qid).answers = answers
        exam.spec_json = spec.model_dump_json()
        s.add(exam)
        s.commit()


def test_regrade_all_applies_key_and_keeps_manual_points(env):
    client, engine = env
    canary = [a for a in _answers(engine, question="5") if a.final_text == "canary"]
    assert len(canary) >= 3 and all(a.status == "wrong" for a in canary)
    pinned = canary[0]
    client.post(f"/api/answer/{pinned.id}/points", json={"points": 0.25})

    # nothing changed yet: regrading is a no-op
    r = client.post(f"/api/exam/{EID}/regrade")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "regraded": len(_answers(engine)), "changed": 0}

    _set_key(engine, "5", ["stack cookie", "canary"])
    r = client.post(f"/api/exam/{EID}/regrade")
    j = r.json()
    assert r.status_code == 200 and j["ok"] and j["changed"] == len(canary) - 1
    for a in _answers(engine, question="5"):
        if a.id == pinned.id:
            assert a.points == 0.25 and a.points_overridden  # manual score kept
        elif a.final_text == "canary":
            assert a.status == "correct" and a.points == 1
    assert _log(engine, entity="exam", field="regrade")
    assert any(row.note == "regrade all" for row in _log(engine, entity="answer", field="status"))
    assert client.post("/api/exam/nope/regrade").status_code == 404


def test_reread_changed_flag_survives_regrade_and_is_a_check(env):
    client, engine = env
    a = next(x for x in _answers(engine, question="2") if x.status == "correct" and not x.flags)
    with _session(engine) as s:
        row = s.get(dbm.Answer, a.id)
        row.flags_json = json.dumps(["reread_changed"])
        row.status = "review"
        s.add(row)
        s.commit()
    client.post(f"/api/exam/{EID}/regrade")
    got = next(x for x in _answers(engine) if x.id == a.id)
    assert got.status == "review" and "reread_changed" in got.flags
    j = _ws(client, s=got.submission_id)
    card = j["main"].split(f'id="card-{a.id}"')[1].split("</article>")[0]
    assert 'data-open="1"' in card and "previous correction not carried over" in card
    review = client.get(f"/exam/{EID}/review?flag=reread_changed").text
    assert 'value="reread_changed" selected' in review and f'"aid": {a.id}' in review


# ------------------------------------------------------------------ re-read PDF (background job)

PDF_BYTES = b"%PDF-1.4\n1 0 obj << /Type /Catalog >> endobj\ntrailer << /Root 1 0 R >>\n%%EOF\n"
STATS = {"sheets": 9, "matched": 8, "unmatched": 1, "review": 3, "carried": 2, "reopened": 1, "dropped": 0}


@pytest.fixture()
def fake_rerun(monkeypatch):
    """Stand-in for pipeline.rerun that stops mid-read until `gate` is set."""
    from autograde import pipeline

    ctl = {"calls": [], "gate": threading.Event(), "error": None}

    def rerun(*, db_path, exam_id, readers, work_dir, pdf=None, progress=None):
        ctl["calls"].append({"db_path": db_path, "exam_id": exam_id, "readers": readers,
                             "work_dir": work_dir, "pdf": pdf})
        progress("ingest", 9, 9)
        progress("read", 4, 9)
        assert ctl["gate"].wait(10)
        if ctl["error"]:
            raise ctl["error"]
        progress("save", 9, 9)
        return dict(STATS)

    monkeypatch.setattr(pipeline, "rerun", rerun, raising=False)
    monkeypatch.setattr(pipeline, "DEFAULT_READERS", ["fake:reader"], raising=False)
    yield ctl
    ctl["gate"].set()  # never leave a job thread waiting


def _set_pdf(engine, path):
    with _session(engine) as s:
        exam = s.get(dbm.Exam, EID)
        exam.pdf_path = str(path)
        s.add(exam)
        s.commit()


def _wait_job(client, state, timeout=5.0):
    end = time.monotonic() + timeout
    while True:
        j = client.get(f"/api/exam/{EID}/job").json()
        if j["state"] == state or time.monotonic() > end:
            return j
        time.sleep(0.02)


def test_reread_job_lifecycle(env, fake_rerun, tmp_path):
    client, engine = env
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(PDF_BYTES)
    _set_pdf(engine, pdf)
    assert client.get(f"/api/exam/{EID}/job").json() == {"state": "idle"}

    r = client.post(f"/api/exam/{EID}/reread")
    assert r.status_code == 200 and r.json()["job"]["state"] == "running"
    j = _wait_job(client, "running")
    for _ in range(100):  # wait for the fake to report the read phase
        if j["phase"] == "read":
            break
        time.sleep(0.02)
        j = client.get(f"/api/exam/{EID}/job").json()
    assert (j["state"], j["phase"], j["done"], j["total"]) == ("running", "read", 4, 9)
    assert j["exam_id"] == EID and j["started"] and j["finished"] is None

    # one job at a time; no regrade of an exam that is being re-read
    assert client.post(f"/api/exam/{EID}/reread").status_code == 409
    assert client.post(f"/api/exam/{EID}/regrade").status_code == 409
    page = client.get(f"/exam/{EID}").text
    assert '"state": "running"' in page and "disabled" in page.split('data-job="regrade"')[1][:300]

    fake_rerun["gate"].set()
    j = _wait_job(client, "done")
    assert j["state"] == "done" and j["stats"] == STATS and j["finished"]
    call = fake_rerun["calls"][0]
    assert call["exam_id"] == EID and call["pdf"] is None and call["readers"] == ["fake:reader"]
    assert Path(call["work_dir"]) == tmp_path / "runs"
    rows = _log(engine, entity="exam", field="reread_job")
    assert [x.new for x in rows] == ["running", "done"]
    assert "carried 2" in rows[-1].note and "reopened 1" in rows[-1].note
    assert client.post(f"/api/exam/{EID}/regrade").status_code == 200  # free again
    assert client.get("/api/exam/nope/job").status_code == 404


def test_reread_failure_reports_error(env, fake_rerun, tmp_path):
    client, engine = env
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(PDF_BYTES)
    _set_pdf(engine, pdf)
    fake_rerun["error"] = RuntimeError("claude CLI exited with status 1")
    fake_rerun["gate"].set()
    assert client.post(f"/api/exam/{EID}/reread").status_code == 200
    j = _wait_job(client, "failed")
    assert j["state"] == "failed" and "claude CLI exited with status 1" in j["error"]
    assert j["stats"] is None and j["finished"]
    row = _log(engine, entity="exam", field="reread_job")[-1]
    assert row.new == "failed" and "claude CLI exited" in row.note
    # a failed job frees the slot
    fake_rerun["error"] = None
    assert client.post(f"/api/exam/{EID}/reread").status_code == 200
    assert _wait_job(client, "done")["state"] == "done"


def test_reread_needs_a_pdf(env, fake_rerun, tmp_path):
    client, engine = env
    r = client.post(f"/api/exam/{EID}/reread")  # the demo exam has no PDF recorded
    assert r.status_code == 400 and "upload" in r.json()["detail"]
    _set_pdf(engine, tmp_path / "gone.pdf")
    r = client.post(f"/api/exam/{EID}/reread")
    assert r.status_code == 400 and "missing" in r.json()["detail"]
    assert not fake_rerun["calls"]
    assert client.post("/api/exam/nope/reread").status_code == 404


def test_reread_upload_saves_pdf_and_rejects_others(env, fake_rerun, tmp_path):
    client, engine = env
    up_dir = tmp_path / "uploads" / EID
    r = client.post(f"/api/exam/{EID}/reread",
                    files={"pdf": ("notes.pdf", b"hello, not a pdf", "application/pdf")})
    assert r.status_code == 400 and "not a PDF" in r.json()["detail"]
    assert not up_dir.exists() or not list(up_dir.iterdir())
    assert client.get(f"/api/exam/{EID}/job").json()["state"] == "idle"

    fake_rerun["gate"].set()
    r = client.post(f"/api/exam/{EID}/reread",
                    files={"pdf": ("../../evil name.pdf", PDF_BYTES, "application/pdf")})
    assert r.status_code == 200, r.text
    saved = list(up_dir.iterdir())
    assert len(saved) == 1 and saved[0].suffix == ".pdf" and "evil" not in saved[0].name
    assert saved[0].read_bytes() == PDF_BYTES
    assert _wait_job(client, "done")["state"] == "done"
    assert Path(fake_rerun["calls"][0]["pdf"]) == saved[0]
    assert str(saved[0]) in _log(engine, entity="exam", field="reread_job")[0].note


def test_reread_upload_size_limit(env, fake_rerun, tmp_path, monkeypatch):
    from autograde.web import app as appmod
    client, engine = env
    monkeypatch.setattr(appmod, "MAX_UPLOAD", 64)
    r = client.post(f"/api/exam/{EID}/reread",
                    files={"pdf": ("big.pdf", PDF_BYTES + b"0" * 2000, "application/pdf")})
    assert r.status_code == 413
    up_dir = tmp_path / "uploads" / EID
    assert not up_dir.exists() or not list(up_dir.iterdir())
    assert not fake_rerun["calls"]


def test_exam_page_shows_pdf_status_and_controls(env, tmp_path):
    client, engine = env
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(PDF_BYTES)
    _set_pdf(engine, pdf)
    old = time.time() - 86400
    os.utime(pdf, (old, old))
    html = client.get(f"/exam/{EID}").text
    assert 'data-job="regrade"' in html and 'data-job="reread"' in html and 'id="reread-dialog"' in html
    assert str(pdf) in html and "last read" in html
    assert "PDF changed since last read" not in html
    later = time.time() + 3600
    os.utime(pdf, (later, later))
    assert "PDF changed since last read" in client.get(f"/exam/{EID}").text
    ws = client.get(f"/exam/{EID}/students").text
    assert 'data-job="reread"' in ws and 'id="job-data"' in ws and "PDF changed" in ws


def test_exam_actions_require_login_when_password_set(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOGRADE_PASSWORD", "invented-test-password")
    db_path = tmp_path / "t.db"
    demo.seed_demo(db_path, tmp_path / "pages")
    client = TestClient(create_app(db_path, input_root=tmp_path / "input"))
    assert client.post(f"/api/exam/{EID}/regrade").status_code == 401
    assert client.get(f"/api/exam/{EID}/job").status_code == 401
    r = client.post(f"/api/exam/{EID}/reread", files={"pdf": ("a.pdf", PDF_BYTES, "application/pdf")})
    assert r.status_code == 401
    assert not (tmp_path / "uploads").exists()


# ------------------------------------------------------------------ courses (input-data/<course>/)
# autograde.sources is built separately: every test swaps in this invented stand-in.

import sys  # noqa: E402
import types  # noqa: E402
from dataclasses import dataclass, field  # noqa: E402

COURSE = "2026-test-course"
D1, D2, D3, D4 = "2026-11-17", "2026-11-19", "2026-11-24", "2026-12-01"
EID2 = "demo-quiz-4"


@dataclass
class FakePdf:
    name: str
    path: str = ""
    sha256: str = ""
    size: int = 123456
    mtime: float = 1764500000.0
    pages: int = 24
    session: str | None = None
    how: str = "none"
    score: float | None = None
    suggestion: str | None = None
    suggestion_score: float | None = None
    assigned_sha256: str | None = None


@dataclass
class FakeSession:
    session: str
    exam_id: str
    title: str = ""
    kind: str = "quiz"
    n_questions: int = 5
    pdfs: list = field(default_factory=list)
    graded: bool = False
    pdf_changed: bool = False
    key_changed: bool = False
    key_edited: bool = False
    roster_changed: bool = False
    sheets: int | None = None
    needs_check: int | None = None
    last_synced: str | None = None
    needs_reread: bool = False
    unmatched: int | None = None
    sources: list = field(default_factory=list)


@dataclass
class FakeCourse:
    course_id: str
    path: str
    sessions: list
    unassigned: list
    roster_size: int
    roster_changed: bool = False
    errors: list = field(default_factory=list)
    pdfs: list = field(default_factory=list)


class FakeSources:
    """In-memory stand-in for autograde.sources with an invented course."""

    def __init__(self, root: Path):
        self.root = root
        self.calls: list[tuple] = []
        self.forced: list[bool] = []  # force_reread of each sync call
        self.gate = threading.Event()
        self.error: BaseException | None = None
        self.sync_result = {"sessions": {D1: {"actions": ["reread"], "stats": {"carried": 2, "reopened": 1},
                                              "error": None},
                                         D2: {"actions": ["graded"], "stats": {"sheets": 27}, "error": None},
                                         D4: {"actions": ["key_updated"], "stats": {}, "error": None}},
                            "detected": {"SCAN0009.PDF": {"session": D3, "score": 0.8}}, "errors": []}
        cdir = root / COURSE
        (cdir / "pdf").mkdir(parents=True)
        (cdir / "answer-key.md").write_text("## 2026-11-17\n", encoding="utf-8")
        (cdir / "student-list.md").write_text("", encoding="utf-8")
        (root / "2025-old-course").mkdir()  # a folder without answer-key.md
        (root / ".hidden").mkdir()
        (root / "notes.txt").write_text("x")
        self.state = FakeCourse(COURSE, str(cdir), sessions=[
            FakeSession(D1, EID, title="Quiz 11-17", pdfs=[FakePdf("quiz-2026-11-17.pdf", session=D1, how="filename")],
                        graded=True, sheets=12, needs_check=3, pdf_changed=True, key_edited=True,
                        unmatched=1, last_synced="2026-11-18T01:02:00+00:00"),
            FakeSession(D2, EID2, title="Quiz 11-19", pdfs=[FakePdf("SCAN0001.PDF", session=D2, how="detected", score=0.87)],
                        graded=True, sheets=0, needs_check=0, key_changed=True, roster_changed=True,
                        needs_reread=True),
            FakeSession(D3, "c-" + D3, pdfs=[FakePdf("SCAN0002.PDF", session=D3, how="assigned")]),
            FakeSession(D4, "c-" + D4),
        ], unassigned=[FakePdf("SCAN0003.PDF", suggestion=D4, suggestion_score=0.42), FakePdf("SCAN0004.PDF")],
            roster_size=14, roster_changed=True, errors=["answer-key.md: Q3 in 2026-12-01 has no answer"])
        self.exam_map = {EID: (COURSE, D1), EID2: (COURSE, D2)}
        m = types.ModuleType("autograde.sources")
        m.DEFAULT_ROOT = "input-data"
        m.PdfFile, m.SessionState, m.CourseState = FakePdf, FakeSession, FakeCourse
        for name in ("list_courses", "exam_id_for", "course_of", "course_state", "assign_pdf",
                     "detect_sessions", "sync", "save_upload"):
            setattr(m, name, getattr(self, name))
        self.module = m

    def list_courses(self, root):
        return [COURSE]

    def exam_id_for(self, course_id, session):
        return f"{course_id}-{session}"

    def course_of(self, db_path, exam_id, root="input-data"):
        assert Path(root) == self.root  # the app passes its input root
        return self.exam_map.get(exam_id)

    def course_state(self, db_path, root, course_id):
        assert Path(root) == self.root and course_id == COURSE
        return self.state

    def _all_pdfs(self):
        return [p for s in self.state.sessions for p in s.pdfs] + list(self.state.unassigned)

    def assign_pdf(self, db_path, root, course_id, pdf_name, session):
        self.calls.append(("assign", pdf_name, session))
        pdf = next(p for p in self._all_pdfs() if p.name == pdf_name)
        for s in self.state.sessions:
            if pdf in s.pdfs:
                s.pdfs.remove(pdf)
        if pdf in self.state.unassigned:
            self.state.unassigned.remove(pdf)
        pdf.session, pdf.how = session, "assigned" if session else "none"
        if session:
            next(s for s in self.state.sessions if s.session == session).pdfs.append(pdf)
        else:
            self.state.unassigned.append(pdf)

    def detect_sessions(self, db_path, root, course_id, pdf_names=None, *, readers=None, progress=None,
                        errors=None):
        self.calls.append(("detect", pdf_names))
        progress("detect SCAN0003.PDF", 1, 2)
        assert self.gate.wait(10)
        errors.append("detect SCAN0005.PDF: RuntimeError: read failed")
        return {"SCAN0003.PDF": (D4, 0.91), "SCAN0004.PDF": (None, 0.1)}

    def sync(self, db_path, root, course_id, *, sessions=None, readers=None, work_dir=None, progress=None,
             detect=True, force_reread=False):
        self.calls.append(("sync", sessions, detect, Path(work_dir)))
        self.forced.append(force_reread)
        progress(f"{D1}: read", 4, 9)
        assert self.gate.wait(10)
        if self.error:
            raise self.error
        return self.sync_result

    def save_upload(self, root, course_id, src, *, session, replace, db_path=None):
        assert db_path is not None
        data = Path(src).read_bytes()
        if not data.startswith(b"%PDF-"):
            raise ValueError("not a PDF")
        dest = Path(root) / course_id / "pdf" / Path(src).name
        dest.write_bytes(data)
        self.calls.append(("upload", dest.name, session, replace))
        return dest


@pytest.fixture()
def course(env, tmp_path, monkeypatch):
    """The demo app plus an invented course whose first date is the demo exam."""
    client, engine = env
    fake = FakeSources(tmp_path / "input")
    monkeypatch.setitem(sys.modules, "autograde.sources", fake.module)
    with _session(engine) as s:  # a second date of the course with the same roster, no sheets yet
        ex = s.get(dbm.Exam, EID)
        s.add(dbm.Exam(id=EID2, title="Quiz 11-19", kind=ex.kind, spec_json=ex.spec_json))
        for sid, name in demo.ROSTER:
            s.add(dbm.Student(exam_id=EID2, student_id=sid, name=name))
        s.commit()
    yield client, engine, fake
    fake.gate.set()  # never leave a job thread waiting


def _wait_course_job(client, state, timeout=5.0):
    end = time.monotonic() + timeout
    while True:
        j = client.get(f"/api/course/{COURSE}/job").json()
        if j["state"] == state or time.monotonic() > end:
            return j
        time.sleep(0.02)


def test_home_lists_course_folders_and_other_exams(course):
    client, engine, fake = course
    html = client.get("/").text
    assert html.index(COURSE) < html.index("2025-old-course")  # newest folder first
    assert f'href="/course/{COURSE}"' in html and 'href="/course/2025-old-course"' in html
    assert "missing answer-key.md, student-list.md, pdf/" in html
    assert ".hidden" not in html and "notes.txt" not in html
    card = html.split(f'href="/course/{COURSE}"')[1].split("</a>")[0]
    for text in ("2 PDFs need a date", "1 date not graded yet", "answer key changed: 11-19",
                 "student list changed", "PDF changed: 11-17", "1 problem with the files"):
        assert text in card, text
    assert ">4</b> dates" in card and ">2</b> graded" in card and ">3</b> to check" in card and ">14</b> students" in card
    # the demo exams belong to the course: no "Other exams" section
    assert "Other exams" not in html
    fake.exam_map.clear()
    fake.state.sessions = []
    html = client.get("/").text
    assert "Other exams" in html and f'href="/exam/{EID}"' in html


def test_home_without_course_support_still_lists_exams(env, tmp_path, monkeypatch):
    client, engine = env
    monkeypatch.setitem(sys.modules, "autograde.sources", None)  # import fails
    (tmp_path / "input" / "2026-x").mkdir(parents=True)
    (tmp_path / "input" / "2026-x" / "answer-key.md").write_text("## TBA\n")
    html = client.get("/").text
    assert "2026-x" in html and "course support is not installed" in html and f"/exam/{EID}" in html
    assert client.get(f"/exam/{EID}/students").status_code == 200


def test_course_page_shows_sessions_pdfs_and_unassigned(course):
    client, engine, fake = course
    r = client.get(f"/course/{COURSE}")
    assert r.status_code == 200
    html = r.text
    rows = html.split('<tbody>')[1].split('</tbody>')[0]
    assert [rows.index(d) for d in (D1, D2, D3, D4)] == sorted(rows.index(d) for d in (D1, D2, D3, D4))
    d1 = rows.split(f'id="date-{D1}"')[1].split("</tr>")[0]
    assert "Graded" in d1 and "12 sheets" in d1 and "3 to check" in d1 and "PDF changed" in d1
    assert "key edited here" in d1 and f'href="/exam/{EID}/students"' in d1 and "from file name" in d1
    assert "1 without a student" in d1 and "synced <span class=\"num\">2026-11-1" in d1 and "T01:02" not in d1
    assert f'data-course-sync="{D1}"' in d1 and 'data-assign="quiz-2026-11-17.pdf"' in d1
    d2 = rows.split(f'id="date-{D2}"')[1].split("</tr>")[0]
    assert "detected 87%" in d2 and "key changed" in d2 and "students changed" in d2 and "nothing to check" in d2
    assert "needs re-read" in d2
    d3 = rows.split(f'id="date-{D3}"')[1].split("</tr>")[0]
    assert "Not graded" in d3 and "set by hand" in d3 and "row-attn" in html.split(f'id="date-{D3}"')[0][-200:]
    d4 = rows.split(f'id="date-{D4}"')[1].split("</tr>")[0]
    assert "No PDF" in d4 and "data-course-sync" not in d4 and "Open" not in d4
    ua = html.split('id="ua-h"')[1]
    assert "PDFs without a date" in ua and "SCAN0003.PDF" in ua and "SCAN0004.PDF" in ua
    assert "looks like" in ua and "42% sure" in ua and f'data-assign-session="{D4}"' in ua and "no suggestion" in ua
    assert "Q3 in 2026-12-01 has no answer" in html.split('class="errbox"')[1]
    assert "Sync all" in html and "Find dates" in html and "Upload PDF" in html and 'id="upload-dialog"' in html
    assert "The folder is the source." in html and "answer-key.md" in html
    assert "Changes in the folder wait for a sync" in html
    assert f'aria-current="page">{COURSE}<' in html  # breadcrumb
    data = json.loads(html.split('<script id="job-data" type="application/json">')[1].split("</script>")[0])
    assert data["key"] == f"course:{COURSE}" and data["urls"]["sync"] == f"/api/course/{COURSE}/sync"
    j = client.get(f"/course/{COURSE}/body").json()
    assert "SCAN0003.PDF" in j["html"] and "<html" not in j["html"] and j["state"]["state"] == "idle"


def test_course_page_for_broken_or_unknown_folder(course):
    client, engine, fake = course
    r = client.get("/course/2025-old-course")
    assert r.status_code == 200 and "has no <code>answer-key.md</code>" in r.text and "Sync all" not in r.text
    assert client.get("/course/nope").status_code == 404
    assert client.get("/course/.hidden").status_code == 404
    assert client.get("/course/..%2Fsecret").status_code == 404
    assert client.post("/api/course/2025-old-course/sync").status_code == 400
    assert client.get("/api/course/nope/job").status_code == 404


def test_course_assign_pdf(course):
    client, engine, fake = course
    r = client.post(f"/api/course/{COURSE}/assign", json={"pdf": "SCAN0004.PDF", "session": D4})
    assert r.status_code == 200 and r.json() == {"ok": True, "pdf": "SCAN0004.PDF", "session": D4}
    assert fake.calls[-1] == ("assign", "SCAN0004.PDF", D4)
    assert "SCAN0004.PDF" in client.get(f"/course/{COURSE}").text.split(f'id="date-{D4}"')[1].split("</tr>")[0]
    assert client.post(f"/api/course/{COURSE}/assign", json={"pdf": "SCAN0001.PDF", "session": None}).status_code == 200
    assert fake.calls[-1] == ("assign", "SCAN0001.PDF", None)
    assert client.post(f"/api/course/{COURSE}/assign", json={"pdf": "nope.pdf", "session": D1}).status_code == 404
    assert client.post(f"/api/course/{COURSE}/assign", json={"pdf": "SCAN0004.PDF", "session": "2030-01-01"}).status_code == 400


def test_course_sync_job_lifecycle_and_busy(course, fake_rerun, tmp_path):
    client, engine, fake = course
    assert client.get(f"/api/course/{COURSE}/job").json() == {"state": "idle"}
    assert client.post(f"/api/course/{COURSE}/sync", json={"sessions": ["2030-01-01"]}).status_code == 400
    assert client.post(f"/api/course/{COURSE}/sync", json={"sessions": "x"}).status_code == 400
    r = client.post(f"/api/course/{COURSE}/sync")
    assert r.status_code == 200 and r.json()["job"]["kind"] == "sync"
    j = _wait_course_job(client, "running")
    for _ in range(100):
        if j["phase"] != "starting":
            break
        time.sleep(0.02)
        j = client.get(f"/api/course/{COURSE}/job").json()
    assert (j["phase"], j["done"], j["total"], j["course"]) == (f"{D1}: read", 4, 9, COURSE)
    # one job at a time, and the course's exams are locked while it syncs
    assert client.post(f"/api/course/{COURSE}/sync").status_code == 409
    assert client.post(f"/api/course/{COURSE}/detect").status_code == 409
    assert client.post(f"/api/course/{COURSE}/assign", json={"pdf": "SCAN0004.PDF", "session": D4}).status_code == 409
    assert client.post(f"/api/exam/{EID}/regrade").status_code == 409
    r = client.post(f"/api/course/{COURSE}/upload", files={"pdf": ("a.pdf", PDF_BYTES, "application/pdf")})
    assert r.status_code == 409 and "sync of 2026-test-course" in r.json()["detail"]
    # exam pages of the course follow the course job
    assert client.get(f"/api/exam/{EID}/job").json()["state"] == "running"
    page = client.get(f"/exam/{EID}/students").text
    assert f'"job": "/api/course/{COURSE}/job"' in page and "disabled" in page.split('data-job="reread"')[1][:300]
    # a legacy exam elsewhere is told who is busy
    fake.exam_map.pop(EID2)
    assert "sync of 2026-test-course" in client.get(f"/api/exam/{EID2}/job").json()["busy"]
    assert client.post(f"/api/exam/{EID2}/reread").status_code == 409
    fake.gate.set()
    j = _wait_course_job(client, "done")
    assert j["stats"]["summary"] == ["SCAN0009.PDF → 11-24 (80%)",
                                     "11-17: re-read, 2 corrections kept, 1 sent back to check",
                                     "11-19: graded 27 sheets", "12-01: key updated"]
    assert fake.calls[0] == ("sync", None, True, tmp_path / "runs")
    assert client.post(f"/api/course/{COURSE}/sync", json={"sessions": [D2]}).status_code == 200
    assert _wait_course_job(client, "done")["sessions"] == [D2]
    assert fake.calls[-1][:3] == ("sync", [D2], False)  # one date: no date detection


def test_course_sync_failure(course):
    client, engine, fake = course
    fake.error = RuntimeError("claude CLI exited with status 1")
    fake.gate.set()
    assert client.post(f"/api/course/{COURSE}/sync").status_code == 200
    j = _wait_course_job(client, "failed")
    assert "claude CLI exited" in j["error"]
    fake.error = None
    assert client.post(f"/api/course/{COURSE}/sync").status_code == 200  # slot freed


def test_course_detect_job(course):
    client, engine, fake = course
    assert client.post(f"/api/course/{COURSE}/detect", json={"pdfs": ["nope.pdf"]}).status_code == 400
    fake.gate.set()
    r = client.post(f"/api/course/{COURSE}/detect")
    assert r.status_code == 200 and r.json()["job"]["kind"] == "detect"
    j = _wait_course_job(client, "done")
    assert j["stats"]["summary"] == ["SCAN0003.PDF → 12-01 (91%)", "SCAN0004.PDF: no date found",
                                     "detect SCAN0005.PDF: RuntimeError: read failed"]
    assert fake.calls[-1] == ("detect", None)
    fake.state.unassigned = []
    assert client.post(f"/api/course/{COURSE}/detect").status_code == 400


def test_course_upload_saves_into_pdf_folder(course, tmp_path):
    client, engine, fake = course
    url = f"/api/course/{COURSE}/upload"
    pdf_dir = tmp_path / "input" / COURSE / "pdf"
    incoming = tmp_path / "uploads" / ".incoming"
    r = client.post(url, files={"pdf": ("notes.pdf", b"hello, not a pdf", "application/pdf")})
    assert r.status_code == 400 and "not a PDF" in r.json()["detail"]
    assert client.post(url, data={"session": D1}).status_code == 400  # no file
    r = client.post(url, files={"pdf": ("a.pdf", PDF_BYTES, "application/pdf")}, data={"session": "2030-01-01"})
    assert r.status_code == 400
    r = client.post(url, files={"pdf": ("a.pdf", PDF_BYTES, "application/pdf")}, data={"replace": "1"})
    assert r.status_code == 400 and "date" in r.json()["detail"]
    assert not list(pdf_dir.iterdir())
    r = client.post(url, files={"pdf": ("../../evil name.pdf", PDF_BYTES, "application/pdf")},
                    data={"session": D3, "replace": "0"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["job"] is None and j["session"] == D3 and j["replace"] is False and "evil" not in j["saved"]
    assert fake.calls[-1] == ("upload", j["saved"], D3, False)
    assert (pdf_dir / j["saved"]).read_bytes() == PDF_BYTES
    assert not [p for p in incoming.iterdir()]  # temp file removed
    fake.gate.set()
    r = client.post(url, files={"pdf": ("b.pdf", PDF_BYTES, "application/pdf")},
                    data={"session": D3, "replace": "1", "sync": "1"})
    assert r.status_code == 200 and r.json()["job"]["sessions"] == [D3]
    assert fake.calls[-2][2:] == (D3, True) and fake.calls[-1][:2] == ("sync", [D3])
    assert _wait_course_job(client, "done")["state"] == "done"
    r = client.post(url, files={"pdf": ("c.pdf", PDF_BYTES, "application/pdf")}, data={"sync": "1"})
    assert r.json()["job"]["sessions"] == []  # no date: a full sync finds it
    _wait_course_job(client, "done")


def test_course_upload_size_limit(course, tmp_path, monkeypatch):
    from autograde.web import app as appmod
    client, engine, fake = course
    monkeypatch.setattr(appmod, "MAX_UPLOAD", 64)
    r = client.post(f"/api/course/{COURSE}/upload", files={"pdf": ("big.pdf", PDF_BYTES + b"0" * 2000, "application/pdf")})
    assert r.status_code == 413
    assert not list((tmp_path / "input" / COURSE / "pdf").iterdir())


def test_exam_breadcrumb_and_date_switcher_keep_student(course):
    client, engine, fake = course
    sid, name = demo.ROSTER[4]
    html = client.get(f"/exam/{EID}/students?sid={sid}").text
    crumbs = html.split('class="crumbs"')[1].split("</nav>")[0]
    assert f'href="/course/{COURSE}"' in crumbs and "›" in crumbs and D1 in crumbs
    sw = html.split('class="dateswitch"')[1].split("</nav>")[0]
    assert f'value="/exam/{EID}/students" selected' in sw and f'value="/exam/{EID2}/students"' in sw
    assert f'href="/exam/{EID2}/students" data-date-link' in sw and "· ? 3" in sw
    for url in (f"/exam/{EID}", f"/exam/{EID}/review", f"/exam/{EID}/key", f"/exam/{EID}/log"):
        assert f'href="/course/{COURSE}"' in client.get(url).text, url
    # the switcher's target keeps the student (?sid=)
    other = client.get(f"/exam/{EID2}/students?sid={sid}").text
    data = json.loads(other.split('<script id="ws-data" type="application/json">')[1].split("</script>")[0])
    assert data["key"] == f"st:{sid}" and data["note"] == ""
    assert name in other.split('id="ws-main"')[1]
    # a student not on that date's roster: the page still opens, with a note
    with _session(engine) as s:
        for st in s.exec(select(dbm.Student).where(dbm.Student.exam_id == EID2, dbm.Student.student_id == sid)):
            s.delete(st)
        s.commit()
    r = client.get(f"/exam/{EID2}/students?sid={sid}")
    assert r.status_code == 200 and "not on the roster" in r.text
    # exams outside a course keep the old header
    fake.exam_map.clear()
    html = client.get(f"/exam/{EID}/students").text
    assert 'class="crumbs"' not in html and 'class="dateswitch"' not in html and "Re-read PDF" in html


def test_course_exam_reread_runs_a_sync_of_that_date(course, fake_rerun, tmp_path):
    client, engine, fake = course
    html = client.get(f"/exam/{EID}").text
    assert "Re-read PDF…" in html and "Sync this date" not in html and f"Re-read {D1}" in html
    dialog = html.split('id="reread-dialog"')[1].split("</dialog>")[0]
    assert "quiz-2026-11-17.pdf" in dialog and "Replace this date's PDF with a new file" in dialog
    assert 'name="mode" value="again" checked' in dialog and "Re-read the same PDF again" in dialog
    assert "corrections are kept where the new reading of that answer is the same" in dialog
    fake.gate.set()
    r = client.post(f"/api/exam/{EID}/reread")
    assert r.status_code == 200 and r.json()["job"]["kind"] == "sync" and r.json()["job"]["sessions"] == [D1]
    assert r.json()["force"] is False
    assert _wait_course_job(client, "done")["state"] == "done"
    assert fake.calls[-1][:3] == ("sync", [D1], False) and not fake_rerun["calls"] and fake.forced[-1] is False
    # "Re-read the same PDF again": a sync of that date that re-reads even an unchanged PDF
    r = client.post(f"/api/exam/{EID}/reread", data={"force": "1"})
    assert r.status_code == 200 and r.json()["force"] is True and r.json()["saved"] is None
    job = r.json()["job"]
    assert job["force"] is True and job["sessions"] == [D1] and job["label"].startswith("a re-read of")
    assert _wait_course_job(client, "done")["force"] is True
    assert fake.calls[-1][:3] == ("sync", [D1], False) and fake.forced[-1] is True and not fake_rerun["calls"]
    # the course page's upload does not force
    r = client.post(f"/api/course/{COURSE}/upload", files={"pdf": ("z.pdf", PDF_BYTES, "application/pdf")},
                    data={"session": D1, "sync": "1", "force": "1"})
    assert r.status_code == 200 and r.json()["force"] is False
    _wait_course_job(client, "done")
    assert fake.forced[-1] is False
    r = client.post(f"/api/exam/{EID}/reread", files={"pdf": ("x.pdf", PDF_BYTES, "application/pdf")},
                    data={"replace": "0"})
    assert r.status_code == 200 and r.json()["saved"]
    assert fake.calls[-2][2:] == (D1, False) and fake.calls[-1][:2] == ("sync", [D1])
    _wait_course_job(client, "done")
    r = client.post(f"/api/exam/{EID}/reread", files={"pdf": ("y.pdf", PDF_BYTES, "application/pdf")})
    assert r.status_code == 200 and fake.calls[-2][2:] == (D1, True)  # replace is the default here
    _wait_course_job(client, "done")
    assert not list((tmp_path / "uploads").glob(f"{EID}/*"))  # nothing in the legacy upload folder


def test_history_shows_sync_rows_readably(course):
    client, engine, fake = course
    with _session(engine) as s:
        dbm.record_change(s, exam_id=EID, entity="exam", entity_id=EID, field="sync", old="",
                          new="rerun", note="PDF changed: 12 sheets, corrections 2 carried")
        s.commit()
    html = client.get(f"/exam/{EID}/log").text
    row = html.split("Sync from files")[1].split("</tr>")[0]
    assert "re-read" in row and "corrections 2 carried" in row and f'href="/course/{COURSE}"' in html.split("Sync from files")[0][-200:]


def test_describe_sync_wording():
    from autograde.web.app import describe_sync, log_value
    assert describe_sync({}) == ["Everything was already up to date."]
    assert describe_sync({"sessions": {"2026-11-17": {"actions": ["run"], "stats": {"sheets": 3, "matched": 3},
                                                      "error": None},
                                       "2026-11-19": {"actions": ["key_merged", "regraded"],
                                                      "stats": {"key_questions_changed": 1, "regrade_changed": 4},
                                                      "error": None}}}) == [
        "11-17: graded 3 sheets", "11-19: key updated, regraded, 1 question changed in the key, 4 answers regraded"]
    got = describe_sync({"sessions": {"2026-11-17": {"actions": [{"action": "reread", "detail": "1 PDF"}],
                                                     "stats": {"carried": 1}, "error": None},
                                      "2026-11-19": {"actions": [], "stats": {}, "error": None},
                                      "TBA": {"actions": [], "stats": {}, "error": "no PDF"}},
                         "errors": ["student-list.md: line 3 has no name"]})
    assert got == ["11-17: re-read (1 PDF), 1 correction kept", "TBA: failed (no PDF)",
                   "student-list.md: line 3 has no name"]
    assert log_value('{"sheets": 3, "carried": 1}') == "sheets 3, carried 1"
    assert log_value("plain text") == "plain text"


def test_course_endpoints_require_login(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOGRADE_PASSWORD", "invented-test-password")
    fake = FakeSources(tmp_path / "input")
    monkeypatch.setitem(sys.modules, "autograde.sources", fake.module)
    db_path = tmp_path / "t.db"
    demo.seed_demo(db_path, tmp_path / "pages")
    client = TestClient(create_app(db_path, input_root=tmp_path / "input"))
    assert client.get(f"/course/{COURSE}", follow_redirects=False).status_code in (303, 307, 401)
    assert client.get(f"/course/{COURSE}/body").status_code == 401
    assert client.get(f"/course/{COURSE}/students", follow_redirects=False).status_code in (303, 307, 401)
    r = client.get(f"/course/{COURSE}/export.csv", follow_redirects=False)
    assert r.status_code in (303, 307, 401) and "student_id" not in r.text
    assert client.get(f"/api/course/{COURSE}/job").status_code == 401
    for path in ("sync", "detect", "assign"):
        assert client.post(f"/api/course/{COURSE}/{path}", json={}).status_code == 401, path
    r = client.post(f"/api/course/{COURSE}/upload", files={"pdf": ("a.pdf", PDF_BYTES, "application/pdf")})
    assert r.status_code == 401
    assert not fake.calls and not list((tmp_path / "input" / COURSE / "pdf").iterdir())


# ------------------------------------------------------------------ contextual sync buttons (course page)

def _row(html, day):
    return html.split(f'id="date-{day}"')[1].split("</tr>")[0]


def _sync_btn(row):
    if "data-course-sync" not in row:
        return None
    b = row.split("data-course-sync")[1].split("</button>")[0]
    return b.split("</span>")[-1].strip(), b.split('title="')[1].split('"')[0]


def test_course_rows_name_what_their_sync_will_do(course):
    client, engine, fake = course
    html = client.get(f"/course/{COURSE}").text
    label, title = _sync_btn(_row(html, D1))  # PDF changed
    assert label == "Re-read PDF" and "read the PDF again with Claude" in title and title.startswith(f"Sync {D1}:")
    label, title = _sync_btn(_row(html, D2))  # key + roster changed, questions changed
    assert label == "Sync: re-read + apply key + re-match"
    assert "read the PDF again" in title and "answer-key.md change" in title and "student-list.md" in title
    assert _sync_btn(_row(html, D3))[0] == "Grade"  # mapped PDF, not graded
    assert _sync_btn(_row(html, D4)) is None and "Open" not in _row(html, D4)  # no PDF: nothing to do
    assert "Sync this date" not in html

    s1, s2 = fake.state.sessions[0], fake.state.sessions[1]
    s1.pdf_changed = False
    s2.needs_reread = s2.roster_changed = False
    html = client.get(f"/course/{COURSE}").text
    d1 = _row(html, D1)
    assert _sync_btn(d1) is None and f'href="/exam/{EID}/students"' in d1  # up to date: just Open
    assert _sync_btn(_row(html, D2))[0] == "Apply key change"
    s2.key_changed, s2.roster_changed = False, True
    assert _sync_btn(_row(client.get(f"/course/{COURSE}").text, D2))[0] == "Re-match students"
    s2.roster_changed, s2.needs_reread = False, True
    assert _sync_btn(_row(client.get(f"/course/{COURSE}").text, D2))[0] == "Re-read PDF"


def test_sync_all_disabled_when_nothing_is_pending(course):
    client, engine, fake = course
    head = lambda html: html.split('class="jobctl course-actions"')[1].split("</div>")[0]  # noqa: E731
    btn = head(client.get(f"/course/{COURSE}").text).split('data-course-sync=""')[1].split(">")[0]
    assert "disabled" not in btn and "data-uptodate" not in btn
    s1, s2, s3 = fake.state.sessions[:3]
    s1.pdf_changed = s2.key_changed = s2.roster_changed = s2.needs_reread = False
    fake.state.roster_changed = False
    s3.pdfs = []
    # undated PDFs still need a sync (it finds their dates)
    html = client.get(f"/course/{COURSE}").text
    assert "Everything is up to date" not in html and "disabled" not in head(html).split('data-course-sync=""')[1].split(">")[0]
    fake.state.unassigned = []
    html = client.get(f"/course/{COURSE}").text
    h = head(html)
    btn = h.split('data-course-sync=""')[1].split(">")[0]
    assert "Everything is up to date" in h and "data-uptodate" in btn and "disabled" in btn
    assert "Changes in the folder wait for a sync" not in html and "data-course-sync=\"2026" not in html
    assert "Every date with a PDF is graded and up to date" in html


# ------------------------------------------------------------------ course gradebook (Students tab)

def _add_sheet(s, exam_id, idx, sid, points, *, review=(), typo=(), accepted=()):
    """An invented sheet on exam_id with one answer per question (points per question)."""
    spec = s.get(dbm.Exam, exam_id).spec
    sub = dbm.Submission(exam_id=exam_id, sheet_index=idx, pages_json="[]", readings_json="[]", student_id=sid,
                         match_json=json.dumps({"sheet_index": idx, "student_id": sid, "score": 1.0,
                                                "method": "id_fuzzy+name" if sid else "unmatched",
                                                "candidates": [], "flags": [] if sid else ["low_score"]}))
    s.add(sub)
    s.flush()
    for q, p in zip(spec.questions, points):
        a = dbm.Answer(submission_id=sub.id, question=q.id, final_text="x", points=p, max_points=q.points,
                       status="review" if q.id in review else ("correct" if p >= q.points else "wrong"),
                       flags_json=json.dumps(["typo"] if q.id in typo else []), readings_json="[]")
        s.add(a)
        s.flush()
        if q.id in accepted:
            dbm.record_change(s, exam_id=exam_id, entity="answer", entity_id=a.id, field="accepted",
                              old=False, new=True, note="test")
    return sub


@pytest.fixture()
def gradebook(course):
    """Second date (EID2, max 6 points): three invented sheets, one unmatched sheet; one student
    of the first date is not on the second date's list."""
    client, engine, fake = course
    R = demo.ROSTER
    with _session(engine) as s:
        _add_sheet(s, EID2, 0, R[0][0], [1, 1, 2, 1, 0])  # 5
        _add_sheet(s, EID2, 1, R[1][0], [1, 0, 2, 0, 0], review=("2", "4"), accepted=("4",))  # 3, 1 open
        _add_sheet(s, EID2, 2, R[2][0], [1, 1, 2, 1, 1], typo=("1",))  # 6, typo only
        um = _add_sheet(s, EID2, 3, None, [1, 1, 0, 0, 0])
        for st in s.exec(select(dbm.Student).where(dbm.Student.exam_id == EID2, dbm.Student.student_id == R[10][0])):
            s.delete(st)
        s.commit()
        um_id = um.id
    return client, engine, fake, um_id


def _d1_expect(engine):
    """Per student on the first date, from the workspace's own code: (score or None, checks)."""
    from autograde.web.app import ExamData, student_row
    with _session(engine) as s:
        d = ExamData(s, s.get(dbm.Exam, EID))
        return {st.student_id: (r["score"], r["checks"]) for st in d.students for r in [student_row(d, st)]}


def _gb_row(html, sid):
    return html.split(f'data-sid="{sid}"')[1].split("</tr>")[0]


def _gb_cell(row, k):
    return row.split(f'data-k="{k}"')[1].split("</td>")[0]


def test_course_gradebook_rows_columns_totals(gradebook):
    from autograde.web.app import fmt_pts
    client, engine, fake, um_id = gradebook
    R = demo.ROSTER
    d1 = _d1_expect(engine)
    r = client.get(f"/course/{COURSE}/students")
    assert r.status_code == 200
    html = r.text
    tabs = html.split('class="subtabs"')[1].split("</nav>")[0]
    assert f'href="/course/{COURSE}/students" aria-current="page"' in tabs and f'href="/course/{COURSE}"' in tabs
    assert 'id="gradebook"' in html and 'class="grid sessions"' not in html  # the dates table is the other tab
    head = html.split('class="gb-head"')[1].split("</tr>")[0]
    # graded dates only (D3, D4 are not graded), key order, short labels, kind and max points
    assert head.index(">11-17<") < head.index(">11-19<") and "11-24" not in head and "12-01" not in head
    assert head.count("Quiz · 6") == 2
    for k in ("name", "ident", "d0", "d1", "total", "max", "avg", "pct", "missing", "open"):
        assert f'data-gb-sort="{k}"' in head, k
    assert "Avg %" in head and "of taken" in head and "% of all" in head and "missing = 0" in head
    # rows: the latest list in list order, then a student who has a sheet but left the list
    body = html.split("<tbody>")[1].split("</tbody>")[0]
    sids = [x.split('"')[0] for x in body.split('data-sid="')[1:]]
    assert sids == [sid for sid, _ in R if sid != R[10][0]] + [R[10][0]]

    a = _gb_row(html, R[0][0])
    assert R[0][1] in a and f'href="/exam/{EID2}/students?sid={R[0][0]}"' in _gb_cell(a, "d1")
    assert "<b>5</b>" in _gb_cell(a, "d1") and "/6" in _gb_cell(a, "d1") and 'data-v="5.0"' in a
    assert f'href="/exam/{EID}/students?sid={R[0][0]}"' in _gb_cell(a, "d0")
    s0, c0 = d1[R[0][0]]
    assert f"<b>{fmt_pts(s0)}</b>" in _gb_cell(a, "d0")
    assert f"<b>{fmt_pts(s0 + 5)}</b>" in _gb_cell(a, "total") and _gb_cell(a, "max").endswith(">12")
    assert f"{(s0 + 5) / 12 * 100:.0f}%" in _gb_cell(a, "pct") and f"{(s0 + 5) / 12 * 100:.0f}%" in _gb_cell(a, "avg")
    # open checks: the "?" badge on the cell, typo-only cells get nothing
    b = _gb_row(html, R[1][0])
    assert "count-check" in _gb_cell(b, "d1") and "gb-open" in b.split('data-k="d1"')[0][-60:]
    assert f'data-k="open" data-v="{d1[R[1][0]][1] + 1}"' in b
    c = _gb_row(html, R[2][0])
    assert "count-check" not in _gb_cell(c, "d1") and "typo" not in _gb_cell(c, "d1") and "<b>6</b>" in _gb_cell(c, "d1")
    # missing sheet on the second date: a dash that still opens the student there, counted 0 in % of all
    d = _gb_row(html, R[3][0])
    s3, _ = d1[R[3][0]]
    assert "—" in _gb_cell(d, "d1") and f'href="/exam/{EID2}/students?sid={R[3][0]}"' in _gb_cell(d, "d1")
    assert 'data-k="missing" data-v="1"' in d and f"{s3 / 6 * 100:.0f}%" in _gb_cell(d, "avg")
    assert f"{s3 / 12 * 100:.0f}%" in _gb_cell(d, "pct")
    # no sheet on either date
    e = _gb_row(html, R[12][0])
    assert d1[R[12][0]][0] is None and 'data-k="missing" data-v="2"' in e and 'data-k="total" data-v=""' in e
    assert _gb_cell(e, "pct").count("0%") == 1 and 'data-k="avg" data-v=""' in e
    # off the latest list: that date is left out (not missing, not in the max)
    f = _gb_row(html, R[10][0])
    assert "off list" in f and "gb-na" in f and 'data-k="missing" data-v="0"' in f and _gb_cell(f, "max").endswith(">6")
    # class average / median per date (sheets with a student only)
    stats = html.split('class="gb-stats"')[1].split("</tr>")[0]
    assert "4.7" in stats and "/ 5<" in stats
    scores = [v[0] for v in d1.values() if v[0] is not None]
    import statistics as stx
    assert fmt_pts(round(stx.fmean(scores), 1)) in stats
    # sheets without a student, per date, linked to the sheet
    um = html.split('id="gb-um-h"')[1]
    assert f'href="/exam/{EID2}/students?s={um_id}"' in um and "11-17" in um and "11-19" in um
    # filters and CSV link
    assert 'data-gb-show="open"' in html and 'data-gb-show="missing"' in html and 'id="gb-search"' in html
    assert f'href="/course/{COURSE}/export.csv"' in html
    # in-place refresh keeps the tab
    j = client.get(f"/course/{COURSE}/body?tab=students").json()
    assert 'id="gradebook"' in j["html"] and "<html" not in j["html"]
    data = json.loads(html.split('<script id="job-data" type="application/json">')[1].split("</script>")[0])
    assert data["urls"]["body"] == f"/course/{COURSE}/body?tab=students"
    assert 'id="gradebook"' not in client.get(f"/course/{COURSE}/body").json()["html"]


def test_course_gradebook_csv(gradebook):
    from autograde.web.app import fmt_pts
    client, engine, fake, um_id = gradebook
    R = demo.ROSTER
    d1 = _d1_expect(engine)
    r = client.get(f"/course/{COURSE}/export.csv")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert f'filename="{COURSE}_gradebook.csv"' in r.headers["content-disposition"]
    assert r.content.startswith("﻿".encode("utf-8"))
    rows = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
    assert rows[0] == ["student_id", "name", f"{D1} (quiz, max 6)", f"{D2} (quiz, max 6)", "total", "max_total",
                       "avg_pct_taken", "pct_of_all_graded", "missing_sheets", "open_checks"]
    by = {x[0]: x for x in rows[1:]}
    assert len(rows) == 1 + 14 and rows[-1][0] == R[10][0]
    s0, c0 = d1[R[0][0]]
    assert by[R[0][0]] == [R[0][0], R[0][1], fmt_pts(s0), "5", fmt_pts(s0 + 5), "12",
                           f"{(s0 + 5) / 12 * 100:.1f}", f"{(s0 + 5) / 12 * 100:.1f}", "0", str(c0)]
    s3, c3 = d1[R[3][0]]
    assert by[R[3][0]][2:] == [fmt_pts(s3), "", fmt_pts(s3), "12", f"{s3 / 6 * 100:.1f}", f"{s3 / 12 * 100:.1f}", "1", str(c3)]
    assert by[R[12][0]][2:] == ["", "", "0", "12", "", "0.0", "2", "0"]
    assert by[R[10][0]][3] == "" and by[R[10][0]][5] == "6"
    assert by[R[1][0]][-1] == str(d1[R[1][0]][1] + 1)


def test_course_gradebook_empty_and_single_pass(course, monkeypatch):
    client, engine, fake = course
    for x in fake.state.sessions:
        x.graded = False
    html = client.get(f"/course/{COURSE}/students").text
    assert "No date of this class is graded yet" in html and 'id="gradebook"' not in html
    for x in fake.state.sessions[:2]:
        x.graded = True
    # a fixed number of queries whatever the number of students and dates
    from sqlalchemy import event
    n = {"q": 0}

    def count(*a, **k):
        n["q"] += 1
    event.listen(engine, "before_cursor_execute", count)
    try:
        assert client.get(f"/course/{COURSE}/export.csv").status_code == 200
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert n["q"] <= 6, n


NEW_SID, NEW_NAME = "2026-99999", "신입생"


def _write_course_list(fake, entries):
    text = "# 수강생\n\n" + "".join(f"{sid}\t{name}\n" for sid, name in entries)
    (fake.root / COURSE / "student-list.md").write_text(text, encoding="utf-8")


def test_course_gradebook_lists_student_list_when_nothing_graded(course):
    """No graded date, no PDF: the Students tab still lists student-list.md (name, ID, search)."""
    client, engine, fake = course
    for x in fake.state.sessions:
        x.graded = False
    entries = list(reversed(demo.ROSTER[:5])) + [(NEW_SID, NEW_NAME), demo.ROSTER[0]]  # a repeated ID once
    _write_course_list(fake, entries)
    html = client.get(f"/course/{COURSE}/students").text
    assert "No date of this class is graded yet" not in html and 'id="gradebook"' in html
    assert "Nothing graded yet" in html and 'id="gb-search"' in html and 'id="gb-count"' in html
    assert f'href="/course/{COURSE}/export.csv"' in html
    head = html.split('class="gb-head"')[1].split("</tr>")[0]
    assert 'data-gb-sort="name"' in head and 'data-gb-sort="ident"' in head
    assert "data-gb-num" not in head and 'class="gb-stats"' not in html and "data-gb-show" not in html
    body = html.split("<tbody>")[1].split("</tbody>")[0]
    sids = [x.split('"')[0] for x in body.split('data-sid="')[1:]]
    assert sids == [sid for sid, _ in entries[:-1]]
    row = _gb_row(html, NEW_SID)
    assert NEW_NAME in row and f'data-search="{NEW_NAME} {NEW_SID}"' in html and 'data-i="5"' in html
    assert "off list" not in body and "gb-cell" not in body
    j = client.get(f"/course/{COURSE}/body?tab=students").json()
    assert 'id="gradebook"' in j["html"] and NEW_SID in j["html"]
    rows = list(csv.reader(io.StringIO(client.get(f"/course/{COURSE}/export.csv").content.decode("utf-8-sig"))))
    assert rows[0][:2] == ["student_id", "name"] and len(rows[0]) == 8
    assert [r[:2] for r in rows[1:]] == [list(e) for e in entries[:-1]]
    assert all(r[2:] == [""] * 6 for r in rows[1:])


def test_course_gradebook_student_list_with_graded_dates(gradebook):
    """Graded dates: student-list.md comes first; a student on no graded date's list still has
    a row ("na" cells, nothing missing), and "off list" means not on student-list.md."""
    client, engine, fake, um_id = gradebook
    R = demo.ROSTER
    entries = [(NEW_SID, NEW_NAME)] + [x for x in R if x[0] != R[1][0]]
    _write_course_list(fake, entries)
    html = client.get(f"/course/{COURSE}/students").text
    body = html.split("<tbody>")[1].split("</tbody>")[0]
    sids = [x.split('"')[0] for x in body.split('data-sid="')[1:]]
    assert sids == [sid for sid, _ in entries] + [R[1][0]]  # then the last date's list
    new = _gb_row(html, NEW_SID)
    assert NEW_NAME in new and new.count("gb-cell gb-na\"") == 2 and 'data-k="missing" data-v="0"' in new
    assert "off list" not in new and 'data-k="total" data-v=""' in new
    assert "off list" in _gb_row(html, R[1][0]) and "<b>3</b>" in _gb_cell(_gb_row(html, R[1][0]), "d1")
    assert "off list" not in _gb_row(html, R[10][0])  # on student-list.md, though not on the last date's list
    by = {x[0]: x for x in csv.reader(io.StringIO(
        client.get(f"/course/{COURSE}/export.csv").content.decode("utf-8-sig")))}
    assert by[NEW_SID][1:] == [NEW_NAME, "", "", "0", "0", "", "", "0", "0"]


# ---------------------------------------------------------------- course PDF pages tab

@pytest.fixture()
def pdfpages(course):
    """The demo date read from two invented PDFs (a.pdf: 3 pages, b.pdf: the rest): sheet 2 is
    blank, sheet 4 has no student (no ID or name written), sheet 6 is a doubtful match."""
    client, engine, fake = course
    with _session(engine) as s:
        subs = list(s.exec(select(dbm.Submission).where(dbm.Submission.exam_id == EID)
                           .order_by(dbm.Submission.sheet_index)))
        for sub in subs:  # the demo pages all say pdf_page 0; give them their place in the PDF
            pages = json.loads(sub.pages_json)
            for pg in pages:
                pg["pdf_page"] = sub.sheet_index
            sub.pages_json = json.dumps(pages)
            s.add(sub)
        blank, nobody, weak = subs[1], subs[3], subs[5]
        blank.readings_json = json.dumps([{"reader": "t", "student_id_text": "", "name_text": "",
                                           "answers": [{"question": "1", "text": "", "blank": True}]}])
        nobody.readings_json = json.dumps([{"reader": "t", "student_id_text": "", "name_text": "",
                                            "answers": [{"question": "1", "text": "42", "blank": False}]}])
        nobody.student_id = None
        nobody.match_json = json.dumps({"method": "unmatched", "flags": []})
        weak.match_json = json.dumps({"student_id": weak.student_id, "method": "name", "flags": ["low_score"]})
        s.add(dbm.ExamSource(exam_id=EID, course_id=COURSE, session=D1, sources_json=json.dumps(
            [{"name": "b.pdf", "sha256": "bb", "size": 1}, {"name": "a.pdf", "sha256": "aa", "size": 1}])))
        s.add(dbm.PdfHash(path="/x/a.pdf", size=1, mtime_ns=1, sha256="aa", pages=3))
        s.add(dbm.PdfHash(path="/x/b.pdf", size=1, mtime_ns=1, sha256="bb", pages=len(subs) - 3))
        ids = {"blank": blank.id, "nobody": nobody.id, "weak": weak.id, "n": len(subs)}
        s.commit()
    return client, engine, ids


def test_course_pages_split_combined_pdf_and_find_problem_pages(pdfpages):
    from autograde.web.pdfpages import course_pages
    client, engine, ids = pdfpages
    st = types.SimpleNamespace(graded=True, exam_id=EID, session=D1)
    with _session(engine) as s:
        pp = course_pages(s, [st, types.SimpleNamespace(graded=False, exam_id=None, session=D3)], None)
    assert [(f["name"], len(f["pages"])) for f in pp["pdfs"]] == [("a.pdf", 3), ("b.pdf", ids["n"] - 3)]
    assert [p["page"] for p in pp["pdfs"][1]["pages"]] == list(range(1, ids["n"] - 2))
    got = {(i["pdf"], i["page"]): (i["status"], i["sub_id"]) for i in pp["issues"]}
    mine = {("a.pdf", 2): ("empty", ids["blank"]), ("b.pdf", 1): ("nostudent", ids["nobody"]),
            ("b.pdf", 3): ("match", ids["weak"])}
    assert {k: got[k] for k in mine if k in got} == mine
    # the demo's own problem sheets: one unmatched, one duplicate/flagged match
    with _session(engine) as s:
        demo_unmatched = [x.id for x in s.exec(select(dbm.Submission).where(
            dbm.Submission.exam_id == EID, dbm.Submission.student_id == None)) if x.id != ids["nobody"]]  # noqa: E711
    rest = {k: v for k, v in got.items() if k not in mine}
    assert sorted(v[1] for v in rest.values() if v[0] == "nostudent") == sorted(demo_unmatched)
    assert pp["counts"]["empty"] == 1 and pp["total"] == ids["n"]
    assert pp["counts"]["nostudent"] == 1 + len(demo_unmatched)
    nobody = next(i for i in pp["issues"] if i["status"] == "nostudent")
    assert nobody["reasons"] == ["no student ID or name was read"]


def test_course_pages_ink_marks_an_empty_page(pdfpages, tmp_path):
    from autograde.web.pdfpages import course_pages
    client, engine, ids = pdfpages
    white = tmp_path / "white.png"
    Image.new("L", (400, 560), 250).save(white)
    with _session(engine) as s:
        sub = s.get(dbm.Submission, ids["weak"])
        pages = json.loads(sub.pages_json)
        pages[0]["path"] = str(white)
        sub.pages_json = json.dumps(pages)
        s.add(sub)
        s.commit()
        pp = course_pages(s, [types.SimpleNamespace(graded=True, exam_id=EID, session=D1)], None)
    i = next(i for i in pp["issues"] if i["sub_id"] == ids["weak"])
    assert i["status"] == "empty" and i["reasons"] == ["almost no ink on the page"] and i["ink"] == 0.0


def test_course_pdf_pages_tab_and_dates_alert(pdfpages):
    client, engine, ids = pdfpages
    r = client.get(f"/course/{COURSE}/pages")
    assert r.status_code == 200
    html = r.text
    tabs = html.split('class="subtabs"')[1].split("</nav>")[0]
    n_issues = html.split('id="pp-issues-h"')[1].split('class="count">')[1].split("<")[0]
    assert f'href="/course/{COURSE}/pages" aria-current="page"' in tabs and f"! {n_issues}" in tabs
    issues = html.split('class="grid pp-issue-table"')[1].split("</table>")[0]
    assert issues.index("a.pdf") < issues.index("b.pdf") and "p. 2" in issues and "Empty page" in issues
    assert f'data-pp-open="{EID}:b.pdf:1"' in issues and f'href="/exam/{EID}/students?s={ids["nobody"]}">Assign student' in issues
    assert html.count('class="pp-tile') == ids["n"] and 'id="pp-viewer"' in html
    assert f'data-src="/img/sheet/{ids["blank"]}/0"' in html
    assert client.get(f"/img/sheet/{ids['blank']}/0?w=220").status_code == 200
    # the Dates tab names the pages and links into the viewer
    d = client.get(f"/course/{COURSE}").text
    alert = d.split('class="checkline pp-alert"')[1].split("</div>")[0]
    assert f"{n_issues} PDF pages to look at" in alert and f'/course/{COURSE}/pages#p={EID}:a.pdf:2' in alert
    assert "no student" in alert and "empty page" in alert
    body = client.get(f"/course/{COURSE}/body?tab=pages").json()["html"]
    assert 'id="pp-viewer"' in body


def test_course_pdf_pages_all_clear(course):
    client, engine, fake = course
    with _session(engine) as s:  # every demo sheet confirmed by hand, one sheet per student
        seen = set()
        for sub in s.exec(select(dbm.Submission).where(dbm.Submission.exam_id == EID)):
            if not sub.student_id or sub.student_id in seen:
                s.delete(sub)
                continue
            seen.add(sub.student_id)
            sub.match_json = json.dumps({"student_id": sub.student_id, "method": "manual", "flags": []})
            s.add(sub)
        s.commit()
    html = client.get(f"/course/{COURSE}/pages").text
    assert "every page belongs to a student" in html and 'class="grid pp-issue-table"' not in html
    tabs = html.split('class="subtabs"')[1].split("</nav>")[0]
    assert f'<span class="count num">{len(seen)}</span>' in tabs
    assert 'class="checkline pp-alert"' not in client.get(f"/course/{COURSE}").text


# ---------------------------------------------------------------- course Answers tab

def test_answerbook_groups_close_and_mixed():
    from autograde.models import QuestionSpec
    from autograde.web.answerbook import question_groups
    q = QuestionSpec(id="1", type="word", answers=["asynchronously", "async"])
    fq = QuestionSpec(id="1", type="word", answers=["asynchronously", "sync-ish"])
    subs = {i: types.SimpleNamespace(student_id=f"s{i}", sheet_index=i) for i in range(7)}

    def ans(i, text, pts):
        return types.SimpleNamespace(id=100 + i, submission_id=i, question="1", final_text=text, points=pts,
                                     max_points=1.0, points_overridden=False, flags=[], status="correct" if pts else "wrong")
    answers = [ans(0, "asynchronously", 1), ans(1, "Asynchronously.", 1), ans(2, "asyncronously", 0),
               ans(3, "banana", 0), ans(4, "", 0), ans(5, "async", 1), ans(6, "async", 0)]
    d = types.SimpleNamespace(answers=answers, sub_by_id=subs, name_of={f"s{i}": f"N{i}" for i in range(7)},
                              is_open=lambda a: False)
    x = question_groups(d, q, fq)
    g = {gr["norm"]: gr for gr in x["groups"]}
    assert g["asynchronously"]["n"] == 2 and g["asynchronously"]["verdict"] == "correct"  # case/period folded
    assert g["asyncronously"]["close"] and not g["banana"]["close"] and g[""]["blank"]
    assert g["async"]["verdict"] == "mixed" and g["async"]["ids_not_correct"] == [106] and g["async"]["added_here"]
    order = [gr["norm"] for gr in x["groups"]]
    assert order[0] == "asynchronously" and order.index("async") < order.index("asyncronously") < order.index("banana")
    assert order[-1] == ""
    assert [(k["text"], k["origin"]) for k in x["key_answers"]] == [
        ("asynchronously", "file"), ("async", "here"), ("sync-ish", "removed")]
    assert (x["correct"], x["wrong"], x["blank"], x["close"], x["mixed"]) == (3, 3, 1, 1, 1)


def test_course_answers_tab_and_group_actions(course):
    client, engine, fake = course
    with _session(engine) as s:
        ex = s.get(dbm.Exam, EID)
        q1 = ex.spec.questions[0]
        file_spec = ex.spec.model_copy(deep=True)
        file_spec.questions[0].answers = file_spec.questions[0].answers[1:]  # the first was added here
        s.add(dbm.ExamSource(exam_id=EID, course_id=COURSE, session=D1, key_json=file_spec.model_dump_json()))
        wrong = [a for a in s.exec(select(dbm.Answer).where(dbm.Answer.question == q1.id))
                 if s.get(dbm.Submission, a.submission_id).exam_id == EID and a.points == 0 and a.final_text.strip()]
        target = wrong[0]
        s.commit()
        tid, ttext = target.id, target.final_text
    r = client.get(f"/course/{COURSE}/answers")
    assert r.status_code == 200
    html = r.text
    tabs = html.split('class="subtabs"')[1].split("</nav>")[0]
    assert f'href="/course/{COURSE}/answers" aria-current="page"' in tabs
    assert f'href="/course/{COURSE}/answers?date={D1}"' in html and 'class="ab-list"' in html
    sec = html.split(f'id="q-{q1.id}"')[1].split("</section>")[0]
    assert f'{q1.answers[0]}<span class="key-tag">added here</span>' in sec
    assert f'href="/exam/{EID}/review?aid={tid}&amp;unresolved=0"' in sec and "data-ab-mark=\"correct\"" in sec
    # mark the group of that wrong answer correct
    with _session(engine) as s:
        same = [a.id for a in s.exec(select(dbm.Answer).where(dbm.Answer.question == q1.id))
                if s.get(dbm.Submission, a.submission_id).exam_id == EID
                and grading.normalize_text(a.final_text) == grading.normalize_text(ttext) and a.points == 0]
    res = client.post("/api/answers/mark", json={"ids": same, "status": "correct"}).json()
    assert res == {"ok": True, "marked": len(same), "status": "correct"}
    with _session(engine) as s:
        assert all(s.get(dbm.Answer, i).points == s.get(dbm.Answer, i).max_points for i in same)
        assert all(s.get(dbm.Answer, i).points_overridden for i in same)
    body = client.get(f"/course/{COURSE}/body?tab=answers&date={D1}").json()["html"]
    assert 'class="ab-list"' in body
    # bad requests
    assert client.post("/api/answers/mark", json={"ids": [], "status": "correct"}).status_code == 400
    assert client.post("/api/answers/mark", json={"ids": [tid], "status": "maybe"}).status_code == 400
    assert client.post("/api/answers/mark", json={"ids": [999999], "status": "wrong"}).status_code == 404


def test_course_answers_tab_without_graded_dates(course):
    client, engine, fake = course
    for x in fake.state.sessions:
        x.graded = False
    assert "No date of this class is graded yet" in client.get(f"/course/{COURSE}/answers").text
