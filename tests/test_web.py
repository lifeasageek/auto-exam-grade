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
    client = TestClient(create_app(db_path))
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
    client.post(f"/api/answer/{a.id}/mark", json={"status": "correct"})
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
    client = TestClient(create_app(db_path))
    assert client.post(f"/api/exam/{EID}/regrade").status_code == 401
    assert client.get(f"/api/exam/{EID}/job").status_code == 401
    r = client.post(f"/api/exam/{EID}/reread", files={"pdf": ("a.pdf", PDF_BYTES, "application/pdf")})
    assert r.status_code == 401
    assert not (tmp_path / "uploads").exists()
