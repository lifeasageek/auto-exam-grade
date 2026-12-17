"""Group single pages into students' sheets when a sheet has several pages.

A multi-page answer sheet (pages_per_student > 1) is not paired by scan order: scans
come out of order (a student's page 2 before page 1, all first pages then all second
pages, a page missing). Instead every page is read on its own, and pages are grouped
by what is on them:

1. owner: the roster student a page names (student ID and name in its header), when the
   page points clearly to one student (MATCH_THRESHOLD, and a unique best);
2. pages with the same owner form one sheet, ordered by the questions on them (the order
   of the answer key); more pages than a sheet has are split into extra sheets, which
   the student matcher then flags as duplicates;
3. a page without an owner (header left empty or unreadable) joins a neighbouring sheet
   in the scan (the previous page's first, then the next page's) that still lacks a page
   and has none of its questions; otherwise it stays a sheet of its own, for a human to
   assign in the dashboard.

Each sheet's readings are then merged per reader: answers of all its pages (page index
remapped into the sheet), the header of the first page that has one, other text and
warnings of every page.
"""
from __future__ import annotations

import logging
import re

from .matching import MATCH_THRESHOLD, _pair
from .models import ExamSpec, RosterEntry, SheetImages, SheetReading

log = logging.getLogger(__name__)

_CLEAR_MARGIN = 0.15  # an owner must beat the runner-up by this much (or be an exact ID)


def page_owner(readings: list[SheetReading], roster: list[RosterEntry]) -> str | None:
    """The roster student a page clearly names, or None."""
    if not roster or not any(r.student_id_text.strip() or r.name_text.strip() for r in readings):
        return None
    scored = sorted(((_pair(readings, e), e.student_id) for e in roster), key=lambda t: -t[0][0])
    (best, ids, _), sid = scored[0]
    second = scored[1][0][0] if len(scored) > 1 else 0.0
    if best < MATCH_THRESHOLD:
        return None
    if ids >= 1.0 or best - second >= _CLEAR_MARGIN:
        return sid
    return None


# recognize.parse_reading adds a blank placeholder, with this warning, for every question
# id a reading did not report; on a single page that is every question of the other pages
_NOT_FOUND = re.compile(r"^question (.+) not found on the sheet$")


def _not_found(r: SheetReading) -> set[str]:
    return {m.group(1) for w in r.warnings if (m := _NOT_FOUND.match(w))}


def _found(r: SheetReading) -> list:
    """The answers a reading really reported (placeholders left out)."""
    nf = _not_found(r)
    return [a for a in r.answers if a.question not in nf]


def _questions(readings: list[SheetReading]) -> set[str]:
    return {a.question for r in readings for a in _found(r)}


def _position(readings: list[SheetReading], order: dict[str, int]) -> int:
    """Where a page sits in the sheet: the first answer-key question it holds."""
    idx = [order[q] for q in _questions(readings) if q in order]
    return min(idx) if idx else len(order)


def merge_readings(pages: list[list[SheetReading]]) -> list[SheetReading]:
    """One reading per reader for a sheet made of `pages` (each: every reader's reading)."""
    n_readers = min(len(p) for p in pages) if pages else 0
    out: list[SheetReading] = []
    for r in range(n_readers):
        parts = [p[r] for p in pages]
        head = next((x for x in parts if x.student_id_text.strip()), None) \
            or next((x for x in parts if x.name_text.strip()), parts[0])
        answers, seen, warnings = [], {}, []
        for k, x in enumerate(parts):
            for a in _found(x):
                if a.question in seen:
                    prev = answers[seen[a.question]]
                    if prev.blank and not a.blank:  # keep the written one
                        answers[seen[a.question]] = a.model_copy(update={"page": k})
                    if not (prev.blank or a.blank):
                        warnings.append(f"question {a.question} is answered on two pages")
                    continue
                seen[a.question] = len(answers)
                answers.append(a.model_copy(update={"page": k}))
            own = [w for w in x.warnings if not _NOT_FOUND.match(w)]
            warnings += [f"page {k}: {w}" for w in own] if len(parts) > 1 else own
        # a question that no page reported gets the placeholder back, once
        for q in sorted(set.intersection(*(_not_found(x) for x in parts)) - set(seen),
                        key=lambda q: next(j for j, a in enumerate(parts[0].answers) if a.question == q)):
            warnings.append(f"question {q} not found on the sheet")
            answers.append(next(a for a in parts[0].answers if a.question == q))
        out.append(SheetReading(
            reader=parts[0].reader, student_id_text=head.student_id_text, name_text=head.name_text,
            header_confidence=head.header_confidence, answers=answers,
            other_text="\n".join(x.other_text for x in parts if x.other_text.strip()),
            warnings=warnings))
    return out


def group_pages(pages: list[SheetImages], page_readings: list[list[SheetReading]],
                roster: list[RosterEntry], spec: ExamSpec
                ) -> tuple[list[SheetImages], list[list[SheetReading]]]:
    """Single-page sheets (in scan order) and their readings -> students' sheets."""
    pps = spec.pages_per_student
    order = {q.id: k for k, q in enumerate(spec.questions)}
    n = len(pages)
    owners = [page_owner(rs, roster) for rs in page_readings]
    qsets = [_questions(rs) for rs in page_readings]

    groups: list[list[int]] = []
    by_owner: dict[str, list[int]] = {}
    for i, o in enumerate(owners):
        if o is not None:
            by_owner.setdefault(o, []).append(i)
    for idx in by_owner.values():
        idx.sort(key=lambda i: (_position(page_readings[i], order), i))
        # more pages than a sheet holds: fill sheets so no sheet gets one page twice
        sheets: list[list[int]] = []
        for i in idx:
            home = next((g for g in sheets if len(g) < pps and not any(qsets[i] & qsets[j] for j in g)), None)
            if home is None:
                sheets.append([i])
            else:
                home.append(i)
        groups += sheets

    group_of = {i: g for g in groups for i in g}
    for i in range(n):
        if owners[i] is not None:
            continue
        home = None
        for j in (i - 1, i + 1):
            g = group_of.get(j)
            if g is not None and len(g) < pps and not any(qsets[i] & qsets[k] for k in g):
                home = g
                break
        if home is None:
            home = []
            groups.append(home)
        home.append(i)
        group_of[i] = home

    groups = [sorted(g, key=lambda i: (_position(page_readings[i], order), i)) for g in groups]
    groups.sort(key=min)
    out_sheets = [SheetImages(sheet_index=k, pages=[pages[i].pages[0] for i in g]) for k, g in enumerate(groups)]
    out_readings = [merge_readings([page_readings[i] for i in g]) for g in groups]
    log.info("grouped %d pages into %d sheets (%d pages without a clear owner)",
             n, len(groups), sum(o is None for o in owners))
    return out_sheets, out_readings
