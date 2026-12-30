"""Tests for the interactive rubric pattern picker and its pure helpers."""

import pytest

from canvas_split_assignment.pattern_picker import (
    PatternPickerState,
    _pick_fragments,
    _preview_fragments,
    adjust_section_bounds,
    build_candidate_patterns,
    build_picker_state,
    candidate_spans,
    choose_best_pattern,
    find_candidate_sections,
    find_section_presets,
    generalize_selection,
    inner_spans_for_section,
    preview_pattern,
)


def section_values(text, section):
    return [(text[s:e], s, e) for s, e in section.inner_spans]


def test_bracket_section_keeps_context_and_inner_tokens():
    text = "Part 01 - Correct Outputs [CLO: B1]"
    sections, rich = find_candidate_sections(text)
    assert rich
    assert len(sections) == 1
    section = sections[0]
    assert text[section.start : section.end] == "[CLO: B1]"
    # Code-like token first, then all remaining tokens.
    assert [text[s:e] for s, e in section.inner_spans] == ["B1", "CLO"]


def test_parenthesized_code_captures_only_code():
    text = "Part 01 - Correct Outputs (B1)"
    sections, _ = find_candidate_sections(text)
    section = sections[0]
    assert text[section.start : section.end] == "(B1)"
    inner_start, inner_end = section.inner_spans[0]
    assert text[inner_start:inner_end] == "B1"
    patterns = build_candidate_patterns(
        text, section.start, section.end, inner_start, inner_end
    )
    assert patterns[0] == r"\(([A-Z]\d+)\)"


@pytest.mark.parametrize(
    ("text", "outer", "selected", "pattern"),
    [
        ("[CLO: B1]", "[CLO: B1]", "B1", r"\[CLO:\s*([A-Z]\d+)\]"),
        ("[A2]", "[A2]", "A2", r"\[([A-Z]\d+)\]"),
        ("(B1)", "(B1)", "B1", r"\(([A-Z]\d+)\)"),
        ("{CLO1}", "{CLO1}", "CLO1", r"\{(CLO\d+)\}"),
        ("[CLO: C3]", "[CLO: C3]", "C3", r"\[CLO:\s*([A-Z]\d+)\]"),
    ],
)
def test_two_step_highlighting_generates_context_anchored_pattern(
    text, outer, selected, pattern
):
    sections, _ = find_candidate_sections(text)
    section = next(
        candidate for candidate in sections if text[candidate.start : candidate.end] == outer
    )
    inner_span = next(
        span for span in section.inner_spans if text[span[0] : span[1]] == selected
    )
    patterns = build_candidate_patterns(
        text, section.start, section.end, inner_span[0], inner_span[1]
    )
    assert patterns[0] == pattern


@pytest.mark.parametrize(
    ("criterion", "outer", "selected", "expected", "captures", "expected_captures"),
    [
        (
            "[CLO: B1] Analysis",
            "[CLO: B1]",
            "B1",
            r"\[CLO:\s*([A-Z]\d+)\]",
            ["[CLO: B1] Analysis", "[CLO: A2] Design", "[CLO: C3] Teamwork"],
            ["B1", "A2", "C3"],
        ),
        (
            "Part 01 (B1)",
            "(B1)",
            "B1",
            r"\(([A-Z]\d+)\)",
            ["Part 01 (B1)", "Part 02 (A2)", "Part 03 (C3)"],
            ["B1", "A2", "C3"],
        ),
        (
            "CLO1: Analysis",
            "CLO1",
            "CLO1",
            r"(?<![A-Za-z0-9])(CLO\d+)(?![A-Za-z0-9])",
            ["CLO1: Analysis", "CLO2: Design", "CLO3: Teamwork"],
            ["CLO1", "CLO2", "CLO3"],
        ),
    ],
)
def test_choose_best_pattern_matches_various_clo_formats(
    criterion,
    outer,
    selected,
    expected,
    captures,
    expected_captures,
):
    sections, _ = find_candidate_sections(criterion)
    section = next(
        candidate for candidate in sections if criterion[candidate.start : candidate.end] == outer
    )
    inner_span = next(
        span for span in section.inner_spans if criterion[span[0] : span[1]] == selected
    )
    pattern, rows = choose_best_pattern(
        criterion,
        section.start,
        section.end,
        inner_span[0],
        inner_span[1],
        [[value] for value in captures],
        points=[4.0, 2.0, 1.0],
        numbers=[1, 2, 3],
    )
    assert pattern == expected
    assert [row.captured for row in rows] == expected_captures


def test_choose_best_pattern_falls_back_when_outer_wrapper_differs():
    criteria = ["[CLO: B1] Analysis", "(CLO: A2) Design"]
    text = criteria[0]
    sections, _ = find_candidate_sections(text)
    section = sections[0]
    inner_start, inner_end = section.inner_spans[0]
    pattern, rows = choose_best_pattern(
        text,
        section.start,
        section.end,
        inner_start,
        inner_end,
        [[value] for value in criteria],
        points=[4.0, 2.0],
        numbers=[1, 2],
    )
    # Anchored bracket pattern covers 1 criterion; boundary fallback covers both.
    assert pattern == r"(?<![A-Za-z0-9])([A-Z]\d+)(?![A-Za-z0-9])"
    assert [row.captured for row in rows] == ["B1", "A2"]


