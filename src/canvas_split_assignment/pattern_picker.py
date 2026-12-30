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

_DELIMITER_PAIRS = {"(": ")", "[": "]", "{": "}"}
_WORD_TOKEN_RE = re.compile(r"[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*")
_CODE_PATTERNS = (
    re.compile(r"\bCLO\s*\d+(?:\.\d+)*\b", re.IGNORECASE),
    re.compile(r"\b[A-Za-z]{1,5}[-_.]?\d+(?:\.\d+)*\b"),
)


@dataclass(frozen=True)
class Section:
    """A selectable outer section and its selectable inner tokens."""

    start: int
    end: int
    inner_spans: tuple[tuple[int, int], ...]


@dataclass(frozen=True)
class CriterionView:
    number: int
    points: float
    texts: list[str]
    display_text: str
    sections: list[Section]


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
    section_index: int = 0
    selection_start: int = 0
    selection_end: int = 0
    inner_index: int = 0
    phase: str = "section"  # section | inner | preview
    pattern: str = ""
    preview_rows: list[PreviewRow] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.selectable:
            self._sync_selection()

    @property
    def current_criterion(self) -> CriterionView:
        return self.selectable[self.criterion_index]

    @property
    def current_section(self) -> Section:
        text = self.current_criterion.display_text
        return Section(
            start=self.selection_start,
            end=self.selection_end,
            inner_spans=inner_spans_for_section(
                text, self.selection_start, self.selection_end
            ),
        )

    @property
    def current_inner_span(self) -> tuple[int, int]:
        return self.current_section.inner_spans[self.inner_index]

    @property
    def current_section_text(self) -> str:
        return self.current_criterion.display_text[
            self.selection_start : self.selection_end
        ]

    @property
    def current_inner_text(self) -> str:
        start, end = self.current_inner_span
        return self.current_criterion.display_text[start:end]

    @property
    def section_adjusted(self) -> bool:
        preset = self.current_criterion.sections[self.section_index]
        return (self.selection_start, self.selection_end) != (preset.start, preset.end)

    def _sync_selection(self) -> None:
        preset = self.current_criterion.sections[self.section_index]
        self.selection_start = preset.start
        self.selection_end = preset.end

    def move_criterion(self, delta: int) -> None:
        self.criterion_index = max(
            0, min(len(self.selectable) - 1, self.criterion_index + delta)
        )
        self.section_index = 0
        self.inner_index = 0
        self._sync_selection()

    def move_section(self, delta: int) -> None:
        sections = self.current_criterion.sections
        self.section_index = max(0, min(len(sections) - 1, self.section_index + delta))
        self.inner_index = 0
        self._sync_selection()

    def adjust_section(self, edge: str, grow: bool) -> None:
        text = self.current_criterion.display_text
        start, end = adjust_section_bounds(
            text, self.selection_start, self.selection_end, edge=edge, grow=grow
        )
        if (start, end) != (self.selection_start, self.selection_end):
            self.selection_start = start
            self.selection_end = end
            self.inner_index = 0

    def grow_left(self) -> None:
        self.adjust_section("left", True)

    def shrink_left(self) -> None:
        self.adjust_section("left", False)

    def grow_right(self) -> None:
        self.adjust_section("right", True)

    def shrink_right(self) -> None:
        self.adjust_section("right", False)

    def choose_section(self) -> None:
        self.inner_index = 0
        self.phase = "inner"

    def move_inner(self, delta: int) -> None:
        spans = self.current_section.inner_spans
        self.inner_index = max(0, min(len(spans) - 1, self.inner_index + delta))

    def confirm_inner(self) -> None:
        criterion = self.current_criterion
        section = self.current_section
        inner_start, inner_end = self.current_inner_span
        self.pattern, self.preview_rows = choose_best_pattern(
            criterion.display_text,
            section.start,
            section.end,
            inner_start,
            inner_end,
            [view.texts for view in self.criteria],
            points=[view.points for view in self.criteria],
            numbers=[view.number for view in self.criteria],
        )
        self.phase = "preview"

    # Compatibility aliases for programmatic callers.
    def accept_selection(self) -> None:
        self.confirm_inner()

    def back_to_section(self) -> None:
        self.phase = "section"

    def back_to_inner(self) -> None:
        self.phase = "inner"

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


