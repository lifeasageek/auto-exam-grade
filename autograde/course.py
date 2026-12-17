"""Parse a course folder: the markdown answer key and the student list.

A course folder (e.g. ``2026-software-security/``) holds:

* ``answer-key.md`` -- sessions (``## 2026-11-17`` or ``## TBA``), each with
  papers (``### Title (Venue)``), each with questions::

      **Q1.** question text, possibly over several lines, with option lines
      such as "- ① ..." or inline "① alloc ② map ③ unmap ④ free"

      **Answer:** **②** — accept: `2`, `②`
      **Answer:** **SPD** — accept: `SPD`, `serial presence detect` (any case)

* ``student-list.md`` -- one student per line: ``202####129<TAB>name``.

Each session becomes one ExamSpec whose questions are numbered 1..n in file
order across all papers of the session (paper A Q1, paper A Q2, paper B Q1 ->
"1", "2", "3"), because that is how students number their answers.

Printed answer sheets: when any question of a session has a dotted label
(``**Q7.1.a.A.**``), every question of that session keeps its label as its id
("7.1.a.A", "16.A0"), so the reader can match the labels printed next to the
blanks. Labels must then be unique within the session.

Points: a question is worth 1 point unless its text starts with ``(2 pts)``.

Session settings, on their own line after ``## session`` and before its first
question: ``Title: Final exam`` (the exam title; default "Paper quiz <session>")
and ``Pages per student: 2`` (pages of one student's sheet in the scan; default 1).

``(exact)`` after the accept list: the answer must match an accepted one exactly
(case included, no typo allowance); a near miss goes to review.

Case sensitivity: a question is case-insensitive by default. It is marked
``case_sensitive=True`` only when its answer line has no "(any case ...)"
marker AND at least one accepted answer contains an uppercase letter (an
author who writes ``SPD`` without "(any case)" may mean it). Choice questions
are always case-insensitive.

Prompt and options: ``prompt`` is the question text with the ``**Qn.**`` label
and the option lines removed (markdown kept); option lines go to ``options``
as "① text" strings. Only circled-digit lines count as options: numbered
steps ("1. ...") and other bullets ("- Run A: ...") stay in the prompt.
"""

from __future__ import annotations

import re
from pathlib import Path

from autograde.models import ExamSpec, QuestionSpec, RosterEntry

ANSWER_KEY_NAME = "answer-key.md"
STUDENT_LIST_NAME = "student-list.md"

_CIRCLED = "".join(chr(c) for c in range(0x2460, 0x2474))  # ① .. ⑳
_CIRCLED_TO_DIGIT = {ch: str(i + 1) for i, ch in enumerate(_CIRCLED)}

_SESSION_RE = re.compile(r"^##\s+(.+?)\s*#*\s*$")
_PAPER_RE = re.compile(r"^###\s+(.+?)\s*#*\s*$")
# "Q1", "Q3a", or a dotted printed-sheet label such as "Q7.1.a.A" / "Q16.A0"
_QUESTION_RE = re.compile(
    r"^\*\*\s*(Q\s*\d+[a-z]?(?:\.[0-9A-Za-z]+)*?)\s*\.?\s*\*\*\s*(.*)$", re.IGNORECASE)
_POINTS_RE = re.compile(r"^\(\s*(\d+(?:\.\d+)?)\s*(?:pts?|points?)\s*\)\s*", re.IGNORECASE)
_TITLE_RE = re.compile(r"^title\s*:\s*(.+?)\s*$", re.IGNORECASE)
_PAGES_RE = re.compile(r"^pages\s+per\s+student\s*:\s*(\d+)\s*$", re.IGNORECASE)
_ANSWER_RE = re.compile(r"^\*\*\s*Answer\s*:?\s*\*\*\s*(.*)$", re.IGNORECASE)
_CANONICAL_RE = re.compile(r"^\*\*(.+?)\*\*(.*)$")
_ACCEPT_RE = re.compile(r"accept\s*:(.*)$", re.IGNORECASE)
_BACKTICK_RE = re.compile(r"`([^`]*)`")
_ANY_CASE_RE = re.compile(r"\(\s*any case\b[^)]*\)", re.IGNORECASE)
_EXACT_RE = re.compile(r"\(\s*exact\s*\)", re.IGNORECASE)
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_OPTION_SPLIT_RE = re.compile(f"[{_CIRCLED}][^{_CIRCLED}]*")


def _circled_to_digits(s: str) -> str:
    return "".join(_CIRCLED_TO_DIGIT.get(ch, ch) for ch in s)


def _is_choice(answer: str) -> bool:
    return len(answer) == 1 and answer in _CIRCLED_TO_DIGIT