def test_plain_vertical_clo_labels_are_selectable():
    text = "CLO 2: Thermodynamics"
    sections, rich = find_candidate_sections(text)
    assert rich
    assert text[sections[0].start : sections[0].end] == "CLO 2"
    assert [text[s:e] for s, e in sections[0].inner_spans][0] == "CLO 2"
    section = sections[0]
    inner_start, inner_end = section.inner_spans[0]
    patterns = build_candidate_patterns(
        text, section.start, section.end, inner_start, inner_end
    )
    assert patterns[0] == r"(?<![A-Za-z0-9])(CLO\s*\d+)(?![A-Za-z0-9])"
    assert patterns[1] == r"(CLO\s*\d+)"


def test_multiple_sections_in_one_criterion():
    text = "See (B1) and [CLO: B2]"
    sections, _ = find_candidate_sections(text)
    values = [text[s.start : s.end] for s in sections]
    assert values == ["(B1)", "[CLO: B2]"]
    second = sections[1]
    assert [text[s:e] for s, e in second.inner_spans] == ["B2", "CLO"]


def test_plain_words_fallback_sections_and_capture():
    text = "Teamwork and participation"
    sections, rich = find_candidate_sections(text)
    assert not rich
    assert [text[s.start : s.end] for s in sections] == [
        "Teamwork",
        "and",
        "participation",
    ]
    first = sections[0]
    inner_start, inner_end = first.inner_spans[0]
    pattern, rows = choose_best_pattern(
        text,
        first.start,
        first.end,
        inner_start,
        inner_end,
        [[text]],
        points=[1.0],
        numbers=[1],
    )
    assert pattern == r"(?<![A-Za-z0-9])(Teamwork)(?![A-Za-z0-9])"
    assert rows[0].captured == "Teamwork"


def test_long_description_is_used_when_description_has_no_rich_code():
    rubric = [
        {
            "description": "See the rubric section below",
            "long_description": "Outcome [CLO: B1] details",
            "points": 4,
        }
    ]
    state = build_picker_state(rubric)
    criterion = state.current_criterion
    assert criterion.display_text == "Outcome [CLO: B1] details"
    assert criterion.display_text[criterion.sections[0].start : criterion.sections[0].end] == "[CLO: B1]"


def test_generalize_and_candidate_helpers():
    assert generalize_selection("B1") == r"[A-Z]\d+"
    assert generalize_selection("CLO1") == r"CLO\d+"
    assert generalize_selection("CLO 1") == r"CLO\s*\d+"
    assert generalize_selection("b2") == r"[a-z]\d+"
    assert candidate_spans("CLO 2: Analysis")[0] == (0, 5)
    assert candidate_spans("") == []


def test_preview_pattern_handles_long_description_and_unmatched():
    rows = preview_pattern(
        r"\[CLO:\s*([A-Z]\d+)\]",
        [
            ["[CLO: B1] first", "[CLO: B1] long"],
            ["No code here", "Also [CLO: A2] got it"],
            ["Nothing matches"],
        ],
        points=[4.0, 2.0, 1.0],
        numbers=[1, 2, 3],
    )
    assert [row.captured for row in rows] == ["B1", "A2", None]
    assert [row.matched for row in rows] == [True, True, False]
    assert rows[1].text == "Also [CLO: A2] got it"


def test_two_step_picker_state_navigation_and_fragments():
    rubric = [
        {"description": "Part 01 - Correct Outputs [CLO: B1]", "points": 4},
        {"description": "Part 02 - Analysis [CLO: A2]", "points": 2},
    ]
    state = build_picker_state(rubric)
    assert state.phase == "section"
    assert state.current_section_text == "[CLO: B1]"

    state.move_criterion(1)
    assert state.current_criterion.number == 2
    assert state.current_section_text == "[CLO: A2]"
    state.move_criterion(-1)
    assert state.current_criterion.number == 1

    state.choose_section()
    assert state.phase == "inner"
    assert state.current_inner_text == "B1"
    state.move_inner(1)
    assert state.current_inner_text == "CLO"
    state.move_inner(-1)
    assert state.current_inner_text == "B1"

    pick_fragments = "".join(text for _style, text in _pick_fragments(state))
    assert "Step 2/2" in pick_fragments
    assert "Capturing: 'B1'" in pick_fragments

    state.confirm_inner()
    assert state.phase == "preview"
    assert state.pattern == r"\[CLO:\s*([A-Z]\d+)\]"
    assert state.matched_count == 2
    preview_fragments = "".join(text for _style, text in _preview_fragments(state))
    assert "Generated pattern" in preview_fragments
    assert "Matched 2/2 criteria" in preview_fragments

    state.back_to_inner()
    assert state.phase == "inner"
    state.back_to_section()
    assert state.phase == "section"


