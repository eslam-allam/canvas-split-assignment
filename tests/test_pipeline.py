"""End-to-end tests: run() against a fake Canvas API served over MockTransport."""

import argparse
import contextlib
import io
import re
from urllib.parse import parse_qs

import httpx
import pytest
from rich.console import Console

from canvas_split_assignment.api import CanvasClient
from canvas_split_assignment.cli import run
from canvas_split_assignment.errors import CanvasError
from canvas_split_assignment.models import RunReport
from canvas_split_assignment.ui import Ui


class FakeUi(Ui):
    """Scripted UI: canned answers, silent output."""

    def __init__(
        self,
        *,
        checkbox_answers=None,
        text_answers=None,
        choice_answers=None,
        confirm_answers=None,
    ):
        super().__init__(console=Console(file=io.StringIO(), width=120))
        self.checkbox_answers = [list(answer) for answer in (checkbox_answers or [])]
        self.text_answers = list(text_answers or [])
        self.choice_answers = list(choice_answers or [])
        self.confirm_answers = list(confirm_answers or [])
        self.seen_choices: list[list] = []
        self.seen_choice_items: list[list[tuple[str, object]]] = []
        self.seen_text_prompts: list[str] = []
        self.seen_choice_prompts: list[str] = []

    def text(self, message, **kwargs):
        if not self.text_answers:
            raise AssertionError(f"unexpected text prompt: {message}")
        self.seen_text_prompts.append(message)
        return self.text_answers.pop(0)

    def secret(self, message):
        raise AssertionError(f"unexpected secret prompt: {message}")

    def confirm(self, message, **kwargs):
        if not self.confirm_answers:
            raise AssertionError(f"unexpected confirm prompt: {message}")
        return self.confirm_answers.pop(0)

    def choice(self, message, choices, *, default=None):
        if not self.choice_answers:
            raise AssertionError(f"unexpected choice prompt: {message}")
        self.seen_choice_prompts.append(message)
        answer = self.choice_answers.pop(0)
        values = [value for _title, value in choices]
        assert answer in values, f"queued {answer!r} is not in {values}"
        return answer

    def checkbox(self, message, choices, *, allow_empty=False):
        self.seen_choices.append([value for _title, value in choices])
        self.seen_choice_items.append(list(choices))
        answer = self.checkbox_answers.pop(0)
        values = {value for _title, value in choices}
        assert set(answer) <= values, f"queued {answer} are not all in {sorted(values)}"
        return list(answer)

    @contextlib.contextmanager
    def status(self, message):
        yield

    @contextlib.contextmanager
    def progress(self, total, description):
        yield lambda: None


