"""Speaker names, company vocabulary and hand corrections (pure functions)."""
from __future__ import annotations

import pytest

from app.services import transcript_tools as tt


def test_speaker_timeline_keeps_only_valid_turns_sorted_and_joined():
    raw = [
        {"name": "  Rahim   Uddin ", "start": 5, "end": 7},
        {"name": "Karim", "start": 0, "end": 2},
        {"name": "Karim", "start": 2.5, "end": 4},  # same person within 1 s: one turn
        {"name": "", "start": 8, "end": 9},
        {"name": "X", "start": -1, "end": 2},
        {"name": "X", "start": 3, "end": 3},
        {"name": "X", "start": float("nan"), "end": 3},
        {"name": "X", "start": True, "end": 3},
        {"name": 5, "start": 1, "end": 3},
        "junk",
    ]
    assert tt.clean_speaker_timeline(raw) == [
        {"name": "Karim", "start": 0.0, "end": 4.0},
        {"name": "Rahim Uddin", "start": 5.0, "end": 7.0},
    ]
    assert tt.clean_speaker_timeline("nope") == []


def test_speaker_names_are_cut_to_a_safe_length():
    turns = tt.clean_speaker_timeline([{"name": "A" * 500, "start": 0, "end": 1}])
    assert len(turns[0]["name"]) == tt.MAX_SPEAKER_NAME


def test_each_line_gets_whoever_spoke_longest_during_it():
    lines = [
        {"at": 0.0, "end_at": 4.0, "text": "a"},
        {"at": 4.0, "end_at": 10.0, "text": "b"},
        {"at": 20.0, "text": "c"},  # nobody was speaking then: no name
    ]
    turns = [
        {"name": "Karim", "start": 0.0, "end": 3.0},
        {"name": "Rahim", "start": 3.0, "end": 5.0},
        {"name": "Rahim", "start": 6.0, "end": 9.0},
    ]
    tt.assign_speakers(lines, turns)
    assert [line.get("speaker") for line in lines] == ["Karim", "Rahim", None]


def test_a_line_without_end_lasts_until_the_next_line():
    lines = [{"at": 0.0, "text": "a"}, {"at": 2.0, "text": "b"}]
    tt.assign_speakers(lines, [{"name": "Late", "start": 2.5, "end": 3.0}])
    assert "speaker" not in lines[0] and lines[1]["speaker"] == "Late"


def test_vocabulary_lines_become_corrections_and_terms():
    vocab, problems = tt.parse_vocabulary(
        "# notes are ignored\n\nsee soft => CSoft\nLiveKit\n  live   kit  =>  LiveKit \nbad =>\n" + "x" * 61
    )
    assert vocab.corrections == (("see soft", "CSoft"), ("live kit", "LiveKit"))
    assert vocab.terms == ("LiveKit",)
    assert vocab.hotwords == "LiveKit CSoft"
    assert problems == ["Line 6: write it as 'wrong => right'.", "Line 7: at most 60 characters."]


def test_vocabulary_has_a_rule_limit():
    vocab, problems = tt.parse_vocabulary("\n".join(f"w{i}" for i in range(tt.MAX_VOCABULARY_RULES + 5)))
    assert len(vocab.terms) == tt.MAX_VOCABULARY_RULES and problems


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("welcome to see soft", "welcome to CSoft"),
        ("SEE   SOFT is here", "CSoft is here"),  # any case, any spacing
        ("seesoft stays", "seesoft stays"),  # whole words only
        ("the app is happy", "the application is happy"),
        ("আমাদের app-এ", "আমাদের application-এ"),
        ("আমাদের অ্যাপ ভালো", "আমাদের application ভালো"),
        ("অ্যাপটা", "অ্যাপটা"),  # not inside a longer Bangla word
    ],
)
def test_corrections_replace_whole_words_in_both_scripts(text, expected):
    vocab, _ = tt.parse_vocabulary("see soft => CSoft\napp => application\nঅ্যাপ => application")
    assert tt.apply_vocabulary(text, vocab) == expected


def test_longer_corrections_win_over_shorter_ones():
    vocab, _ = tt.parse_vocabulary("soft => SOFT\nsee soft meeting => CSoft Meetings")
    assert tt.apply_vocabulary("see soft meeting today", vocab) == "CSoft Meetings today"


def test_correction_text_is_literal_not_a_regex_replacement():
    vocab, _ = tt.parse_vocabulary(r"x => \1 $0 \g<0>")
    assert tt.apply_vocabulary("x", vocab) == r"\1 $0 \g<0>"


def _parts():
    return {1: [{"start": 0, "text": "ভুল"}, {"start": 2, "text": "ঠিক"}], 2: [{"start": 0, "text": "two"}]}


def test_edits_change_text_and_keep_the_original():
    parts = _parts()
    changed = tt.apply_edits(parts, [{"part": 1, "index": 0, "text": "  সঠিক   কথা "}, {"part": 2, "index": 0, "text": "two"}])
    assert changed == {1}  # part 2 was unchanged
    assert parts[1][0] == {"start": 0, "text": "সঠিক কথা", "original": "ভুল", "edited": True}
    tt.apply_edits(parts, [{"part": 1, "index": 0, "text": "third"}])
    assert parts[1][0]["original"] == "ভুল"  # the model's words are kept from the first edit
    assert tt.part_text(parts[1]) == "third ঠিক"


@pytest.mark.parametrize(
    "edit",
    [
        {"part": 9, "index": 0, "text": "x"},
        {"part": 1, "index": 5, "text": "x"},
        {"part": 1, "index": -1, "text": "x"},
        {"part": "1", "index": 0, "text": "x"},
        {"part": 1, "index": 0, "text": None},
        {"part": 1, "index": 0, "text": "x" * (tt.MAX_LINE_TEXT + 1)},
    ],
)
def test_a_bad_edit_changes_nothing(edit):
    parts = _parts()
    with pytest.raises(tt.EditError):
        tt.apply_edits(parts, [{"part": 1, "index": 1, "text": "fine"}, edit])
    assert parts == _parts()


def test_too_many_edits_are_refused():
    with pytest.raises(tt.EditError):
        tt.apply_edits(_parts(), [{"part": 1, "index": 0, "text": "x"}] * (tt.MAX_EDITS + 1))
