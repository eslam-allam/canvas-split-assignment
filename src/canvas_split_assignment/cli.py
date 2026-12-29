"""Command-line pipeline: prompts, planning, execution and the entry point."""

from __future__ import annotations

import argparse
import html
import os
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from rich import box
from rich.panel import Panel

from .api import CanvasClient, normalize_base_url
from .errors import CanvasAPIError, CanvasAuthError, CanvasError
from .pattern_picker import pick_pattern_interactive
from .models import (
    AssignmentPlan,
    AssignmentRunStats,
    CloTarget,
    CourseInfo,
    QuizMapping,
    QuizQuestion,
    QuizReportAttempt,
    RunReport,
)
from .scoring import (
    build_clo_mapping,
    build_quiz_targets,
    build_targets,
    evaluate_quiz_submission,
    evaluate_submission,
    extract_classic_quiz_questions,
    extract_quiz_questions,
    find_clo_variants,
    format_points,
    parse_classic_quiz_report,
    parse_new_quiz_student_analysis,
)
from .ui import (
    Ui,
    describe_pattern,
    render_group_suggestions,
    render_plan,
    render_summary,
)


# --------------------------------------------------------------------------- #
# Prompts
# --------------------------------------------------------------------------- #


NEW_PATTERN_CHOICE = "__new_pattern__"
PICK_FROM_RUBRIC_CHOICE = "__pick_from_rubric__"


def choose_pattern(
    ui: Ui,
    assignment_name: str,
    known_patterns: list[str],
    args: argparse.Namespace,
    rubric: list[dict[str, Any]] | None = None,
) -> re.Pattern[str]:
    """Lazily pick the rubric CLO regex for one assignment."""
    if args.pattern is not None:
        raw = args.pattern
        try:
            compiled = re.compile(raw)
        except re.error as exc:
            ui.error(f"Invalid regular expression: {exc}")
            args.pattern = None
        else:
            if raw not in known_patterns:
                known_patterns.append(raw)
                describe_pattern(ui, compiled)
            return compiled

    choices = [(pattern, pattern) for pattern in known_patterns]
    choices.append(("Pick from this rubric (interactive)…", PICK_FROM_RUBRIC_CHOICE))
    choices.append(("Enter a new regex…", NEW_PATTERN_CHOICE))
    picked = ui.choice(
        f"CLO regex for '{assignment_name}'",
        choices,
        default=known_patterns[0] if known_patterns else PICK_FROM_RUBRIC_CHOICE,
    )
    if picked == PICK_FROM_RUBRIC_CHOICE:
        generated = pick_pattern_interactive(rubric or [])
        if generated:
            if generated not in known_patterns:
                known_patterns.append(generated)
                describe_pattern(ui, re.compile(generated))
            return re.compile(generated)
        ui.warn("Interactive picker cancelled — enter a regex manually.")
    elif picked != NEW_PATTERN_CHOICE:
        return re.compile(str(picked))

    while True:
        raw = ui.text(
            f"Regex that captures the CLO in a rubric criterion for '{assignment_name}'",
            default="",
            instruction="e.g.  (CLO\\s*\\d+)  or  CLO[:\\s-]*(\\S+)",
        )
        try:
            compiled = re.compile(raw)
        except re.error as exc:
            ui.error(f"Invalid regular expression: {exc}")
            continue
        if raw not in known_patterns:
            known_patterns.append(raw)
            describe_pattern(ui, compiled)
        return compiled


def connect(ui: Ui, args: argparse.Namespace) -> tuple[CanvasClient, dict[str, Any]] | None:
    """Prompt for (or reuse) connection settings and verify the token."""
    first = True
    while True:
        if first and args.url:
            raw_url = args.url
        else:
            default = os.environ.get("CANVAS_BASE_URL", "")
            raw_url = ui.text(
                "Canvas base URL", default=default, instruction="e.g. https://canvas.school.edu"
            )
        try:
            base_url, notes = normalize_base_url(raw_url)
        except CanvasError as exc:
            ui.error(str(exc))
            first = False
            continue
        for note in notes:
            ui.info(note)

        if first and args.token:
            token = args.token
        else:
            default_token = os.environ.get("CANVAS_ACCESS_TOKEN", "")
            if default_token and first:
                if ui.confirm(
                    f"Use the access token from $CANVAS_ACCESS_TOKEN ({default_token[:4]}…)?",
                    default=True,
                ):
                    token = default_token
                else:
                    token = ui.secret("Canvas access token")
            else:
                token = ui.secret("Canvas access token")
        token = token.strip()
        if not token:
            ui.error("The access token cannot be empty.")
            first = False
            continue

        client = CanvasClient(base_url, token)
        try:
            with ui.status(f"Connecting to {base_url} …"):
                me = client.me()
        except CanvasAuthError as exc:
            client.close()
            ui.error(str(exc))
        except CanvasError as exc:
            client.close()
            ui.error(str(exc))
        else:
            return client, me
        first = False
        if not ui.confirm("Try different connection settings?", default=True):
            return None


# --------------------------------------------------------------------------- #
# Planning
# --------------------------------------------------------------------------- #