class FakeCanvas:
    """In-memory Canvas API.

    Faithful to the behaviors this tool depends on:
      * grades cannot be posted to unpublished assignments (403);
      * the single-student PUT refuses some students ("user not authorized")
        while the bulk endpoint can still grade them (inactive enrollments);
      * the bulk endpoint (update_grades) silently skips students it cannot see
        and fails the Progress with a message;
      * GET .../submissions reflects what was actually stored (for verification).
    """

    def __init__(self, *, course_pages, assignments, details, submissions):
        self.course_pages = course_pages
        self.assignments = assignments
        self.details = details
        self.submissions = submissions
        self.created: list[dict] = []
        self.graded: list[tuple[int, int, str]] = []
        self.published: list[tuple[int, bool]] = []  # (assignment_id, published)
        self.events: list[tuple] = []  # ("publish", id) / ("grade", aid, uid)
        self.bulk_requests: list[tuple[int, dict[int, str]]] = []
        self.single_put_calls: int = 0
        self.bulk_available: bool = True
        self.inactive_users: set[int] = set()  # single PUT 403s, bulk still grades
        self.bulk_missing_users: set[int] = set()  # bulk skips them entirely
        self.new_quizzes: dict[int, dict] = {}  # aid -> quiz
        self.quiz_items: dict[int, list[dict]] = {}  # aid -> items
        self.quiz_submissions: dict[int, dict] = {}  # canvas submission id -> NQ submission
        self.quiz_item_results: dict[int, list[dict]] = {}  # canvas submission id -> results
        self.quiz_requests: list[tuple[int, int]] = []
        self.classic_questions: dict[int, list[dict]] = {}  # quiz_id -> questions
        self.classic_submissions: dict[int, list[dict]] = {}  # quiz_id -> quiz_submissions
        self.classic_report_csv: str = ""
        self.classic_report_requests: int = 0
        self.nq_submissions_unavailable: bool = False
        self.nq_report_csv: str = ""
        self.nq_report_requests: int = 0
        self.posted: dict[int, dict[int, float]] = {}  # aid -> {uid: score}
        self.progress: dict[int, dict] = {}
        self._progress_counter = 0
        self.publish_state: dict[int, bool] = {
            int(a["id"]): bool(a.get("published", True))
            for items in assignments.values()
            for a in items
        }
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method.upper()

        if path == "/api/v1/users/self":
            return httpx.Response(200, json={"id": 1, "name": "Teacher T"})

        if path == "/api/v1/courses":
            page = int(request.url.params.get("page", "1"))
            headers = {}
            if page < len(self.course_pages):
                headers["Link"] = f'<https://canvas.test/api/v1/courses?page={page + 1}>; rel="next"'
            return httpx.Response(200, json=self.course_pages[page - 1], headers=headers)

        match = re.fullmatch(r"/api/v1/progress/(\d+)", path)
        if match and method == "GET":
            pid = int(match.group(1))
            return httpx.Response(200, json=self.progress.get(pid, {"id": pid, "workflow_state": "completed"}))

        match = re.fullmatch(r"/api/v1/courses/(\d+)/assignments", path)
        if match and method == "GET":
            return httpx.Response(200, json=self.assignments.get(int(match.group(1)), []))
        if match and method == "POST":
            form = parse_qs(request.content.decode())
            self.created.append(form)
            new_id = 500 + len(self.created)
            self.publish_state[new_id] = form.get("assignment[published]", ["false"])[0] == "true"
            self.events.append(("create", form["assignment[name]"][0]))
            return httpx.Response(200, json={"id": new_id})

        match = re.fullmatch(r"/api/v1/courses/(\d+)/assignments/(\d+)/submissions/update_grades", path)
        if match and method == "POST":
            aid = int(match.group(2))
            if not self.bulk_available:
                return httpx.Response(404, json={"errors": [{"message": "Not found"}]})
            if not self.publish_state.get(aid, True):
                return httpx.Response(
                    403, json={"errors": [{"message": "user not authorized to perform that action"}]}
                )
            form = parse_qs(request.content.decode())
            grades: dict[int, str] = {}
            for key, values in form.items():
                m = re.fullmatch(r"grade_data\[(\d+)\]\[posted_grade\]", key)
                if m:
                    grades[int(m.group(1))] = values[0]
            self.bulk_requests.append((aid, grades))
            missing = []
            for uid, grade in grades.items():
                if uid in self.bulk_missing_users:
                    missing.append(uid)  # silently skipped, like a hidden student
                    continue
                self._apply_grade(aid, uid, grade)
            self._progress_counter += 1
            pid = 100 + self._progress_counter
            if missing:
                self.progress[pid] = {
                    "id": pid,
                    "workflow_state": "failed",
                    "message": "Couldn't find User(s) with API ids "
                    + ", ".join(f"'{u}'" for u in missing),
                }
            else:
                self.progress[pid] = {"id": pid, "workflow_state": "completed", "completion": 100}
            return httpx.Response(200, json={"id": pid, "workflow_state": "queued"})

        match = re.fullmatch(r"/api/v1/courses/(\d+)/assignments/(\d+)", path)
        if match and method == "GET":
            detail = self.details.get(int(match.group(2)))
            if detail is None:
                return httpx.Response(404, json={"errors": [{"message": "not found"}]})
            return httpx.Response(200, json=detail)
        if match and method == "PUT":
            form = parse_qs(request.content.decode())
            aid = int(match.group(2))
            state = form.get("assignment[published]", ["true"])[0] == "true"
            self.publish_state[aid] = state
            self.published.append((aid, state))
            self.events.append(("publish", aid))
            return httpx.Response(200, json={"id": aid, "published": state})

        if path == "/files/quiz_report.csv" and method == "GET":
            return httpx.Response(
                200, text=self.classic_report_csv, headers={"content-type": "text/csv"}
            )
        if path == "/files/nq_report.csv" and method == "GET":
            return httpx.Response(
                200, text=self.nq_report_csv, headers={"content-type": "text/csv"}
            )

        match = re.fullmatch(r"/api/quiz/v1/courses/(\d+)/quizzes/(\d+)/reports", path)
        if match and method == "POST":
            self.nq_report_requests += 1
            self.progress[555] = {
                "id": 555,
                "workflow_state": "completed",
                "completion": 100,
                "results": {"url": "https://canvas.test/files/nq_report.csv"},
            }
            return httpx.Response(
                201,
                json={
                    "progress": {
                        "id": "555",
                        "workflow_state": "queued",
                        "url": "https://canvas.test/api/v1/progress/555",
                    }
                },
            )

        match = re.fullmatch(r"/api/v1/courses/(\d+)/quizzes/(\d+)/reports", path)
        if match and method == "POST":
            self.classic_report_requests += 1
            return httpx.Response(
                200,
                json={
                    "id": 1,
                    "file": {"url": "https://canvas.test/files/quiz_report.csv"},
                },
            )

        match = re.fullmatch(r"/api/v1/courses/(\d+)/quizzes/(\d+)/questions", path)
        if match and method == "GET":
            qid = int(match.group(2))
            if qid not in self.classic_questions:
                return httpx.Response(404, json={"errors": [{"message": "not found"}]})
            return httpx.Response(200, json=self.classic_questions[qid])

        match = re.fullmatch(r"/api/v1/courses/(\d+)/quizzes/(\d+)/submissions", path)
        if match and method == "GET":
            qid = int(match.group(2))
            return httpx.Response(
                200, json={"quiz_submissions": self.classic_submissions.get(qid, [])}
            )

        match = re.fullmatch(r"/api/quiz/v1/courses/(\d+)/quizzes/(\d+)", path)
        if match and method == "GET":
            aid = int(match.group(2))
            quiz = self.new_quizzes.get(aid)
            if quiz is None:
                return httpx.Response(404, json={"errors": [{"message": "not found"}]})
            return httpx.Response(200, json=quiz)

        match = re.fullmatch(r"/api/quiz/v1/courses/(\d+)/quizzes/(\d+)/items", path)
        if match and method == "GET":
            aid = int(match.group(2))
            if aid not in self.quiz_items:
                return httpx.Response(404, json={"errors": [{"message": "not found"}]})
            return httpx.Response(200, json=self.quiz_items[aid])

        match = re.fullmatch(
            r"/api/quiz/v1/courses/(\d+)/quizzes/(\d+)/submissions/(\d+)/item_results", path
        )
        if match and method == "GET":
            if self.nq_submissions_unavailable:
                return httpx.Response(
                    404, json={"errors": [{"message": "An error occurred.", "error_code": "not_found"}]}
                )
            sid = int(match.group(3))
            self.quiz_requests.append((int(match.group(2)), sid))
            if sid not in self.quiz_item_results:
                return httpx.Response(404, json={"errors": [{"message": "not found"}]})
            return httpx.Response(200, json=self.quiz_item_results[sid])

        match = re.fullmatch(
            r"/api/quiz/v1/courses/(\d+)/quizzes/(\d+)/submissions/(\d+)", path
        )
        if match and method == "GET":
            if self.nq_submissions_unavailable:
                return httpx.Response(
                    404, json={"errors": [{"message": "An error occurred.", "error_code": "not_found"}]}
                )
            sid = int(match.group(3))
            if sid not in self.quiz_submissions:
                return httpx.Response(404, json={"errors": [{"message": "not found"}]})
            return httpx.Response(200, json=self.quiz_submissions[sid])

        match = re.fullmatch(r"/api/v1/courses/(\d+)/assignments/(\d+)/submissions", path)
        if match and method == "GET":
            aid = int(match.group(2))
            if aid in self.submissions:
                return httpx.Response(200, json=self.submissions[aid])
            # verification reads for the CLO assignments: what we actually stored
            rows = [
                {"user_id": uid, "score": score}
                for uid, score in sorted(self.posted.get(aid, {}).items())
            ]
            return httpx.Response(200, json=rows)

        match = re.fullmatch(r"/api/v1/courses/(\d+)/assignments/(\d+)/submissions/(\d+)", path)
        if match and method == "PUT":
            aid = int(match.group(2))
            uid = int(match.group(3))
            self.single_put_calls += 1
            if not self.publish_state.get(aid, True):
                # Canvas's real behavior: grades on unpublished assignments are 403
                return httpx.Response(
                    403,
                    json={
                        "errors": [{"message": "This assignment is still unpublished"}],
                        "error_message": "This assignment is still unpublished",
                    },
                )
            if uid in self.inactive_users:
                return httpx.Response(
                    403,
                    json={
                        "errors": [{"message": "user not authorized to perform that action"}],
                        "error_message": "user not authorized to perform that action",
                    },
                )
            form = parse_qs(request.content.decode())
            grade = form["submission[posted_grade]"][0]
            self._apply_grade(aid, uid, grade)
            return httpx.Response(200, json={"id": 1, "posted_at": "2026-01-01"})

        return httpx.Response(404, json={"errors": [{"message": f"unhandled {method} {path}"}]})

    def _apply_grade(self, aid: int, uid: int, grade: str) -> None:
        self.graded.append((aid, uid, grade))
        self.events.append(("grade", aid, uid))
        self.posted.setdefault(aid, {})[uid] = float(grade)


