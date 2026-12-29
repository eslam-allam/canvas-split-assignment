"""Pure scoring and CLO-mapping logic (no I/O, fully unit-testable)."""

from __future__ import annotations

import csv
import html
import io
import re
from collections.abc import Sequence
from typing import Any

from .models import (
    CloTarget,
    CriterionClo,
    QuizMapping,
    QuizQuestion,
    QuizReportAttempt,
    SubmissionEvaluation,
)

#: |score - rubric_total| above this is treated as "grade adjusted outside the rubric".
SCORE_MATCH_TOLERANCE = 0.01

#: Canvas' default maximum assignment name length.
MAX_NAME_LENGTH = 255


# --------------------------------------------------------------------------- #
# CLO extraction
# --------------------------------------------------------------------------- #


def extract_clo(pattern: re.Pattern[str], text: str | None) -> str | None:
    """Return the CLO captured by *pattern* inside *text*, if any."""
    if not text:
        return None
    match = pattern.search(text)
    if match is None:
        return None
    if match.groups() and match.group(1) is not None:
        value = match.group(1)
    else:
        value = match.group(0)
    value = (value or "").strip()
    return value or None


def _criterion_texts(criterion: dict[str, Any]) -> list[str]:
    """Description-ish texts of a rubric criterion, most specific first."""
    texts: list[str] = []
    for key in ("description", "long_description"):
        value = criterion.get(key)
        if isinstance(value, str) and value.strip():
            texts.append(value.strip())
    return texts


def _assessment_texts(entry: dict[str, Any]) -> list[str]:
    """Description-ish texts of a graded rubric assessment entry."""
    texts = _criterion_texts(entry)
    nested = entry.get("criterion")
    if isinstance(nested, dict):
        texts.extend(_criterion_texts(nested))
    return texts


def build_clo_mapping(
    criteria: Sequence[dict[str, Any]], pattern: re.Pattern[str]
) -> tuple[list[CriterionClo], list[str]]:
    """Map every rubric criterion to a CLO.

    Returns the mapped criteria and the descriptions of criteria the pattern
    could not match (those are excluded from the CLO totals).
    """
    mapped: list[CriterionClo] = []
    unmatched: list[str] = []
    for criterion in criteria or []:
        raw_id = criterion.get("id")
        criterion_id = "" if raw_id is None else str(raw_id)
        texts = _criterion_texts(criterion)
        display = re.sub(r"\s+", " ", texts[0] if texts else criterion_id) or criterion_id
        clo = None
        for text in texts:
            clo = extract_clo(pattern, text)
            if clo:
                break
        if not clo:
            unmatched.append(display)
            continue
        try:
            points = float(criterion.get("points") or 0.0)
        except (TypeError, ValueError):
            points = 0.0
        mapped.append(CriterionClo(criterion_id, clo, points, display))
    return mapped, unmatched


# --------------------------------------------------------------------------- #
# CLO targets
# --------------------------------------------------------------------------- #


def clo_assignment_name(source_name: str, clo: str) -> str:
    return f"{source_name} - [{clo}]"


def build_targets(
    source_name: str,
    mapped: Sequence[CriterionClo],
    existing_by_name: dict[str, int],
    existing_published: dict[str, bool] | None = None,
) -> tuple[list[CloTarget], list[str]]:
    """Group mapped criteria into one CloTarget per unique CLO."""
    warnings: list[str] = []
    existing_published = existing_published or {}
    ordered: dict[str, CloTarget] = {}
    for criterion in mapped:
        target = ordered.get(criterion.clo)
        if target is None:
            name = clo_assignment_name(source_name, criterion.clo)
            if len(name) > MAX_NAME_LENGTH:
                warnings.append(
                    f"assignment name '{name[:60]}...' exceeds {MAX_NAME_LENGTH} characters "
                    "and will be truncated"
                )
                name = name[:MAX_NAME_LENGTH]
            existing_id = existing_by_name.get(name)
            target = CloTarget(
                clo=criterion.clo,
                name=name,
                existing_assignment_id=existing_id,
                published=bool(existing_published.get(name)) if existing_id is not None else False,
            )
            ordered[criterion.clo] = target
        target.points_possible += criterion.points
        target.criteria_ids.append(criterion.criterion_id)
    return list(ordered.values()), warnings