def _word_tokens(text: str, start: int = 0, end: int | None = None) -> list[tuple[int, int]]:
    end = len(text) if end is None else end
    return [
        (match.start() + start, match.end() + start)
        for match in _WORD_TOKEN_RE.finditer(text[start:end])
    ]


def _code_spans(text: str, start: int = 0, end: int | None = None) -> list[tuple[int, int]]:
    end = len(text) if end is None else end
    segment = text[start:end]
    spans: list[tuple[int, int]] = []
    for pattern in _CODE_PATTERNS:
        for match in pattern.finditer(segment):
            span = (match.start() + start, match.end() + start)
            if span not in spans:
                spans.append(span)
    spans.sort()
    return spans


def inner_spans_for_section(
    text: str, section_start: int, section_end: int
) -> tuple[tuple[int, int], ...]:
    """All selectable inner spans, code-like ones first, then all tokens."""
    code_spans = _code_spans(text, section_start, section_end)
    tokens = _word_tokens(text, section_start, section_end)
    ordered: list[tuple[int, int]] = []
    for span in code_spans + tokens:
        if span[0] < span[1] and span not in ordered:
            ordered.append(span)
    return tuple(ordered)


def _bracket_sections(text: str) -> list[Section]:
    stack: list[tuple[str, int]] = []
    sections: list[Section] = []
    for index, char in enumerate(text):
        if char in _DELIMITER_PAIRS:
            stack.append((char, index))
        elif char in _DELIMITER_PAIRS.values():
            match_index = next(
                (
                    pos
                    for pos in range(len(stack) - 1, -1, -1)
                    if _DELIMITER_PAIRS[stack[pos][0]] == char
                ),
                None,
            )
            if match_index is None:
                continue
            _opening, start = stack[match_index]
            stack = stack[:match_index]
            end = index + 1
            content = text[start + 1 : end - 1]
            tokens = _word_tokens(text, start + 1, end - 1)
            if not tokens or len(content.strip()) > 100:
                continue
            if not _code_spans(text, start, end) and len(tokens) > 4:
                continue
            sections.append(
                Section(
                    start=start,
                    end=end,
                    inner_spans=inner_spans_for_section(text, start, end),
                )
            )
    # Prefer outer sections first when brackets are nested.
    sections.sort(key=lambda section: (section.start, -(section.end - section.start)))
    return sections


def find_candidate_sections(text: str) -> tuple[list[Section], bool]:
    """Return candidate outer sections and whether richer anchors were found."""
    if not text:
        return [], False
    sections = _bracket_sections(text)
    covered = [(section.start, section.end) for section in sections]
    outside_code = [
        span
        for span in _code_spans(text)
        if not any(span[0] >= start and span[1] <= end for start, end in covered)
    ]
    for start, end in outside_code:
        sections.append(
            Section(
                start=start,
                end=end,
                inner_spans=inner_spans_for_section(text, start, end),
            )
        )
    if sections:
        sections.sort(key=lambda section: (section.start, section.end))
        return sections, True
    tokens = _word_tokens(text)
    fallback = [
        Section(
            start=start,
            end=end,
            inner_spans=inner_spans_for_section(text, start, end),
        )
        for start, end in tokens
    ]
    return fallback, False


_CLAUSE_SEPARATORS = ("\n", "|", ";", "•", " - ", " — ", " – ", ": ")


def _trim_span(text: str, start: int, end: int) -> tuple[int, int]:
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    return start, end