def make_args(**overrides):
    defaults = dict(
        url="https://canvas.test",
        token="token",
        pattern=r"(CLO\s*\d+)",
        dry_run=False,
        all_courses=False,
        yes=True,
    )
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


RUBRIC = [
    {"id": "c1", "points": 10, "description": "CLO1: fundamentals"},
    {"id": "c2", "points": 10, "description": "CLO2: analysis"},
]

DETAIL = {
    "id": 10,
    "name": "Homework 1",
    "points_possible": 20.0,
    "use_rubric_for_grading": True,
    "rubric": RUBRIC,
}

SUBMISSIONS = [
    {
        "user_id": 7,
        "workflow_state": "graded",
        "score": 20.0,
        "user": {"name": "Jane"},
        "rubric_assessment": {"c1": {"points": 10.0}, "c2": {"points": 10.0}},
    },
    {
        "user_id": 8,
        "workflow_state": "graded",
        "score": 15.0,
        "points_deducted": 5.0,
        "late_policy_status": "late",
        "user": {"name": "Sam"},
        "rubric_assessment": {"c1": {"points": 10.0}, "c2": {"points": 10.0}},
    },
    {
        "user_id": 9,
        "workflow_state": "submitted",
        "score": None,
        "user": {"name": "Pat"},
        "rubric_assessment": {},
    },
    {
        "user_id": 10,
        "workflow_state": "graded",
        "score": 17.0,
        "user": {"name": "Ann"},
        "rubric_assessment": {"c1": {"points": 8.0}, "c2": {"points": 10.0}},
    },
]


def make_canvas(extra_assignments=None, course_pages=None):
    assignments = [
        {"id": 10, "name": "Homework 1", "points_possible": 20.0, "rubric": RUBRIC},
    ] + list(extra_assignments or [])
    return FakeCanvas(
        course_pages=course_pages
        or [
            [{"id": 1, "name": "Thermo", "course_code": "ENGR101", "workflow_state": "available",
              "term": {"name": "Fall 2026"}}],
            [{"id": 2, "name": "Fluids", "course_code": "ENGR102", "workflow_state": "available"}],
        ],
        assignments={1: assignments, 2: []},
        details={10: DETAIL},
        submissions={10: SUBMISSIONS},
    )


def patch_transport(monkeypatch, fake):
    """Route every CanvasClient through the fake transport."""
    real_init = CanvasClient.__init__

    def patched(self, base_url, token, **kwargs):
        kwargs["transport"] = fake.transport
        real_init(self, base_url, token, **kwargs)

    monkeypatch.setattr(CanvasClient, "__init__", patched)


# --------------------------------------------------------------------------- #
# tests
# --------------------------------------------------------------------------- #


def test_full_run_creates_assignments_and_posts_grades(monkeypatch):
    fake = make_canvas()
    patch_transport(monkeypatch, fake)
    ui = FakeUi(checkbox_answers=[[1], [10]])  # course 1, assignment 10
    report = RunReport()

    code = run(ui, make_args(), report)

    assert code == 0
    # both course pages were served -> both courses were offered
    assert ui.seen_choices[0] == [1, 2]

    # two CLO assignments created as No Submission, unpublished, counted in final grade
    assert len(fake.created) == 2
    by_name = {form["assignment[name]"][0]: form for form in fake.created}
    assert set(by_name) == {"Homework 1 - [CLO1]", "Homework 1 - [CLO2]"}
    for form in by_name.values():
        assert form["assignment[submission_types][]"] == ["none"]
        assert form["assignment[grading_type]"] == ["points"]
        assert form["assignment[published]"] == ["false"]
        assert form["assignment[omit_from_final_grade]"] == ["false"]
        assert form["assignment[points_possible]"] == ["10"]

    # per-student grades: Jane full marks, Sam minus half the penalty per CLO,
    # nothing for Pat (ungraded) or Ann (grade/rubric mismatch)
    clo1_id, clo2_id = 501, 502
    assert sorted(fake.graded) == [
        (clo1_id, 7, "10"),
        (clo1_id, 8, "7.5"),
        (clo2_id, 7, "10"),
        (clo2_id, 8, "7.5"),
    ]

    # both drafts were published before any grade was posted (Canvas requirement)
    assert sorted(fake.published) == [(501, True), (502, True)]
    for aid in (501, 502):
        publish_at = fake.events.index(("publish", aid))
        grade_at = fake.events.index(("grade", aid, 7))
        assert publish_at < grade_at

    stats = report.plans[0].stats
    assert stats.graded_submissions == 3
    assert stats.skipped_ungraded == 1
    assert stats.skipped_score_mismatch == 1
    assert stats.late_penalties == 1
    assert stats.late_penalty_points == 5.0
    assert stats.grades_posted == 4
    assert stats.grades_failed == 0
    # Ann's mismatch is called out by name
    assert any("Ann" in w and "17" in w and "18" in w for w in report.plans[0].warnings)
    # the auto-publish is called out
    assert any("published 'Homework 1 - [CLO1]'" in w for w in report.plans[0].warnings)


def test_reuses_existing_assignment_with_the_same_name(monkeypatch):
    fake = make_canvas(
        extra_assignments=[
            {"id": 99, "name": "Homework 1 - [CLO1]", "points_possible": 10.0, "published": True}
        ]
    )
    patch_transport(monkeypatch, fake)
    ui = FakeUi(checkbox_answers=[[1], [10]])

    code = run(ui, make_args(), RunReport())

    assert code == 0
    # only CLO2 is created (id 501); CLO1 grades go to the pre-existing #99
    assert [form["assignment[name]"][0] for form in fake.created] == ["Homework 1 - [CLO2]"]
    assert sorted(fake.graded) == [
        (99, 7, "10"),
        (99, 8, "7.5"),
        (501, 7, "10"),
        (501, 8, "7.5"),
    ]
    # an already-published reused assignment is left alone
    assert all(aid != 99 for aid, _state in fake.published)