def plan_assignment(
    course: CourseInfo,
    detail: dict[str, Any],
    pattern: re.Pattern[str],
    existing_by_name: dict[str, int],
    existing_published: dict[str, bool] | None = None,
) -> AssignmentPlan:
    """Work out which CLO assignments a source assignment needs."""
    assignment_id = int(detail.get("id") or 0)
    source_name = str(detail.get("name") or f"assignment {assignment_id}")
    plan = AssignmentPlan(course=course, assignment_id=assignment_id, assignment_name=source_name)

    criteria = detail.get("rubric") or []
    if not criteria:
        plan.skipped_reason = "no rubric"
        plan.warnings.append("has no rubric attached — skipped")
        return plan

    if detail.get("use_rubric_for_grading") is False:
        plan.warnings.append(
            "rubric is advisory only (not used for grading) — grades that were set "
            "outside the rubric will be skipped"
        )
    if detail.get("group_category_id") and not detail.get("grade_group_students_individually"):
        plan.warnings.append("group assignment — every student's submission is split individually")

    mapped, unmatched = build_clo_mapping(criteria, pattern)
    plan.unmatched = unmatched
    for description in unmatched[:3]:
        plan.warnings.append(f"criterion '{description[:70]}' matches no CLO — excluded")
    if len(unmatched) > 3:
        plan.warnings.append(f"...and {len(unmatched) - 3} more criteria match no CLO")
    if not mapped:
        plan.skipped_reason = "no criteria matched the CLO pattern"
        plan.warnings.append("no rubric criterion matched the CLO pattern — skipped")
        return plan

    for variants in find_clo_variants([c.clo for c in mapped]):
        plan.warnings.append(
            "possible duplicate CLO labels: " + ", ".join(f"'{v}'" for v in variants)
        )

    targets, name_warnings = build_targets(source_name, mapped, existing_by_name, existing_published)
    plan.warnings.extend(name_warnings)
    for target in targets:
        if target.existing_assignment_id is not None:
            plan.warnings.append(
                f"an assignment named '{target.name}' already exists "
                f"(#{target.existing_assignment_id}) — it will be reused"
            )
        if target.existing_assignment_id is not None and not target.published:
            plan.warnings.append(
                f"'{target.name}' is unpublished — it will be published before grading "
                "(Canvas only accepts grades on published assignments)"
            )
    plan.mapping = {c.criterion_id: c for c in mapped}
    plan.pattern = pattern.pattern
    plan.targets = targets
    return plan


# --------------------------------------------------------------------------- #
# New Quizzes mapping prompts and planning
# --------------------------------------------------------------------------- #


SPLIT_MODE_CHOICES = [
    ("Split evenly among the selected CLOs", "even"),
    ("Give full points to each selected CLO", "full"),
    ("Enter custom percentages", "custom"),
]


def parse_clo_labels(raw: str) -> list[str]:
    """Split a comma-separated CLO list, trimming and deduplicating."""
    labels: list[str] = []
    for part in re.split(r"[,\n]", raw or ""):
        label = part.strip()
        if label and label not in labels:
            labels.append(label)
    return labels


def ask_quiz_clos(ui: Ui, quiz_name: str) -> list[str]:
    while True:
        raw = ui.text(
            f"CLO labels for '{quiz_name}' (comma-separated)",
            default="",
            instruction="e.g.  CLO1, CLO2, CLO3",
        )
        labels = parse_clo_labels(raw)
        if labels:
            return labels
        ui.warn("Please enter at least one CLO label.")


def _parse_percentage(raw: str) -> float | None:
    text_value = (raw or "").strip().rstrip("%").strip()
    try:
        value = float(text_value)
    except ValueError:
        return None
    if value <= 0 or value > 100:
        return None
    return value


def ask_question_shares(ui: Ui, selected: list[str]) -> dict[str, float]:
    """Return the per-CLO share of one question's points."""
    if len(selected) == 1:
        return {selected[0]: 1.0}
    mode = ui.choice(
        "How should this question's points count toward "
        + ", ".join(selected)
        + "?",
        SPLIT_MODE_CHOICES,
        default="even",
    )
    if mode == "full":
        return {clo: 1.0 for clo in selected}
    if mode == "even":
        share = 1.0 / len(selected)
        return {clo: share for clo in selected}
    while True:
        shares: dict[str, float] = {}
        for clo in selected:
            raw = ui.text(f"Percentage of this question's points for '{clo}'", default="")
            value = _parse_percentage(raw)
            if value is None:
                ui.warn("Enter a percentage between 0 and 100 (exclusive).")
                shares = {}
                break
            shares[clo] = value / 100.0
        if not shares:
            continue
        total = sum(shares.values()) * 100.0
        if abs(total - 100.0) > 0.01:
            ui.warn(f"The percentages must add up to 100% (got {format_points(total)}%).")
            continue
        return shares


@dataclass
class SharedQuizSettings:
    """CLO labels and per-question mappings keyed by quiz question layout."""

    entries: dict[
        tuple[tuple[str, float, str], ...],
        tuple[list[str], list[dict[str, float] | None]],
    ] = field(default_factory=dict)


def _quiz_question_signature(
    questions: list[QuizQuestion],
) -> tuple[tuple[str, float, str], ...]:
    """Identity of a quiz for grouping: question texts/titles and points."""
    return tuple(
        (
            question.title,
            round(question.points_possible, 4),
            question.content_key or question.snippet,
        )
        for question in questions
    )


def _mappings_from_selections(
    questions: list[QuizQuestion],
    selections: list[dict[str, float] | None],
) -> list[QuizMapping]:
    mappings: list[QuizMapping] = []
    for question, shares in zip(questions, selections):
        if not shares:
            continue
        mappings.append(
            QuizMapping(
                item_id=question.item_id,
                position=question.position,
                title=question.title,
                points_possible=question.points_possible,
                shares=dict(shares),
                entry_id=question.entry_id,
            )
        )
    return mappings


def prompt_quiz_mapping(
    ui: Ui, quiz_name: str, questions: list[QuizQuestion]
) -> tuple[list[QuizMapping], list[str], list[dict[str, float] | None]]:
    """Ask for the quiz's CLOs, then map each question to one or more of them."""
    clos = ask_quiz_clos(ui, quiz_name)
    ui.info(f"{len(questions)} question(s) — map each to its CLO(s), or select none to skip it")
    mappings: list[QuizMapping] = []
    selections: list[dict[str, float] | None] = []
    for index, question in enumerate(questions, start=1):
        heading = (
            f"Q{index}/{len(questions)} · {question.title} · "
            f"{format_points(question.points_possible)} pts"
        )
        if question.snippet:
            heading += f" — {question.snippet}"
        ui.heading(heading)
        picked = ui.checkbox(
            f"Which CLO(s) does this question contribute to?",
            [(clo, clo) for clo in clos],
            allow_empty=True,
        )
        if not picked:
            ui.info("Not mapped — excluded from CLO totals")
            selections.append(None)
            continue
        shares = ask_question_shares(ui, picked)
        selections.append(shares)
        mappings.append(
            QuizMapping(
                item_id=question.item_id,
                position=question.position,
                title=question.title,
                points_possible=question.points_possible,
                shares=shares,
                entry_id=question.entry_id,
            )
        )
    return mappings, clos, selections


