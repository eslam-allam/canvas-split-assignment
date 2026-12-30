# Canvas Split Assignment

Split rubric-graded Canvas assignments into **one “No Submission” assignment per CLO**
and post each student's rubric points per CLO.

For every assignment you select, the tool:

1. reads the assignment's rubric and extracts a CLO from each criterion using a
   regular expression you provide — or, for a **New Quiz without a rubric**, asks
   you for the quiz's CLOs and maps each question to the CLO(s) it contributes to;
2. creates one **No Submission** assignment per unique CLO, named
   `<assignment name> - [<CLO>]` — points possible equal the CLO's rubric (or
   mapped question) points, counted toward the final grade;
3. walks the graded submissions, splits each student's rubric (or quiz-item)
   points per CLO, and posts the totals as that student's grade in the matching
   CLO assignment.

### Quizzes without a rubric (New Quizzes and Classic Quizzes)

When a selected assignment has no rubric, the tool checks whether it is a
Canvas **Classic Quiz** (`quiz_id` on the assignment) or a **New Quiz**
(`/api/quiz/v1`). For either type it:

1. lists the quiz's questions (title, text snippet, points);
2. prompts for the quiz's CLO labels (comma-separated);
3. asks, for each question, which CLO(s) it contributes to. Selecting none
   excludes the question from CLO totals; selecting several lets you **split
   evenly**, give **full points to each CLO**, or enter **custom percentages**
   that add up to 100%.

When several selected assignments are quizzes with identical questions and
question points, the tool offers to group them so the CLO labels and
question-to-CLO mapping are asked only once for the group.

Each CLO's assignment points possible is the sum of the question points
attributed to it. Student scores come from:

* **New Quizzes** — item results for Canvas's score-to-keep attempt, using
  partial credit per item. If an instance does not serve the New Quizzes
  submission-results API (it returns 404), the tool automatically falls back to
  generating the quiz's Student Analysis report once and parsing its
  per-question earned points. That fallback report does not expose fudge points,
  so submissions with fudge adjustments are skipped and warned about;
* **Classic Quizzes** — the quiz's Student Analysis report (generated through
  the Quiz Reports API and parsed for per-question earned points), matched with
  each student's kept quiz submission.

The same grade-integrity rules apply:

* unanswered / ungraded items skip that student with a warning;
* item totals must reconcile with the recorded Canvas score;
* automatic late penalties (`points_deducted`) are spread evenly across the
  CLOs;
* **fudge points** are spread evenly across the CLOs too (positive or negative);
  if the recorded score still cannot be reconciled, the student is skipped and
  warned about.

The New Quizzes API uses a separate token scope
(`/api/quiz/v1/...`); if the token lacks it, the tool reports a 403 warning.
When falling back to the Student Analysis report, the tool sends a
report-generation POST to `/api/quiz/v1/.../reports` (this does not change any
quiz, submission, or grade data), polls its progress, and downloads the CSV.
Classic Quizzes use the standard `/api/v1/courses/:id/quizzes/...` endpoints.

### How grades are posted

Grades are sent with the **bulk grading endpoint**
(`POST /api/v1/courses/:id/assignments/:id/submissions/update_grades`) — **one
request per assignment** instead of one request per student. Canvas applies them
in a background job and the tool waits for it to finish, then **reads the grades
back** so the summary reflects what Canvas actually stored. Students Canvas
cannot grade (e.g. inactive enrollments, which the per-student endpoint rejects
with `403 user not authorized to perform that action`) are reported by name.
If a Canvas server lacks the bulk endpoint, the tool falls back to per-student
requests automatically.

> **Note on publishing:** Canvas rejects grades on unpublished assignments
> (403 "This assignment is still unpublished" — `Submission#can_grade_symbolic_status`),
> so each CLO assignment is **published automatically right before** its grades are
> posted. To keep the new columns and grades hidden from students longer, set the
> course's grade posting policy to *Manual* before running.

### Grade-integrity rules

* A submission is only split when its recorded grade equals the total of its
  rubric assessment / quiz items, adjusted by any late penalty and fudge points
  (within `0.01` points).
* If the grade is lower than the rubric total by **exactly** the automatic
  late/missing penalty (`points_deducted`), the submission is kept and the
  penalty is **spread evenly across the CLOs** (rounding remainder goes to the
  largest CLO so the totals always add up to the recorded grade).