def test_unpublished_reused_assignment_is_published_before_grading(monkeypatch):
    fake = make_canvas(
        extra_assignments=[
            {"id": 99, "name": "Homework 1 - [CLO1]", "points_possible": 10.0, "published": False}
        ]
    )
    patch_transport(monkeypatch, fake)
    ui = FakeUi(checkbox_answers=[[1], [10]])
    report = RunReport()

    code = run(ui, make_args(), report)

    assert code == 0
    # Canvas would 403 otherwise: #99 must be published before its first grade
    assert (99, True) in fake.published
    publish_at = fake.events.index(("publish", 99))
    grade_at = fake.events.index(("grade", 99, 7))
    assert publish_at < grade_at
    assert (99, 7, "10") in fake.graded
    assert any("unpublished" in w and "published before grading" in w for w in report.plans[0].warnings)


def test_403_error_surfaces_canvas_message(monkeypatch):
    """Regression: never swallow Canvas's reason behind a generic hint."""
    fake = make_canvas()
    patch_transport(monkeypatch, fake)
    client = CanvasClient("https://canvas.test", "token")
    fake.publish_state[501] = False  # grading an unpublished assignment -> 403

    with pytest.raises(CanvasError) as excinfo:
        client.post_grade(1, 501, 7, 10.0)

    message = str(excinfo.value)
    assert "This assignment is still unpublished" in message  # Canvas's own words
    assert "unpublished" in message  # plus the likely-causes hint


# --------------------------------------------------------------------------- #
# bulk grading (one request per assignment)
# --------------------------------------------------------------------------- #


def test_grades_are_posted_in_one_request_per_assignment(monkeypatch):
    fake = make_canvas()
    patch_transport(monkeypatch, fake)
    ui = FakeUi(checkbox_answers=[[1], [10]])
    report = RunReport()

    code = run(ui, make_args(), report)

    assert code == 0
    # exactly one bulk request per CLO assignment, zero per-student PUTs
    assert sorted(aid for aid, _grades in fake.bulk_requests) == [501, 502]
    assert fake.single_put_calls == 0
    grades_501 = dict(fake.bulk_requests)[501]
    assert grades_501 == {7: "10", 8: "7.5"}
    assert report.plans[0].stats.grades_posted == 4


def test_bulk_grades_students_the_single_endpoint_refuses(monkeypatch):
    """The user-visible bug: per-student PUTs 403 on inactive enrollments; bulk can grade them."""
    fake = make_canvas()
    fake.inactive_users = {8}  # Sam: "user not authorized" on PUT, gradeable in bulk
    patch_transport(monkeypatch, fake)
    ui = FakeUi(checkbox_answers=[[1], [10]])
    report = RunReport()

    code = run(ui, make_args(), report)

    assert code == 0
    assert (501, 8, "7.5") in fake.graded
    assert (502, 8, "7.5") in fake.graded
    stats = report.plans[0].stats
    assert stats.grades_posted == 4
    assert stats.grades_failed == 0


def test_verification_reports_grades_that_silently_did_not_land(monkeypatch):
    fake = make_canvas()
    fake.bulk_missing_users = {8}  # bulk job skips Sam entirely
    patch_transport(monkeypatch, fake)
    ui = FakeUi(checkbox_answers=[[1], [10]])
    report = RunReport()

    code = run(ui, make_args(), report)

    assert code == 2
    stats = report.plans[0].stats
    assert stats.grades_posted == 2  # Jane's two grades verified
    assert stats.grades_failed == 2  # Sam's two reported missing
    errors = report.plans[0].errors
    assert any("Sam" in e and "not in Canvas" in e and "7.5" in e for e in errors)


def test_falls_back_to_per_student_posts_without_bulk_endpoint(monkeypatch):
    fake = make_canvas()
    fake.bulk_available = False  # older Canvas: update_grades is missing
    patch_transport(monkeypatch, fake)
    ui = FakeUi(checkbox_answers=[[1], [10]])
    report = RunReport()

    code = run(ui, make_args(), report)

    assert code == 0
    assert fake.single_put_calls == 4
    assert fake.bulk_requests == []
    assert any("falling back" in w for w in report.plans[0].warnings)
    assert report.plans[0].stats.grades_posted == 4


def test_dry_run_writes_nothing_but_projects_results(monkeypatch):
    fake = make_canvas()
    patch_transport(monkeypatch, fake)
    ui = FakeUi(checkbox_answers=[[1], [10]])
    report = RunReport()

    code = run(ui, make_args(dry_run=True), report)

    assert code == 0
    # nothing was written to Canvas
    assert fake.created == []
    assert fake.graded == []
    assert fake.published == []
    assert all(t.action == "would create" for t in report.plans[0].targets)
    # ...but the submissions were analysed so the summary can project the outcome
    stats = report.plans[0].stats
    assert stats.graded_submissions == 3
    assert stats.skipped_ungraded == 1
    assert stats.skipped_score_mismatch == 1
    assert stats.grades_posted == 4  # projected
    by_clo = {t.clo: t for t in report.plans[0].targets}
    assert by_clo["CLO1"].students_graded == 2
    assert by_clo["CLO1"].points_posted == 17.5
    assert by_clo["CLO2"].students_graded == 2
    assert by_clo["CLO2"].points_posted == 17.5


def test_assignment_without_rubric_is_skipped_with_warning(monkeypatch):
    fake = make_canvas()
    fake.details[10] = {"id": 10, "name": "Homework 1", "points_possible": 20.0}
    patch_transport(monkeypatch, fake)
    ui = FakeUi(checkbox_answers=[[1], [10]])
    report = RunReport()

    code = run(ui, make_args(), report)

    assert code == 2
    assert fake.created == []
    assert report.plans[0].skipped_reason == "no rubric"
    assert any("no rubric" in w for w in report.plans[0].warnings)


def test_rubric_patterns_are_asked_lazily_and_reused(monkeypatch):
    fake = make_canvas(
        extra_assignments=[
            {"id": 11, "name": "Homework 2", "points_possible": 20.0, "rubric": RUBRIC}
        ]
    )
    fake.details[11] = {
        "id": 11,
        "name": "Homework 2",
        "points_possible": 20.0,
        "use_rubric_for_grading": True,
        "rubric": RUBRIC,
    }
    fake.submissions[11] = SUBMISSIONS
    patch_transport(monkeypatch, fake)
    from canvas_split_assignment.cli import NEW_PATTERN_CHOICE

    ui = FakeUi(
        checkbox_answers=[[1], [10, 11]],
        text_answers=[r"(CLO\s*\d+)"],
        choice_answers=[NEW_PATTERN_CHOICE, r"(CLO\s*\d+)"],
    )
    report = RunReport()

    code = run(ui, make_args(pattern=None), report)

    assert code == 0
    assert len(report.plans) == 2
    assert all(p.pattern == r"(CLO\s*\d+)" for p in report.plans)
    assert ui.text_answers == []
    assert ui.choice_answers == []
    assert "Homework 1" in ui.seen_choice_prompts[0]
    assert "Homework 2" in ui.seen_choice_prompts[1]
    assert "Homework 1" in ui.seen_text_prompts[0]


