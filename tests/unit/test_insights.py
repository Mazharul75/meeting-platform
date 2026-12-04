from app.services.insights import extract_insights, split_sentences

ENGLISH = (
    "Good morning everyone. Today we will discuss the website redesign and the launch plan. "
    "The launch plan depends on the design team finishing the homepage mockups this week. "
    "We decided to go live on the fifteenth of next month. "
    "Rahim will send the final mockups by Friday. "
    "The homepage mockups need review from marketing before the launch plan is final. "
    "Thanks all."
)
BANGLA = (
    "আজকের আলোচ্যসূচি হলো নতুন প্রজেক্টের বাজেট। "
    "বাজেটের বিষয়ে আমরা সিদ্ধান্ত নিয়েছি যে মোট খরচ পাঁচ লাখ টাকার মধ্যে থাকবে। "
    "করিম ভাই শুক্রবারের মধ্যে রিপোর্ট পাঠাতে হবে। "
    "প্রজেক্টের বাজেট নিয়ে সবাই একমত হয়েছেন।"
)


def test_split_sentences_handles_danda_and_drops_fragments():
    parts = split_sentences("প্রথম বাক্যটি এখানে আছে। দ্বিতীয় বাক্যটিও এখানে আছে। ok.")
    assert len(parts) == 2


def test_english_meeting_is_sorted_into_sections():
    r = extract_insights(ENGLISH)
    assert any("website redesign" in s for s in r.agenda)
    assert any("go live" in s for s in r.decisions)
    assert any("Rahim will send" in a.text for a in r.action_items)
    assert r.key_points and all(s not in r.agenda + r.decisions + [a.text for a in r.action_items] for s in r.key_points)


def test_bangla_meeting_is_sorted_into_sections():
    r = extract_insights(BANGLA)
    assert any("আলোচ্যসূচি" in s for s in r.agenda)
    assert any("সিদ্ধান্ত" in s for s in r.decisions)
    assert any("রিপোর্ট" in a.text for a in r.action_items)


def test_empty_and_tiny_transcripts_do_not_crash():
    assert extract_insights("").as_dict() == {"agenda": [], "key_points": [], "decisions": [], "action_items": []}
    assert extract_insights("ok").key_points == []


def test_each_section_is_capped():
    text = " ".join(f"We decided item number {i} is approved today." for i in range(30))
    assert len(extract_insights(text).decisions) <= 8


def test_unpunctuated_run_is_cut_into_readable_pieces():
    text = " ".join(f"word{i}" for i in range(95))
    parts = split_sentences(text)
    assert len(parts) == 4 and all(len(p.split()) <= 30 for p in parts)


def test_realistic_bangla_meeting_is_summarised_correctly():
    from pathlib import Path

    text = (Path(__file__).parent / "data" / "meeting_bn.txt").read_text(encoding="utf-8")
    r = extract_insights(text)
    assert len(r.agenda) == 4 and "এজেন্ডা" in r.agenda[0]  # the agenda line plus each topic change
    assert len(r.decisions) == 2 and "পনেরো তারিখে" in r.decisions[0]
    owners_and_due = [(a.owner, a.due) for a in r.action_items if a.owner]
    assert owners_and_due == [
        ("রাকিব ভাই", "বৃহস্পতিবারের মধ্যে"),
        ("নাদিয়া আপু", "আজকেই"),
        ("মাজহার", "সোমবারের মধ্যে"),
    ]
    assert not any(a.text.startswith("ঠিক আছে") for a in r.action_items)  # the "ok, I will" reply is merged
    everything = r.agenda + r.key_points + r.decisions + [a.text for a in r.action_items]
    assert not any("ধন্যবাদ" in s or "আসসালামু" in s for s in everything)  # pleasantries are skipped


