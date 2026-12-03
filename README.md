# autograde

Grades scanned, handwritten quiz/exam answer sheets against an answer key, then
lets you review and correct every grade in a web dashboard.

```
PDF (one quiz, many students)
  -> ingest     render pages, turn upside-down scans upright, group pages per student
  -> recognize  read ID, name and answers with Claude via the claude CLI (never shown the key)
  -> match      assign each sheet to a roster student (ID digits + Korean/English name)
  -> grade      normalize and compare with accepted answers; flag doubtful cases
  -> dashboard  review queue, student list, answer key editor, change history, CSV export
```

## Setup

```sh
uv sync
# recognition runs through the `claude` CLI on your Claude subscription (no API key)
```

## Inputs

A course folder with:

- `answer-key.md`: `## <date>` sessions, `### <paper>` sections, `**Q1.**` questions,
  `**Answer:** **②** — accept: \`2\`, \`②\``. Questions are numbered 1..n per
  session in file order, matching how students number their answers.
- `student-list.md`: `<student id><TAB><name>` per line; IDs may be masked (`202####180`).

Course folders hold student data and are git-ignored (`2026-*/`).

Alternatively: `--exam exam.yaml --roster roster.csv` (see `autograde/config.py`).

## Use

```sh
uv run autograde sessions --course 2026-software-security
uv run autograde run --course 2026-software-security --session 2026-11-17 --pdf scans/1117.pdf
uv run autograde serve            # http://127.0.0.1:8000
```

Readers are pluggable (`--reader`, repeatable). With two readers, any
disagreement is sent to review:

- `claude-code:opus` (default): headless `claude -p` with structured output on your subscription; `claude-code:sonnet` is cheaper
- `import:readings.json`: readings produced elsewhere (e.g. hand-labeled)

A re-run of an exam that is already in the DB is refused unless `--replace`
(which discards manual corrections).

## What gets flagged for review

Reader disagreement, low confidence, near-miss spelling (`priviledge`),
hedged answers (`asynchronously (independently?)`), several circled choices,
unparseable numbers, and uncertain student matches. Every manual change is
recorded in the change history.
