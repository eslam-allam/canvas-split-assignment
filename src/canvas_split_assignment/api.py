"""Canvas REST client: authentication, pagination and gentle retries.

Endpoint reference (Canvas LMS REST API):
  GET  /api/v1/users/self
  GET  /api/v1/courses                                  (Link-header pagination)
  GET  /api/v1/courses/:course_id/assignments
  GET  /api/v1/courses/:course_id/assignments/:id       (includes `rubric`)
  GET  /api/v1/courses/:course_id/assignments/:id/submissions
        ?include[]=rubric_assessment&include[]=user
  POST /api/v1/courses/:course_id/assignments           (assignment[submission_types][]=none)
  PUT  /api/v1/courses/:course_id/assignments/:aid/submissions/:uid
        (submission[posted_grade])
  GET  /api/quiz/v1/courses/:course_id/quizzes/:assignment_id
  GET  /api/quiz/v1/courses/:course_id/quizzes/:assignment_id/items
  GET  /api/quiz/v1/courses/:course_id/quizzes/:assignment_id/submissions/:sid
  GET  /api/quiz/v1/courses/:course_id/quizzes/:assignment_id/submissions/:sid/item_results
  GET  /api/v1/courses/:course_id/quizzes/:quiz_id/questions
  GET  /api/v1/courses/:course_id/quizzes/:quiz_id/submissions
  POST /api/v1/courses/:course_id/quizzes/:quiz_id/reports  (student_analysis)
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterator
from typing import Any

import httpx

from .errors import CanvasAPIError, CanvasAuthError, CanvasError
from .models import CourseInfo
from .scoring import format_points

API_PREFIX = "/api/v1"
PER_PAGE = 100
USER_AGENT = "canvas-split-assignment/0.2"

#: Attempts for idempotent requests (GET / PUT).
GET_ATTEMPTS = 5
#: Attempts for non-idempotent requests (POST); only throttling is retried.
POST_ATTEMPTS = 2


def normalize_base_url(raw: str) -> tuple[str, list[str]]:
    """Return a clean Canvas base URL plus human-readable notes about fixes."""
    notes: list[str] = []
    url = (raw or "").strip()
    if not url:
        raise CanvasError("The Canvas base URL cannot be empty.")
    if not re.match(r"^https?://", url, re.IGNORECASE):
        url = "https://" + url
        notes.append("no scheme given — assuming https://")
    match = re.match(r"^(https?://)(.*)$", url, re.IGNORECASE)
    assert match is not None
    scheme, rest = match.group(1), match.group(2).rstrip("/")
    if rest.lower().endswith("/api/v1"):
        rest = rest[: -len("/api/v1")].rstrip("/")
        notes.append("stripped a trailing '/api/v1' from the URL")
    if not rest:
        raise CanvasError("The Canvas base URL cannot be empty.")
    return scheme + rest, notes


def _next_link(link_header: str | None) -> str | None:
    if not link_header:
        return None
    for part in link_header.split(","):
        match = re.match(r'\s*<([^>]+)>\s*;\s*rel="?([^";]+)"?', part)
        if match and match.group(2) == "next":
            return match.group(1)
    return None


def _error_message(response: httpx.Response) -> str:
    """Best-effort extraction of Canvas' error message."""
    try:
        body = response.json()
    except ValueError:
        return (response.text or "").strip()[:160] or "no error message"
    if isinstance(body, dict):
        errors = body.get("errors")
        if isinstance(errors, list):
            messages = []
            for item in errors:
                if isinstance(item, dict):
                    messages.append(str(item.get("message") or item))
                else:
                    messages.append(str(item))
            if messages:
                return "; ".join(messages)
        if isinstance(errors, dict):
            return "; ".join(f"{k}: {v}" for k, v in errors.items())
        for key in ("message", "error_message", "error"):
            if body.get(key):
                return str(body[key])
    return str(body)[:160]


