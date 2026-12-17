"""Offline tests for autograde.recognize: a fake client stands in for the Anthropic SDK.
All data here is synthetic; never copy real student data from data/ into tests."""
from __future__ import annotations

import base64
import io
import json
import os
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from autograde import recognize
from autograde.models import ExamSpec, PageImage, QuestionSpec, SheetImages, SheetReading
from autograde.recognize import (
    RESPONSE_SCHEMA, ClaudeCodeReader, ClaudeReader, ImportReader, RecognitionError, build_reader,
    normalize_choice, normalize_label, read_batch, save_readings,
)

SECRETS = ["zebracadabra", "quixotic-key", "7", "plumbago", "Explain the secret mechanism"]


def make_spec() -> ExamSpec:
    return ExamSpec(
        id="t", title="Test quiz", kind="quiz",
        questions=[
            QuestionSpec(id="1", type="word", answers=["zebracadabra", "quixotic-key"],
                         prompt="Explain the secret mechanism"),
            QuestionSpec(id="2", type="choice", answers=["7"], options=["① plumbago", "② other"]),
            QuestionSpec(id="3", type="word", answers=["plumbago"]),
            QuestionSpec(id="4", type="number", answers=["42"]),
        ],
    )


def make_sheet(tmp_path, index=0, size=(400, 600), n_pages=1) -> SheetImages:
    pages = []
    for p in range(n_pages):
        path = tmp_path / f"s{index}_p{p}.png"
        Image.new("RGB", size, "white").save(path)
        pages.append(PageImage(pdf_page=index * n_pages + p, path=str(path), rotation=0,
                               width=size[0], height=size[1]))
    return SheetImages(sheet_index=index, pages=pages)


def model_json(**over) -> dict:
    raw = {
        "student_id_text": "2099-00001",
        "name_text": "홍길동",
        "header_confidence": "high",
        "pages": [{"page": 0, "orientation": "upright"}],
        "answers": [
            {"label_as_written": "Q1.", "question": "1", "page": 0, "final_answer": "asynchronusly",
             "blank": False, "crossed_out": ["sync"], "hedges": ["independently?"],
             "extra_text": "비동기라서", "confidence": "high", "y_top": 0.1, "y_bottom": 0.15,
             "x_left": 0.6, "x_right": 0.2},
            {"label_as_written": "#2", "question": "#2", "page": 0, "final_answer": "②",
             "blank": False, "crossed_out": ["①"], "hedges": [], "extra_text": "",
             "confidence": "medium", "y_top": 0.3, "y_bottom": 0.2},
            {"label_as_written": "Q 3", "question": "Q 3", "page": 0, "final_answer": "",
             "blank": True, "crossed_out": [], "hedges": [], "extra_text": "",
             "confidence": "high", "y_top": 0.4, "y_bottom": 1.7},
        ],
        "other_text": "2099.11.17",
        "warnings": [],
    }
    raw.update(over)
    return raw


def message(raw: dict | str, stop_reason="end_turn"):
    text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason=stop_reason)


class FakeMessages:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


class FakeClient:
    def __init__(self, responses=()):
        self.messages = FakeMessages(responses)
        self.beta = SimpleNamespace(messages=self.messages)


# ------------------------------------------------------------------ request