def find_clo_variants(clos: Sequence[str]) -> list[list[str]]:
    """Groups of CLO labels that only differ in spacing/case (likely duplicates)."""
    groups: dict[str, list[str]] = {}
    for clo in clos:
        key = re.sub(r"\s+", "", clo).lower()
        groups.setdefault(key, [])
        if clo not in groups[key]:
            groups[key].append(clo)
    return [sorted(values) for values in groups.values() if len(values) > 1]


# --------------------------------------------------------------------------- #
# Per-submission scoring
# --------------------------------------------------------------------------- #


def score_assessment(
    assessment: dict[str, Any],
    mapping: dict[str, CriterionClo],
    pattern: re.Pattern[str],
) -> tuple[dict[str, float], list[str], int]:
    """Sum awarded rubric points per CLO.

    Criterion ids are resolved through the assignment's rubric mapping first;
    unknown ids fall back to running the CLO pattern over the graded rubric's
    own descriptions.  Returns (totals, warnings, fallback_count).
    """
    totals: dict[str, float] = {}
    warnings: list[str] = []
    fallback = 0
    for raw_id, entry in (assessment or {}).items():
        criterion_id = "" if raw_id is None else str(raw_id)
        if not isinstance(entry, dict):
            warnings.append(f"criterion '{criterion_id}' has a malformed rubric assessment")
            continue
        criterion = mapping.get(criterion_id)
        if criterion is not None:
            clo = criterion.clo
        else:
            clo = None
            for text in _assessment_texts(entry):
                clo = extract_clo(pattern, text)
                if clo:
                    break
            if clo:
                fallback += 1
        if not clo:
            warnings.append(
                f"criterion '{criterion_id}' matches no CLO (neither the rubric mapping "
                "nor the pattern) — its points are left out"
            )
            continue
        raw_points = entry.get("points")
        try:
            points = float(raw_points)
        except (TypeError, ValueError):
            points = 0.0
            warnings.append(
                f"criterion '{criterion_id}' ({clo}) has no usable points "
                f"({raw_points!r}) — counted as 0"
            )
        totals[clo] = totals.get(clo, 0.0) + points
    return totals, warnings, fallback


