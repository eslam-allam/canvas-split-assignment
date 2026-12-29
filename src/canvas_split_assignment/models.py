"""Data structures shared across the tool."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class CourseInfo:
    id: int
    name: str
    code: str
    workflow_state: str = ""
    term: str | None = None
    concluded: bool = False

    @property
    def archived(self) -> bool:
        """A course the user would call archived: concluded or completed/deleted."""
        return self.concluded or self.workflow_state in ("completed", "deleted")

    @property
    def label(self) -> str:
        bits = [self.name]
        if self.code:
            bits.append(f"({self.code})")
        bits.append(f"#{self.id}")
        return " ".join(bits)


@dataclass(frozen=True)
class CriterionClo:
    """A rubric criterion bound to the CLO extracted from its description."""

    criterion_id: str
    clo: str
    points: float
    description: str


@dataclass(frozen=True)
class QuizQuestion:
    """A gradable New Quizzes item shown in the mapping prompts."""

    item_id: str
    position: int
    title: str
    snippet: str
    points_possible: float
    #: New Quizzes question-entry id (used by the Student Analysis report)
    entry_id: str | None = None
    #: full normalized question text, used to verify identical quizzes
    content_key: str = ""


@dataclass(frozen=True)
class QuizMapping:
    """A New Quiz item mapped to one or more CLOs with weights."""

    item_id: str
    position: int
    title: str
    points_possible: float
    #: CLO label -> share of the question's points (1.0 = full points; shares may
    #: exceed 1/n when a question gives full points to several CLOs).
    shares: dict[str, float]
    entry_id: str | None = None


@dataclass(frozen=True)
class QuizReportAttempt:
    """One student attempt row from a New Quizzes Student Analysis report."""

    attempt: int | None
    scores: dict[str, float | None]
    overall_score: float | None = None


@dataclass
class CloTarget:
    """One CLO assignment that will back a source assignment."""

    clo: str
    name: str
    points_possible: float = 0.0
    criteria_ids: list[str] = field(default_factory=list)
    existing_assignment_id: int | None = None
    #: Canvas published state (new targets start as drafts, reused ones come from the listing)
    published: bool = False
    # filled during execution
    assignment_id: int | None = None
    action: str = "planned"  # planned | created | reused | failed
    published_by_tool: bool = False
    students_graded: int = 0
    points_posted: float = 0.0


@dataclass
class AssignmentRunStats:
    graded_submissions: int = 0
    skipped_ungraded: int = 0
    skipped_excused: int = 0
    skipped_no_rubric: int = 0
    skipped_score_mismatch: int = 0
    skipped_no_clo: int = 0
    skipped_pending: int = 0
    skipped_no_items: int = 0
    late_penalties: int = 0
    late_penalty_points: float = 0.0
    fudge_adjustments: int = 0
    fudge_points: float = 0.0
    grades_posted: int = 0
    grades_failed: int = 0


@dataclass
class AssignmentPlan:
    course: CourseInfo
    assignment_id: int
    assignment_name: str
    targets: list[CloTarget] = field(default_factory=list)
    mapping: dict[str, CriterionClo] = field(default_factory=dict)
    #: non-empty for quiz assignments (keyed by quiz question/item id)
    quiz_items: dict[str, QuizMapping] = field(default_factory=dict)
    #: "new" (New Quizzes) or "classic" (Classic Quizzes)
    quiz_kind: str | None = None
    #: Classic Quizzes quiz id (New Quizzes use the assignment id)
    quiz_id: int | None = None
    #: rubric CLO regex chosen for this assignment (empty for quizzes)
    pattern: str = ""
    #: item ids of every gradable quiz question, in report order
    quiz_question_order: list[str] = field(default_factory=list)
    unmatched: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    skipped_reason: str | None = None
    stats: AssignmentRunStats = field(default_factory=AssignmentRunStats)

    @property
    def is_processable(self) -> bool:
        return self.skipped_reason is None and bool(self.targets)

    @property
    def is_quiz(self) -> bool:
        return bool(self.quiz_items)


@dataclass
class RunReport:
    dry_run: bool = False
    user: str = ""
    base_url: str = ""
    pattern: str = ""
    plans: list[AssignmentPlan] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


@dataclass
class SubmissionEvaluation:
    """Result of checking one submission against the rubric."""

    status: str  # graded | excused | ungraded | no_rubric | no_items | pending_items | score_mismatch | no_mapped_criteria
    totals: dict[str, float] = field(default_factory=dict)
    rubric_total: float = 0.0
    score: float | None = None
    warnings: list[str] = field(default_factory=list)
    #: late-penalty points that were spread evenly across `totals`
    penalty_applied: float = 0.0
    #: the per-CLO share of the penalty
    penalty_per_clo: float = 0.0
    #: fudge points (signed) that were spread evenly across `totals`
    fudge_applied: float = 0.0
    #: the per-CLO share of the fudge points
    fudge_per_clo: float = 0.0
