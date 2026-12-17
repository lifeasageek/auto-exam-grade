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

One folder per class and semester under `input-data/` (git-ignored: it holds student data):

```
input-data/<course>/            e.g. input-data/2026-software-security/
  answer-key.md                 may be updated at any time
  student-list.md               may be updated at any time
  pdf/                          scans; each PDF holds ONE session's sheets, any name (SCAN0000.PDF)
  pdf/.replaced/                older scans moved aside when a session's PDF is replaced
```

- `answer-key.md`: `## <date>` sessions, `### <paper>` sections, `**Q1.**` questions,
  `**Answer:** **②** — accept: \`2\`, \`②\``. Questions are numbered 1..n per
  session in file order, matching how students number their answers.
  For a printed answer sheet, give each blank its printed label (`**Q7.1.a.A.**`,
  `**Q16.A0.**`): then the labels are the question ids. `(2 pts)` at the start of a
  question sets its points (default 1). After `## <session>`, the lines
  `Title: Final exam` and `Pages per student: 2` set the exam title and the pages of
  one student's sheet. A course with a single session (e.g. `## final`) takes every PDF.
  A sheet of several pages is read page by page, and the pages are grouped by the
  student named on each, so scanned pages may come in any order. `(exact)` after an
  accept list turns off typo and case tolerance for that question.
- `student-list.md`: `<student id><TAB><name>` per line; IDs may be masked (`202####180`).

Each session becomes one exam, `<course>-<session>`. A PDF is matched to its session by,
in order: a manual assignment (`autograde assign`), a date in the file name
(`2026-11-17`, `2026_11_17`, `20261117`, `261117`; `11-17` / `1117` only when unambiguous),
or detection: the first two sheets are read (without the answer key) and every session is
scored by how many of its questions they answer correctly. Detection maps a PDF only when
one session is clearly ahead; otherwise the PDF stays unassigned with a suggestion.
Several PDFs for one session are combined (by file name) into one exam.

Alternatively: `--exam exam.yaml --roster roster.csv` (see `autograde/config.py`).

## Use

```sh
uv run autograde courses                  # every course and session: PDFs, graded?, what changed
uv run autograde sync                     # read new PDFs, apply answer-key/roster/PDF changes
uv run autograde sync --course 2026-software-security --session 2026-11-17
uv run autograde assign --course 2026-software-security SCAN0001.PDF 2026-11-19
uv run autograde serve                    # http://127.0.0.1:8000
```

`sync` (per session; `--no-detect` skips reading unassigned PDFs):

- new PDF for a session without an exam: read and grade it;
- changed PDF (a replaced or added file) for an existing exam: re-read it, keeping manual
  corrections where the reading is unchanged (others go back to review);
- `answer-key.md` changed: per question, a question changed in the file takes the file
  version and an unchanged one keeps the dashboard's key edits; then every answer is
  regraded keeping manual points. If the questions themselves were added or removed, the
  sheets are re-read;
- `student-list.md` changed: the roster of every exam is updated and sheets not assigned
  by hand are matched again (logged in the change history).

While the dashboard is running, prefer `scripts/assign-sync.sh` to `assign` + `sync`: it
sets the dates and grades them as one dashboard job (with its progress bar), waits for a
job already running, and queues behind another run of itself instead of racing it:

```sh
scripts/assign-sync.sh 2026-software-security SCAN0005.PDF=2026-10-20 SCAN0002.PDF=2026-12-03
```

Every sync action is logged in the change history. Exams made before sync are adopted:
their current key is kept, and an identical PDF is recorded without re-reading.

The older single-PDF commands still work (`--course` takes a folder or a course name
under `--root input-data`):

```sh
uv run autograde sessions --course 2026-software-security
uv run autograde run --course 2026-software-security --session 2026-11-17 --pdf scans/1117.pdf
```

Readers are pluggable (`--reader`, repeatable). With two readers, any
disagreement is sent to review:

- `claude-code:opus` (default): headless `claude -p` with structured output on your subscription; `claude-code:sonnet` is cheaper
- `import:readings.json`: readings produced elsewhere (e.g. hand-labeled)

`run` refuses an exam that is already in the DB unless `--replace`
(which discards manual corrections); `sync` re-reads instead and keeps them.

## What gets flagged for review

Reader disagreement, low confidence, near-miss spelling (`priviledge`),
hedged answers (`asynchronously (independently?)`), several circled choices,
unparseable numbers, and uncertain student matches. Every manual change is
recorded in the change history.
