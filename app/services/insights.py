"""Free meeting insights (agenda, key points, decisions, action items) from a transcript.

No AI model and no third-party service: sentences are picked with transparent rules - cue
phrases in English and Bangla (including Banglish spellings) for agenda/decisions/actions, and
word-frequency scoring for key points. It runs in milliseconds on the web server. It finds what
was *said*; it does not understand or rewrite it, so the result should be reviewed by a person.
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

MAX_ITEMS = 8
# Speech recognition often leaves long stretches without punctuation (common for Bangla). Such a
# run is cut into pieces of about this many words so one "sentence" is never the whole meeting.
MAX_SENTENCE_WORDS = 30
_SENTENCE_END = re.compile(r"(?<=[।॥])\s*|(?<=[.!?])\s+|\n+")
_WORD = re.compile(r"[\w\u0980-\u09ff]+", re.UNICODE)  # \w alone drops Bangla vowel signs

_AGENDA_CUES = (
    "agenda", "today we", "we will discuss", "we are going to discuss", "let's discuss", "let us discuss",
    "first topic", "next topic", "topic is", "main topic", "move on to", "moving on to", "item number",
    "আজকের আলোচ্যসূচি", "আলোচ্যসূচি", "আজকের আলোচনা", "আলোচনার বিষয়", "আজকের বিষয়", "প্রথম বিষয়",
    "পরের বিষয়", "পরবর্তী বিষয়", "এজেন্ডা", "আলোচনা করব", "আলোচনা করবো", "আলোচনা করা হবে",
    "টপিক", "আজকে আমরা", "আজ আমরা", "ডিসকাস", "আলোচনা করি", "নিয়ে কথা বলি", "নিয়ে কথা বলব",
    "নিয়ে কথা বলবো", "নিয়ে আলোচনা", "শেষ বিষয়", "আরেকটা বিষয়", "পরের পয়েন্ট",
    "ajker agenda", "ajke amra", "next topic", "alochona korbo",
)
# Greetings, thanks and wrap-up lines carry no content: never listed in any section.
_SKIP_CUES = (
    "thank you", "thanks everyone", "thanks all", "any questions", "good morning", "good afternoon",
    "আসসালামু", "ধন্যবাদ", "কোন প্রশ্ন", "কোনো প্রশ্ন", "শুভ সকাল", "মিটিং এখানেই শেষ",
)
_DECISION_CUES = (
    "we decided", "we have decided", "decision", "it is decided", "agreed", "we agree", "finalized",
    "finalised", "approved", "let's go with", "we will go with", "confirmed",
    "সিদ্ধান্ত", "ঠিক হয়েছে", "ঠিক করা হয়েছে", "একমত", "অনুমোদন", "চূড়ান্ত", "ফাইনাল", "কনফার্ম",
    "ডিসিশন", "অ্যাপ্রুভ", "এপ্রুভ", "ফাইনালাইজ", "এটাই করব", "এভাবেই হবে",
    "siddhanto", "final kora", "approve kora",
    # English spoken in a Bangla meeting is written phonetically in Bangla script by the model.
    "ডিসাইড", "এগ্রিড", "এগ্রি করেছি",
)
_ACTION_CUES = (
    "action item", "will do", "will send", "will share", "will prepare", "will complete", "will finish",
    "will update", "will check", "need to", "needs to", "has to", "have to", "deadline",
    "by tomorrow", "by monday", "by tuesday", "by wednesday", "by thursday", "by friday", "by next week",
    "by end of", "follow up", "take care of", "responsible", "assigned", "please ", "can you", "could you",
    "করতে হবে", "করবো", "করব", "দিতে হবে", "পাঠাতে হবে", "পাঠাবো", "পাঠাব", "জমা দিতে", "ডেডলাইন",
    "দায়িত্ব", "শেষ করতে", "আপডেট দিতে", "আপডেট দেব", "আপডেট দিব", "দেখে নিতে", "ফলো আপ", "অ্যাকশন",
    "করে দেব", "করে দিব", "করে দিবো", "পাঠিয়ে দেব", "পাঠিয়ে দিব", "পাঠিয়ে দিবো", "দেখবো", "দেখব",
    "আগামীকালের মধ্যে", "কালকের মধ্যে", "সপ্তাহের মধ্যে", "মধ্যে দিতে", "টাস্ক", "অ্যাসাইন",
    "korte hobe", "kore dibo", "kore debo", "pathiye dibo", "dite hobe", "deadline",
    "প্লিজ", "সেন্ড", "শেয়ার করবে", "শেয়ার করবেন", "শেয়ার করব", "অ্যাকশন আইটেম",
)
_STOPWORDS = frozenset(
    """a an the and or but if so to of in on at for with by from as is are was were be been it this that
    these those i you we they he she me my our your their there here then than not no yes ok okay just
    also very can could would will shall do does did have has had about up out over into more some any
    what which who when where why how all one like um uh yeah hmm
    এবং ও আর কিন্তু তবে যে যা এই এটা এটি ওই সেই আমি আমরা তুমি তোমরা আপনি আপনারা সে তারা তার তাদের আমার আমাদের
    আপনার না হ্যাঁ হ্যা জি আছে নেই হবে হয় হয়ে হয়েছে করে করা করি করছি করব থেকে জন্য সাথে মধ্যে কী কি কেন কোন কোনো
    তো না তাহলে আচ্ছা ঠিক আছে একটা একটি""".split()
)


@dataclass
class ActionItem:
    text: str
    owner: str = ""  # who it was given to, when a name is said ("রাকিব ভাই", "Sara")
    due: str = ""  # by when, as said ("বৃহস্পতিবারের মধ্যে", "by Friday")

    def as_dict(self) -> dict[str, str]:
        return {"text": self.text, "owner": self.owner, "due": self.due}


@dataclass
class Insights:
    agenda: list[str] = field(default_factory=list)
    key_points: list[str] = field(default_factory=list)
    decisions: list[str] = field(default_factory=list)
    action_items: list[ActionItem] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "agenda": self.agenda,
            "key_points": self.key_points,
            "decisions": self.decisions,
            "action_items": [a.as_dict() for a in self.action_items],
        }


def _chunk(sentence: str) -> list[str]:
    words = sentence.split()
    if len(words) <= MAX_SENTENCE_WORDS:
        return [sentence]
    return [" ".join(words[i : i + MAX_SENTENCE_WORDS]) for i in range(0, len(words), MAX_SENTENCE_WORDS)]


_MIN_SENTENCE_CHARS = 12


def split_sentences(text: str) -> list[str]:
    text = unicodedata.normalize("NFC", text)
    joined: list[str] = []
    carry = ""
    for raw in _SENTENCE_END.split(text):
        piece = f"{carry} {raw.strip()}".strip() if carry else raw.strip()
        if len(piece) < _MIN_SENTENCE_CHARS:
            carry = piece  # "Dr." or "ok." - joined to what follows instead of being lost
            continue
        carry = ""
        joined.append(piece)
    if len(carry) >= _MIN_SENTENCE_CHARS:
        joined.append(carry)
    return [c for piece in joined for c in _chunk(piece)]


def _cue_pattern(cues: tuple[str, ...]) -> re.Pattern[str]:
    """English cues must be whole words ("agreed" must not match "disagreed"); Bangla cues
    match inside words, because Bangla glues endings onto them (করব -> করবো, করবে)."""
    parts = [
        rf"(?<![a-z]){re.escape(c.strip())}(?![a-z])" if c.isascii() else re.escape(c)
        for c in cues
    ]
    return re.compile("|".join(parts))


_CUE_PATTERNS: dict[int, re.Pattern[str]] = {}


def _pattern_for(cues: tuple[str, ...]) -> re.Pattern[str]:
    pattern = _CUE_PATTERNS.get(id(cues))
    if pattern is None:
        pattern = _CUE_PATTERNS[id(cues)] = _cue_pattern(cues)
    return pattern


def _has_cue(sentence: str, cues: tuple[str, ...]) -> bool:
    return _pattern_for(cues).search(sentence.lower()) is not None


# "Not final yet" is not a decision. The negative word has to sit right next to the decision
# word - English puts it before ("not decided"), Bangla after ("ফাইনাল হয়নি") - because a
# sentence can contain "না" elsewhere and still record a decision ("…না আসলে…, সবাই একমত").
_NEGATION_EN = frozenset("not never cannot can't won't didn't don't isn't wasn't haven't hasn't no".split())
_NEGATION_BN = frozenset({"না", "নয়", "নেই", "নাই", "হয়নি", "হয়নাই", "করিনি", "নি"})
_NEGATION_WINDOW = 3  # words


def _negated(sentence: str, cues: tuple[str, ...]) -> bool:
    """True when every decision word in the sentence is negated."""
    low = sentence.lower()
    found = False
    for match in _pattern_for(cues).finditer(low):
        found = True
        if match.group(0).isascii():
            near = low[: match.start()].split()[-_NEGATION_WINDOW:]
            if not any(w.strip(".,!?") in _NEGATION_EN for w in near):
                return False
        else:
            near = _WORD.findall(low[match.end() :])[:_NEGATION_WINDOW]
            if not any(w in _NEGATION_BN for w in near):
                return False
    return found


def _words(sentence: str) -> list[str]:
    return [w for w in (m.lower() for m in _WORD.findall(sentence)) if w not in _STOPWORDS and len(w) > 1]


def _key_points(sentences: list[str], exclude: set[int]) -> list[str]:
    freq = Counter(w for s in sentences for w in _words(s))
    scored: list[tuple[float, int]] = []
    for i, s in enumerate(sentences):
        if i in exclude:
            continue
        ws = _words(s)
        if len(ws) < 4:
            continue
        # Average word weight: favours sentences full of the meeting's recurring topics, and the
        # square root of the length stops very long run-on sentences from always winning.
        scored.append((sum(freq[w] for w in ws) / (len(ws) ** 0.5), i))
    top = sorted(scored, reverse=True)[:MAX_ITEMS]
    return [sentences[i] for _, i in sorted(top, key=lambda t: t[1])]


_BN = "\u0980-\u09ff"
# "<name> ভাই/আপু/..." anywhere, or "<name> তুমি/আপনি" at the start of the sentence.
_OWNER_HONORIFIC = re.compile(rf"(?<![{_BN}])([{_BN}]+\s+(?:ভাই|ভাইয়া|আপু|আপা|সাহেব|স্যার|দা|দিদি))(?![{_BN}])")
_OWNER_PRONOUN = re.compile(rf"^([{_BN}]+)\s+(?:তুমি|আপনি)(?![{_BN}])")
_OWNER_EN = re.compile(r"\b([A-Z][a-z]+) (?:will|should|needs to|has to|must|can you|could you)\b")
_NOT_NAMES = frozenset(
    """আমি আমরা তুমি তোমরা আপনি আপনারা সে তারা এটা ওটা তো আর এবং আমার আমাদের তোমার তোমাদের আপনার আপনাদের তার
    তাদের ওর ওদের আছে জি জ্বি ধন্যবাদ ঠিক হ্যাঁ আচ্ছা না ভালো কেউ সবাই সবাইকে এখন তখন তাহলে ওকে
    We You They It This That Please Someone Everyone Everybody Nobody Who What When Where Why How If
    There He She I Our Your Their Today Tomorrow Then Maybe Also So And But Now Yes No Ok Okay Sir Team""".split()
)
# Bangla "…র/…ের মধ্যে" means "by …" (বৃহস্পতিবারের মধ্যে = by Thursday); a leading আগামী/এই/পরের is kept.
_DUE_BN = re.compile(
    rf"(?<![{_BN}])((?:(?:আগামী|এই|পরের|[০-৯0-9]+)\s+)?[{_BN}]+(?:ের|র)\s+মধ্যে)"
    r"|(আজকেই|আজকের মধ্যে|আজই|আজকে|আগামীকাল|কালকে)"
)
_DUE_EN = re.compile(
    r"\b(?:by|before|until)\s+((?:next|this|the end of(?: the)?|end of(?: the)?)\s+\w+"
    r"|today|tonight|tomorrow|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b",
    re.IGNORECASE,
)
# A reply that only agrees to the task just before it ("ঠিক আছে, আমি করে দিব") is not a new task.
_ACK_START = re.compile(r"^(?:ঠিক আছে|জি|জ্বি|আচ্ছা|হ্যাঁ|ok|okay|sure|yes|alright)(?![\w\u0980-\u09ff])", re.IGNORECASE)


def _owner(sentence: str) -> str:
    for pattern in (_OWNER_HONORIFIC, _OWNER_PRONOUN, _OWNER_EN):
        for match in pattern.finditer(sentence):
            if match.group(1).split()[0] not in _NOT_NAMES:
                return match.group(1)
    return ""


_TIME_WORD = re.compile(
    r"বার|সপ্তাহ|হপ্তা|মাস|বছর|কাল|আজ|তারিখ|দিন|ঘণ্টা|ঘন্টা|সকাল|দুপুর|বিকাল|বিকেল|সন্ধ্যা|রাত|[০-৯0-9]"
)


def _due(sentence: str) -> str:
    for match in _DUE_BN.finditer(sentence):
        if match.group(2) or _TIME_WORD.search(match.group(1)):
            return match.group(1) or match.group(2)
    english = _DUE_EN.search(sentence)
    return english.group(0) if english else ""


def _action_items(sentences: list[str], used: set[int]) -> list[ActionItem]:
    items: list[ActionItem] = []
    previous = -2
    for i, s in enumerate(sentences):
        if i in used or not _has_cue(s, _ACTION_CUES):
            continue
        used.add(i)
        if previous == i - 1 and _ACK_START.match(s):
            previous = i  # the agreement belongs to the task above; a deadline it adds is kept
            if items and not items[-1].due:
                items[-1].due = _due(s)
            continue
        previous = i
        items.append(ActionItem(text=s, owner=_owner(s), due=_due(s)))
    return items[:MAX_ITEMS]


def extract_insights(transcript: str) -> Insights:
    sentences = split_sentences(transcript)
    result = Insights()
    # Short pleasantries are skipped; a long piece is kept even if it starts with "thank you",
    # since unpunctuated speech can glue a greeting onto real content.
    used: set[int] = {
        i for i, s in enumerate(sentences) if len(s.split()) <= 12 and _has_cue(s, _SKIP_CUES)
    }
    # A sentence said (or transcribed) twice is listed once: later copies are skipped.
    seen: set[str] = set()
    for i, s in enumerate(sentences):
        key = " ".join(re.sub(r"[।.!?,;:]+", " ", s).casefold().split())
        if key in seen:
            used.add(i)
        seen.add(key)
    for attr, cues in (("agenda", _AGENDA_CUES), ("decisions", _DECISION_CUES)):
        found = [
            i
            for i, s in enumerate(sentences)
            if i not in used and _has_cue(s, cues) and not (cues is _DECISION_CUES and _negated(s, cues))
        ][:MAX_ITEMS]
        used.update(found)
        setattr(result, attr, [sentences[i] for i in found])
    result.action_items = _action_items(sentences, used)
    result.key_points = _key_points(sentences, used)
    return result