class CanvasClient:
    """Small Canvas REST client with pagination and gentle retries."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.base_url, _ = normalize_base_url(base_url)
        self.token = token.strip()
        self._client = httpx.Client(
            transport=transport,
            timeout=timeout,
            follow_redirects=True,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
        )

    # -- plumbing ---------------------------------------------------------- #

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> CanvasClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _url(self, path: str) -> str:
        if path.startswith(("http://", "https://")):
            return path
        if path.startswith("/api/"):
            # e.g. the New Quizzes service lives under /api/quiz/v1
            return f"{self.base_url}{path}"
        return f"{self.base_url}{API_PREFIX}{path}"

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        idempotent: bool = True,
    ) -> httpx.Response:
        url = self._url(path)
        attempts = GET_ATTEMPTS if idempotent else POST_ATTEMPTS
        for attempt in range(1, attempts + 1):
            try:
                response = self._client.request(
                    method, url, params=params, data=data, json=json_body
                )
            except httpx.TimeoutException as exc:
                if attempt < attempts:
                    time.sleep(min(2**attempt, 8))
                    continue
                raise CanvasError(
                    f"Timed out contacting {url} — check the base URL and your connection."
                ) from exc
            except httpx.HTTPError as exc:
                if attempt < attempts:
                    time.sleep(min(2**attempt, 8))
                    continue
                raise CanvasError(f"Network error contacting {url}: {exc}") from exc

            status = response.status_code
            if status == 429 or status >= 500:
                if attempt < attempts:
                    retry_after = response.headers.get("Retry-After")
                    try:
                        delay = float(retry_after) if retry_after else min(2**attempt, 8)
                    except ValueError:
                        delay = min(2**attempt, 8)
                    time.sleep(max(delay, 1.0))
                    continue
                raise CanvasAPIError(
                    f"Canvas returned {status} for {method} {url} after {attempts} attempts.",
                    status=status,
                )
            if status == 401:
                raise CanvasAuthError(
                    f"Canvas rejected the access token (401) for {url}. "
                    "Check that the token is valid and not expired."
                )
            if status == 403:
                raise CanvasAPIError(
                    f"Permission denied (403) for {method} {url}: {_error_message(response)}. "
                    "Likely causes: the assignment is unpublished (Canvas only accepts grades "
                    "on published assignments) or your token cannot manage grades in this "
                    "course (teacher/TA/admin required).",
                    status=status,
                )
            if status == 404:
                raise CanvasAPIError(
                    f"Not found (404) for {method} {url} — check the base URL and ids.",
                    status=status,
                )
            if not response.is_success:
                raise CanvasAPIError(
                    f"Canvas returned {status} for {method} {url}: {_error_message(response)}",
                    status=status,
                )
            return response
        raise CanvasError(f"Request failed: {method} {url}")  # pragma: no cover

    @staticmethod
    def _json(response: httpx.Response, url: str) -> Any:
        try:
            return response.json()
        except ValueError as exc:
            body = (response.text or "").strip()[:120]
            raise CanvasError(
                f"Expected JSON from {url} but got "
                f"{response.headers.get('content-type', '?')!r}. "
                "Check that the base URL points at your Canvas instance. "
                f"Response starts with: {body!r}"
            ) from exc

    def _paginate(self, path: str, params: dict[str, Any] | None = None) -> Iterator[dict]:
        response = self._request("GET", path, params=params)
        while True:
            payload = self._json(response, self._url(path))
            if not isinstance(payload, list):
                raise CanvasAPIError(
                    f"Expected a list from {self._url(path)} but got {type(payload).__name__}."
                )
            for item in payload:
                if isinstance(item, dict):
                    yield item
            nxt = _next_link(response.headers.get("Link") or response.headers.get("link"))
            if not nxt:
                return
            response = self._request("GET", nxt)

    # -- endpoints --------------------------------------------------------- #

    def me(self) -> dict[str, Any]:
        response = self._request("GET", "/users/self")
        payload = self._json(response, self._url("/users/self"))
        if not isinstance(payload, dict):
            raise CanvasAPIError("Unexpected response for /users/self.")
        return payload

    def list_courses(self) -> list[CourseInfo]:
        courses: list[CourseInfo] = []
        for item in self._paginate(
            "/courses",
            params={
                "include[]": ["term", "total_students", "concluded"],
                "per_page": PER_PAGE,
            },
        ):
            term = item.get("term") if isinstance(item.get("term"), dict) else None
            courses.append(
                CourseInfo(
                    id=int(item.get("id") or 0),
                    name=str(item.get("name") or item.get("original_name") or "(unnamed course)"),
                    code=str(item.get("course_code") or ""),
                    workflow_state=str(item.get("workflow_state") or ""),
                    term=str(term.get("name")) if term else None,
                    concluded=bool(item.get("concluded")),
                )
            )
        courses.sort(
            key=lambda c: (c.archived, c.term is None, (c.term or "").lower(), c.name.lower())
        )
        return courses

    def list_assignments(self, course_id: int) -> list[dict[str, Any]]:
        return list(
            self._paginate(
                f"/courses/{course_id}/assignments",
                params={"per_page": PER_PAGE, "order_by": "name"},
            )
        )

    def get_assignment(self, course_id: int, assignment_id: int) -> dict[str, Any]:
        path = f"/courses/{course_id}/assignments/{assignment_id}"
        response = self._request("GET", path)
        payload = self._json(response, self._url(path))
        if not isinstance(payload, dict):
            raise CanvasAPIError(f"Unexpected response for assignment {assignment_id}.")
        return payload

    def list_submissions(self, course_id: int, assignment_id: int) -> list[dict[str, Any]]:
        return list(
            self._paginate(
                f"/courses/{course_id}/assignments/{assignment_id}/submissions",
                params={
                    "include[]": ["rubric_assessment", "user"],
                    "per_page": PER_PAGE,
                },
            )
        )

    def create_assignment(self, course_id: int, data: dict[str, Any]) -> dict[str, Any]:
        response = self._request(
            "POST", f"/courses/{course_id}/assignments", data=data, idempotent=False
        )
        payload = self._json(response, self._url(f"/courses/{course_id}/assignments"))
        if not isinstance(payload, dict):
            raise CanvasAPIError("Unexpected response when creating an assignment.")
        return payload

    def update_assignment(self, course_id: int, assignment_id: int, data: dict[str, Any]) -> dict[str, Any]:
        """Edit an assignment (used to publish it: PUT with assignment[published])."""
        path = f"/courses/{course_id}/assignments/{assignment_id}"
        response = self._request("PUT", path, data=data)
        payload = self._json(response, self._url(path))
        return payload if isinstance(payload, dict) else {}

    def post_grade(
        self, course_id: int, assignment_id: int, user_id: int, points: float
    ) -> dict[str, Any]:
        path = f"/courses/{course_id}/assignments/{assignment_id}/submissions/{user_id}"
        response = self._request(
            "PUT",
            path,
            data={"submission[posted_grade]": format_points(points)},
        )
        payload = self._json(response, self._url(path))
        return payload if isinstance(payload, dict) else {}

    # -- bulk grading ------------------------------------------------------ #

    def bulk_post_grades(
        self, course_id: int, assignment_id: int, grades: dict[int, float]
    ) -> dict[str, Any]:
        """Post every grade of one assignment in a single request.

        Uses POST .../submissions/update_grades with grade_data[<student_id>][posted_grade].
        Canvas applies the grades in a background job and answers with a Progress
        object.  Setting the same grade twice is harmless, so retries are safe.
        """
        data = {
            f"grade_data[{user_id}][posted_grade]": format_points(points)
            for user_id, points in grades.items()
        }
        response = self._request(
            "POST",
            f"/courses/{course_id}/assignments/{assignment_id}/submissions/update_grades",
            data=data,
        )
        payload = self._json(
            response, self._url(f"/courses/{course_id}/assignments/{assignment_id}/submissions/update_grades")
        )
        return payload if isinstance(payload, dict) else {}

    def wait_for_progress(
        self, progress_id: int, *, timeout: float = 300.0, interval: float = 1.0
    ) -> dict[str, Any] | None:
        """Poll GET /api/v1/progress/:id until the job settles. None on timeout."""
        deadline = time.monotonic() + timeout
        while True:
            response = self._request("GET", f"/progress/{progress_id}")
            payload = self._json(response, self._url(f"/progress/{progress_id}"))
            if isinstance(payload, dict):
                if str(payload.get("workflow_state") or "") in ("completed", "failed"):
                    return payload
            if time.monotonic() >= deadline:
                return None
            time.sleep(interval)

    def list_submission_scores(
        self, course_id: int, assignment_id: int
    ) -> dict[int, float | None]:
        """Lightweight verification read: user_id -> score for one assignment."""
        scores: dict[int, float | None] = {}
        for item in self._paginate(
            f"/courses/{course_id}/assignments/{assignment_id}/submissions",
            params={"per_page": PER_PAGE},
        ):
            try:
                user_id = int(item.get("user_id"))
            except (TypeError, ValueError):
                continue
            try:
                scores[user_id] = float(item.get("score")) if item.get("score") is not None else None
            except (TypeError, ValueError):
                scores[user_id] = None
        return scores

    # -- Classic Quizzes --------------------------------------------------- #

    def list_classic_quiz_questions(
        self, course_id: int, quiz_id: int
    ) -> list[dict[str, Any]]:
        return list(
            self._paginate(
                f"/courses/{course_id}/quizzes/{quiz_id}/questions",
                params={"per_page": PER_PAGE},
            )
        )

    def list_classic_quiz_submissions(
        self, course_id: int, quiz_id: int
    ) -> list[dict[str, Any]]:
        path = f"/courses/{course_id}/quizzes/{quiz_id}/submissions"
        response = self._request("GET", path, params={"include[]": ["submission", "user"]})
        payload = self._json(response, self._url(path))
        if isinstance(payload, dict):
            items = payload.get("quiz_submissions") or []
            return [item for item in items if isinstance(item, dict)]
        if isinstance(payload, list):
            return [item for item in payload if isinstance(item, dict)]
        return []

    def create_classic_quiz_report(self, course_id: int, quiz_id: int) -> dict[str, Any]:
        path = f"/courses/{course_id}/quizzes/{quiz_id}/reports"
        response = self._request(
            "POST",
            path,
            params={"include[]": ["file", "progress"]},
            data={"quiz_report[report_type]": "student_analysis"},
        )
        payload = self._json(response, self._url(path))
        return payload if isinstance(payload, dict) else {}

    def get_classic_quiz_report(
        self, course_id: int, quiz_id: int, report_id: int
    ) -> dict[str, Any]:
        path = f"/courses/{course_id}/quizzes/{quiz_id}/reports/{report_id}"
        response = self._request(
            "GET", path, params={"include[]": ["file", "progress"]}
        )
        payload = self._json(response, self._url(path))
        return payload if isinstance(payload, dict) else {}

    def fetch_classic_quiz_report_csv(
        self,
        course_id: int,
        quiz_id: int,
        *,
        timeout: float = 300.0,
        interval: float = 1.0,
    ) -> str:
        """Generate/load the quiz's Student Analysis report and return its CSV."""
        report = self.create_classic_quiz_report(course_id, quiz_id)
        report_id = report.get("id")
        deadline = time.monotonic() + timeout
        file_obj: dict[str, Any] | None = None
        while True:
            file_obj = report.get("file") if isinstance(report.get("file"), dict) else None
            if file_obj and (file_obj.get("url") or file_obj.get("id")):
                break
            progress = report.get("progress")
            if not isinstance(progress, dict) and report.get("progress_url"):
                # The regular JSON API returns progress_url instead of embedding progress.
                try:
                    progress_payload = self._json(
                        self._request("GET", str(report["progress_url"])),
                        self._url(str(report["progress_url"])),
                    )
                except CanvasError:
                    progress_payload = None
                if isinstance(progress_payload, dict):
                    progress = progress_payload
            if isinstance(progress, dict):
                state = str(progress.get("workflow_state") or "").lower()
                if state == "failed":
                    message = progress.get("message") or "unknown error"
                    raise CanvasError(
                        f"Canvas could not generate the quiz analysis report: {message}"
                    )
            if report_id is None:
                raise CanvasError("Canvas did not return a quiz report id.")
            if time.monotonic() >= deadline:
                raise CanvasError("Timed out waiting for Canvas to generate the quiz report.")
            time.sleep(interval)
            report = self.get_classic_quiz_report(course_id, quiz_id, int(report_id))
        url = file_obj.get("url") or f"/api/v1/files/{file_obj['id']}/download?download_frd=1"
        response = self._request("GET", url)
        return response.text

    # -- New Quizzes ------------------------------------------------------- #

    def get_new_quiz(self, course_id: int, assignment_id: int) -> dict[str, Any]:
        """GET a New Quiz by its Canvas assignment id (404 if not a New Quiz)."""
        path = f"/api/quiz/v1/courses/{course_id}/quizzes/{assignment_id}"
        response = self._request("GET", path)
        payload = self._json(response, self._url(path))
        if not isinstance(payload, dict):
            raise CanvasAPIError(f"Unexpected response for New Quiz {assignment_id}.")
        return payload

    def list_new_quiz_items(self, course_id: int, assignment_id: int) -> list[dict[str, Any]]:
        path = f"/api/quiz/v1/courses/{course_id}/quizzes/{assignment_id}/items"
        return list(self._paginate(path, params={"per_page": PER_PAGE}))

    def get_new_quiz_submission(
        self, course_id: int, assignment_id: int, submission_id: int
    ) -> dict[str, Any]:
        path = (
            f"/api/quiz/v1/courses/{course_id}/quizzes/{assignment_id}"
            f"/submissions/{submission_id}"
        )
        response = self._request("GET", path)
        payload = self._json(response, self._url(path))
        if not isinstance(payload, dict):
            raise CanvasAPIError(f"Unexpected response for quiz submission {submission_id}.")
        return payload

    def list_new_quiz_item_results(
        self, course_id: int, assignment_id: int, submission_id: int
    ) -> list[dict[str, Any]]:
        path = (
            f"/api/quiz/v1/courses/{course_id}/quizzes/{assignment_id}"
            f"/submissions/{submission_id}/item_results"
        )
        return list(self._paginate(path, params={"per_page": PER_PAGE}))

    def fetch_new_quiz_report_csv(
        self,
        course_id: int,
        assignment_id: int,
        *,
        timeout: float = 300.0,
        interval: float = 1.0,
    ) -> str:
        """Generate/load a New Quiz's Student Analysis report CSV.

        This is the fallback when the per-submission New Quizzes endpoints are
        unavailable.  It POSTs a report-generation request (no quiz, grade, or
        submission data is changed), polls the progress object with GET, and
        downloads the resulting CSV.
        """
        path = (
            f"/api/quiz/v1/courses/{course_id}/quizzes/{assignment_id}/reports"
        )
        response = self._request(
            "POST",
            path,
            json_body={"quiz_report": {"report_type": "student_analysis"}},
            idempotent=False,
        )
        report = self._json(response, self._url(path))
        if not isinstance(report, dict):
            raise CanvasError("Unexpected response when starting the quiz analysis report.")
        file_url = ""
        if isinstance(report.get("file"), dict):
            file_url = str(report["file"].get("url") or "")
        progress = report.get("progress") if isinstance(report.get("progress"), dict) else None
        if progress is None and "workflow_state" in report:
            progress = report
        progress_url = ""
        if isinstance(progress, dict):
            progress_url = str(progress.get("url") or "")
        elif report.get("progress_url"):
            progress_url = str(report["progress_url"])
        if not progress_url and isinstance(progress, dict) and progress.get("id") is not None:
            progress_url = f"/api/v1/progress/{progress['id']}"
        if not progress_url and isinstance(report.get("id"), (int, str)):
            progress_url = f"/api/v1/progress/{report['id']}"
        if not file_url and not progress_url:
            raise CanvasError("Canvas did not return progress for the quiz analysis report.")

        deadline = time.monotonic() + timeout
        while not file_url:
            if not progress_url:
                raise CanvasError("Canvas did not return progress for the quiz analysis report.")
            polled = self._json(self._request("GET", progress_url), self._url(progress_url))
            if not isinstance(polled, dict):
                raise CanvasError("Unexpected response while waiting for the quiz report.")
            progress = polled
            state = str(progress.get("workflow_state") or "").lower()
            if state == "failed":
                message = progress.get("message") or "unknown error"
                raise CanvasError(
                    f"Canvas could not generate the quiz analysis report: {message}"
                )
            if state == "completed":
                results = progress.get("results")
                if isinstance(results, dict) and results.get("url"):
                    file_url = str(results["url"])
                    break
                if isinstance(progress.get("file"), dict) and progress["file"].get("url"):
                    file_url = str(progress["file"]["url"])
                    break
            if time.monotonic() >= deadline:
                raise CanvasError("Timed out waiting for Canvas to generate the quiz report.")
            time.sleep(interval)
        download = self._request("GET", file_url)
        return download.text