def _top_level_clause_spans(text: str) -> list[tuple[int, int]]:
    """Split criterion text at top-level line/clause separators."""
    spans: list[tuple[int, int]] = []
    depth = 0
    segment_start = 0
    index = 0
    while index < len(text):
        char = text[index]
        if char in _DELIMITER_PAIRS:
            depth += 1
            index += 1
            continue
        if char in _DELIMITER_PAIRS.values():
            if depth > 0:
                depth -= 1
            index += 1
            continue
        if depth == 0:
            matched = next(
                (
                    separator
                    for separator in _CLAUSE_SEPARATORS
                    if text.startswith(separator, index)
                ),
                None,
            )
            if matched is not None:
                spans.append((segment_start, index))
                index += len(matched)
                segment_start = index
                continue
        index += 1
    spans.append((segment_start, len(text)))
    return spans


def find_section_presets(text: str) -> tuple[list[Section], bool]:
    """Return selectable outer section presets and whether rich anchors exist."""
    if not text:
        return [], False
    detected, rich = find_candidate_sections(text)
    presets: list[Section] = []
    seen: set[tuple[int, int]] = set()

    def add(start: int, end: int) -> None:
        start, end = _trim_span(text, start, end)
        if start >= end or (start, end) in seen:
            return
        seen.add((start, end))
        presets.append(
            Section(
                start=start,
                end=end,
                inner_spans=inner_spans_for_section(text, start, end),
            )
        )

    if rich:
        for section in detected:
            add(section.start, section.end)
        add(0, len(text))
    else:
        add(0, len(text))
    for start, end in _top_level_clause_spans(text):
        add(start, end)
    if not rich:
        for section in detected:
            add(section.start, section.end)
    if not presets:
        for start, end in _word_tokens(text):
            add(start, end)
    return presets, rich


def _selection_units(text: str) -> list[tuple[int, int]]:
    """Word-like tokens plus single punctuation characters, excluding whitespace."""
    units: list[tuple[int, int]] = []
    position = 0
    for match in _WORD_TOKEN_RE.finditer(text):
        start, end = match.span()
        for index in range(position, start):
            if not text[index].isspace():
                units.append((index, index + 1))
        units.append((start, end))
        position = end
    for index in range(position, len(text)):
        if not text[index].isspace():
            units.append((index, index + 1))
    return units


def adjust_section_bounds(
    text: str, start: int, end: int, *, edge: str, grow: bool
) -> tuple[int, int]:
    """Grow or shrink one edge of a section by one word/punctuation unit."""
    if edge not in ("left", "right"):
        raise ValueError(f"unknown section edge: {edge}")
    units = _selection_units(text)
    if not units:
        return start, end
    included = [
        index
        for index, (unit_start, unit_end) in enumerate(units)
        if unit_start >= start and unit_end <= end
    ]
    if not included:
        return start, end
    first, last = included[0], included[-1]
    if edge == "left":
        if grow:
            if first > 0:
                start = units[first - 1][0]
        elif first < last:
            start = units[first + 1][0]
    else:
        if grow:
            if last + 1 < len(units):
                end = units[last + 1][1]
        elif last > first:
            end = units[last - 1][1]
    return start, end


def candidate_spans(text: str) -> list[tuple[int, int]]:
    """Return likely CLO-code spans in a rubric criterion text."""
    if not text:
        return []
    spans: list[tuple[int, int]] = []
    for pattern in _CODE_PATTERNS:
        spans.extend(match.span() for match in pattern.finditer(text))
    if not spans:
        spans = _word_tokens(text)
    ordered: list[tuple[int, int]] = []
    for span in sorted(spans):
        if span[0] < span[1] and span not in ordered:
            ordered.append(span)
    return ordered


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


def _literal_context(text: str) -> str:
    """Escape literal context, making whitespace flexible."""
    parts: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char.isspace():
            end = index + 1
            while end < len(text) and text[end].isspace():
                end += 1
            parts.append(r"\s*")
            index = end
        else:
            parts.append(re.escape(char))
            index += 1
    return "".join(parts)