def test_rubric_second_assignment_can_enter_a_new_pattern(monkeypatch):
    fake = make_canvas(
        extra_assignments=[
            {"id": 11, "name": "Homework 2", "points_possible": 20.0, "rubric": RUBRIC}
        ]
    )
    fake.details[11] = {
        "id": 11,
        "name": "Homework 2",
        "points_possible": 20.0,
        "use_rubric_for_grading": True,
        "rubric": RUBRIC,
    }
    fake.submissions[11] = SUBMISSIONS
    patch_transport(monkeypatch, fake)
    from canvas_split_assignment.cli import NEW_PATTERN_CHOICE

    ui = FakeUi(
        checkbox_answers=[[1], [10, 11]],
        text_answers=[r"(CLO\s*\d+)", r"CLO\s*(\d+)"],
        choice_answers=[NEW_PATTERN_CHOICE, NEW_PATTERN_CHOICE],
    )
    report = RunReport()

    code = run(ui, make_args(pattern=None), report)

    assert code == 0
    assert [p.pattern for p in report.plans] == [r"(CLO\s*\d+)", r"CLO\s*(\d+)"]
    assert "Homework 2" in ui.seen_choice_prompts[1]
    assert ui.text_answers == []
    assert ui.choice_answers == []


def test_rubric_can_use_interactive_picker(monkeypatch):
    fake = make_canvas()
    patch_transport(monkeypatch, fake)
    from canvas_split_assignment.cli import PICK_FROM_RUBRIC_CHOICE
    import canvas_split_assignment.cli as cli_module

    seen_rubrics = []

    def fake_picker(rubric):
        seen_rubrics.append(rubric)
        return r"(CLO\s*\d+)"

    monkeypatch.setattr(cli_module, "pick_pattern_interactive", fake_picker)
    ui = FakeUi(
        checkbox_answers=[[1], [10]],
        choice_answers=[PICK_FROM_RUBRIC_CHOICE],
    )
    report = RunReport()

    code = run(ui, make_args(pattern=None), report)

    assert code == 0
    assert report.plans[0].pattern == r"(CLO\s*\d+)"
    assert seen_rubrics == [RUBRIC]
    assert ui.text_answers == []


def test_criteria_without_clo_are_excluded_and_warned(monkeypatch):
    fake = make_canvas()
    fake.details[10] = {
        "id": 10,
        "name": "Homework 1",
        "points_possible": 25.0,
        "use_rubric_for_grading": True,
        "rubric": RUBRIC + [{"id": "c3", "points": 5, "description": "Teamwork"}],
    }
    fake.submissions[10] = [
        {
            "user_id": 7,
            "workflow_state": "graded",
            "score": 25.0,
            "user": {"name": "Jane"},
            "rubric_assessment": {
                "c1": {"points": 10.0},
                "c2": {"points": 10.0},
                "c3": {"points": 5.0},
            },
        }
    ]
    patch_transport(monkeypatch, fake)
    ui = FakeUi(checkbox_answers=[[1], [10]])
    report = RunReport()

    code = run(ui, make_args(), report)

    assert code == 0
    assert any("Teamwork" in w and "matches no CLO" in w for w in report.plans[0].warnings)
    # only the mapped criteria are posted
    assert sorted(fake.graded) == [(501, 7, "10"), (502, 7, "10")]


# --------------------------------------------------------------------------- #
# New Quizzes (rubric-less, question-mapped)
# --------------------------------------------------------------------------- #


def make_quiz_canvas():
    fake = make_canvas(
        extra_assignments=[{"id": 20, "name": "Quiz 1", "points_possible": 12.0}]
    )
    fake.details[20] = {"id": 20, "name": "Quiz 1", "points_possible": 12.0}
    fake.new_quizzes[20] = {"id": "90", "title": "Quiz 1"}
    fake.quiz_items[20] = [
        {
            "id": "q1",
            "position": 1,
            "points_possible": 4.0,
            "entry_type": "Item",
            "entry": {"title": "Question one", "item_body": "<p>What is 1 + 1?</p>"},
        },
        {
            "id": "q2",
            "position": 2,
            "points_possible": 4.0,
            "entry_type": "Item",
            "entry": {"title": "Question two", "item_body": "<p>What is 2 + 2?</p>"},
        },
        {
            "id": "q3",
            "position": 3,
            "points_possible": 4.0,
            "entry_type": "Item",
            "entry": {"title": "Question three", "item_body": "<p>What is 4 + 4?</p>"},
        },
        {
            "id": "p1",
            "position": 4,
            "points_possible": 0,
            "entry_type": "Stimulus",
            "entry": {"title": "Passage", "item_body": "<p>Read this.</p>"},
        },
    ]
    fake.submissions[20] = [
        {
            "id": 101,
            "user_id": 7,
            "workflow_state": "graded",
            "score": 12.0,
            "user": {"name": "Jane"},
        },
        {
            "id": 102,
            "user_id": 8,
            "workflow_state": "graded",
            "score": 10.0,
            "points_deducted": 2.0,
            "user": {"name": "Sam"},
        },
        {
            "id": 103,
            "user_id": 11,
            "workflow_state": "graded",
            "score": 14.0,
            "user": {"name": "Ann"},
        },
        {
            "id": 104,
            "user_id": 12,
            "workflow_state": "graded",
            "score": 8.0,
            "user": {"name": "Bob"},
        },
        {
            "id": 105,
            "user_id": 9,
            "workflow_state": "submitted",
            "score": None,
            "user": {"name": "Pat"},
        },
        {
            "id": 106,
            "user_id": 13,
            "workflow_state": "graded",
            "score": 11.0,
            "user": {"name": "Eve"},
        },
    ]

    def results(scores, *, fudge=0.0):
        return {
            "id": "1",
            "authoritative_result": {"fudge_points": fudge},
        }, [
            {"item_id": item_id, "position": pos, "score": score}
            for item_id, pos, score in zip(
                ("q1", "q2", "q3"), (1, 2, 3), scores, strict=True
            )
        ]

    for sid, scores, fudge in [
        (101, (4.0, 4.0, 4.0), 0.0),
        (102, (4.0, 4.0, 4.0), 0.0),
        (103, (4.0, 4.0, 4.0), 2.0),
        (104, (4.0, None, 4.0), 0.0),
        (106, (4.0, 4.0, 4.0), 0.0),
    ]:
        sub, item_results = results(scores, fudge=fudge)
        fake.quiz_submissions[sid] = sub
        fake.quiz_item_results[sid] = item_results
    return fake


