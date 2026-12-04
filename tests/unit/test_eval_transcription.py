import pytest

from scripts.eval_transcription import normalize, word_error_rate


def test_normalize_drops_punctuation_and_danda():
    assert normalize("আমরা শুরু করছি। Hello, World!") == ["আমরা", "শুরু", "করছি", "hello", "world"]


def test_wer_perfect_and_partial():
    assert word_error_rate("a b c d", "a b c d") == 0
    assert word_error_rate("a b c d", "a x c") == 0.5  # one substitution + one deletion


def test_wer_rejects_empty_reference():
    with pytest.raises(ValueError):
        word_error_rate("", "anything")


def test_cer_counts_characters():
    from scripts.eval_transcription import char_error_rate

    assert char_error_rate("abcd", "abcd") == 0
    assert char_error_rate("abcd", "abxd") == 0.25


def test_score_totals_across_files():
    from scripts.eval_transcription import Score

    s = Score()
    s.add("a b", "a b")
    s.add("c d", "c x")
    assert s.wer == 0.25  # 1 wrong word out of 4, not the average of per-file rates


def test_find_pairs_matches_audio_with_text(tmp_path):
    from scripts.eval_transcription import find_pairs

    (tmp_path / "one.wav").write_bytes(b"x")
    (tmp_path / "one.txt").write_text("hello", encoding="utf-8")
    (tmp_path / "orphan.wav").write_bytes(b"x")
    pairs = find_pairs(tmp_path, None)
    assert [(p.name, ref) for p, ref in pairs] == [("one.wav", "hello")]


def test_lenient_score_accepts_bangla_spelling_variants_but_not_real_mistakes():
    from scripts.eval_transcription import Score, normalize

    assert normalize("ভালো সরকারী এসেছিলো", lenient=True) == normalize("ভাল সরকারি এসেছিল", lenient=True)
    assert normalize("ভালো", lenient=False) != normalize("ভাল", lenient=False)  # the strict score is unchanged
    score = Score(lenient=True)
    score.add("কী বোর্ড ভাল", "কিবোর্ড ভালো")
    assert score.cer == 0.0  # compound spacing and o-kar are not character errors
    wrong = Score(lenient=True)
    wrong.add("দুটি পয়েন্ট", "টুটি পয়েন্ট")
    assert wrong.wer == 0.5  # a wrong letter is still an error


def test_lenient_score_splits_english_glued_to_bangla():
    from scripts.eval_transcription import normalize

    assert normalize("impressএর", lenient=True) == normalize("Impress-এর", lenient=True) == ["impress", "এর"]