def build_candidate_patterns(
    text: str,
    section_start: int,
    section_end: int,
    inner_start: int,
    inner_end: int,
) -> list[str]:
    """Build candidates from an outer section and the inner capture span."""
    selected = text[inner_start:inner_end]
    if not selected:
        return []
    body = generalize_selection(selected)
    group = f"({body})"
    prefix = _literal_context(text[section_start:inner_start])
    suffix = _literal_context(text[inner_end:section_end])
    candidates: list[str] = []
    if prefix or suffix:
        candidates.append(prefix + group + suffix)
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
            group_index = 1 if match.lastindex else 0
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
    section_start: int,
    section_end: int,
    inner_start: int,
    inner_end: int,
    criteria_texts: list[list[str]],
    *,
    points: list[float] | None = None,
    numbers: list[int] | None = None,
) -> tuple[str, list[PreviewRow]]:
    """Pick the generated pattern with the best rubric coverage."""
    candidates = build_candidate_patterns(
        text, section_start, section_end, inner_start, inner_end
    )
    best_pattern = candidates[0] if candidates else ""
    best_rows: list[PreviewRow] = []
    best_score = -1
    for candidate in candidates:
        rows = preview_pattern(
            candidate, criteria_texts, points=points, numbers=numbers
        )
        score = sum(1 for row in rows if row.matched)
        # Earlier candidates are more specific (e.g. full outer context), so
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
        chosen_text = ""
        chosen_sections: list[Section] = []
        fallback_text = ""
        fallback_sections: list[Section] = []
        for text in texts:
            sections, rich = find_section_presets(text)
            if sections and rich:
                chosen_text = text
                chosen_sections = sections
                break
            if sections and not fallback_sections:
                fallback_text = text
                fallback_sections = sections
        if not chosen_sections and fallback_sections:
            chosen_text = fallback_text
            chosen_sections = fallback_sections
        view = CriterionView(
            number=index,
            points=points,
            texts=texts,
            display_text=chosen_text,
            sections=chosen_sections,
        )
        views.append(view)
        if chosen_sections:
            selectable.append(view)
    if not selectable:
        raise ValueError("This rubric has no selectable text to highlight.")
    return PatternPickerState(criteria=views, selectable=selectable)


_STYLE = Style.from_dict(
    {
        "header": "bold #5fd7ff",
        "help": "#a0a0a0",
        "section": "bg:#005f87 #ffffff",
        "hl": "reverse bold #ffff00",
        "ok": "bold #5fff5f",
        "bad": "bold #ff5f5f",
        "dim": "#808080",
        "pattern": "bold #ffff5f",
    }
)


def _section_rendered_fragments(
    text: str,
    criterion: CriterionView,
    section_index: int,
    selected_section: Section,
    inner_span: tuple[int, int] | None = None,
) -> list[tuple[str, str]]:
    fragments: list[tuple[str, str]] = []
    fragments.append(("", text[: selected_section.start]))
    if inner_span is None:
        fragments.append(
            ("class:section", text[selected_section.start : selected_section.end])
        )
    else:
        inner_start, inner_end = inner_span
        fragments.append(
            ("class:section", text[selected_section.start : inner_start])
        )
        fragments.append(("class:hl", text[inner_start:inner_end]))
        fragments.append(("class:section", text[inner_end : selected_section.end]))
    fragments.append(("", text[selected_section.end :]))
    return fragments