def test_picker_requires_selectable_text():
    with pytest.raises(ValueError, match="no selectable text"):
        build_picker_state([{"description": "   ", "points": 1}])


def test_section_presets_include_whole_criterion_clauses_and_brackets():
    text = "Part 01 - Correct Outputs [CLO: B1]"
    presets, rich = find_section_presets(text)
    assert rich
    values = [text[section.start : section.end] for section in presets]
    # Detected bracket section remains the default first preset.
    assert values[0] == "[CLO: B1]"
    assert text in values
    assert "Correct Outputs [CLO: B1]" in values
    assert "Part 01" in values


def test_clause_splitting_ignores_separators_inside_brackets():
    text = "Part 01: Correct Outputs [CLO: B1]"
    presets, _ = find_section_presets(text)
    values = [text[section.start : section.end] for section in presets]
    assert "Part 01" in values
    assert "Correct Outputs [CLO: B1]" in values
    assert "Correct Outputs [CLO" not in values
    assert "B1]" not in values


def test_no_bracket_criterion_offers_whole_criterion_section():
    text = "Correct Outputs: B1"
    presets, rich = find_section_presets(text)
    assert rich  # B1 is still detected as a code-like token.
    values = [text[section.start : section.end] for section in presets]
    assert values[0] == "B1"
    assert text in values
    assert "Correct Outputs" in values

    state = build_picker_state([{"description": text, "points": 4}])
    assert state.current_section_text == "B1"
    state.move_section(1)
    assert state.current_section_text == text
    state.choose_section()
    assert state.current_inner_text == "B1"
    state.confirm_inner()
    assert state.pattern
    assert state.preview_rows[0].captured == "B1"


def test_plain_criterion_presets_include_whole_text_and_clauses():
    text = "Part 01 - Teamwork and participation"
    presets, rich = find_section_presets(text)
    assert not rich
    values = [text[section.start : section.end] for section in presets[:4]]
    assert values[0] == text
    assert "Part 01" in values
    assert "Teamwork and participation" in values


def test_grow_and_shrink_left_and_right_edges():
    text = "Part 01 - Correct Outputs [CLO: B1] Analysis"
    state = build_picker_state([{"description": text, "points": 4}])
    assert state.current_section_text == "[CLO: B1]"
    assert not state.section_adjusted

    state.grow_left()
    assert state.current_section_text == "Outputs [CLO: B1]"
    assert state.section_adjusted
    state.shrink_left()
    assert state.current_section_text == "[CLO: B1]"
    state.shrink_left()
    assert state.current_section_text == "CLO: B1]"

    state.grow_right()
    assert state.current_section_text == "CLO: B1] Analysis"
    state.shrink_right()
    assert state.current_section_text == "CLO: B1]"
    state.grow_left()
    assert state.current_section_text == "[CLO: B1]"
    state.grow_right()
    assert state.current_section_text == "[CLO: B1] Analysis"
    state.shrink_right()
    assert state.current_section_text == "[CLO: B1]"


def test_shrink_never_collapses_selection_to_empty():
    text = "Part 01 - Correct Outputs"
    presets = [section for section in find_section_presets(text)[0] if text[section.start : section.end] == "Part 01"]
    start, end = presets[0].start, presets[0].end
    assert adjust_section_bounds(text, start, end, edge="left", grow=False) == (
        start + 5,
        end,
    )
    start, end = adjust_section_bounds(text, start, end, edge="left", grow=False)
    assert text[start:end] == "01"
    assert adjust_section_bounds(text, start, end, edge="left", grow=False) == (
        start,
        end,
    )
    assert adjust_section_bounds(text, start, end, edge="right", grow=False) == (
        start,
        end,
    )


def test_adjusted_section_is_used_for_regex_generation_and_preview():
    rubric = [
        {"description": "[CLO: B1] Analysis", "points": 4},
        {"description": "[CLO: A2] Analysis", "points": 2},
    ]
    state = build_picker_state(rubric)
    state.grow_right()
    assert state.current_section_text == "[CLO: B1] Analysis"
    assert state.section_adjusted
    pick_text = "".join(text for _style, text in _pick_fragments(state))
    assert "(adjusted)" in pick_text
    assert "Selected section: '[CLO: B1] Analysis'" in pick_text
    assert "grow left/right" in pick_text

    state.choose_section()
    assert state.current_inner_text == "B1"
    state.confirm_inner()
    assert state.pattern == r"\[CLO:\s*([A-Z]\d+)\]\s*Analysis"
    assert [row.captured for row in state.preview_rows] == ["B1", "A2"]
    assert state.matched_count == 2


def test_adjust_section_bounds_validates_edge():
    with pytest.raises(ValueError, match="unknown section edge"):
        adjust_section_bounds("abc", 0, 3, edge="middle", grow=True)