def _late_penalty(submission: dict[str, Any]) -> float:
    """Automatic late/missing-policy deduction applied to the score, if any."""
    try:
        value = float(submission.get("points_deducted") or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return value if value > 0.0 else 0.0


def apply_adjustment_evenly(
    totals: dict[str, float], delta: float
) -> tuple[dict[str, float], float]:
    """Spread a signed point adjustment evenly across the CLO totals.

    Returns ``(adjusted totals, per-CLO share)``.  A rounding remainder is put on
    the largest CLO so the adjusted totals always add up to the recorded grade.
    """
    if not totals:
        return {}, 0.0
    per_clo = delta / len(totals)
    adjusted = {clo: round(points + per_clo, 2) for clo, points in totals.items()}
    target_sum = round(sum(totals.values()) + delta, 2)
    residual = round(target_sum - sum(adjusted.values()), 2)
    if residual:
        biggest = max(adjusted, key=lambda clo: adjusted[clo])
        adjusted[biggest] = round(adjusted[biggest] + residual, 2)
    return adjusted, per_clo


def apply_penalty_evenly(totals: dict[str, float], penalty: float) -> tuple[dict[str, float], float]:
    """Spread a late penalty evenly across the CLO totals.

    Returns ``(adjusted totals, per-CLO share)``.  A rounding remainder is put on
    the largest CLO so the adjusted totals always add up to the recorded grade.
    """
    adjusted, per_clo = apply_adjustment_evenly(totals, -penalty)
    return adjusted, -per_clo


# --------------------------------------------------------------------------- #
# New Quizzes (item-based) mapping and scoring
# --------------------------------------------------------------------------- #


def strip_html(text: str) -> str:
    """Turn a question's HTML body into a single-line text snippet."""
    plain = re.sub(r"<[^>]+>", " ", text or "")
    plain = html.unescape(plain)
    return re.sub(r"\s+", " ", plain).strip()


def extract_quiz_questions(items: Sequence[dict[str, Any]]) -> tuple[list[QuizQuestion], int]:
    """Return the gradable New Quiz items plus a count of skipped non-questions."""
    questions: list[QuizQuestion] = []
    skipped = 0
    for index, item in enumerate(items or []):
        if not isinstance(item, dict):
            skipped += 1
            continue
        entry_type = str(item.get("entry_type") or "Item").strip().lower()
        try:
            points = float(item.get("points_possible") or 0.0)
        except (TypeError, ValueError):
            points = 0.0
        entry = item.get("entry") if isinstance(item.get("entry"), dict) else {}
        raw_id = item.get("id") or item.get("quiz_entry_id")
        # Only direct QuestionItems can be mapped; stimulus, BankEntry, and Bank
        # items have different shapes and are excluded.
        if entry_type != "item" or raw_id is None or points <= 0:
            skipped += 1
            continue
        try:
            position = int(item.get("position") or index + 1)
        except (TypeError, ValueError):
            position = index + 1
        title = str(entry.get("title") or f"Question {position}").strip()
        content = strip_html(str(entry.get("item_body") or ""))
        snippet = content
        if len(snippet) > 100:
            snippet = snippet[:97].rstrip() + "..."
        entry_id = entry.get("id")
        questions.append(
            QuizQuestion(
                item_id=str(raw_id),
                position=position,
                title=title or f"Question {position}",
                snippet=snippet,
                points_possible=points,
                entry_id=str(entry_id) if entry_id is not None else None,
                content_key=content,
            )
        )
    return questions, skipped


def extract_classic_quiz_questions(
    questions: Sequence[dict[str, Any]],
) -> tuple[list[QuizQuestion], int]:
    """Return the gradable Classic Quiz questions plus a count of skipped ones."""
    result: list[QuizQuestion] = []
    skipped = 0
    for index, question in enumerate(questions or []):
        if not isinstance(question, dict):
            skipped += 1
            continue
        question_type = str(question.get("question_type") or "").strip().lower()
        try:
            points = float(question.get("points_possible") or 0.0)
        except (TypeError, ValueError):
            points = 0.0
        raw_id = question.get("id")
        if question_type == "text_only_question" or raw_id is None or points <= 0:
            skipped += 1
            continue
        try:
            position = int(question.get("position") or index + 1)
        except (TypeError, ValueError):
            position = index + 1
        title = str(question.get("question_name") or f"Question {position}").strip()
        content = strip_html(str(question.get("question_text") or ""))
        snippet = content
        if len(snippet) > 100:
            snippet = snippet[:97].rstrip() + "..."
        result.append(
            QuizQuestion(
                item_id=str(raw_id),
                position=position,
                title=title or f"Question {position}",
                snippet=snippet,
                points_possible=points,
                content_key=content,
            )
        )
    return result, skipped


def parse_classic_quiz_report(csv_text: str) -> dict[int, dict[str, float]]:
    """Parse a Classic Quiz ``student_analysis`` CSV report.

    Returns ``{user_id: {question_id: earned_points}}``.  The report has
    alternating columns per question: ``"<question_id>: <question text>"``
    followed by the earned points for that question.
    """
    rows = list(csv.reader(io.StringIO(csv_text or "")))
    if len(rows) < 2:
        return {}
    header = [str(cell).lstrip("\ufeff").strip() for cell in rows[0]]
    lowered = [cell.lower() for cell in header]
    id_col = next((i for i, cell in enumerate(lowered) if cell == "id"), None)
    if id_col is None:
        return {}
    question_cols: dict[str, int] = {}
    for index, cell in enumerate(header):
        match = re.match(r"^(\d+)\s*:", cell)
        if match and index + 1 < len(header):
            question_cols[match.group(1)] = index + 1
    if not question_cols:
        return {}
    parsed: dict[int, dict[str, float]] = {}
    for row in rows[1:]:
        if len(row) <= id_col:
            continue
        try:
            user_id = int(str(row[id_col]).strip())
        except ValueError:
            continue
        scores: dict[str, float] = {}
        for question_id, col in question_cols.items():
            raw = row[col].strip() if col < len(row) else ""
            if not raw:
                scores[question_id] = 0.0
                continue
            try:
                scores[question_id] = float(raw)
            except ValueError:
                scores[question_id] = 0.0
        parsed[user_id] = scores
    return parsed


def parse_new_quiz_student_analysis(
    csv_text: str,
) -> dict[int, list[QuizReportAttempt]]:
    """Parse a New Quizzes ``student_analysis`` CSV report.

    Returns ``{user_id: [QuizReportAttempt, ...]}``.  The report has repeated
    question blocks headed ``ItemID``, ``ItemType``, question text,
    ``EarnedPoints`` and ``Status``, plus a leading student ``ID``/``Attempt``
    and a trailing ``OverallScore`` column.
    """
    rows = list(csv.reader(io.StringIO(csv_text or "")))
    if len(rows) < 2:
        return {}
    header = [str(cell).lstrip("\ufeff").strip() for cell in rows[0]]
    normalized = [re.sub(r"[^a-z0-9]", "", cell.lower()) for cell in header]
    id_col = next((i for i, cell in enumerate(normalized) if cell == "id"), None)
    if id_col is None:
        return {}
    attempt_col = next(
        (i for i, cell in enumerate(normalized) if cell == "attempt"), None
    )
    overall_col = next(
        (i for i, cell in enumerate(normalized) if cell == "overallscore"), None
    )
    item_starts = [i for i, cell in enumerate(normalized) if cell == "itemid"]
    if not item_starts:
        return {}
    earned_aliases = {"earnedpoints", "pointsearned", "points", "score"}
    blocks: list[tuple[int, int, int, int | None]] = []
    for pos, start in enumerate(item_starts):
        end = item_starts[pos + 1] if pos + 1 < len(item_starts) else len(header)
        earned_col = next(
            (i for i in range(start + 1, end) if normalized[i] in earned_aliases), None
        )
        status_col = next(
            (i for i in range(start + 1, end) if normalized[i] == "status"), None
        )
        if earned_col is not None:
            blocks.append((start, earned_col, status_col if status_col is not None else -1, pos))
    if not blocks:
        return {}

    def _cell(row: list[str], index: int | None) -> str:
        if index is None or index < 0 or index >= len(row):
            return ""
        return str(row[index]).strip()

    def _number(raw: str) -> float | None:
        raw = raw.strip()
        if not raw:
            return None
        try:
            return float(raw)
        except ValueError:
            return None

    parsed: dict[int, list[QuizReportAttempt]] = {}
    for row in rows[1:]:
        if len(row) <= id_col:
            continue
        try:
            user_id = int(_cell(row, id_col))
        except ValueError:
            continue
        scores: dict[str, float | None] = {}
        for start, earned_col, status_col, _pos in blocks:
            item_id = _cell(row, start)
            if not item_id:
                continue
            status = _cell(row, status_col).lower()
            if "not graded" in status or "notgraded" in status.replace(" ", ""):
                scores[item_id] = None
                continue
            earned = _number(_cell(row, earned_col))
            scores[item_id] = earned if earned is not None else 0.0
        attempt_value = _cell(row, attempt_col)
        try:
            attempt = int(attempt_value) if attempt_value else None
        except ValueError:
            attempt = None
        overall = _number(_cell(row, overall_col))
        parsed.setdefault(user_id, []).append(
            QuizReportAttempt(attempt=attempt, scores=scores, overall_score=overall)
        )
    return parsed


def build_quiz_targets(
    source_name: str,
    mappings: Sequence[QuizMapping],
    existing_by_name: dict[str, int],
    existing_published: dict[str, bool] | None = None,
) -> tuple[list[CloTarget], list[str]]:
    """Group weighted quiz-item mappings into one CloTarget per CLO."""
    warnings: list[str] = []
    existing_published = existing_published or {}
    ordered: dict[str, CloTarget] = {}
    for mapping in mappings:
        for clo, share in mapping.shares.items():
            target = ordered.get(clo)
            if target is None:
                name = clo_assignment_name(source_name, clo)
                if len(name) > MAX_NAME_LENGTH:
                    warnings.append(
                        f"assignment name '{name[:60]}...' exceeds {MAX_NAME_LENGTH} characters "
                        "and will be truncated"
                    )
                    name = name[:MAX_NAME_LENGTH]
                existing_id = existing_by_name.get(name)
                target = CloTarget(
                    clo=clo,
                    name=name,
                    existing_assignment_id=existing_id,
                    published=(
                        bool(existing_published.get(name)) if existing_id is not None else False
                    ),
                )
                ordered[clo] = target
            target.points_possible += mapping.points_possible * share
    for target in ordered.values():
        target.points_possible = round(target.points_possible, 2)
    return list(ordered.values()), warnings


def _quiz_result_lookup(
    item_results: Sequence[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[int, dict[str, Any]]]:
    by_id: dict[str, dict[str, Any]] = {}
    by_position: dict[int, dict[str, Any]] = {}
    for result in item_results:
        if not isinstance(result, dict):
            continue
        raw_id = result.get("item_id")
        if raw_id is not None:
            by_id[str(raw_id)] = result
        try:
            position = int(result.get("position"))
        except (TypeError, ValueError):
            position = None
        if position is not None:
            by_position.setdefault(position, result)
    return by_id, by_position


def evaluate_quiz_submission(
    submission: dict[str, Any],
    quiz_items: dict[str, QuizMapping],
    item_results: Sequence[dict[str, Any]],
    *,
    fudge_points: float = 0.0,
    pending_review: bool = False,
    tolerance: float = SCORE_MATCH_TOLERANCE,
) -> SubmissionEvaluation:
    """Split a New Quiz submission's item scores per CLO.

    Mirrors ``evaluate_submission``'s integrity rules: the recorded grade must
    equal the sum of all item results adjusted by any late penalty and fudge
    points.  Late penalties and fudge points are each spread evenly across the
    CLOs.  Any item result without a score skips the whole submission.
    """
    if submission.get("excused"):
        return SubmissionEvaluation(status="excused")
    if submission.get("workflow_state") != "graded":
        return SubmissionEvaluation(status="ungraded")
    if pending_review:
        return SubmissionEvaluation(
            status="pending_items",
            warnings=["quiz attempt is still being graded/reviewed — cannot split per CLO"],
        )

    results = [r for r in (item_results or []) if isinstance(r, dict)]
    if not results:
        return SubmissionEvaluation(
            status="no_items",
            warnings=["graded without quiz item results — cannot split per CLO"],
        )

    pending_positions: list[str] = []
    item_total = 0.0
    for result in results:
        raw_score = result.get("score")
        if raw_score is None:
            label = result.get("item_id") or result.get("position") or "?"
            pending_positions.append(str(label))
            continue
        try:
            item_total += float(raw_score)
        except (TypeError, ValueError):
            label = result.get("item_id") or result.get("position") or "?"
            pending_positions.append(str(label))
    if pending_positions:
        return SubmissionEvaluation(
            status="pending_items",
            warnings=[
                "some quiz question(s) are not graded yet ("
                + ", ".join(pending_positions)
                + ") — cannot split per CLO"
            ],
        )

    by_id, by_position = _quiz_result_lookup(results)
    totals: dict[str, float] = {}
    missing: list[str] = []
    for mapping in quiz_items.values():
        result = by_id.get(mapping.item_id)
        if result is None:
            result = by_position.get(mapping.position)
        if result is None:
            missing.append(f"{mapping.title} (item {mapping.item_id})")
            continue
        try:
            earned = float(result.get("score") or 0.0)
        except (TypeError, ValueError):
            earned = 0.0
        for clo, share in mapping.shares.items():
            totals[clo] = round(totals.get(clo, 0.0) + earned * share, 2)
    if missing:
        return SubmissionEvaluation(
            status="pending_items",
            warnings=[
                "no item result for " + ", ".join(missing) + " — cannot split per CLO"
            ],
        )
    if not totals:
        return SubmissionEvaluation(
            status="no_mapped_criteria",
            rubric_total=item_total,
            warnings=["no quiz question maps to a CLO"],
        )

    raw_score = submission.get("score")
    try:
        score = float(raw_score) if raw_score is not None else None
    except (TypeError, ValueError):
        score = None
    if score is None:
        return SubmissionEvaluation(
            status="score_mismatch",
            rubric_total=item_total,
            warnings=[
                f"is graded but has no score while the quiz items total "
                f"{format_points(item_total)} — the two cannot be reconciled"
            ],
        )

    def _as_float(value: Any) -> float:
        try:
            return float(value or 0.0)
        except (TypeError, ValueError):
            return 0.0

    penalty = _late_penalty(submission)
    fudge = _as_float(fudge_points)
    expected = item_total - penalty + fudge
    if abs(expected - score) <= tolerance:
        warnings: list[str] = []
        adjusted = dict(totals)
        penalty_per_clo = 0.0
        fudge_per_clo = 0.0
        if penalty > 0.0:
            adjusted, penalty_per_clo = apply_penalty_evenly(adjusted, penalty)
        if fudge:
            adjusted, fudge_per_clo = apply_adjustment_evenly(adjusted, fudge)
        negative = [
            f"{clo} {format_points(value)}" for clo, value in sorted(adjusted.items()) if value < 0
        ]
        if negative:
            bits = []
            if penalty > 0.0:
                bits.append(f"late penalty of {format_points(penalty)}")
            if fudge:
                bits.append(f"fudge points of {format_points(fudge)}")
            warnings.append(
                f"{' and '.join(bits) or 'adjustment'} leaves a negative CLO total "
                f"({', '.join(negative)})"
            )
        return SubmissionEvaluation(
            status="graded",
            totals=adjusted,
            rubric_total=item_total,
            score=score,
            warnings=warnings,
            penalty_applied=penalty,
            penalty_per_clo=penalty_per_clo,
            fudge_applied=fudge,
            fudge_per_clo=fudge_per_clo,
        )

    parts = [f"quiz items total {format_points(item_total)}"]
    if penalty > 0.0:
        parts.append(f"late penalty {format_points(penalty)}")
    if fudge:
        parts.append(f"fudge points {format_points(fudge)}")
    reason = (
        f"grade {format_points(score)} does not match the expected total "
        f"{format_points(expected)} ({', '.join(parts)}) — the grade was adjusted outside "
        "the quiz items (manual override, extra credit, ...)"
    )
    return SubmissionEvaluation(
        status="score_mismatch",
        rubric_total=item_total,
        score=score,
        warnings=[reason],
    )


def evaluate_submission(
    submission: dict[str, Any],
    mapping: dict[str, CriterionClo],
    pattern: re.Pattern[str],
    *,
    tolerance: float = SCORE_MATCH_TOLERANCE,
) -> SubmissionEvaluation:
    """Decide whether a submission can be split per CLO, and compute its totals.

    The recorded grade must equal the total of the rubric assessment (within
    *tolerance*); otherwise the CLO split would not reconcile with the gradebook
    and the submission is warned about and skipped.  One exception: when the
    grade is lower than the rubric total by exactly the automatic late/missing
    penalty, the penalty is spread evenly across the CLOs instead of skipping.
    """
    if submission.get("excused"):
        return SubmissionEvaluation(status="excused")
    if submission.get("workflow_state") != "graded":
        return SubmissionEvaluation(status="ungraded")

    assessment = submission.get("rubric_assessment")
    if not isinstance(assessment, dict) or not assessment:
        return SubmissionEvaluation(
            status="no_rubric",
            warnings=["graded without a rubric assessment — cannot split per CLO"],
        )

    rubric_total = 0.0
    for entry in assessment.values():
        if isinstance(entry, dict):
            try:
                rubric_total += float(entry.get("points") or 0.0)
            except (TypeError, ValueError):
                continue

    raw_score = submission.get("score")
    try:
        score = float(raw_score) if raw_score is not None else None
    except (TypeError, ValueError):
        score = None
    if score is None:
        return SubmissionEvaluation(
            status="score_mismatch",
            rubric_total=rubric_total,
            warnings=[
                f"is graded but has no score while the rubric totals "
                f"{format_points(rubric_total)} — the two cannot be reconciled"
            ],
        )

    totals, warnings, _fallback = score_assessment(assessment, mapping, pattern)
    if not totals:
        return SubmissionEvaluation(
            status="no_mapped_criteria",
            rubric_total=rubric_total,
            score=score,
            warnings=warnings or ["no rubric criterion maps to a CLO"],
        )

    gap = rubric_total - score
    if abs(gap) <= tolerance:
        return SubmissionEvaluation(
            status="graded",
            totals=totals,
            rubric_total=rubric_total,
            score=score,
            warnings=warnings,
        )

    penalty = _late_penalty(submission)
    if gap > tolerance and penalty > 0.0 and abs(gap - penalty) <= tolerance:
        # The grade is the rubric total minus the automatic late penalty:
        # keep the submission and spread the penalty evenly across the CLOs.
        adjusted, per_clo = apply_penalty_evenly(totals, gap)
        negative = [
            f"{clo} {format_points(value)}" for clo, value in sorted(adjusted.items()) if value < 0
        ]
        if negative:
            warnings = warnings + [
                f"late penalty of {format_points(gap)} leaves a negative CLO total "
                f"({', '.join(negative)})"
            ]
        return SubmissionEvaluation(
            status="graded",
            totals=adjusted,
            rubric_total=rubric_total,
            score=score,
            warnings=warnings,
            penalty_applied=gap,
            penalty_per_clo=per_clo,
        )

    if penalty > 0.0:
        reason = (
            f"grade {format_points(score)} does not match the rubric total "
            f"{format_points(rubric_total)}: the late penalty is {format_points(penalty)} but "
            f"the gap is {format_points(gap)}, so something besides the late penalty "
            "changed the grade"
        )
    else:
        reason = (
            f"grade {format_points(score)} does not match the rubric total "
            f"{format_points(rubric_total)} — the grade was adjusted outside the rubric "
            "(extra credit, manual override, ...)"
        )
    return SubmissionEvaluation(
        status="score_mismatch",
        rubric_total=rubric_total,
        score=score,
        warnings=[reason],
    )


# --------------------------------------------------------------------------- #
# Formatting
# --------------------------------------------------------------------------- #


def format_points(value: float | int | None) -> str:
    """Format a score for humans and for Canvas (``13``, ``13.5``, ``0``)."""
    if value is None:
        return "0"
    try:
        rounded = round(float(value), 2)
    except (TypeError, ValueError):
        return "0"
    if rounded == 0:
        return "0"
    return f"{rounded:.2f}".rstrip("0").rstrip(".")