def _split_options(line: str) -> tuple[str | None, list[str]]:
    """Return (stem_part, options) if ``line`` holds circled-digit options.

    A line is an option line when, after an optional bullet marker, it starts
    with a circled digit, or when it contains two or more circled digits (an
    inline option list after some stem text). Returns (None, []) otherwise.
    """
    body = _BULLET_RE.sub("", line, count=1).strip()
    n_circled = sum(ch in _CIRCLED_TO_DIGIT for ch in body)
    if not body or n_circled == 0:
        return None, []
    if body[0] in _CIRCLED_TO_DIGIT:
        stem = ""
    elif n_circled >= 2 and not _BULLET_RE.match(line):
        stem = body[: next(i for i, ch in enumerate(body) if ch in _CIRCLED_TO_DIGIT)].strip()
    else:
        return None, []
    options = [" ".join(m.group(0).split()) for m in _OPTION_SPLIT_RE.finditer(body)]
    return stem, options


def _parse_answer(text: str, where: str) -> tuple[list[str], bool, bool]:
    """Parse the text after ``**Answer:**`` -> (answers, is_choice, any_case)."""
    m = _CANONICAL_RE.match(text.strip())
    if not m:
        raise ValueError(f"{where}: cannot find the bold canonical answer in {text!r}")
    canonical = m.group(1).strip()
    rest = m.group(2)
    accepts: list[str] = []
    am = _ACCEPT_RE.search(rest)
    if am:
        accepts = [a.strip() for a in _BACKTICK_RE.findall(am.group(1))]
    any_case = bool(_ANY_CASE_RE.search(rest))
    choice = _is_choice(canonical)
    answers: list[str] = []
    for a in [canonical, *accepts]:
        if choice:
            a = _circled_to_digits(a)
        if a and a not in answers:
            answers.append(a)
    return answers, choice, any_case


def _source_label(label: str) -> str:
    """"Q 1" -> "Q1", "q3a" -> "Q3A"; a dotted label keeps its case: "Q7.1.a.A"."""
    label = re.sub(r"\s+", "", label)
    return "Q" + label[1:] if "." in label else label.upper()


def _build_question(
    qid: str, label: str, lines: list[str], answer_text: str, paper: str | None, where: str
) -> QuestionSpec:
    prompt_lines: list[str] = []
    options: list[str] = []
    points = 1.0
    first = next((k for k, ln in enumerate(lines) if ln.strip()), None)
    if first is not None and (pm := _POINTS_RE.match(lines[first].strip())):
        points = float(pm.group(1))
        lines = [*lines[:first], lines[first].strip()[pm.end():], *lines[first + 1:]]
    for line in lines:
        stem, opts = _split_options(line)
        if opts:
            options.extend(opts)
            if stem:
                prompt_lines.append(stem)
        else:
            prompt_lines.append(line.rstrip())
    prompt = re.sub(r"\n{3,}", "\n\n", "\n".join(prompt_lines)).strip()
    answers, choice, any_case = _parse_answer(answer_text, where)
    exact = not choice and bool(_EXACT_RE.search(answer_text))
    case_sensitive = (not choice) and (not any_case) and (exact or any(a != a.lower() for a in answers))
    return QuestionSpec(
        id=qid,
        type="choice" if choice else "word",
        points=points,
        answers=answers,
        case_sensitive=case_sensitive,
        exact=exact,
        prompt=prompt or None,
        options=options,
        paper=paper,
        source_label=_source_label(label),
    )


