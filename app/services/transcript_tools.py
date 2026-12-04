"""Small, pure helpers around a finished transcript: speaker names, the company vocabulary and
hand corrections. No I/O here, so every rule is unit-tested directly."""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any

MAX_SPEAKER_TURNS = 5_000  # a 3-hour meeting with a change every 2 seconds
MAX_SPEAKER_NAME = 60
MAX_VOCABULARY_RULES = 300
MAX_TERM_LENGTH = 60
# A line with no end time (older transcripts) is assumed to last this long, or up to the next line.
DEFAULT_LINE_SECONDS = 4.0
LOW_CONFIDENCE = 0.45  # below this the speech model was unsure: the page marks the line "check"


def _finite(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def clean_speaker_timeline(raw: object) -> list[dict[str, Any]]:
    """Keeps only well-formed turns: a name and 0 <= start < end. Sorted by start; neighbouring
    turns of the same person are joined so the stored list stays short."""
    if not isinstance(raw, list):
        return []
    turns: list[dict[str, Any]] = []
    for item in raw[:MAX_SPEAKER_TURNS]:
        if not isinstance(item, dict):
            continue
        name, start, end = item.get("name"), item.get("start"), item.get("end")
        if not isinstance(name, str) or not _finite(start) or not _finite(end):
            continue
        name = " ".join(name.split())[:MAX_SPEAKER_NAME]
        if not name or start < 0 or end <= start:  # type: ignore[operator]
            continue
        turns.append({"name": name, "start": round(float(start), 2), "end": round(float(end), 2)})  # type: ignore[arg-type]
    turns.sort(key=lambda t: t["start"])
    joined: list[dict[str, Any]] = []
    for turn in turns:
        last = joined[-1] if joined else None
        if last and last["name"] == turn["name"] and turn["start"] - last["end"] <= 1.0:
            last["end"] = max(last["end"], turn["end"])
        else:
            joined.append(dict(turn))
    return joined


def assign_speakers(lines: list[dict[str, Any]], turns: list[dict[str, Any]]) -> None:
    """Writes `speaker` into each transcript line: the person who spoke longest during it.
    A line nobody was heard speaking in keeps no name - a wrong name is worse than none."""
    for i, line in enumerate(lines):
        start = float(line["at"])
        raw_end = line.get("end_at")
        if _finite(raw_end) and float(raw_end) > start:  # type: ignore[arg-type]
            end = float(raw_end)  # type: ignore[arg-type]
        else:
            nxt = float(lines[i + 1]["at"]) if i + 1 < len(lines) else start + DEFAULT_LINE_SECONDS
            end = min(start + DEFAULT_LINE_SECONDS, nxt) if nxt > start else start + DEFAULT_LINE_SECONDS
        talk: dict[str, float] = {}
        for turn in turns:
            if turn["start"] >= end:
                break  # sorted by start
            overlap = min(end, turn["end"]) - max(start, turn["start"])
            if overlap > 0:
                talk[turn["name"]] = talk.get(turn["name"], 0.0) + overlap
        if talk:
            line["speaker"] = max(talk.items(), key=lambda kv: kv[1])[0]


@dataclass(frozen=True)
class Vocabulary:
    """The company's own words. `corrections` fix what the speech model keeps getting wrong
    ("see soft" -> "CSoft"); `terms` are names and product words the English model is told to
    listen for."""

    corrections: tuple[tuple[str, str], ...] = ()
    terms: tuple[str, ...] = ()

    @property
    def hotwords(self) -> str:
        words = list(self.terms) + [right for _wrong, right in self.corrections]
        seen: list[str] = []
        for w in words:
            if w not in seen:
                seen.append(w)
        return " ".join(seen)[:400]


def parse_vocabulary(text: str) -> tuple[Vocabulary, list[str]]:
    """One rule per line: `wrong => right` is a correction, a bare word or phrase is a term.
    Lines starting with # are comments. Returns the vocabulary and a list of problems."""
    corrections: list[tuple[str, str]] = []
    terms: list[str] = []
    problems: list[str] = []
    for n, raw in enumerate((text or "").splitlines(), start=1):
        line = " ".join(raw.split())
        if not line or line.startswith("#"):
            continue
        if len(corrections) + len(terms) >= MAX_VOCABULARY_RULES:
            problems.append(f"Only the first {MAX_VOCABULARY_RULES} rules are used.")
            break
        if "=>" in line:
            wrong, _, right = (part.strip() for part in line.partition("=>"))
            if not wrong or not right:
                problems.append(f"Line {n}: write it as 'wrong => right'.")
                continue
            if len(wrong) > MAX_TERM_LENGTH or len(right) > MAX_TERM_LENGTH:
                problems.append(f"Line {n}: at most {MAX_TERM_LENGTH} characters on each side.")
                continue
            if wrong.casefold() == right.casefold() and wrong == right:
                continue
            corrections.append((wrong, right))
        else:
            if len(line) > MAX_TERM_LENGTH:
                problems.append(f"Line {n}: at most {MAX_TERM_LENGTH} characters.")
                continue
            terms.append(line)
    return Vocabulary(tuple(corrections), tuple(terms)), problems


def _pattern(wrong: str) -> re.Pattern[str]:
    # Whole words only, in any script: "app" must not change "happy" or "apple".
    words = [re.escape(w) for w in wrong.split()]
    return re.compile(r"(?<![\wঀ-৿])" + r"\s+".join(words) + r"(?![\wঀ-৿])", re.IGNORECASE)


def apply_vocabulary(text: str, vocabulary: Vocabulary) -> str:
    """Applies the corrections, longest phrase first so "see soft meetings" wins over "see soft"."""
    for wrong, right in sorted(vocabulary.corrections, key=lambda c: len(c[0]), reverse=True):
        text = _pattern(wrong).sub(lambda _m, r=right: r, text)  # type: ignore[misc]
    return text


class EditError(ValueError):
    pass


MAX_EDITS = 500
MAX_LINE_TEXT = 2_000


def apply_edits(parts: dict[int, list[dict[str, Any]]], edits: list[dict[str, Any]]) -> set[int]:
    """Replaces the text of the given lines in place. `parts` maps a part number to its segment
    list. Returns the part numbers that changed. Raises EditError for an unknown line or bad text;
    nothing is changed in that case."""
    if len(edits) > MAX_EDITS:
        raise EditError("too many changes at once")
    planned: list[tuple[int, int, str]] = []
    for edit in edits:
        part, index, text = edit.get("part"), edit.get("index"), edit.get("text")
        if not isinstance(part, int) or not isinstance(index, int) or not isinstance(text, str):
            raise EditError("bad change")
        segments = parts.get(part)
        if segments is None or not 0 <= index < len(segments):
            raise EditError("unknown line")
        text = " ".join(text.split())
        if len(text) > MAX_LINE_TEXT:
            raise EditError("line too long")
        planned.append((part, index, text))
    changed: set[int] = set()
    for part, index, text in planned:
        seg = parts[part][index]
        if seg.get("text") == text:
            continue
        if "original" not in seg:
            seg["original"] = seg.get("text", "")  # what the speech model wrote, kept for reference
        seg["text"] = text
        seg["edited"] = True
        changed.add(part)
    return changed


def part_text(segments: list[dict[str, Any]]) -> str:
    return " ".join(seg["text"] for seg in segments if seg.get("text")).strip()