@dataclass
class PendingQuizPlan:
    """A quiz whose questions are loaded but whose CLO mapping is deferred."""

    plan: AssignmentPlan
    source_name: str
    questions: list[QuizQuestion]
    ignored: int
    existing_by_name: dict[str, int]
    existing_published: dict[str, bool] | None
    shared_settings: SharedQuizSettings | None = None


def prepare_quiz_assignment(
    client: CanvasClient,
    course: CourseInfo,
    detail: dict[str, Any],
    existing_by_name: dict[str, int],
    existing_published: dict[str, bool] | None = None,
) -> AssignmentPlan | PendingQuizPlan:
    """Load a rubric-less New Quiz assignment (or skip it if it is not one)."""
    assignment_id = int(detail.get("id") or 0)
    source_name = str(detail.get("name") or f"assignment {assignment_id}")
    plan = AssignmentPlan(course=course, assignment_id=assignment_id, assignment_name=source_name)

    try:
        client.get_new_quiz(course.id, assignment_id)
    except CanvasAPIError as exc:
        if exc.status == 404:
            plan.skipped_reason = "no rubric"
            plan.warnings.append("has no rubric attached — skipped")
        elif exc.status == 403:
            plan.skipped_reason = "no rubric"
            plan.warnings.append(
                "has no rubric, and Canvas refused the New Quizzes API (403) — "
                "the token may lack the New Quizzes scope: " + str(exc)
            )
        else:
            plan.errors.append(f"could not check whether this is a New Quiz: {exc}")
        return plan
    except CanvasError as exc:
        plan.errors.append(f"could not check whether this is a New Quiz: {exc}")
        return plan

    try:
        items = client.list_new_quiz_items(course.id, assignment_id)
    except CanvasError as exc:
        plan.errors.append(f"could not read the quiz's questions: {exc}")
        return plan

    questions, ignored = extract_quiz_questions(items)
    plan.quiz_kind = "new"
    plan.quiz_id = assignment_id
    return PendingQuizPlan(
        plan=plan,
        source_name=source_name,
        questions=questions,
        ignored=ignored,
        existing_by_name=existing_by_name,
        existing_published=existing_published,
    )


def _finish_quiz_plan(
    ui: Ui,
    plan: AssignmentPlan,
    source_name: str,
    questions: list[QuizQuestion],
    ignored: int,
    existing_by_name: dict[str, int],
    existing_published: dict[str, bool] | None,
    shared_settings: SharedQuizSettings | None = None,
) -> AssignmentPlan:
    if ignored:
        plan.warnings.append(f"{ignored} non-question/zero-point item(s) ignored")
    if not questions:
        plan.skipped_reason = "quiz has no gradable questions"
        plan.warnings.append("has no gradable questions — skipped")
        return plan

    signature = _quiz_question_signature(questions)
    if shared_settings is not None and signature in shared_settings.entries:
        _clos, selections = shared_settings.entries[signature]
        mappings = _mappings_from_selections(questions, selections)
        plan.warnings.append(
            "reused the shared CLO settings from an earlier identical quiz"
        )
    else:
        mappings, clos, selections = prompt_quiz_mapping(ui, source_name, questions)
        if shared_settings is not None and mappings:
            shared_settings.entries[signature] = (clos, selections)
    if not mappings:
        plan.skipped_reason = "no quiz question mapped to a CLO"
        plan.warnings.append("no quiz question was mapped to a CLO — skipped")
        return plan

    all_clos: list[str] = []
    for mapping in mappings:
        for clo in mapping.shares:
            if clo not in all_clos:
                all_clos.append(clo)
    for variants in find_clo_variants(all_clos):
        plan.warnings.append(
            "possible duplicate CLO labels: " + ", ".join(f"'{v}'" for v in variants)
        )

    targets, name_warnings = build_quiz_targets(
        source_name, mappings, existing_by_name, existing_published
    )
    plan.warnings.extend(name_warnings)
    for target in targets:
        if target.existing_assignment_id is not None:
            plan.warnings.append(
                f"an assignment named '{target.name}' already exists "
                f"(#{target.existing_assignment_id}) — it will be reused"
            )
        if target.existing_assignment_id is not None and not target.published:
            plan.warnings.append(
                f"'{target.name}' is unpublished — it will be published before grading "
                "(Canvas only accepts grades on published assignments)"
            )
    plan.quiz_items = {mapping.item_id: mapping for mapping in mappings}
    plan.quiz_question_order = [question.item_id for question in questions]
    plan.targets = targets
    return plan


def prepare_classic_quiz_assignment(
    client: CanvasClient,
    course: CourseInfo,
    detail: dict[str, Any],
    existing_by_name: dict[str, int],
    existing_published: dict[str, bool] | None = None,
) -> AssignmentPlan | PendingQuizPlan:
    """Load a rubric-less Classic Quiz assignment."""
    assignment_id = int(detail.get("id") or 0)
    source_name = str(detail.get("name") or f"assignment {assignment_id}")
    plan = AssignmentPlan(course=course, assignment_id=assignment_id, assignment_name=source_name)
    try:
        quiz_id = int(detail.get("quiz_id"))
    except (TypeError, ValueError):
        plan.errors.append("assignment has an invalid quiz_id")
        return plan
    plan.quiz_kind = "classic"
    plan.quiz_id = quiz_id

    try:
        items = client.list_classic_quiz_questions(course.id, quiz_id)
    except CanvasError as exc:
        plan.errors.append(f"could not read the classic quiz's questions: {exc}")
        return plan

    questions, ignored = extract_classic_quiz_questions(items)
    return PendingQuizPlan(
        plan=plan,
        source_name=source_name,
        questions=questions,
        ignored=ignored,
        existing_by_name=existing_by_name,
        existing_published=existing_published,
    )


