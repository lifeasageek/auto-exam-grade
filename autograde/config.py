"""Load the three user-provided inputs: exam metadata+key (YAML), roster (CSV)."""

from __future__ import annotations

import csv
from pathlib import Path

import yaml

from .models import ExamSpec, RosterEntry


def load_exam(path: str | Path) -> ExamSpec:
    """exam.yaml holds the metadata and the answer key together.

    id: quiz-2026-11-17
    title: "Quiz 3"
    kind: quiz            # quiz | exam
    pages_per_student: 1
    questions:
      - {id: "1", type: word, points: 1, answers: ["asynchronously"]}
      - {id: "2", type: choice, points: 1, answers: ["2"]}
    """
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    for q in data.get("questions", []):
        q["id"] = str(q["id"])
        q["answers"] = [str(a) for a in q.get("answers", [])]
    return ExamSpec.model_validate(data)


def load_roster(path: str | Path) -> list[RosterEntry]:
    """roster.csv with header `student_id,name` (UTF-8, BOM tolerated)."""
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    out = []
    for r in rows:
        r = {k.strip().lower(): (v or "").strip() for k, v in r.items() if k}
        if not r.get("student_id"):
            continue
        out.append(RosterEntry(student_id=r["student_id"], name=r.get("name", "")))
    return out
