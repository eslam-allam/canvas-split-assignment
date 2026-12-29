"""Tests for the interactive rubric pattern picker and its pure helpers."""

from canvas_split_assignment.pattern_picker import (
    build_candidate_patterns,
    build_picker_state,
    candidate_spans,
    choose_best_pattern,
    generalize_selection,
    preview_pattern,
)


def test_candidate_spans_finds_parenthesized_and_prefixed_codes():
    text = "Part 01 - Correct Outputs (B1)"
    start, end = candidate_spans(text)[0]
    assert text[start:end] == "B1"

    clo_text = "CLO 2: Analysis and design"
    spans = candidate_spans(clo_text)
    assert [clo_text[s:e] for s, e in spans] == ["CLO 2"]


def test_candidate_spans_falls_back_to_words():
    text = "Teamwork and participation"
    assert [text[s:e] for s, e in candidate_spans(text)] == [
        "Teamwork",
        "and",
        "participation",
    ]


def test_generalize_selection_builds_readable_fragments():
    assert generalize_selection("B1") == r"[A-Z]\d+"
    assert generalize_selection("CLO1") == r"CLO\d+"
    assert generalize_selection("CLO 1") == r"CLO\s*\d+"


def test_build_candidate_patterns_uses_surrounding_delimiters():
    text = "Part 01 - Correct Outputs (B1)"
    start = text.index("B1")
    patterns = build_candidate_patterns(text, start, start + 2)
    assert patterns[0] == r"\(([A-Z]\d+)\)"
    assert any(r"(?<![A-Za-z0-9])" in p for p in patterns)


def test_choose_best_pattern_matches_all_rubric_criteria():
    criteria = [
        "Part 01 - Correct Outputs (B1)",
        "Part 02 - Analysis (A2)",
        "Unrelated teamwork",
    ]
    pattern, rows = choose_best_pattern(
        criteria[0],
        criteria[0].index("B1"),
        criteria[0].index("B1") + 2,
        [[text] for text in criteria],
        points=[4.0, 2.0, 1.0],
        numbers=[1, 2, 3],
    )
    assert pattern == r"\(([A-Z]\d+)\)"
    assert [row.captured for row in rows] == ["B1", "A2", None]
    assert [row.matched for row in rows] == [True, True, False]


def test_preview_pattern_handles_long_description_texts():
    rows = preview_pattern(
        r"CLO\d+",
        [["Intro text", "Something CLO3 follows"], ["No CLO here"]],
        points=[3.0, 1.0],
        numbers=[1, 2],
    )
    assert rows[0].matched and rows[0].captured == "CLO3"
    assert rows[0].text == "Something CLO3 follows"
    assert not rows[1].matched


def test_picker_state_navigation_and_preview_mode():
    rubric = [
        {"description": "Part 01 - Correct Outputs (B1)", "points": 4},
        {"description": "Part 02 - Analysis (A2)", "points": 2},
    ]
    state = build_picker_state(rubric)
    assert state.current_criterion.number == 1
    assert state.criterion_index == 0

    state.move_criterion(1)
    assert state.current_criterion.number == 2
    state.move_criterion(-1)
    assert state.current_criterion.number == 1

    state.accept_selection()
    assert state.phase == "preview"
    assert state.pattern == r"\(([A-Z]\d+)\)"
    assert state.matched_count == 2
    state.back_to_pick()
    assert state.phase == "pick"


def test_picker_state_requires_selectable_text():
    try:
        build_picker_state([{"description": "   ", "points": 1}])
    except ValueError as exc:
        assert "no selectable text" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected ValueError")