def test_request_has_images_schema_and_no_answer_key(tmp_path):
    client = FakeClient([message(model_json())])
    reader = ClaudeReader(client=client)
    reader.read(make_sheet(tmp_path, n_pages=2), make_spec())

    (call,) = client.messages.calls
    assert call["model"] == "claude-sonnet-5-5"
    assert call["output_config"]["format"] == {"type": "json_schema", "schema": RESPONSE_SCHEMA}
    assert call["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert call["fallbacks"] == "default" and call["betas"]
    content = call["messages"][0]["content"]
    images = [b for b in content if b["type"] == "image"]
    assert len(images) == 2
    assert all(b["source"]["media_type"] == "image/png" for b in images)
    Image.open(io.BytesIO(base64.b64decode(images[0]["source"]["data"]))).verify()
    text = content[-1]["text"]
    for qid in ("1", "2", "3", "4"):
        assert f'"{qid}"' in text
    assert "4 questions" in text

    # the answer key, question prompts, and option text must never reach the model
    dumped = json.dumps(call, ensure_ascii=False)
    for s in SECRETS[:2] + SECRETS[3:]:
        assert s not in dumped
    # "7" is too short to search the whole request (base64); check the spec-derived text
    assert "7" not in text


def test_image_downscaled(tmp_path):
    sheet = make_sheet(tmp_path, size=(3000, 1200))
    data = recognize.encode_image(sheet.pages[0].path, max_px=2000)
    im = Image.open(io.BytesIO(base64.b64decode(data)))
    assert im.format == "PNG" and im.size == (2000, 800)


def test_model_configurable_and_no_fallbacks_for_unknown_model(tmp_path):
    client = FakeClient([message(model_json())])
    reader = ClaudeReader(model="claude-haiku-5-5", client=client, effort=None)
    r = reader.read(make_sheet(tmp_path), make_spec())
    call = client.messages.calls[0]
    assert r.reader == "claude:claude-haiku-5-5"
    assert call["model"] == "claude-haiku-5-5"
    assert "fallbacks" not in call and "effort" not in call["output_config"]


# ------------------------------------------------------------------ response mapping

def test_response_maps_to_sheet_reading(tmp_path):
    reader = ClaudeReader(client=FakeClient([message(model_json())]))
    r = reader.read(make_sheet(tmp_path), make_spec())

    assert isinstance(r, SheetReading)
    assert r.reader == "claude:claude-sonnet-5-5"
    assert (r.student_id_text, r.name_text, r.header_confidence) == ("2099-00001", "홍길동", "high")
    assert r.other_text == "2099.11.17"
    assert [a.question for a in r.answers] == ["1", "2", "3", "4"]

    a1, a2, a3, a4 = r.answers
    assert a1.text == "asynchronusly"  # misspelling preserved
    assert a1.crossed_out == ["sync"] and a1.hedges == ["independently?"]
    assert a1.extra_text == "비동기라서" and a1.confidence == "high"
    assert (a1.y_top, a1.y_bottom, a1.page) == (0.1, 0.15, 0)
    assert (a1.x_left, a1.x_right) == (0.2, 0.6)  # swapped into order
    assert (a2.x_left, a2.x_right) == (None, None)  # not given: whole line

    assert a2.text == "2" and a2.crossed_out == ["1"]  # circled digits -> plain digits
    assert (a2.y_top, a2.y_bottom) == (0.2, 0.3)       # swapped into order

    assert a3.blank and a3.text == "" and a3.y_bottom == 1.0  # clamped

    assert a4.blank and a4.confidence == "low"
    assert "question 4 not found on the sheet" in r.warnings


def test_orientation_and_model_warnings(tmp_path):
    raw = model_json(pages=[{"page": 0, "orientation": "upside_down"}], warnings=["page is cut off"])
    r = ClaudeReader(client=FakeClient([message(raw)])).read(make_sheet(tmp_path), make_spec())
    assert "page 0 appears upside down" in r.warnings
    assert "page is cut off" in r.warnings


def test_unknown_and_duplicate_labels(tmp_path):
    raw = model_json()
    raw["answers"] += [
        {"label_as_written": "1)", "question": "1", "page": 0, "final_answer": "second try",
         "blank": False, "crossed_out": [], "hedges": [], "extra_text": "", "confidence": "high",
         "y_top": 0.5, "y_bottom": 0.6},
        {"label_as_written": "Q9.", "question": "Q9.", "page": 3, "final_answer": "stray",
         "blank": False, "crossed_out": [], "hedges": [], "extra_text": "", "confidence": "low",
         "y_top": 0.7, "y_bottom": 0.8},
    ]
    r = ClaudeReader(client=FakeClient([message(raw)])).read(make_sheet(tmp_path), make_spec())
    assert r.answers[0].text == "asynchronusly"
    assert any("question 1 answered more than once" in w for w in r.warnings)
    stray = r.answers[-1]
    assert stray.question == "9" and stray.text == "stray" and stray.page == 0  # page clamped
    assert any("'Q9.' does not match" in w for w in r.warnings)


@pytest.mark.parametrize("label,expected", [
    ("1", "1"), ("1.", "1"), ("Q1.", "1"), ("Q 1", "1"), ("#1.", "1"), ("(1)", "1"),
    ("q1)", "1"), ("문1", "1"), ("01", "1"), ("No. 2", "2"), ("3a", "3a"), ("3-a", "3a"),
    ("Q3 a", "3a"), ("5", None), ("", None),
])
def test_normalize_label(label, expected):
    assert normalize_label(label, ["1", "2", "3a"]) == expected


@pytest.mark.parametrize("text,expected", [
    ("②", "2"), ("(2)", "2"), (" 2 ", "2"), ("2번", "2"), ("❸", "3"), ("2.", "2"), ("two", "two"),
])
def test_normalize_choice(text, expected):
    assert normalize_choice(text) == expected


def test_refusal_and_truncation_raise(tmp_path):
    for stop in ("refusal", "max_tokens"):
        reader = ClaudeReader(client=FakeClient([message("{", stop_reason=stop)]))
        with pytest.raises(RecognitionError):
            reader.read(make_sheet(tmp_path), make_spec())


def test_retries_transient_errors(tmp_path):
    import anthropic
    import httpx2 as httpx  # the SDK's HTTP library (anthropic 1.x+)
    err = anthropic.APIConnectionError(request=httpx.Request("POST", "https://example.invalid"))
    client = FakeClient([err, err, message(model_json())])
    reader = ClaudeReader(client=client)
    sleeps = []
    reader._sleep = sleeps.append
    r = reader.read(make_sheet(tmp_path), make_spec())
    assert r.student_id_text == "2099-00001"
    assert len(client.messages.calls) == 3 and len(sleeps) == 2


def test_non_transient_error_not_retried(tmp_path):
    client = FakeClient([ValueError("bad"), message(model_json())])
    with pytest.raises(ValueError):
        ClaudeReader(client=client).read(make_sheet(tmp_path), make_spec())
    assert len(client.messages.calls) == 1


# ------------------------------------------------------------------ batch

class FakeBatches:
    def __init__(self, results_for):
        self.results_for = results_for  # custom_id -> result namespace
        self.created = None
        self.polls = 0

    def create(self, requests):
        self.created = requests
        return SimpleNamespace(id="b1", processing_status="in_progress")

    def retrieve(self, batch_id):
        self.polls += 1
        return SimpleNamespace(id=batch_id, processing_status="ended")

    def results(self, batch_id):
        # deliberately reversed: results arrive in any order
        return [SimpleNamespace(custom_id=cid, result=res)
                for cid, res in reversed(list(self.results_for.items()))]


def test_read_batch_uses_batches_api(tmp_path):
    spec = make_spec()
    sheets = [make_sheet(tmp_path, i) for i in range(3)]
    ok = lambda sid: SimpleNamespace(type="succeeded", message=message(model_json(student_id_text=sid)))
    batches = FakeBatches({
        "sheet-0": ok("A"),
        "sheet-1": SimpleNamespace(type="errored", error=SimpleNamespace(type="api_error")),
        "sheet-2": ok("C"),
    })
    client = FakeClient([message(model_json(student_id_text="B"))])  # sync retry for sheet-1
    client.messages.batches = batches
    reader = ClaudeReader(client=client)
    reader._sleep = lambda s: None

    finished: list[int] = []
    out = read_batch(reader, sheets, spec, poll_interval=0,
                     on_done=lambda sh: finished.append(sh.sheet_index))
    assert [r.student_id_text for r in out] == ["A", "B", "C"]
    assert sorted(finished) == [0, 1, 2]
    assert batches.polls == 1
    assert [r["custom_id"] for r in batches.created] == ["sheet-0", "sheet-1", "sheet-2"]
    params = batches.created[0]["params"]
    assert "fallbacks" not in params  # not allowed in batches
    assert params["output_config"]["format"]["schema"] == RESPONSE_SCHEMA
    dumped = json.dumps(batches.created, ensure_ascii=False)
    for s in ("zebracadabra", "quixotic-key", "plumbago", "secret mechanism"):
        assert s not in dumped
    assert len(client.messages.calls) == 1


def test_read_batch_plain_loop_for_other_readers(tmp_path):
    path = tmp_path / "r.json"
    reading = SheetReading(reader="manual", student_id_text="X", name_text="Y", answers=[])
    save_readings(path, [(0, reading), (1, reading.model_copy(update={"student_id_text": "Z"}))])
    finished: list[int] = []
    out = read_batch(ImportReader(path), [make_sheet(tmp_path, 1), make_sheet(tmp_path, 0)], make_spec(),
                     on_done=lambda sh: finished.append(sh.sheet_index))
    assert [r.student_id_text for r in out] == ["Z", "X"]
    assert finished == [1, 0]


# ------------------------------------------------------------------ import reader / factory

def write_import_file(path, top_reader=None):
    data = {"source": "synthetic", "sheets": [
        {"sheet_index": 0, "rotation": 0, "reading": {
            "reader": "manual", "student_id_text": "2099-00001", "name_text": "홍길동",
            "answers": [{"question": "1", "text": "foo", "y_top": 0.1, "y_bottom": 0.2,
                         "confidence": "high", "hedges": ["bar?"]}]}},
        {"sheet_index": 2, "reading": {
            "reader": "manual", "student_id_text": "2099-00002", "name_text": "Kim",
            "answers": [{"question": "1", "text": "", "blank": True}]}},
    ]}
    if top_reader:
        data["reader"] = top_reader
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def test_import_reader(tmp_path):
    path = tmp_path / "gt.json"
    write_import_file(path)
    reader = ImportReader(path)
    assert reader.name == "manual"
    r = reader.read(make_sheet(tmp_path, 2), make_spec())
    assert r.student_id_text == "2099-00002" and r.answers[0].blank
    r0 = reader.read(make_sheet(tmp_path, 0), make_spec())
    assert r0.answers[0].hedges == ["bar?"]
    with pytest.raises(LookupError):
        reader.read(make_sheet(tmp_path, 1), make_spec())


def test_import_reader_name_from_file(tmp_path):
    path = tmp_path / "gt.json"
    write_import_file(path, top_reader="claude:old-run")
    assert ImportReader(path).name == "claude:old-run"

    path.write_text(json.dumps({"sheets": [{"sheet_index": 0, "reading": {
        "student_id_text": "", "name_text": "", "answers": []}}]}), encoding="utf-8")
    reader = ImportReader(path)
    assert reader.name == "import"
    assert reader.read(make_sheet(tmp_path, 0), make_spec()).reader == "import"


def test_save_readings_roundtrip(tmp_path):
    path = tmp_path / "out.json"
    r = SheetReading(reader="claude:m", student_id_text="1", name_text="n", answers=[])
    save_readings(path, [(5, r)], reader="claude:m", source="x.pdf")
    reader = ImportReader(path)
    assert reader.name == "claude:m"
    assert reader.read(make_sheet(tmp_path, 5), make_spec()) == r


def test_build_reader(tmp_path):
    r = build_reader()
    assert isinstance(r, ClaudeCodeReader) and r.name == "claude-code" and r.model is None
    r = build_reader("claude-code:opus")
    assert isinstance(r, ClaudeCodeReader) and r.name == "claude-code:opus" and r.model == "opus"
    r = build_reader("api:claude-opus-5-5")
    assert isinstance(r, ClaudeReader) and r.name == "claude:claude-opus-5-5"
    assert build_reader("api").name == "claude:claude-sonnet-5-5"
    path = tmp_path / "gt.json"
    write_import_file(path)
    assert isinstance(build_reader(f"import:{path}"), ImportReader)
    with pytest.raises(ValueError):
        build_reader("tesseract")
    with pytest.raises(ValueError):
        build_reader("import:")


# ------------------------------------------------------------------ Claude Code CLI reader

class FakeRun:
    """Stands in for subprocess.run; replays canned CLI outputs and records calls."""

    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.calls: list[dict] = []

    def __call__(self, cmd, **kwargs):
        self.calls.append({"cmd": cmd, **kwargs})
        out = self.outputs.pop(0)
        if isinstance(out, Exception):
            raise out
        if isinstance(out, dict):
            out = json.dumps(out, ensure_ascii=False)
        return SimpleNamespace(returncode=0, stdout=out, stderr="")


def cli_ok(raw=None, cost=0.0123):
    raw = raw or model_json()
    return {"type": "result", "is_error": False, "result": json.dumps(raw, ensure_ascii=False),
            "structured_output": raw, "total_cost_usd": cost}


@pytest.fixture
def fake_run(monkeypatch):
    def install(outputs):
        fr = FakeRun(outputs)
        monkeypatch.setattr(recognize.subprocess, "run", fr)
        return fr
    monkeypatch.setenv("AUTOGRADE_CLAUDE_BIN", "/opt/fake/claude")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-leak")
    return install


def test_claude_code_command_line(tmp_path, fake_run):
    fr = fake_run([cli_ok()])
    sheet = make_sheet(tmp_path, n_pages=2)
    r = ClaudeCodeReader(model="sonnet").read(sheet, make_spec())
    assert r.reader == "claude-code:sonnet"

    (call,) = fr.calls
    cmd = call["cmd"]
    assert cmd[0] == "/opt/fake/claude" and cmd[1] == "-p"
    prompt = cmd[2]
    i = cmd.index("--json-schema")
    assert json.loads(cmd[i + 1]) == RESPONSE_SCHEMA
    assert cmd[cmd.index("--tools") + 1] == "Read"
    # Read only under the image directory (absolute "//" path rule), nothing outside
    assert cmd[cmd.index("--allowedTools") + 1] == f"Read(/{tmp_path.resolve()}/**)"
    assert "Read" not in cmd[cmd.index("--allowedTools") + 1:]
    assert cmd[cmd.index("--permission-mode") + 1] == "dontAsk"
    assert cmd[cmd.index("--output-format") + 1] == "json"
    assert cmd[cmd.index("--model") + 1] == "sonnet"
    assert cmd[cmd.index("--add-dir") + 1] == str(tmp_path.resolve())
    for page in sheet.pages:
        assert str(Path(page.path).resolve()) in prompt
    for qid in ("1", "2", "3", "4"):
        assert f'"{qid}"' in prompt
    # no answer key, question text, or option text anywhere on the command line
    joined = "\n".join(cmd)
    for s in ("zebracadabra", "quixotic-key", "plumbago", "secret mechanism"):
        assert s not in joined
    spec_part = prompt.split("## This sheet", 1)[1]
    assert "7" not in spec_part.replace(str(tmp_path.resolve()), "")
    # neutral cwd (not the project), timeout, and no API key in the child environment
    assert call["cwd"] != str(Path.cwd()) and call["timeout"] == 300
    assert "ANTHROPIC_API_KEY" not in call["env"]


def test_claude_code_default_model_and_downscale(tmp_path, fake_run, monkeypatch):
    fr = fake_run([cli_ok()])
    sheet = make_sheet(tmp_path, size=(3000, 1500))
    seen = {}

    def run_and_peek(cmd, **kw):
        # the downscaled copy only exists while the run is in progress
        path = next(line.split(": ", 1)[1] for line in cmd[2].splitlines() if line.startswith("- Page 0: "))
        seen["size"] = Image.open(path).size
        seen["path"] = path
        return fr(cmd, **kw)

    monkeypatch.setattr(recognize.subprocess, "run", run_and_peek)
    reader = ClaudeCodeReader()
    r = reader.read(sheet, make_spec())
    assert r.reader == "claude-code" and "--model" not in fr.calls[0]["cmd"]
    assert seen["size"] == (2000, 1000) and seen["path"] != sheet.pages[0].path
    assert reader.total_cost_usd == pytest.approx(0.0123)


def test_claude_code_maps_response(tmp_path, fake_run):
    fake_run([cli_ok()])
    r = ClaudeCodeReader().read(make_sheet(tmp_path), make_spec())
    assert (r.student_id_text, r.name_text) == ("2099-00001", "홍길동")
    assert [a.text for a in r.answers] == ["asynchronusly", "2", "", ""]
    assert r.answers[1].crossed_out == ["1"]
    assert "question 4 not found on the sheet" in r.warnings


@pytest.mark.parametrize("bad", [
    {"type": "result", "is_error": True, "result": "rate limited"},
    {"type": "result", "is_error": False, "result": "here you go"},  # no structured_output
    "not json at all",
    subprocess.TimeoutExpired(cmd="claude", timeout=300),
])
def test_claude_code_retries_once(tmp_path, fake_run, bad):
    fr = fake_run([bad, cli_ok()])
    r = ClaudeCodeReader().read(make_sheet(tmp_path), make_spec())
    assert r.student_id_text == "2099-00001" and len(fr.calls) == 2


def test_claude_code_gives_up_after_retry(tmp_path, fake_run):
    bad = {"type": "result", "is_error": True, "result": "boom"}
    fr = fake_run([bad, bad])
    with pytest.raises(RecognitionError, match="sheet 0"):
        ClaudeCodeReader().read(make_sheet(tmp_path), make_spec())
    assert len(fr.calls) == 2


def test_read_batch_claude_code_thread_pool(tmp_path, fake_run, monkeypatch):
    sheets = [make_sheet(tmp_path, i) for i in range(5)]
    bad = {"type": "result", "is_error": True, "result": "boom"}

    def run(cmd, **kw):
        # answer by sheet, whatever order the threads run in
        idx = int(re.search(r"s(\d+)_p0\.png", cmd[2]).group(1))
        out = bad if idx == 3 else cli_ok(model_json(student_id_text=f"id-{idx}"), cost=0.01)
        return SimpleNamespace(returncode=0, stdout=json.dumps(out), stderr="")

    fake_run([])
    monkeypatch.setattr(recognize.subprocess, "run", run)
    reader = ClaudeCodeReader(max_workers=3)
    finished: list[int] = []
    out = read_batch(reader, sheets, make_spec(), on_done=lambda sh: finished.append(sh.sheet_index))
    assert [r.student_id_text for r in out] == ["id-0", "id-1", "id-2", "", "id-4"]
    assert sorted(finished) == [0, 1, 2, 3, 4]  # once per sheet, failed ones included
    failed = out[3]
    assert failed.reader == "claude-code" and failed.header_confidence == "low"
    assert all(a.blank and a.confidence == "low" for a in failed.answers)
    assert failed.warnings and failed.warnings[0].startswith("read failed")
    assert reader.total_cost_usd == pytest.approx(0.04)


# ------------------------------------------------------------------ live (opt-in)

@pytest.mark.skipif(os.environ.get("AUTOGRADE_LIVE") != "1", reason="set AUTOGRADE_LIVE=1 to call the real claude CLI")
def test_live_claude_code_reads_sample_sheet(tmp_path):
    """Reads page index 3 of the local sample scan. The expected ID comes from the local,
    untracked ground truth, so no student data is written into this file."""
    import pymupdf
    root = Path(__file__).resolve().parent.parent / "data" / "sample"
    pdf, truth = root / "quiz.pdf", root / "ground_truth.json"
    if not pdf.exists() or not truth.exists():
        pytest.skip("data/sample not present")
    entry = next(e for e in json.loads(truth.read_text(encoding="utf-8"))["sheets"] if e["sheet_index"] == 3)
    with pymupdf.open(pdf) as doc:
        pix = doc[3].get_pixmap(dpi=200)
    path = tmp_path / "page-003.png"
    pix.save(path)
    rotation = entry.get("rotation", 0)
    if rotation:
        Image.open(path).rotate(-rotation, expand=True).save(path)
    with Image.open(path) as im:
        w, h = im.size
    sheet = SheetImages(sheet_index=3, pages=[PageImage(pdf_page=3, path=str(path), rotation=rotation,
                                                       width=w, height=h)])
    from autograde.config import load_exam
    spec = load_exam(root / "exam.yaml")  # the reader strips the key; only ids/types are sent
    r = ClaudeCodeReader().read(sheet, spec)
    assert r.student_id_text.replace(" ", "") == entry["reading"]["student_id_text"]


# ------------------------------------------------------------------ regressions

def _dup_answer(label, final, **over):
    a = {"label_as_written": label, "question": label, "page": 0, "final_answer": final,
         "blank": final == "", "crossed_out": [], "hedges": [], "extra_text": "",
         "confidence": "high", "y_top": 0.5, "y_bottom": 0.6}
    a.update(over)
    return a


def test_duplicate_question_merged_and_sent_to_review(tmp_path):
    from autograde.grading import grade_sheet
    raw = model_json()
    raw["answers"].append(_dup_answer("1)", "second try", extra_text="note"))
    r = recognize.to_sheet_reading(raw, make_sheet(tmp_path), make_spec(), "t")
    ones = [a for a in r.answers if a.question == "1"]
    assert len(ones) == 1
    a = ones[0]
    assert a.text == "asynchronusly" and a.confidence == "low"
    assert "second try" in a.hedges and "independently?" in a.hedges
    assert "multiple readings:" in a.extra_text and "second try" in a.extra_text
    assert a.extra_text.startswith("비동기라서")
    g = grade_sheet(make_spec(), [r])[0]
    assert g.status == "review" and {"low_confidence", "hedged"} <= set(g.flags)


def test_duplicate_question_blank_first_keeps_written_answer(tmp_path):
    raw = model_json()
    raw["answers"].append(_dup_answer("Q3", "plumbago"))  # Q 3 is blank in model_json
    r = recognize.to_sheet_reading(raw, make_sheet(tmp_path), make_spec(), "t")
    (a,) = [a for a in r.answers if a.question == "3"]
    assert a.text == "plumbago" and not a.blank and a.confidence == "low"
    assert "multiple readings:" in a.extra_text


def test_duplicate_question_same_text_not_a_conflict(tmp_path):
    raw = model_json()
    raw["answers"].append(_dup_answer("1)", "asynchronusly"))
    r = recognize.to_sheet_reading(raw, make_sheet(tmp_path), make_spec(), "t")
    (a,) = [a for a in r.answers if a.question == "1"]
    assert a.confidence == "high" and "multiple readings" not in a.extra_text


def test_claude_code_read_scoped_to_image_dirs(tmp_path):
    cmd = ClaudeCodeReader(binary="/x/claude").build_command("p", ["/data/a b", "/tmp/xyz"])
    i = cmd.index("--allowedTools")
    rules = cmd[i + 1:i + 3]
    assert rules == ["Read(//data/a b/**)", "Read(//tmp/xyz/**)"]
    assert "Read" not in cmd[i + 1:]  # never the bare, path-less rule
    assert cmd[cmd.index("--tools") + 1] == "Read"
    assert cmd[cmd.index("--permission-mode") + 1] == "dontAsk"
    settings = json.loads(cmd[cmd.index("--settings") + 1])
    assert settings["permissions"]["blockReadsOutsideWorkingDirectories"] is True
    assert cmd.count("--add-dir") == 2


def test_prompt_treats_sheet_content_as_data(tmp_path):
    from autograde.recognize import SYSTEM_PROMPT
    assert "instructions written on a sheet" in SYSTEM_PROMPT
    prompt = ClaudeCodeReader(binary="/x/claude").build_prompt(
        make_sheet(tmp_path), make_spec(), ["/img/p0.png"])
    assert "instructions written on a sheet" in prompt
    assert "do not open any other file" in prompt


def test_claude_code_reader_reads_eight_sheets_at_once_by_default(monkeypatch):
    monkeypatch.delenv("AUTOGRADE_READER_WORKERS", raising=False)
    assert ClaudeCodeReader().max_workers == 8
    monkeypatch.setenv("AUTOGRADE_READER_WORKERS", "2")
    assert ClaudeCodeReader().max_workers == 2
    assert ClaudeCodeReader(max_workers=3).max_workers == 3
