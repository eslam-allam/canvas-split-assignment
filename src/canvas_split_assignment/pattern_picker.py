"""Interactive rubric pattern picker and pure regex-generation helpers."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from prompt_toolkit import Application
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.styles import Style

from .scoring import format_points

_PAIRED_DELIMITERS = {"(": ")", "[": "]", "{": "}", "<": ">"}


@dataclass(frozen=True)
class CriterionView:
    number: int
    points: float
    texts: list[str]
    display_text: str
    spans: list[tuple[int, int]]


@dataclass(frozen=True)
class PreviewRow:
    number: int
    points: float
    text: str
    matched: bool
    captured: str | None = None
    span: tuple[int, int] | None = None


@dataclass
class PatternPickerState:
    criteria: list[CriterionView]
    selectable: list[CriterionView]
    criterion_index: int = 0
    span_index: int = 0
    phase: str = "pick"
    pattern: str = ""
    preview_rows: list[PreviewRow] = field(default_factory=list)

    @property
    def current_criterion(self) -> CriterionView:
        return self.selectable[self.criterion_index]

    @property
    def current_span(self) -> tuple[int, int]:
        return self.current_criterion.spans[self.span_index]

    def move_criterion(self, delta: int) -> None:
        self.criterion_index = max(
            0, min(len(self.selectable) - 1, self.criterion_index + delta)
        )
        self.span_index = 0

    def move_span(self, delta: int) -> None:
        spans = self.current_criterion.spans
        self.span_index = max(0, min(len(spans) - 1, self.span_index + delta))

    def accept_selection(self) -> None:
        criterion = self.current_criterion
        start, end = self.current_span
        self.pattern, self.preview_rows = choose_best_pattern(
            criterion.display_text,
            start,
            end,
            [view.texts for view in self.criteria],
            points=[view.points for view in self.criteria],
            numbers=[view.number for view in self.criteria],
        )
        self.phase = "preview"

    def back_to_pick(self) -> None:
        self.phase = "pick"

    @property
    def matched_count(self) -> int:
        return sum(1 for row in self.preview_rows if row.matched)


def _criterion_texts(criterion: dict[str, Any]) -> list[str]:
    texts: list[str] = []
    for key in ("description", "long_description"):
        value = criterion.get(key)
        if isinstance(value, str) and value.strip():
            texts.append(value)
    return texts


def candidate_spans(text: str) -> list[tuple[int, int]]:
    """Return likely CLO-code spans in a rubric criterion text."""
    if not text:
        return []
    prioritized: list[tuple[int, int]] = []

    # Codes wrapped in parentheses/brackets/braces, e.g. "(B1)" or "[A2]".
    for match in re.finditer(
        r"([\(\[\{<])\s*([A-Za-z][A-Za-z0-9._-]{0,20})\s*([\)\]\}>])", text
    ):
        inner = match.group(2)
        if any(ch.isdigit() for ch in inner) or len(inner) <= 4:
            prioritized.append(match.span(2))

    # CLO 1 / CLO1 style labels.
    for match in re.finditer(r"\bCLO\s*\d+(?:\.\d+)*\b", text, re.IGNORECASE):
        prioritized.append(match.span())

    # Short uppercase/numeric codes like A1, B2, CS1, OUT-2.
    for match in re.finditer(
        r"\b[A-Za-z]{1,5}[-_.]?\d+(?:\.\d+)*\b", text
    ):
        prioritized.append(match.span())

    spans: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()
    for start, end in sorted(prioritized):
        if start >= end:
            continue
        if any(not (end <= s or start >= e) for s, e in spans):
            continue
        if (start, end) in seen:
            continue
        seen.add((start, end))
        spans.append((start, end))

    if spans:
        return spans

    # Fallback: every alphanumeric word.
    return [match.span() for match in re.finditer(r"[A-Za-z0-9]+", text)]


def generalize_selection(selected: str) -> str:
    """Turn a highlighted sample like ``B1`` into a reusable regex body."""
    parts: list[str] = []
    index = 0
    while index < len(selected):
        char = selected[index]
        if char.isdigit():
            end = index + 1
            while end < len(selected) and selected[end].isdigit():
                end += 1
            parts.append(r"\d+")
            index = end
        elif char.isalpha():
            end = index + 1
            while end < len(selected) and selected[end].isalpha():
                end += 1
            run = selected[index:end]
            if len(run) == 1:
                if run.isupper():
                    parts.append("[A-Z]")
                elif run.islower():
                    parts.append("[a-z]")
                else:
                    parts.append("[A-Za-z]")
            else:
                parts.append(re.escape(run))
            index = end
        elif char.isspace():
            end = index + 1
            while end < len(selected) and selected[end].isspace():
                end += 1
            parts.append(r"\s*")
            index = end
        else:
            parts.append(re.escape(char))
            index += 1
    return "".join(parts)


def build_candidate_patterns(text: str, start: int, end: int) -> list[str]:
    """Build candidate regexes that capture the highlighted sample span."""
    selected = text[start:end]
    if not selected:
        return []
    body = generalize_selection(selected)
    group = f"({body})"
    candidates: list[str] = []
    before = text[start - 1] if start > 0 else ""
    after = text[end] if end < len(text) else ""
    closing = _PAIRED_DELIMITERS.get(before)
    if closing is not None and after == closing:
        candidates.append(re.escape(before) + group + re.escape(after))
    candidates.append(r"(?<![A-Za-z0-9])" + group + r"(?![A-Za-z0-9])")
    candidates.append(group)
    unique: list[str] = []
    for candidate in candidates:
        if candidate not in unique:
            unique.append(candidate)
    return unique


def preview_pattern(
    pattern: str,
    criteria_texts: list[list[str]],
    *,
    points: list[float] | None = None,
    numbers: list[int] | None = None,
) -> list[PreviewRow]:
    """Show what *pattern* captures across the rubric criteria."""
    try:
        compiled = re.compile(pattern)
    except re.error:
        return []
    rows: list[PreviewRow] = []
    for index, texts in enumerate(criteria_texts):
        number = numbers[index] if numbers is not None else index + 1
        point_value = points[index] if points is not None else 0.0
        matched = False
        captured: str | None = None
        span: tuple[int, int] | None = None
        display = texts[0] if texts else ""
        for text in texts:
            match = compiled.search(text)
            if match is None:
                continue
            if match.lastindex:
                group_index = 1
            else:
                group_index = 0
            start, end = match.span(group_index)
            captured = match.group(group_index)
            span = (start, end)
            display = text
            matched = True
            break
        rows.append(
            PreviewRow(
                number=number,
                points=point_value,
                text=display,
                matched=matched,
                captured=captured,
                span=span,
            )
        )
    return rows


def choose_best_pattern(
    text: str,
    start: int,
    end: int,
    criteria_texts: list[list[str]],
    *,
    points: list[float] | None = None,
    numbers: list[int] | None = None,
) -> tuple[str, list[PreviewRow]]:
    """Pick the generated pattern with the best rubric coverage."""
    candidates = build_candidate_patterns(text, start, end)
    best_pattern = candidates[0] if candidates else ""
    best_rows: list[PreviewRow] = []
    best_score = -1
    for candidate in candidates:
        rows = preview_pattern(
            candidate, criteria_texts, points=points, numbers=numbers
        )
        score = sum(1 for row in rows if row.matched)
        # Earlier candidates are more specific (e.g. include delimiters), so
        # only replace on a strictly better coverage score.
        if score > best_score:
            best_score = score
            best_pattern = candidate
            best_rows = rows
    return best_pattern, best_rows


def build_picker_state(rubric: list[dict[str, Any]]) -> PatternPickerState:
    views: list[CriterionView] = []
    selectable: list[CriterionView] = []
    for index, criterion in enumerate(rubric or [], start=1):
        if not isinstance(criterion, dict):
            continue
        texts = _criterion_texts(criterion)
        try:
            points = float(criterion.get("points") or 0.0)
        except (TypeError, ValueError):
            points = 0.0
        display_text = texts[0] if texts else ""
        spans: list[tuple[int, int]] = []
        for text in texts:
            spans = candidate_spans(text)
            if spans:
                display_text = text
                break
        view = CriterionView(
            number=index,
            points=points,
            texts=texts,
            display_text=display_text,
            spans=spans,
        )
        views.append(view)
        if spans:
            selectable.append(view)
    if not selectable:
        raise ValueError("This rubric has no selectable text to highlight.")
    return PatternPickerState(criteria=views, selectable=selectable)


_STYLE = Style.from_dict(
    {
        "header": "bold #5fd7ff",
        "help": "#a0a0a0",
        "hl": "reverse bold #00ffff",
        "ok": "bold #5fff5f",
        "bad": "bold #ff5f5f",
        "dim": "#808080",
        "pattern": "bold #ffff5f",
    }
)


def _pick_fragments(state: PatternPickerState) -> list[tuple[str, str]]:
    criterion = state.current_criterion
    text = criterion.display_text
    start, end = state.current_span
    fragments: list[tuple[str, str]] = [
        ("class:header", "New Quizzes CLO pattern picker\n"),
        (
            "class:help",
            "↑/↓ choose criterion · ←/→ highlight part · Enter preview · Esc cancel\n\n",
        ),
        (
            "class:header",
            f"Criterion {criterion.number} of {len(state.criteria)} · "
            f"{format_points(criterion.points)} pts · "
            f"highlight {state.span_index + 1}/{len(criterion.spans)}\n\n",
        ),
    ]
    fragments.append(("", text[:start]))
    fragments.append(("class:hl", text[start:end]))
    fragments.append(("", text[end:]))
    fragments.append(("", "\n\n"))
    fragments.append(
        (
            "class:help",
            "The highlighted part will be captured as the CLO; the regex is built automatically.",
        )
    )
    return fragments


def _preview_fragments(state: PatternPickerState) -> list[tuple[str, str]]:
    fragments: list[tuple[str, str]] = [
        ("class:header", "Generated pattern\n"),
        ("class:pattern", state.pattern + "\n\n"),
        (
            "class:header",
            f"Matched {state.matched_count}/{len(state.preview_rows)} criteria\n",
        ),
        (
            "class:help",
            "Enter accept · Backspace choose another highlight · Esc cancel\n\n",
        ),
    ]
    for row in state.preview_rows:
        mark = "✓" if row.matched else "✗"
        style = "class:ok" if row.matched else "class:bad"
        fragments.append((style, f"{mark} "))
        fragments.append(
            (
                "class:dim",
                f"{row.number:>2} · {format_points(row.points)} pts  ",
            )
        )
        if row.matched and row.span is not None:
            start, end = row.span
            before = re.sub(r"\s+", " ", row.text[:start]).strip()
            if len(before) > 100:
                before = "…" + before[-100:]
            captured = row.text[start:end]
            after = re.sub(r"\s+", " ", row.text[end:]).strip()
            if len(after) > 100:
                after = after[:100] + "…"
            fragments.append(("", before))
            fragments.append(("class:hl", captured))
            fragments.append(("", after))
        else:
            text = re.sub(r"\s+", " ", row.text).strip()
            if len(text) > 180:
                text = text[:180] + "…"
            fragments.append(("class:dim", text))
        fragments.append(("", "\n"))
    return fragments


def pick_pattern_interactive(rubric: list[dict[str, Any]]) -> str | None:
    """Run the interactive rubric picker; return the generated regex or None."""
    try:
        state = build_picker_state(rubric)
    except ValueError:
        return None

    bindings = KeyBindings()

    @bindings.add("up")
    def _up(event: Any) -> None:
        if state.phase == "pick":
            state.move_criterion(-1)
        event.app.invalidate()

    @bindings.add("down")
    def _down(event: Any) -> None:
        if state.phase == "pick":
            state.move_criterion(1)
        event.app.invalidate()

    @bindings.add("left")
    def _left(event: Any) -> None:
        if state.phase == "pick":
            state.move_span(-1)
        event.app.invalidate()

    @bindings.add("right")
    def _right(event: Any) -> None:
        if state.phase == "pick":
            state.move_span(1)
        event.app.invalidate()

    @bindings.add("enter")
    def _enter(event: Any) -> None:
        if state.phase == "pick":
            state.accept_selection()
            event.app.invalidate()
        else:
            event.app.exit(result=state.pattern)

    @bindings.add("backspace")
    def _back(event: Any) -> None:
        if state.phase == "preview":
            state.back_to_pick()
            event.app.invalidate()

    @bindings.add("escape")
    def _escape(event: Any) -> None:
        event.app.exit(result=None)

    @bindings.add("c-c")
    def _cancel(event: Any) -> None:
        event.app.exit(result=None)

    def _fragments() -> list[tuple[str, str]]:
        if state.phase == "pick":
            return _pick_fragments(state)
        return _preview_fragments(state)

    application: Application[str | None] = Application(
        layout=Layout(
            Window(
                FormattedTextControl(_fragments, show_cursor=False),
                wrap_lines=True,
                always_hide_cursor=True,
            )
        ),
        key_bindings=bindings,
        style=_STYLE,
        full_screen=True,
        mouse_support=False,
    )
    return application.run()