def test_english_written_in_bangla_script_is_still_understood():
    # What the Bangla model produces for spoken English.
    text = "দ্য প্রজেক্ট ডেডলাইন ইজ নেক্সট ফ্রাইডে। সো প্লিজ সেন্ডমি ইয়োর উইকলি আপডেট বাই থার্সডে। উই ডিসাইডেড টু হায়ার টু মোর ডেভেলপারস।"
    r = extract_insights(text)
    assert any("ডিসাইডেড" in s for s in r.decisions)
    assert any("প্লিজ" in a.text for a in r.action_items)


def test_english_owner_and_deadline_are_picked_out():
    text = "Sara will send the final report by Friday. Okay, I will check it too. Please update the budget sheet before next week."
    items = extract_insights(text).action_items
    assert [(a.owner, a.due) for a in items] == [("Sara", "by Friday"), ("", "before next week")]


def test_agreement_reply_adds_a_missing_deadline_to_the_task_above():
    text = "রাকিব ভাই রিপোর্টটা পাঠাতে হবে। ঠিক আছে আমি কালকের মধ্যে পাঠিয়ে দিব।"
    items = extract_insights(text).action_items
    assert len(items) == 1 and items[0].owner == "রাকিব ভাই" and items[0].due == "কালকের মধ্যে"


def test_pronouns_are_never_reported_as_owners():
    items = extract_insights("আমি তুমি রিপোর্টটা পাঠাতে হবে আজকে। We will send it by Monday.").action_items
    assert all(a.owner not in ("আমি", "We") for a in items)


def test_common_words_are_never_reported_as_owners():
    items = extract_insights(
        "ঠিক আছে স্যার, আমি রিপোর্টটা কালকে পাঠিয়ে দেব। "
        "There will be a review, please prepare slides. He will send the invoice today. "
        "Today will be busy, please update the tracker."
    ).action_items
    assert [a.owner for a in items] == ["", "", "", ""]


def test_among_us_is_not_a_deadline():
    items = extract_insights(
        "আমাদের মধ্যে কেউ একজন রিপোর্টটা পাঠাতে হবে। তার মধ্যে বাজেটের অংশটা আপডেট দিতে হবে।"
    ).action_items
    assert [a.due for a in items] == ["", ""]


def test_real_bangla_deadlines_are_kept():
    items = extract_insights(
        "রিপোর্টটা আগামী সপ্তাহের মধ্যে পাঠাতে হবে। বাজেট ১৫ তারিখের মধ্যে জমা দিতে হবে।"
    ).action_items
    assert [a.due for a in items] == ["আগামী সপ্তাহের মধ্যে", "১৫ তারিখের মধ্যে"]


def test_negated_sentences_are_not_decisions():
    r = extract_insights(
        "We disagreed with the vendor about the price. The plan has not been approved yet. "
        "এটা এখনো ফাইনাল হয়নি, পরে দেখা যাবে। বাজেট নিয়ে সবাই একমত হয়েছেন।"
    )
    assert r.decisions == ["বাজেট নিয়ে সবাই একমত হয়েছেন।"]


def test_danda_without_space_and_abbreviations_are_split_sensibly():
    parts = split_sentences("আমরা বাজেট নিয়ে কথা বলব।পরের সপ্তাহে আবার বসব। Dr. Rahman will join the next meeting.")
    assert parts == ["আমরা বাজেট নিয়ে কথা বলব।", "পরের সপ্তাহে আবার বসব।", "Dr. Rahman will join the next meeting."]


def test_a_very_long_unbroken_word_is_handled_quickly():
    import time

    started = time.monotonic()
    extract_insights("ক" * 20_000 + " ভাই রিপোর্ট পাঠাতে হবে।")
    assert time.monotonic() - started < 2


def test_a_repeated_sentence_is_listed_once():
    text = "We decided to launch on Friday. Rahim will send the report by Monday. " * 2 + "We decided to launch on Friday!"
    result = extract_insights(text)
    assert len(result.decisions) == 1 and len(result.action_items) == 1
