"""Evaluate handwriting readings against ground truth, or produce readings from a PDF.

  # compare a readings JSON with the hand-made ground truth
  uv run scripts/eval_readings.py compare readings.json [--truth data/sample/ground_truth.json]

  # read a PDF through the headless Claude Code CLI (your Claude subscription, no API key),
  # write readings.json, then compare
  uv run scripts/eval_readings.py read --pdf data/sample/quiz.pdf --exam-spec data/sample/exam.yaml \\
      --out data/sample/readings.json [--reader claude-code:opus] [--workers 4] \\
      [--truth data/sample/ground_truth.json]

  --reader takes any autograde.recognize.build_reader spec: claude-code[:model] (default),
  api[:model] (Anthropic API, needs ANTHROPIC_API_KEY; uses the Message Batches API), import:path.

Both files have the shape {"sheets": [{"sheet_index": i, "reading": {...SheetReading...}}]}.
Readings and outputs contain student data: keep them out of git (e.g. under data/).
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

DEFAULT_TRUTH = "data/sample/ground_truth.json"


def norm(s: str | None) -> str:
    """Trim, collapse inner whitespace, lowercase."""
    return " ".join((s or "").split()).lower()


def load_sheets(path: str | Path) -> dict[int, dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return {int(e["sheet_index"]): e["reading"] for e in data.get("sheets", [])}


def _qkey(q: str):
    return (0, int(q), "") if q.isdigit() else (1, 0, q)


def compare(readings_path: str | Path, truth_path: str | Path = DEFAULT_TRUTH, out=sys.stdout) -> dict:
    truth = load_sheets(truth_path)
    got = load_sheets(readings_path)
    score: dict[str, list[int]] = defaultdict(lambda: [0, 0])  # field -> [correct, total]
    mismatches: list[str] = []

    def check(field: str, sheet: int, expected: str, actual: str | None, label: str) -> None:
        ok = actual is not None and norm(expected) == norm(actual)
        score[field][0] += ok
        score[field][1] += 1
        if not ok:
            mismatches.append(f"sheet {sheet:>3} {label:<12} expected {expected!r:<24} got "
                              + ("(missing)" if actual is None else repr(actual)))

    for i in sorted(truth):
        t, r = truth[i], got.get(i)
        if r is None:
            mismatches.append(f"sheet {i:>3} (no reading for this sheet)")
            r = {}
        check("student_id", i, t.get("student_id_text", ""), r.get("student_id_text") if r else None, "student_id")
        check("name", i, t.get("name_text", ""), r.get("name_text") if r else None, "name")
        answers = {a["question"]: a for a in r.get("answers", [])}
        for ta in t.get("answers", []):
            q = ta["question"]
            ra = answers.get(q)
            expected = "" if ta.get("blank") else ta.get("text", "")
            actual = None if ra is None else ("" if ra.get("blank") else ra.get("text", ""))
            check("answers", i, expected, actual, f"Q{q}")
            score[f"Q{q}"][0] += actual is not None and norm(expected) == norm(actual)
            score[f"Q{q}"][1] += 1
    extra = sorted(set(got) - set(truth))

    print(f"readings: {readings_path}\ntruth:    {truth_path}\n", file=out)
    print(f"{'field':<14}{'correct':>8}{'total':>7}{'accuracy':>10}", file=out)
    order = ["student_id", "name", "answers"] + sorted(
        (k for k in score if k.startswith("Q")), key=lambda k: _qkey(k[1:]))
    for k in order:
        c, n = score[k]
        name = f"  {k}" if k.startswith("Q") else k
        print(f"{name:<14}{c:>8}{n:>7}{(100 * c / n if n else 0):>9.1f}%", file=out)
    if extra:
        print(f"\nsheets in readings but not in truth: {extra}", file=out)
    print(f"\nmismatches ({len(mismatches)}):", file=out)
    for m in mismatches:
        print("  " + m, file=out)
    return {k: tuple(v) for k, v in score.items()} | {"mismatches": mismatches}


def read_pdf(args: argparse.Namespace) -> None:
    from autograde.config import load_exam
    from autograde.ingest import ingest_pdf
    from autograde.recognize import ClaudeCodeReader, build_reader, read_batch, save_readings

    spec = load_exam(args.exam_spec)
    reader = build_reader(args.reader)
    work = Path(args.work_dir) if args.work_dir else Path(tempfile.mkdtemp(prefix="autograde-pages-"))
    work.mkdir(parents=True, exist_ok=True)
    sheets = ingest_pdf(args.pdf, work, pages_per_student=spec.pages_per_student)
    print(f"{len(sheets)} sheets from {args.pdf}; page images in {work}; reader {reader.name}", file=sys.stderr)

    readings = read_batch(reader, sheets, spec, max_workers=args.workers)
    for s, r in zip(sheets, readings):
        failed = [w for w in r.warnings if w.startswith("read failed")]
        print(f"  sheet {s.sheet_index}: {'FAILED: ' + failed[0] if failed else 'ok'}", file=sys.stderr)
    if isinstance(reader, ClaudeCodeReader):
        print(f"total cost reported by claude CLI: ${reader.total_cost_usd:.4f}", file=sys.stderr)
    save_readings(args.out, [(s.sheet_index, r) for s, r in zip(sheets, readings)],
                  reader=reader.name, source=Path(args.pdf).name)
    print(f"wrote {args.out}", file=sys.stderr)
    if args.truth:
        compare(args.out, args.truth)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("compare", help="compare a readings JSON with ground truth")
    c.add_argument("readings")
    c.add_argument("--truth", default=DEFAULT_TRUTH)

    r = sub.add_parser("read", help="read a PDF with a reader (default: Claude Code CLI) and write a readings JSON")
    r.add_argument("--pdf", required=True)
    r.add_argument("--exam-spec", required=True, help="exam YAML (the answer key in it is never sent to the model)")
    r.add_argument("--out", default="readings.json")
    r.add_argument("--reader", default="claude-code", help="claude-code[:model] | api[:model] | import:path")
    r.add_argument("--workers", type=int, default=None, help="concurrent claude-code runs (default 4)")
    r.add_argument("--work-dir", help="where ingest writes page images (default: a temp dir)")
    r.add_argument("--truth", help="ground truth JSON to compare against after reading")

    args = p.parse_args(argv)
    if args.cmd == "compare":
        compare(args.readings, args.truth)
    else:
        read_pdf(args)


if __name__ == "__main__":
    main()