def test_new_quiz_prompts_for_clos_and_maps_questions(monkeypatch):
    fake = make_quiz_canvas()
    patch_transport(monkeypatch, fake)
    ui = FakeUi(
        checkbox_answers=[
            [1],  # course
            [20],  # assignment
            ["CLO1"],  # Q1 -> CLO1
            ["CLO1", "CLO2"],  # Q2 -> split evenly
            ["CLO1", "CLO2"],  # Q3 -> custom 75/25
        ],
        text_answers=["CLO1, CLO2", "75", "25"],
        choice_answers=["even", "custom"],
    )
    report = RunReport()

    code = run(ui, make_args(pattern=None), report)

    assert code == 0
    # quiz-only selection never asks for a rubric regex
    assert ui.seen_text_prompts[0].startswith("CLO labels for")
    # question-mapping prompts happened, with the question text shown
    out = ui.console.file.getvalue()
    assert "Q1/3" in out and "What is 1 + 1?" in out
    assert "Q3/3" in out
    assert not any("Passage" in prompt for prompt in ui.seen_text_prompts)
    # the CLO question multi-select was offered for each gradable question
    assert ui.seen_choices[2] == ["CLO1", "CLO2"]

    # CLO1 = 4 (Q1) + 2 (half Q2) + 3 (75% Q3) = 9
    # CLO2 = 2 (half Q2) + 1 (25% Q3) = 3
    by_name = {form["assignment[name]"][0]: form for form in fake.created}
    assert set(by_name) == {"Quiz 1 - [CLO1]", "Quiz 1 - [CLO2]"}
    assert by_name["Quiz 1 - [CLO1]"]["assignment[points_possible]"] == ["9"]
    assert by_name["Quiz 1 - [CLO2]"]["assignment[points_possible]"] == ["3"]

    clo1_id, clo2_id = 501, 502
    assert sorted(fake.graded) == [
        (clo1_id, 7, "9"),
        (clo1_id, 8, "8"),  # late penalty 2 spread evenly: -1 per CLO
        (clo1_id, 11, "10"),  # fudge +2 spread evenly: +1 per CLO
        (clo2_id, 7, "3"),
        (clo2_id, 8, "2"),
        (clo2_id, 11, "4"),
    ]
    # no quiz calls for the ungraded student (Pat / submission 105)
    assert 105 not in {sid for _aid, sid in fake.quiz_requests}

    stats = report.plans[0].stats
    assert stats.graded_submissions == 5
    assert stats.skipped_pending == 1
    assert stats.skipped_score_mismatch == 1
    assert stats.skipped_ungraded == 1
    assert stats.late_penalties == 1
    assert stats.late_penalty_points == 2.0
    assert stats.fudge_adjustments == 1
    assert stats.fudge_points == 2.0
    assert stats.grades_posted == 6
    warnings = report.plans[0].warnings
    assert any("Bob" in w and "not graded yet" in w for w in warnings)
    assert any("Eve" in w and "does not match" in w for w in warnings)


def test_quiz_full_points_to_each_clo_reuses_existing_assignment(monkeypatch):
    fake = make_canvas(
        extra_assignments=[
            {"id": 20, "name": "Quiz 1", "points_possible": 4.0},
            {
                "id": 99,
                "name": "Quiz 1 - [CLO1]",
                "points_possible": 4.0,
                "published": True,
            },
        ]
    )
    fake.details[20] = {"id": 20, "name": "Quiz 1", "points_possible": 4.0}
    fake.new_quizzes[20] = {"id": "90", "title": "Quiz 1"}
    fake.quiz_items[20] = [
        {
            "id": "q1",
            "position": 1,
            "points_possible": 4.0,
            "entry_type": "Item",
            "entry": {"title": "Question one", "item_body": "<p>One question</p>"},
        }
    ]
    fake.submissions[20] = [
        {
            "id": 201,
            "user_id": 7,
            "workflow_state": "graded",
            "score": 4.0,
            "user": {"name": "Jane"},
        }
    ]
    fake.quiz_submissions[201] = {
        "id": "1",
        "authoritative_result": {"fudge_points": 0.0},
    }
    fake.quiz_item_results[201] = [{"item_id": "q1", "position": 1, "score": 3.0}]
    # Canvas records the score; item result is also 3 -> reconcile below by using 3
    fake.submissions[20][0]["score"] = 3.0
    patch_transport(monkeypatch, fake)
    ui = FakeUi(
        checkbox_answers=[[1], [20], ["CLO1", "CLO2"]],
        text_answers=["CLO1, CLO2"],
        choice_answers=["full"],
    )
    report = RunReport()

    code = run(ui, make_args(), report)

    assert code == 0
    # CLO1 reused (#99), CLO2 created (501); both get a max of 4 full points
    assert [form["assignment[name]"][0] for form in fake.created] == ["Quiz 1 - [CLO2]"]
    assert fake.created[0]["assignment[points_possible]"] == ["4"]
    targets = {t.clo: t for t in report.plans[0].targets}
    assert targets["CLO1"].existing_assignment_id == 99
    assert targets["CLO1"].points_possible == 4.0
    assert targets["CLO2"].points_possible == 4.0
    assert sorted(fake.graded) == [(99, 7, "3"), (501, 7, "3")]


def test_shared_quiz_settings_are_asked_once_for_identical_quizzes(monkeypatch):
    fake = make_quiz_canvas()
    # Same quiz copied into the second course (different assignment id).
    fake.assignments[2].append(
        {"id": 21, "name": "Quiz 1", "points_possible": 12.0}
    )
    fake.details[21] = {"id": 21, "name": "Quiz 1", "points_possible": 12.0}
    fake.new_quizzes[21] = {"id": "91", "title": "Quiz 1"}
    fake.quiz_items[21] = fake.quiz_items[20]
    fake.submissions[21] = fake.submissions[20]
    patch_transport(monkeypatch, fake)
    ui = FakeUi(
        checkbox_answers=[
            [1, 2],  # courses
            [20],  # assignment in course 1
            [21],  # assignment in course 2
            ["CLO1"],  # Q1 of the first quiz
            ["CLO2"],  # Q2 of the first quiz
            [],  # Q3 not mapped
        ],
        text_answers=["CLO1, CLO2"],
        confirm_answers=[True],  # same settings for all selected assignments
    )
    report = RunReport()

    code = run(ui, make_args(), report)

    assert code == 0
    assert ui.confirm_answers == []
    assert len(report.plans) == 2
    for plan in report.plans:
        targets = {t.clo: t for t in plan.targets}
        assert set(targets) == {"CLO1", "CLO2"}
        assert targets["CLO1"].points_possible == 4.0
        assert targets["CLO2"].points_possible == 4.0
        assert plan.stats.grades_posted == 6
        assert not plan.errors
    assert any(
        "reused the shared CLO settings" in w for w in report.plans[1].warnings
    )
    out = ui.console.file.getvalue()
    assert "grouping suggestions" in out
    assert "Thermo" in out and "Fluids" in out
    # First quiz asked for mapping; second reused it without extra prompts.
    assert not ui.checkbox_answers