def parse_answer_key(text: str, course: str) -> dict[str, ExamSpec]:
    """Parse answer-key markdown into {session: ExamSpec}, in file order.

    ``course`` is used for ExamSpec ids: ``<course>-<session>``.
    """
    sessions: dict[str, list[QuestionSpec]] = {}
    titles: dict[str, str] = {}
    pages: dict[str, int] = {}
    session: str | None = None
    paper: str | None = None
    # question being collected: (label, body lines, start line number)
    q_label: str | None = None
    q_lines: list[str] = []
    q_start = 0
    answer_text: str | None = None

    def flush() -> None:
        nonlocal q_label, q_lines, answer_text
        if q_label is None:
            return
        where = f"line {q_start}"
        if answer_text is None:
            raise ValueError(f"{where}: question {q_label} has no **Answer:** line")
        if session is None:
            raise ValueError(f"{where}: question {q_label} appears before any '## session' heading")
        qs = sessions[session]
        qs.append(_build_question(str(len(qs) + 1), q_label, q_lines, answer_text, paper, where))
        q_label, q_lines, answer_text = None, [], None

    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.rstrip()
        if m := _PAPER_RE.match(line):
            flush()
            paper = m.group(1)
        elif m := _SESSION_RE.match(line):
            flush()
            session = m.group(1)
            sessions.setdefault(session, [])
            paper = None
        elif line.startswith("# "):
            flush()
        elif m := _QUESTION_RE.match(line):
            flush()
            q_label, q_lines, q_start = m.group(1), [m.group(2)], lineno
        elif m := _ANSWER_RE.match(line):
            if q_label is None:
                raise ValueError(f"line {lineno}: **Answer:** without a preceding question")
            if answer_text is not None:
                raise ValueError(f"line {lineno}: question {q_label} has two **Answer:** lines")
            answer_text = m.group(1)
        elif q_label is None and session is not None and (
                m := _TITLE_RE.match(line) or _PAGES_RE.match(line)):
            if sessions[session]:
                raise ValueError(f"line {lineno}: {line.split(':')[0]!r} must come before the "
                                 f"first question of session {session}")
            if m.re is _TITLE_RE:
                titles[session] = m.group(1)
            else:
                pages[session] = int(m.group(1))
                if pages[session] < 1:
                    raise ValueError(f"line {lineno}: pages per student must be at least 1")
        elif q_label is not None:
            if answer_text is None:
                q_lines.append(line)
            elif line.strip():  # answer continued on the next line
                answer_text += " " + line.strip()
            else:
                flush()
    flush()

    for s, qs in sessions.items():
        if any("." in (q.source_label or "") for q in qs):
            seen: dict[str, str] = {}
            for q in qs:
                qid = (q.source_label or "")[1:]  # "Q7.1.a.A" -> "7.1.a.A"
                # the reader maps labels with dots, dashes and case ignored ("1.1" ~ "11")
                key = re.sub(r"[\s.):\]\-_,]+", "", qid.lower())
                if key in seen:
                    raise ValueError(f"session {s}: question labels Q{seen[key]} and Q{qid} are "
                                     "the same once dots are ignored")
                seen[key] = qid
                q.id = qid

    return {
        s: ExamSpec(
            id=f"{course}-{s}",
            title=titles.get(s, f"Paper quiz {s}"),
            kind="quiz",
            session=s,
            pages_per_student=pages.get(s, 1),
            questions=qs,
        )
        for s, qs in sessions.items()
    }


def load_answer_key(path: str | Path) -> dict[str, ExamSpec]:
    """Load ``answer-key.md``; the course name is the parent folder's name."""
    path = Path(path)
    return parse_answer_key(path.read_text(encoding="utf-8"), path.resolve().parent.name)


def list_sessions(path: str | Path) -> list[str]:
    """Session names (dates or e.g. "TBA") in file order."""
    return list(load_answer_key(path))


# ---------------------------------------------------------------- roster

# digits and '#' masks, optionally one dash ("2026-16180", "202####180"); at
# least 4 characters and at least one digit, so row numbers are not taken
_ID_RE = re.compile(r"^(?=[0-9#-]*\d)[0-9#]{2,}(?:-[0-9#]+)?$")
_TABLE_SEP_RE = re.compile(r"^\|?\s*:?-{3,}")


def _is_id(token: str) -> bool:
    return len(token) >= 4 and bool(_ID_RE.match(token))


def parse_student_list(text: str) -> list[RosterEntry]:
    """Parse student-list markdown. Lines without a student ID (headers,
    table separators, prose) are skipped."""
    entries: list[RosterEntry] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or _TABLE_SEP_RE.match(line):
            continue
        if "|" in line:
            cells = [c.strip() for c in line.strip("|").split("|")]
        else:
            line = _BULLET_RE.sub("", line, count=1)
            cells = line.split("\t") if "\t" in line else line.split()
        cells = [c.strip().strip("`*") for c in cells if c.strip()]
        for i, cell in enumerate(cells):
            # the ID may share a cell with the name when the separator is a space
            first, _, rest = cell.partition(" ")
            if _is_id(first):
                name_parts = [rest] if rest.strip() else []
                if "|" in raw or "\t" in raw:
                    name_parts += cells[i + 1 : i + 2]
                else:
                    name_parts += cells[i + 1 :]
                name = " ".join(" ".join(name_parts).split())
                if name:
                    entries.append(RosterEntry(student_id=first, name=name))
                break
    return entries


def load_student_list(path: str | Path) -> list[RosterEntry]:
    return parse_student_list(Path(path).read_text(encoding="utf-8"))


# ---------------------------------------------------------------- folder

def _find(folder: Path, name: str) -> Path:
    for p in folder.iterdir():
        if p.is_file() and p.name.lower() == name:
            return p
    raise FileNotFoundError(f"{name} not found in {folder}")


def load_course(folder: str | Path) -> tuple[dict[str, ExamSpec], list[RosterEntry]]:
    """Load a course folder -> ({session: ExamSpec}, roster)."""
    folder = Path(folder)
    key_path = _find(folder, ANSWER_KEY_NAME)
    exams = parse_answer_key(key_path.read_text(encoding="utf-8"), folder.resolve().name)
    roster = load_student_list(_find(folder, STUDENT_LIST_NAME))
    return exams, roster