def _map_quiz_report_item_ids(
    plan: AssignmentPlan, report_rows: dict[int, list[QuizReportAttempt]]
) -> dict[str, str]:
    """Map New Quizzes report ItemIDs to the plan's quiz item ids."""
    report_ids: list[str] = []
    for attempts in report_rows.values():
        if attempts:
            report_ids = list(attempts[0].scores.keys())
            break
    if not report_ids:
        return {}
    aliases: dict[str, str] = {}
    for mapping in plan.quiz_items.values():
        aliases[mapping.item_id] = mapping.item_id
        if mapping.entry_id:
            aliases[mapping.entry_id] = mapping.item_id
    order = plan.quiz_question_order
    mapped: dict[str, str] = {}
    for index, report_id in enumerate(report_ids):
        if report_id in aliases:
            mapped[report_id] = aliases[report_id]
        elif index < len(order):
            mapped[report_id] = order[index]
        else:
            mapped[report_id] = report_id
    return mapped


def _choose_quiz_report_attempt(
    attempts: list[QuizReportAttempt], submission: dict[str, Any]
) -> QuizReportAttempt:
    if len(attempts) == 1:
        return attempts[0]
    try:
        recorded = float(submission.get("score"))
    except (TypeError, ValueError):
        recorded = None
    if recorded is not None:
        for attempt in reversed(attempts):
            score = attempt.overall_score
            if score is None:
                values = [v for v in attempt.scores.values() if v is not None]
                score = sum(values)
            if abs(score - recorded) <= 0.01:
                return attempt
    try:
        wanted_attempt = int(submission.get("attempt"))
    except (TypeError, ValueError):
        wanted_attempt = None
    for attempt in attempts:
        if wanted_attempt is not None and attempt.attempt == wanted_attempt:
            return attempt
    return attempts[-1]


def _quiz_report_item_results(
    attempt: QuizReportAttempt, item_id_map: dict[str, str]
) -> list[dict[str, Any]]:
    return [
        {
            "item_id": item_id_map.get(report_id, report_id),
            "position": index,
            "score": score,
        }
        for index, (report_id, score) in enumerate(attempt.scores.items(), start=1)
    ]


# --------------------------------------------------------------------------- #
# Execution
# --------------------------------------------------------------------------- #