def test_quizzes_with_different_question_points_are_not_grouped(monkeypatch):
    fake = make_quiz_canvas()
    fake.assignments[2].append(
        {"id": 21, "name": "Quiz 1", "points_possible": 13.0}
    )
    fake.details[21] = {"id": 21, "name": "Quiz 1", "points_possible": 13.0}
    fake.new_quizzes[21] = {"id": "91", "title": "Quiz 1"}
    changed_items = [dict(item) for item in fake.quiz_items[20]]
    changed_items[0] = {**changed_items[0], "points_possible": 5.0}
    fake.quiz_items[21] = changed_items
    fake.submissions[21] = fake.submissions[20]
    patch_transport(monkeypatch, fake)
    ui = FakeUi(
        checkbox_answers=[
            [1, 2],
            [20],
            [21],
            ["CLO1"], ["CLO2"], [],  # first quiz mapping
            ["CLO1"], ["CLO2"], [],  # second quiz mapping (asked again)
        ],
        text_answers=["CLO1, CLO2", "CLO1, CLO2"],
    )
    report = RunReport()

    code = run(ui, make_args(), report)

    assert code == 0
    # differ in question points -> no grouping prompt, mappings asked twice
    assert len(report.plans) == 2
    assert report.plans[0].targets[0].points_possible == 4.0
    assert report.plans[1].targets[0].points_possible == 5.0
    assert not any(
        "reused the shared CLO settings" in w
        for plan in report.plans
        for w in plan.warnings
    )
    # FakeUi.confirm raises when called with no queued answer, proving no group prompt.


def test_new_quiz_falls_back_to_student_analysis_report(monkeypatch):
    fake = make_quiz_canvas()
    fake.nq_submissions_unavailable = True
    header = (
        "Name,ID,SectionIDs,SectionNames,Submitted,ElapsedTime,Attempt,"
        "ItemID,ItemType,Q1,EarnedPoints,Status,"
        "ItemID,ItemType,Q2,EarnedPoints,Status,"
        "ItemID,ItemType,Q3,EarnedPoints,Status,"
        "NumberOfCorrect,NumberOfIncorrect,NoResponse,PointsPossible,OverallScore"
    )

    def row(name, uid, uid_q2_status="Graded", q1=4.0, q2=4.0, q3=4.0, overall=12.0):
        return (
            f"{name},{uid},1,Sec,2026-01-01,00:10:00,1,"
            f"6318,multiple_choice,Q1,{q1},Graded,"
            f"6319,multiple_choice,Q2,{q2},{uid_q2_status},"
            f"6320,multiple_choice,Q3,{q3},Graded,"
            f"3,0,0,12,{overall}"
        )

    fake.nq_report_csv = "\n".join(
        [
            header,
            row("Jane", 7),
            row("Sam", 8),
            row("Ann", 11),
            row("Bob", 12, uid_q2_status="Not Graded"),
            row("Eve", 13),
        ]
    )
    patch_transport(monkeypatch, fake)
    ui = FakeUi(
        checkbox_answers=[
            [1],
            [20],
            ["CLO1"],
            ["CLO2"],
            [],  # Q3 not mapped
        ],
        text_answers=["CLO1, CLO2"],
    )
    report = RunReport()

    code = run(ui, make_args(), report)

    assert code == 0
    assert fake.nq_report_requests == 1
    by_name = {form["assignment[name]"][0]: form for form in fake.created}
    assert set(by_name) == {"Quiz 1 - [CLO1]", "Quiz 1 - [CLO2]"}
    assert by_name["Quiz 1 - [CLO1]"]["assignment[points_possible]"] == ["4"]
    assert by_name["Quiz 1 - [CLO2]"]["assignment[points_possible]"] == ["4"]
    assert sorted(fake.graded) == [
        (501, 7, "4"),
        (501, 8, "3"),  # late penalty of 2 spread evenly across 2 CLOs
        (502, 7, "4"),
        (502, 8, "3"),
    ]
    stats = report.plans[0].stats
    assert stats.graded_submissions == 5
    assert stats.skipped_pending == 1
    assert stats.skipped_score_mismatch == 2
    assert stats.skipped_ungraded == 1
    assert stats.late_penalties == 1
    assert stats.grades_posted == 4
    assert any("Student Analysis report" in w for w in report.plans[0].warnings)


# --------------------------------------------------------------------------- #
# Classic Quizzes
# --------------------------------------------------------------------------- #


