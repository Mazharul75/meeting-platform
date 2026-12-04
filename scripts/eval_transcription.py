"""Compare Whisper models on your own meeting audio, so the choice is based on numbers.

    python -m scripts.eval_transcription meeting.webm reference.txt --models tiny large-v3
    python -m scripts.eval_transcription clips_folder --models large-v3 some-user/bangla-ct2

The reference is the correct, hand-typed transcript. With a folder, every audio file in it
(.wav/.webm/.mp4/.mp3/.m4a/.ogg/.flac) is paired with the .txt file of the same name. For each
model the script prints the word error rate (WER) and character error rate (CER) - lower is
better; CER is the fairer number for Bangla, where one wrong vowel sign makes a whole word
"wrong" - and the real-time factor (seconds of work per second of audio). A model name can be
a size ("large-v3"), a local folder or a Hugging Face id of a CTranslate2 model. Big models need
a few GB of free RAM: run this on a PC or a free Colab/Kaggle runtime, not on Render.
"""
from __future__ import annotations

import argparse
import re
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path

AUDIO_SUFFIXES = (".wav", ".webm", ".mp4", ".mp3", ".m4a", ".ogg", ".flac")


# Spellings Bangla writers use interchangeably (dictionaries accept both): long/short i and u,
# the two n letters, the nasal sign, and a word-final o-kar (ভালো/ভাল, হলো/হল, এসেছিলো/এসেছিল).
_LENIENT = str.maketrans({"ী": "ি", "ূ": "ু", "ণ": "ন", "ঁ": None,
                          "‌": None, "‍": None, "ঈ": "ই", "ঊ": "উ"})


_SCRIPT_JOIN = re.compile(r"(?<=[a-z0-9])(?=[ঀ-৿])|(?<=[ঀ-৿])(?=[a-z0-9])")


def normalize(text: str, lenient: bool = False) -> list[str]:
    """Lower-cases, drops punctuation (incl. the Bangla danda) and splits into words. `lenient`
    also treats accepted Bangla spelling variants as equal (for a second, fairer score)."""
    text = unicodedata.normalize("NFC", text).lower()
    if lenient:  # "impressএর" and "impress-এর" are the same two words
        text = _SCRIPT_JOIN.sub(" ", text)
    # Drop by Unicode category (punctuation/symbols), not by regex \w, which would also strip
    # Bangla vowel signs. The danda "।" is category Po, so it goes too.
    words = "".join(" " if unicodedata.category(c)[0] in "PS" else c for c in text).split()
    if not lenient:
        return words
    out = []
    for w in words:
        w = w.translate(_LENIENT)
        if len(w) > 2 and w.endswith("ো"):  # word-final o-kar
            w = w[:-1]
        out.append(w)
    return out


def _edit_distance(a: list[str], b: list[str]) -> int:
    prev = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        cur = [i]
        for j, y in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (x != y)))
        prev = cur
    return prev[-1]


def word_error_rate(reference: str, hypothesis: str) -> float:
    ref = normalize(reference)
    if not ref:
        raise ValueError("reference transcript is empty")
    return _edit_distance(ref, normalize(hypothesis)) / len(ref)


def char_error_rate(reference: str, hypothesis: str) -> float:
    ref = list(" ".join(normalize(reference)))
    if not ref:
        raise ValueError("reference transcript is empty")
    return _edit_distance(ref, list(" ".join(normalize(hypothesis)))) / len(ref)


@dataclass
class Score:
    lenient: bool = False
    word_edits: int = 0
    words: int = 0
    char_edits: int = 0
    chars: int = 0
    audio_seconds: float = 0.0
    work_seconds: float = 0.0

    def add(self, reference: str, hypothesis: str) -> None:
        ref_w, hyp_w = normalize(reference, self.lenient), normalize(hypothesis, self.lenient)
        self.word_edits += _edit_distance(ref_w, hyp_w)
        self.words += len(ref_w)
        # Lenient characters ignore spaces too: "কী বোর্ড" and "কিবোর্ড" are the same word.
        sep = "" if self.lenient else " "
        ref_c, hyp_c = list(sep.join(ref_w)), list(sep.join(hyp_w))
        self.char_edits += _edit_distance(ref_c, hyp_c)
        self.chars += len(ref_c)

    @property
    def wer(self) -> float:
        return self.word_edits / max(self.words, 1)

    @property
    def cer(self) -> float:
        return self.char_edits / max(self.chars, 1)

    @property
    def rtf(self) -> float:
        return self.work_seconds / max(self.audio_seconds, 1e-9)


def find_pairs(audio: Path, reference: Path | None) -> list[tuple[Path, str]]:
    if audio.is_dir():
        pairs = [
            (f, f.with_suffix(".txt").read_text(encoding="utf-8"))
            for f in sorted(audio.iterdir())
            if f.suffix.lower() in AUDIO_SUFFIXES and f.with_suffix(".txt").exists()
        ]
        if not pairs:
            raise SystemExit(f"no audio + .txt pairs found in {audio}")
        return pairs
    if reference is None:
        raise SystemExit("a reference .txt file is needed when the audio is a single file")
    return [(audio, reference.read_text(encoding="utf-8"))]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("audio", type=Path, help="an audio file, or a folder of audio + .txt pairs")
    parser.add_argument("reference", type=Path, nargs="?", help="the correct transcript (single-file mode)")
    parser.add_argument("--models", nargs="+", default=["large-v3"])
    parser.add_argument("--language", default="bn", help="'' to auto-detect")
    parser.add_argument("--beam-size", type=int, default=5)
    parser.add_argument("--prompt", default="", help="optional initial prompt (vocabulary/spelling hints)")
    parser.add_argument("--threads", type=int, default=0, help="CPU threads, 0 = library default")
    parser.add_argument("--out", type=Path, default=Path("eval_output"), help="where model transcripts are saved")
    args = parser.parse_args()

    from faster_whisper import WhisperModel

    pairs = find_pairs(args.audio, args.reference)
    args.out.mkdir(parents=True, exist_ok=True)
    print(f"{len(pairs)} file(s)\n{'model':<60}{'WER':>8}{'CER':>8}{'WER-L':>8}{'CER-L':>8}{'RTF':>8}")
    for name in args.models:
        model = WhisperModel(name, device="auto", compute_type="int8", cpu_threads=args.threads)
        score, lenient = Score(), Score(lenient=True)  # lenient: accepted Bangla spelling variants
        lines = []
        for path, reference in pairs:
            started = time.monotonic()
            segments, info = model.transcribe(
                str(path),
                language=args.language or None,
                initial_prompt=args.prompt or None,
                beam_size=args.beam_size,
                vad_filter=True,
                condition_on_previous_text=False,
            )
            hypothesis = " ".join(s.text.strip() for s in segments).strip()
            score.work_seconds += time.monotonic() - started
            score.audio_seconds += info.duration
            score.add(reference, hypothesis)
            lenient.add(reference, hypothesis)
            lines.append(f"{path.name}\nREF: {reference.strip()}\nHYP: {hypothesis}\n")
        del model
        (args.out / f"{name.replace('/', '_')}.txt").write_text("\n".join(lines), encoding="utf-8")
        print(f"{name:<60}{score.wer:>8.1%}{score.cer:>8.1%}{lenient.wer:>8.1%}{lenient.cer:>8.1%}{score.rtf:>8.2f}",
              flush=True)


if __name__ == "__main__":
    main()