def execute_plan(
    ui: Ui,
    client: CanvasClient,
    plan: AssignmentPlan,
    *,
    dry_run: bool = False,
) -> None:
    """Create the CLO assignments and post the per-student totals.

    With ``dry_run=True`` nothing is written to Canvas: the submissions are
    still fetched and scored so the summary can show projected numbers.
    """
    stats = plan.stats
    if not plan.is_processable:
        return

    course_id = plan.course.id

    # 1. resolve/create the CLO assignments -------------------------------- #
    if dry_run:
        for target in plan.targets:
            target.action = (
                "would create" if target.existing_assignment_id is None else "would reuse"
            )
        live_targets = list(plan.targets)
    else:
        for target in plan.targets:
            if target.existing_assignment_id is not None:
                target.assignment_id = target.existing_assignment_id
                target.action = "reused"
                continue
            description = (
                f"<p>Auto-generated CLO breakdown of "
                f"<strong>{html.escape(plan.assignment_name)}</strong>. "
                f"The grade in this column is the total points a student earned for "
                f"<strong>{html.escape(target.clo)}</strong>.</p>"
            )
            data = {
                "assignment[name]": target.name,
                "assignment[submission_types][]": "none",
                "assignment[grading_type]": "points",
                "assignment[points_possible]": format_points(target.points_possible),
                "assignment[published]": "false",
                "assignment[omit_from_final_grade]": "false",
                "assignment[description]": description,
            }
            try:
                with ui.status(f"Creating '{target.name}' …"):
                    created = client.create_assignment(course_id, data)
            except CanvasError as exc:
                target.action = "failed"
                plan.errors.append(f"could not create '{target.name}': {exc}")
                continue
            target.assignment_id = int(created.get("id") or 0) or None
            target.action = "created" if target.assignment_id else "failed"
            if target.assignment_id is None:
                plan.errors.append(f"Canvas did not return an id for '{target.name}'")

        live_targets = [
            t for t in plan.targets if t.assignment_id and t.action in ("created", "reused")
        ]
        if not live_targets:
            plan.errors.append("no CLO assignment could be created — nothing was posted")
            return

    # 2. fetch submissions ------------------------------------------------- #
    try:
        with ui.status(f"Fetching graded submissions of '{plan.assignment_name}' …"):
            submissions = client.list_submissions(course_id, plan.assignment_id)
    except CanvasError as exc:
        plan.errors.append(f"could not fetch submissions: {exc}")
        return

    # 3. evaluate every submission ---------------------------------------- #
    posts: list[tuple[dict[str, Any], dict[str, float], str]] = []
    orphan: dict[str, int] = {}
    live_clos = {t.clo for t in live_targets}
    is_quiz = plan.is_quiz
    rubric_pattern = re.compile(plan.pattern) if not is_quiz and plan.pattern else None

    classic_report: dict[int, dict[str, float]] = {}
    classic_submissions: dict[int, list[dict[str, Any]]] = {}
    if is_quiz and plan.quiz_kind == "classic":
        quiz_id = plan.quiz_id or plan.assignment_id
        try:
            with ui.status(f"Reading quiz submissions of '{plan.assignment_name}' …"):
                raw_quiz_submissions = client.list_classic_quiz_submissions(course_id, quiz_id)
        except CanvasError as exc:
            plan.errors.append(f"could not read the classic quiz's submissions: {exc}")
            return
        for record in raw_quiz_submissions:
            try:
                uid = int(record.get("user_id"))
            except (TypeError, ValueError):
                continue
            classic_submissions.setdefault(uid, []).append(record)
        try:
            with ui.status(
                f"Generating the quiz analysis report for '{plan.assignment_name}' …"
            ):
                report_csv = client.fetch_classic_quiz_report_csv(course_id, quiz_id)
        except CanvasError as exc:
            plan.errors.append(f"could not get the quiz analysis report: {exc}")
            return
        classic_report = parse_classic_quiz_report(report_csv)
        if not classic_report:
            plan.warnings.append(
                "the quiz analysis report has no per-question student rows — "
                "no CLO grades can be computed"
            )

    new_quiz_report_rows: dict[int, list[QuizReportAttempt]] | None = None
    new_quiz_report_map: dict[str, str] = {}
    new_quiz_report_tried = False
    new_quiz_report_failed: str | None = None

    for submission in submissions:
        if not isinstance(submission, dict):
            continue
        student = submission.get("user") if isinstance(submission.get("user"), dict) else {}
        name = str(student.get("name") or f"user {submission.get('user_id')}")
        if is_quiz:
            if submission.get("excused"):
                stats.skipped_excused += 1
                continue
            if submission.get("workflow_state") != "graded":
                stats.skipped_ungraded += 1
                continue
            if plan.quiz_kind == "classic":
                try:
                    uid = int(submission.get("user_id"))
                except (TypeError, ValueError):
                    uid = None
                scores = classic_report.get(uid) if uid is not None else None
                if scores is None:
                    stats.graded_submissions += 1
                    stats.skipped_no_items += 1
                    plan.warnings.append(
                        f"skipped {name}: no per-question scores in the quiz report"
                    )
                    continue
                item_results = [
                    {"item_id": qid, "position": index, "score": score}
                    for index, (qid, score) in enumerate(scores.items(), start=1)
                ]
                records = classic_submissions.get(uid, []) if uid is not None else []
                complete = [
                    r
                    for r in records
                    if str(r.get("workflow_state") or "").lower() == "complete"
                ]
                chosen = complete[-1] if complete else (records[-1] if records else None)
                fudge = chosen.get("fudge_points") if isinstance(chosen, dict) else 0.0
                state = (
                    str(chosen.get("workflow_state") or "").lower()
                    if isinstance(chosen, dict)
                    else ""
                )
                pending_review = bool(chosen) and state != "complete"
                evaluation = evaluate_quiz_submission(
                    submission,
                    plan.quiz_items,
                    item_results,
                    fudge_points=fudge,
                    pending_review=pending_review,
                )
            else:
                canvas_submission_id = submission.get("id")
                try:
                    submission_id = int(canvas_submission_id)
                except (TypeError, ValueError):
                    submission_id = None
                if submission_id is None:
                    stats.graded_submissions += 1
                    stats.skipped_no_items += 1
                    plan.warnings.append(
                        f"skipped {name}: Canvas submission has no id — cannot read quiz items"
                    )
                    continue
                use_report = False
                try:
                    quiz_submission = client.get_new_quiz_submission(
                        course_id, plan.assignment_id, submission_id
                    )
                    item_results = client.list_new_quiz_item_results(
                        course_id, plan.assignment_id, submission_id
                    )
                except CanvasAPIError as exc:
                    if exc.status in (404, 405):
                        use_report = True
                        if not new_quiz_report_tried:
                            new_quiz_report_tried = True
                            try:
                                with ui.status(
                                    f"Generating the New Quizzes analysis report for "
                                    f"'{plan.assignment_name}' …"
                                ):
                                    report_csv = client.fetch_new_quiz_report_csv(
                                        course_id, plan.assignment_id
                                    )
                                new_quiz_report_rows = parse_new_quiz_student_analysis(
                                    report_csv
                                )
                                new_quiz_report_map = _map_quiz_report_item_ids(
                                    plan, new_quiz_report_rows
                                )
                                plan.warnings.append(
                                    "New Quizzes submission endpoints are unavailable — "
                                    "used the Student Analysis report for per-question scores"
                                )
                                plan.warnings.append(
                                    "the Student Analysis report does not expose fudge "
                                    "points — submissions with fudge adjustments are skipped"
                                )
                                if not new_quiz_report_rows:
                                    plan.warnings.append(
                                        "the New Quizzes analysis report has no student rows"
                                    )
                            except CanvasError as report_exc:
                                new_quiz_report_failed = str(report_exc)
                                plan.errors.append(
                                    "could not get the New Quizzes analysis report: "
                                    + new_quiz_report_failed
                                )
                    else:
                        stats.graded_submissions += 1
                        stats.skipped_no_items += 1
                        plan.warnings.append(
                            f"skipped {name}: could not read quiz responses: {exc}"
                        )
                        continue
                except CanvasError as exc:
                    stats.graded_submissions += 1
                    stats.skipped_no_items += 1
                    plan.warnings.append(f"skipped {name}: could not read quiz responses: {exc}")
                    continue
                if use_report:
                    if new_quiz_report_rows is None:
                        stats.graded_submissions += 1
                        stats.skipped_no_items += 1
                        plan.warnings.append(
                            f"skipped {name}: could not read quiz responses "
                            f"({new_quiz_report_failed or 'no report'})"
                        )
                        continue
                    try:
                        uid = int(submission.get("user_id"))
                    except (TypeError, ValueError):
                        uid = None
                    attempts = new_quiz_report_rows.get(uid) if uid is not None else None
                    if not attempts:
                        stats.graded_submissions += 1
                        stats.skipped_no_items += 1
                        plan.warnings.append(
                            f"skipped {name}: no quiz attempt in the Student Analysis report"
                        )
                        continue
                    chosen_attempt = _choose_quiz_report_attempt(attempts, submission)
                    item_results = _quiz_report_item_results(
                        chosen_attempt, new_quiz_report_map
                    )
                    fudge = 0.0
                    pending_review = False
                else:
                    authoritative = (
                        quiz_submission.get("authoritative_result")
                        if isinstance(quiz_submission.get("authoritative_result"), dict)
                        else {}
                    )
                    fudge = authoritative.get("fudge_points")
                    auth_status = str(authoritative.get("status") or "").lower()
                    top_status = str(quiz_submission.get("status") or "").lower()
                    pending_review = bool(
                        authoritative.get("requires_additional_review")
                    ) or (
                        auth_status not in ("", "graded")
                        or top_status in ("needs_grading", "pending_review")
                    )
                evaluation = evaluate_quiz_submission(
                    submission,
                    plan.quiz_items,
                    item_results,
                    fudge_points=fudge,
                    pending_review=pending_review,
                )
        else:
            assert rubric_pattern is not None
            evaluation = evaluate_submission(submission, plan.mapping, rubric_pattern)
        if evaluation.status == "ungraded":
            stats.skipped_ungraded += 1
            continue
        if evaluation.status == "excused":
            stats.skipped_excused += 1
            continue
        stats.graded_submissions += 1
        if evaluation.status == "no_rubric":
            stats.skipped_no_rubric += 1
            plan.warnings.append(f"skipped {name}: {evaluation.warnings[0]}")
            continue
        if evaluation.status == "no_items":
            stats.skipped_no_items += 1
            plan.warnings.append(
                f"skipped {name}: {'; '.join(evaluation.warnings) or 'no quiz item results'}"
            )
            continue
        if evaluation.status == "pending_items":
            stats.skipped_pending += 1
            plan.warnings.append(
                f"skipped {name}: {'; '.join(evaluation.warnings) or 'quiz items not graded yet'}"
            )
            continue
        if evaluation.status == "score_mismatch":
            stats.skipped_score_mismatch += 1
            plan.warnings.append(f"skipped {name}: {evaluation.warnings[0]}")
            continue
        if evaluation.status == "no_mapped_criteria":
            stats.skipped_no_clo += 1
            plan.warnings.append(
                f"skipped {name}: {'; '.join(evaluation.warnings) or 'no CLO points'}"
            )
            continue
        if evaluation.penalty_applied:
            stats.late_penalties += 1
            stats.late_penalty_points += evaluation.penalty_applied
        if evaluation.fudge_applied:
            stats.fudge_adjustments += 1
            stats.fudge_points += evaluation.fudge_applied
        for warning in evaluation.warnings:
            plan.warnings.append(f"{name}: {warning}")
        for clo in evaluation.totals:
            if clo not in live_clos:
                orphan[clo] = orphan.get(clo, 0) + 1
        posts.append((submission, evaluation.totals, name))

    if orphan:
        plan.warnings.append(
            "no CLO assignment available to post to for "
            + ", ".join(
                f"'{clo}' ({count} submission(s))" for clo, count in sorted(orphan.items())
            )
            + " — those points were not posted"
        )

    # 4. post grades (or project them on a dry run) ----------------------- #
    planned_posts = [
        (target, submission, name, points)
        for submission, totals, name in posts
        for target in live_targets
        if (points := totals.get(target.clo)) is not None
    ]
    if not planned_posts:
        plan.warnings.append("no grades to post")
        return

    if dry_run:
        for target, _submission, _name, points in planned_posts:
            stats.grades_posted += 1
            target.students_graded += 1
            target.points_posted += float(points)
        return

    # Canvas rejects grades on unpublished assignments (403 "This assignment is
    # still unpublished"), so publish each target once, before grading it.
    publish_failed: set[int] = set()
    for target in live_targets:
        if target.published or not any(t is target for t, *_ in planned_posts):
            continue
        try:
            with ui.status(f"Publishing '{target.name}' …"):
                client.update_assignment(
                    course_id,
                    int(target.assignment_id),
                    {"assignment[published]": "true"},
                )
        except CanvasError as exc:
            publish_failed.add(id(target))
            plan.errors.append(
                f"could not publish '{target.name}' — no grades were posted to it "
                f"(Canvas only accepts grades on published assignments): {exc}"
            )
            continue
        target.published = True
        target.published_by_tool = True
        plan.warnings.append(
            f"published '{target.name}' — Canvas only accepts grades on published assignments"
        )

    posts_for_grading = [p for p in planned_posts if id(p[0]) not in publish_failed]
    stats.grades_failed += len(planned_posts) - len(posts_for_grading)
    if not posts_for_grading:
        return

    # 5. post every grade of one assignment in a single request, then verify
    #    against what Canvas actually stores (one bulk request per assignment
    #    instead of one request per student).
    by_target: dict[int, tuple[CloTarget, list[tuple[dict[str, Any], str, float]]]] = {}
    for target, submission, name, points in posts_for_grading:
        _t, entries = by_target.setdefault(id(target), (target, []))
        entries.append((submission, name, points))

    for target, entries in by_target.values():
        grades = {int(sub.get("user_id")): float(points) for sub, _name, points in entries}
        try:
            with ui.status(f"Posting {len(grades)} grade(s) to '{target.name}' …"):
                progress = client.bulk_post_grades(course_id, int(target.assignment_id), grades)
        except CanvasError as exc:
            if getattr(exc, "status", None) in (404, 405):
                plan.warnings.append(
                    f"bulk grading is not available on this Canvas ({exc}) — "
                    f"falling back to one request per student for '{target.name}'"
                )
                _post_grades_individually(
                    ui, client, course_id, target, entries, plan, stats
                )
                continue
            stats.grades_failed += len(entries)
            plan.errors.append(f"could not post grades to '{target.name}': {exc}")
            continue

        progress_id = progress.get("id")
        if progress_id is not None:
            with ui.status(f"Waiting for Canvas to apply the grades on '{target.name}' …"):
                final = client.wait_for_progress(int(progress_id))
            if final is None:
                plan.warnings.append(
                    f"Canvas is still applying the grades on '{target.name}' — "
                    "verify them in the gradebook later"
                )
            elif str(final.get("workflow_state")) == "failed" and final.get("message"):
                plan.warnings.append(
                    f"Canvas reported a problem on '{target.name}': {final['message']}"
                )

        # Verify: read back what Canvas stores, so the summary reflects reality
        # even when Canvas silently skips students (e.g. inactive enrollments).
        try:
            with ui.status(f"Verifying grades on '{target.name}' …"):
                actual = client.list_submission_scores(course_id, int(target.assignment_id))
        except CanvasError as exc:
            plan.warnings.append(f"could not verify the grades on '{target.name}': {exc}")
            actual = {}

        if actual:
            by_name = {int(sub.get("user_id")): name for sub, name, _p in entries}
            for user_id, points in grades.items():
                got = actual.get(user_id)
                if got is not None and abs(got - points) <= 0.01:
                    stats.grades_posted += 1
                    target.students_graded += 1
                    target.points_posted += points
                else:
                    stats.grades_failed += 1
                    shown = format_points(got) if got is not None else "no score"
                    plan.errors.append(
                        f"{by_name.get(user_id, f'user {user_id}')}: {target.clo} = "
                        f"{format_points(points)} is not in Canvas (it shows {shown}) — "
                        "the student may not be assignable to this assignment "
                        "(inactive/rejected enrollment)"
                    )
        else:
            # verification unavailable — trust the submission and say so
            stats.grades_posted += len(grades)
            target.students_graded += len(grades)
            target.points_posted += sum(grades.values())