def make_classic_quiz_canvas():
    fake = make_canvas(
        extra_assignments=[{"id": 30, "name": "Classic Quiz", "points_possible": 12.0}]
    )
    fake.details[30] = {
        "id": 30,
        "name": "Classic Quiz",
        "points_possible": 12.0,
        "quiz_id": 301,
        "submission_types": ["online_quiz"],
    }
    fake.classic_questions[301] = [
        {
            "id": 1,
            "position": 1,
            "question_name": "Question one",
            "question_type": "multiple_choice_question",
            "question_text": "<p>What is 1 + 1?</p>",
            "points_possible": 4,
        },
        {
            "id": 2,
            "position": 2,
            "question_name": "Question two",
            "question_type": "multiple_choice_question",
            "question_text": "<p>What is 2 + 2?</p>",
            "points_possible": 4,
        },
        {
            "id": 3,
            "position": 3,
            "question_name": "Question three",
            "question_type": "multiple_choice_question",
            "question_text": "<p>What is 4 + 4?</p>",
            "points_possible": 4,
        },
        {
            "id": 4,
            "position": 4,
            "question_name": "Read this",
            "question_type": "text_only_question",
            "question_text": "<p>Passage</p>",
            "points_possible": 0,
        },
    ]
    fake.submissions[30] = [
        {"id": 301, "user_id": 7, "workflow_state": "graded", "score": 12.0,
         "user": {"name": "Jane"}},
        {"id": 302, "user_id": 8, "workflow_state": "graded", "score": 10.0,
         "points_deducted": 2.0, "user": {"name": "Sam"}},
        {"id": 303, "user_id": 11, "workflow_state": "graded", "score": 14.0,
         "user": {"name": "Ann"}},
        {"id": 304, "user_id": 12, "workflow_state": "graded", "score": 8.0,
         "user": {"name": "Bob"}},
        {"id": 305, "user_id": 9, "workflow_state": "submitted", "score": None,
         "user": {"name": "Pat"}},
        {"id": 306, "user_id": 13, "workflow_state": "graded", "score": 11.0,
         "user": {"name": "Eve"}},
    ]
    fake.classic_submissions[301] = [
        {"id": 1, "quiz_id": 301, "user_id": 7, "workflow_state": "complete",
         "fudge_points": 0.0, "kept_score": 12.0},
        {"id": 2, "quiz_id": 301, "user_id": 8, "workflow_state": "complete",
         "fudge_points": 0.0, "kept_score": 10.0},
        {"id": 3, "quiz_id": 301, "user_id": 11, "workflow_state": "complete",
         "fudge_points": 2.0, "kept_score": 14.0},
        {"id": 4, "quiz_id": 301, "user_id": 12, "workflow_state": "pending_review",
         "fudge_points": 0.0},
        {"id": 5, "quiz_id": 301, "user_id": 13, "workflow_state": "complete",
         "fudge_points": 0.0, "kept_score": 11.0},
    ]
    header = (
        "name,id,section,section_id,submitted,"
        "1: What is 1 + 1?,4,"
        "2: What is 2 + 2?,4,"
        "3: What is 4 + 4?,4,"
        "4: Passage,0,"
        "n correct,n incorrect,score\n"
    )
    fake.classic_report_csv = header + "\n".join(
        [
            "Jane,7,Sec,1,2026-01-01,2,4,4,4,8,4,,0,3,0,12",
            "Sam,8,Sec,1,2026-01-01,2,4,4,4,8,4,,0,3,0,12",
            "Ann,11,Sec,1,2026-01-01,2,4,4,4,8,4,,0,3,0,12",
            "Bob,12,Sec,1,2026-01-01,2,4,4,4,8,4,,0,3,0,8",
            "Eve,13,Sec,1,2026-01-01,2,4,4,4,8,4,,0,3,0,11",
        ]
    )
    return fake


def test_classic_quiz_maps_questions_and_posts_per_clo_grades(monkeypatch):
    fake = make_classic_quiz_canvas()
    patch_transport(monkeypatch, fake)
    ui = FakeUi(
        checkbox_answers=[
            [1],  # course
            [30],  # assignment
            ["CLO1"],  # Q1 -> CLO1
            ["CLO1", "CLO2"],  # Q2 -> split evenly
            ["CLO2"],  # Q3 -> CLO2
        ],
        text_answers=["CLO1, CLO2"],
        choice_answers=["even"],
    )
    report = RunReport()

    code = run(ui, make_args(), report)

    assert code == 0
    assert fake.classic_report_requests == 1
    assert "Q1/3" in ui.console.file.getvalue()
    by_name = {form["assignment[name]"][0]: form for form in fake.created}
    assert set(by_name) == {"Classic Quiz - [CLO1]", "Classic Quiz - [CLO2]"}
    assert by_name["Classic Quiz - [CLO1]"]["assignment[points_possible]"] == ["6"]
    assert by_name["Classic Quiz - [CLO2]"]["assignment[points_possible]"] == ["6"]
    assert sorted(fake.graded) == [
        (501, 7, "6"),
        (501, 8, "5"),  # late penalty 2 spread evenly: -1 per CLO
        (501, 11, "7"),  # fudge +2 spread evenly: +1 per CLO
        (502, 7, "6"),
        (502, 8, "5"),
        (502, 11, "7"),
    ]
    stats = report.plans[0].stats
    assert stats.graded_submissions == 5
    assert stats.skipped_pending == 1
    assert stats.skipped_score_mismatch == 1
    assert stats.skipped_ungraded == 1
    assert stats.late_penalties == 1
    assert stats.fudge_adjustments == 1
    assert stats.fudge_points == 2.0
    assert stats.grades_posted == 6
    warnings = report.plans[0].warnings
    assert any("Bob" in w and "graded/reviewed" in w for w in warnings)
    assert any("Eve" in w and "does not match" in w for w in warnings)


# --------------------------------------------------------------------------- #
# course visibility (archived / concluded courses)
# --------------------------------------------------------------------------- #

COURSE_PAGES_WITH_ARCHIVED = [
    [
        {"id": 1, "name": "Thermo", "course_code": "ENGR101", "workflow_state": "available",
         "term": {"name": "Fall 2026"}},
        {"id": 2, "name": "Old Thermo", "course_code": "ENGR101", "workflow_state": "completed",
         "term": {"name": "Fall 2024"}, "concluded": True},
        {"id": 3, "name": "Fluids", "course_code": "ENGR102", "workflow_state": "available"},
    ],
]


def test_archived_courses_are_hidden_by_default(monkeypatch):
    fake = make_canvas(course_pages=COURSE_PAGES_WITH_ARCHIVED)
    patch_transport(monkeypatch, fake)
    ui = FakeUi(checkbox_answers=[[1], [10]])

    code = run(ui, make_args(), RunReport())

    assert code == 0
    assert ui.seen_choices[0] == [1, 3]  # course 2 (completed/concluded) is not offered


def test_all_courses_flag_shows_archived_courses(monkeypatch):
    fake = make_canvas(course_pages=COURSE_PAGES_WITH_ARCHIVED)
    patch_transport(monkeypatch, fake)
    ui = FakeUi(checkbox_answers=[[1], [10]])

    code = run(ui, make_args(all_courses=True), RunReport())

    assert code == 0
    assert ui.seen_choices[0] == [1, 3, 2]  # archived last
    titles = {value: title for title, value in ui.seen_choice_items[0]}
    assert "[archived]" in titles[2]


def test_unpublished_course_is_shown_and_marked(monkeypatch):
    fake = make_canvas(course_pages=[[
        {"id": 1, "name": "Thermo", "course_code": "ENGR101", "workflow_state": "unpublished"},
    ]])
    patch_transport(monkeypatch, fake)
    ui = FakeUi(checkbox_answers=[[1], [10]])

    code = run(ui, make_args(), RunReport())

    assert code == 0
    assert ui.seen_choices[0] == [1]
    assert "[unpublished]" in ui.seen_choice_items[0][0][0]