* Anything else — extra credit, manual override, a rubric not used for grading —
  is **warned about and skipped**, so the CLO columns always reconcile with the
  gradebook.
* Ungraded, excused, and rubric-less submissions are counted and reported, never posted.
* Rubric criteria the pattern cannot match are excluded and reported.

Re-running is safe: an assignment named `<assignment name> - [<CLO>]` that already
exists in the course is **reused** instead of duplicated.

## Install

As a global command with [uv](https://docs.astral.sh/uv/):

```bash
uv tool install .
```

That gives you `canvas-split-assignment` (alias: `canvas-clo-split`).

Or run it straight from the project without installing:

```bash
uv run canvas-clo-split            # or: uv run canvas-split-assignment
uv run python -m canvas_split_assignment
```

## Usage

```bash
canvas-clo-split
```

You will be prompted for:

1. **Canvas base URL** — e.g. `https://canvas.school.edu` (a missing scheme or a
   trailing `/api/v1` is fixed for you; `CANVAS_BASE_URL` is offered as default).
2. **Access token** — a Canvas API token with grading rights
   (`CANVAS_ACCESS_TOKEN` is offered if set).
3. **Courses** — multi-select (space to toggle, enter to confirm). Archived /
   concluded courses are hidden by default (Canvas returns them for teacher-type
   accounts; `--all-courses` includes them, marked `[archived]`). Unpublished
   courses are shown and marked `[unpublished]`.
4. **Assignments** — multi-select per course; assignments with a rubric are marked.

For each selected **rubric assignment**, the tool lazily asks for a CLO regex
that captures just the CLO in a criterion's description, e.g. `(CLO\s*\d+)` or
`CLO[:\s-]*(\S+)`. Group 1 is used as the CLO (the whole match if the pattern
has no group). The criterion's `description` is tried first, then
`long_description`.

The pattern prompt always offers **Pick from this rubric (interactive)** in two
steps:

1. **Choose the outer section** — cycle presets (detected `[CLO: B1]`/code
   section, whole criterion, clauses, tokens) with **←/→**, and move between
   criteria with **↑/↓**. Adjust the highlighted section with **`[`** / **`]`**
   (grow left/right) and **`{`** / **`}`** (shrink left/right). The selected
   section becomes literal context in the generated regex.
2. **Choose what to capture** — **←/→** cycles all tokens inside the section
   (code-like tokens first). The inner token becomes the capture group.

The tool generates the regex automatically and shows a live preview of what it
captures across all criteria before you accept (Enter accepts, Backspace goes
back, Esc cancels). Previously used patterns are also offered as a choice
list, along with an option to enter a new pattern manually. Quiz assignments
never prompt for a regex.

Then review the plan and confirm. A full summary (created/reused assignments,
students graded, points posted, warnings, errors) is printed at the end.

### Options

| Flag | Effect |
| --- | --- |
| `--url URL` | Canvas base URL (skips the prompt) |
| `--token TOKEN` | Canvas API access token (skips the prompt) |
| `--pattern REGEX` | CLO capture pattern for all rubric assignments (skips the pattern prompts) |
| `--dry-run` | build the plan and project results without creating assignments or posting grades |
| `--all-courses` | also list archived/concluded courses (hidden by default) |
| `--yes` | skip the final confirmation prompt |

Tip: run `canvas-clo-split --dry-run` first to see exactly what would be created
and the projected per-student CLO totals — nothing is written to Canvas.

Exit codes: `0` success, `1` aborted/connection failure, `2` finished with errors.

> **About 403 errors:** Canvas rate limiting answers `429` (the tool retries
> those automatically). A `403 user not authorized to perform that action` on a
> grade means Canvas refuses to grade that *student* — typically an inactive or
> rejected enrollment (e.g. a student who dropped the course). Those students
> are skipped and reported; nothing else is affected.

## Development

```bash
uv sync --group dev     # install deps + pytest
uv run pytest           # run the test suite (unit + API-mocked end-to-end)
```

Layout:

```
src/canvas_split_assignment/
  api.py       Canvas REST client (pagination, retries, New Quizzes API)
  models.py    shared dataclasses
  scoring.py   pure CLO/quiz mapping and per-submission scoring logic
  ui.py        rich rendering + questionary prompts
  cli.py       prompts, planning, execution, entry point
tests/
  test_core.py       unit tests for the scoring rules
  test_pipeline.py   end-to-end tests against a fake Canvas API
```