def _post_grades_individually(
    ui: Ui,
    client: CanvasClient,
    course_id: int,
    target: CloTarget,
    entries: list[tuple[dict[str, Any], str, float]],
    plan: AssignmentPlan,
    stats: AssignmentRunStats,
) -> None:
    """Fallback for Canvas servers without the bulk grading endpoint."""
    with ui.progress(len(entries), f"Posting grades to '{target.name}'") as tick:
        for submission, name, points in entries:
            try:
                client.post_grade(
                    course_id, int(target.assignment_id), int(submission.get("user_id")), points
                )
            except (CanvasError, TypeError, ValueError) as exc:
                stats.grades_failed += 1
                plan.errors.append(
                    f"could not post {target.clo} = {format_points(points)} for {name}: {exc}"
                )
            else:
                stats.grades_posted += 1
                target.students_graded += 1
                target.points_posted += float(points)
            tick()


# --------------------------------------------------------------------------- #
# Pipeline
# --------------------------------------------------------------------------- #


def run(ui: Ui, args: argparse.Namespace, report: RunReport | None = None) -> int:
    ui.banner()
    if report is None:
        report = RunReport()
    report.dry_run = bool(args.dry_run)

    ui.step(1, 5, "Connect to Canvas")
    connection = connect(ui, args)
    if connection is None:
        ui.warn("Aborted.")
        return 1
    client, me = connection
    with client:
        report.base_url = client.base_url
        report.user = str(me.get("name") or me.get("id") or "")
        ui.ok(f"Signed in as {report.user or 'unknown user'} on {client.base_url}")

        ui.step(2, 5, "Select courses")
        try:
            with ui.status("Fetching your courses …"):
                courses = client.list_courses()
        except CanvasError as exc:
            ui.error(f"Could not list your courses: {exc}")
            return 1
        if not courses:
            ui.error("No active courses found for this account.")
            return 1
        hidden = [c for c in courses if c.archived]
        selectable = courses if args.all_courses else [c for c in courses if not c.archived]
        if hidden and not args.all_courses:
            ui.info(
                f"{len(selectable)} active course(s) found — {len(hidden)} archived/concluded "
                "course(s) hidden (use --all-courses to include them)"
            )
        else:
            ui.info(f"{len(selectable)} course(s) found")

        def course_title(course: CourseInfo) -> str:
            bits = [course.label]
            if course.term:
                bits.append(f"— {course.term}")
            if course.archived:
                bits.append("[archived]")
            elif course.workflow_state == "unpublished":
                bits.append("[unpublished]")
            return " ".join(bits)

        course_ids = ui.checkbox(
            "Which course(s) do you want to process?",
            [(course_title(c), c.id) for c in selectable],
        )
        selected_courses = [c for c in selectable if c.id in set(course_ids)]
        if not selected_courses:
            ui.warn("No courses selected — nothing to do.")
            return 0

        ui.step(3, 5, "Select assignments")
        work: list[tuple[CourseInfo, dict[str, Any], dict[str, int], dict[str, bool]]] = []
        for course in selected_courses:
            try:
                with ui.status(f"Fetching assignments of {course.label} …"):
                    assignments = client.list_assignments(course.id)
            except CanvasError as exc:
                report.errors.append(f"{course.label}: could not list assignments: {exc}")
                continue
            if not assignments:
                ui.warn(f"{course.label} has no assignments.")
                continue
            existing_by_name: dict[str, int] = {}
            existing_published: dict[str, bool] = {}
            choices: list[tuple[str, Any]] = []
            for item in assignments:
                name = str(item.get("name") or f"assignment {item.get('id')}")
                existing_by_name.setdefault(name, int(item.get("id") or 0))
                existing_published.setdefault(name, bool(item.get("published")))
                points = item.get("points_possible")
                marker = "  ✓ rubric" if item.get("rubric") else ""
                choices.append(
                    (
                        f"{name}  ·  {format_points(points)} pts  ·  "
                        f"#{item.get('id')}{marker}",
                        item.get("id"),
                    )
                )
            picked = ui.checkbox(f"Which assignment(s) in {course.label}?", choices)
            by_id = {int(a.get("id") or 0): a for a in assignments}
            for assignment_id in picked:
                item = by_id.get(int(assignment_id))
                if item is not None:
                    work.append((course, item, existing_by_name, existing_published))
        if not work:
            ui.warn("No assignments selected — nothing to do.")
            return 0

        ui.step(4, 5, "Review plan")
        prepared: list[AssignmentPlan | PendingQuizPlan] = []
        known_patterns: list[str] = []
        for course, item, existing_by_name, existing_published in work:
            assignment_id = int(item.get("id") or 0)
            try:
                with ui.status(f"Reading rubric of '{item.get('name')}' …"):
                    detail = client.get_assignment(course.id, assignment_id)
            except CanvasError as exc:
                plan = AssignmentPlan(
                    course=course,
                    assignment_id=assignment_id,
                    assignment_name=str(item.get("name")),
                )
                plan.errors.append(f"could not read the assignment: {exc}")
                prepared.append(plan)
                continue
            if detail.get("rubric"):
                assignment_pattern = choose_pattern(
                    ui,
                    str(item.get("name") or f"assignment {assignment_id}"),
                    known_patterns,
                    args,
                    detail.get("rubric") if isinstance(detail.get("rubric"), list) else [],
                )
                prepared.append(
                    plan_assignment(
                        course, detail, assignment_pattern, existing_by_name, existing_published
                    )
                )
            elif detail.get("quiz_id"):
                prepared.append(
                    prepare_classic_quiz_assignment(
                        client, course, detail, existing_by_name, existing_published
                    )
                )
            else:
                prepared.append(
                    prepare_quiz_assignment(
                        client, course, detail, existing_by_name, existing_published
                    )
                )

        # Verify which selected quiz assignments are identical and offer to group them.
        quiz_groups: dict[
            tuple[tuple[str, float, str], ...], list[PendingQuizPlan]
        ] = {}
        for entry in prepared:
            if isinstance(entry, PendingQuizPlan) and entry.questions:
                key = _quiz_question_signature(entry.questions)
                quiz_groups.setdefault(key, []).append(entry)
        suggestions = [group for group in quiz_groups.values() if len(group) >= 2]
        if suggestions:
            render_group_suggestions(
                ui,
                [
                    [
                        (
                            pending.plan.course.label,
                            pending.plan.assignment_name,
                            len(pending.questions),
                            sum(q.points_possible for q in pending.questions),
                        )
                        for pending in group
                    ]
                    for group in suggestions
                ],
            )
            for index, group in enumerate(suggestions, start=1):
                if ui.confirm(
                    f"Group suggestion {index} ({len(group)} identical assignments) "
                    "and use the same CLO settings?",
                    default=True,
                ):
                    shared_settings = SharedQuizSettings()
                    for pending in group:
                        pending.shared_settings = shared_settings

        report.plans = []
        for entry in prepared:
            if isinstance(entry, PendingQuizPlan):
                plan = _finish_quiz_plan(
                    ui,
                    entry.plan,
                    entry.source_name,
                    entry.questions,
                    entry.ignored,
                    entry.existing_by_name,
                    entry.existing_published,
                    entry.shared_settings,
                )
            else:
                plan = entry
            report.plans.append(plan)

        report.pattern = " | ".join(
            dict.fromkeys(p.pattern for p in report.plans if p.pattern)
        )
        processable = [p for p in report.plans if p.is_processable]
        if not processable:
            ui.error("None of the selected assignments has a usable rubric — nothing to do.")
            render_summary(ui, report)
            return 2
        render_plan(ui, report.plans)

        if args.dry_run:
            for plan in report.plans:
                execute_plan(ui, client, plan, dry_run=True)
            render_summary(ui, report)
            ui.console.print(
                Panel(
                    "Dry run only — no assignments were created and no grades were posted. "
                    "Student counts and points above are projections.",
                    border_style="yellow",
                    box=box.ROUNDED,
                )
            )
            return 0

        new_count = sum(
            1 for p in processable for t in p.targets if t.existing_assignment_id is None
        )
        reuse_count = sum(
            1 for p in processable for t in p.targets if t.existing_assignment_id is not None
        )
        if not args.yes:
            message = (
                f"Create {new_count} assignment(s)"
                + (f", reuse {reuse_count}" if reuse_count else "")
                + " and post per-student CLO grades? Note: Canvas only accepts grades on "
                "published assignments, so each CLO assignment will be published as it is "
                "graded (hide results from students with a manual grade posting policy)."
            )
            if not ui.confirm(message, default=True):
                ui.warn("Aborted before any change was made.")
                return 0

        ui.step(5, 5, "Apply changes")
        for plan in report.plans:
            execute_plan(ui, client, plan)

        render_summary(ui, report)
        has_errors = bool(report.errors) or any(p.errors for p in report.plans)
        return 2 if has_errors else 0


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="canvas-split-assignment",
        description=(
            "Split rubric-graded Canvas assignments into one 'No Submission' "
            "assignment per CLO and post per-student CLO totals."
        ),
    )
    parser.add_argument("--url", help="Canvas base URL (skips the prompt)")
    parser.add_argument("--token", help="Canvas API access token (skips the prompt)")
    parser.add_argument(
        "--pattern", help="Regex capturing the CLO in a rubric criterion (skips the prompt)"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="build and show the plan without creating assignments or posting grades",
    )
    parser.add_argument(
        "--all-courses",
        action="store_true",
        help="also list archived/concluded courses (hidden by default)",
    )
    parser.add_argument("--yes", action="store_true", help="skip the final confirmation prompt")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    ui = Ui()
    try:
        return run(ui, args)
    except KeyboardInterrupt:
        ui.console.print("\n[yellow]Cancelled — no further changes were made.[/]")
        return 130
    except (EOFError, OSError):
        ui.console.print(
            "\n[yellow]Input closed — this tool needs an interactive terminal "
            "for its prompts.[/]"
        )
        return 130