def _pick_fragments(state: PatternPickerState) -> list[tuple[str, str]]:
    criterion = state.current_criterion
    text = criterion.display_text
    section = state.current_section
    in_inner_step = state.phase == "inner"
    fragments: list[tuple[str, str]] = []
    if in_inner_step:
        fragments.extend(
            [
                ("class:header", "CLO pattern picker — Step 2/2: choose the part to capture\n"),
                (
                    "class:help",
                    "←/→ choose part · Enter preview · Backspace choose another section · Esc cancel\n\n",
                ),
                (
                    "class:header",
                    f"Criterion {criterion.number} of {len(state.criteria)} · "
                    f"{format_points(criterion.points)} pts · "
                    f"section {state.section_index + 1}/{len(criterion.sections)} · "
                    f"part {state.inner_index + 1}/{len(section.inner_spans)}\n\n",
                ),
            ]
        )
        fragments.extend(
            _section_rendered_fragments(
                text, criterion, state.section_index, section, state.current_inner_span
            )
        )
        fragments.append(
            (
                "class:help",
                f"\n\nCapturing: '{state.current_inner_text}' "
                "(the surrounding section is used as literal context).",
            )
        )
    else:
        adjusted = " (adjusted)" if state.section_adjusted else ""
        fragments.extend(
            [
                ("class:header", "CLO pattern picker — Step 1/2: choose the whole section\n"),
                (
                    "class:help",
                    "↑/↓ criterion · ←/→ section · [ ] grow left/right · "
                    "{ } shrink left/right · Enter choose part · Esc cancel\n\n",
                ),
                (
                    "class:header",
                    f"Criterion {criterion.number} of {len(state.criteria)} · "
                    f"{format_points(criterion.points)} pts · "
                    f"section {state.section_index + 1}/{len(criterion.sections)}{adjusted}\n\n",
                ),
            ]
        )
        fragments.extend(
            _section_rendered_fragments(
                text, criterion, state.section_index, section, None
            )
        )
        selected = re.sub(r"\s+", " ", state.current_section_text).strip()
        if len(selected) > 100:
            selected = selected[:100] + "…"
        fragments.append(("", "\n\n"))
        fragments.append(
            (
                "class:help",
                f"Selected section: '{selected}'\n"
                "The selected section becomes literal context; you'll choose "
                "the CLO part inside it next.",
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
            "Enter accept · Backspace choose another part · Esc cancel\n\n",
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
        if state.phase == "section":
            state.move_criterion(-1)
        event.app.invalidate()

    @bindings.add("down")
    def _down(event: Any) -> None:
        if state.phase == "section":
            state.move_criterion(1)
        event.app.invalidate()

    @bindings.add("left")
    def _left(event: Any) -> None:
        if state.phase == "section":
            state.move_section(-1)
        elif state.phase == "inner":
            state.move_inner(-1)
        event.app.invalidate()

    @bindings.add("right")
    def _right(event: Any) -> None:
        if state.phase == "section":
            state.move_section(1)
        elif state.phase == "inner":
            state.move_inner(1)
        event.app.invalidate()

    @bindings.add("[")
    def _grow_left(event: Any) -> None:
        if state.phase == "section":
            state.grow_left()
        event.app.invalidate()

    @bindings.add("]")
    def _grow_right(event: Any) -> None:
        if state.phase == "section":
            state.grow_right()
        event.app.invalidate()

    @bindings.add("{")
    def _shrink_left(event: Any) -> None:
        if state.phase == "section":
            state.shrink_left()
        event.app.invalidate()

    @bindings.add("}")
    def _shrink_right(event: Any) -> None:
        if state.phase == "section":
            state.shrink_right()
        event.app.invalidate()

    @bindings.add("enter")
    def _enter(event: Any) -> None:
        if state.phase == "section":
            state.choose_section()
            event.app.invalidate()
        elif state.phase == "inner":
            state.confirm_inner()
            event.app.invalidate()
        else:
            event.app.exit(result=state.pattern)

    @bindings.add("backspace")
    def _back(event: Any) -> None:
        if state.phase == "inner":
            state.back_to_section()
            event.app.invalidate()
        elif state.phase == "preview":
            state.back_to_inner()
            event.app.invalidate()

    @bindings.add("escape")
    def _escape(event: Any) -> None:
        event.app.exit(result=None)

    @bindings.add("c-c")
    def _cancel(event: Any) -> None:
        event.app.exit(result=None)

    def _fragments() -> list[tuple[str, str]]:
        if state.phase == "preview":
            return _preview_fragments(state)
        return _pick_fragments(state)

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
