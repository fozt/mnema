from mnema.core.models import Segment, Word
from mnema.core.speakers import ME, Turn, assign, label, named, parse_label, speaker_count


def seg(text: str, words: list[tuple[str, float, float]], speaker: str = "system") -> Segment:
    return Segment(
        start=words[0][1],
        end=words[-1][2],
        text=text,
        speaker=speaker,
        words=[Word(text=t, start=s, end=e) for t, s, e in words],
    )


def one(word: tuple[str, float, float], turns: list[Turn]) -> str | None:
    return assign([seg(word[0], [word])], turns, "system")[0].speaker


def test_label_and_parse() -> None:
    assert label("system", 0) == "system 1"
    assert parse_label("system 2") == ("system", 2)
    assert parse_label("mic") == ("mic", None)
    assert parse_label("system") == ("system", None)
    assert parse_label("Валерий") is None
    assert parse_label(None) is None
    assert parse_label("system 9") is None


def test_named() -> None:
    assert named("system 2", {"system 2": "Валерий"}) == "Валерий"
    assert named("system 2", {}) == "system 2"
    assert named("system 2", {"system 2": ME}) == "mic"
    assert named(None, {}) is None


def test_speaker_count() -> None:
    turns = [Turn(start=0, end=1, speaker=3), Turn(start=1, end=2, speaker=3)]
    assert speaker_count(turns) == 1
    assert speaker_count(turns + [Turn(start=2, end=3, speaker=0)]) == 2
    assert speaker_count([]) == 0


def test_numbers_follow_first_appearance() -> None:
    turns = [Turn(start=0, end=2, speaker=1), Turn(start=2, end=4, speaker=0)]
    out = assign(
        [seg("a", [("a", 0.5, 1.0)]), seg("b", [("b", 2.5, 3.0)])],
        turns,
        "system",
    )
    assert [s.speaker for s in out] == ["system 1", "system 2"]


def test_word_goes_to_larger_overlap() -> None:
    turns = [Turn(start=0, end=2, speaker=0), Turn(start=2, end=4, speaker=1)]
    assert one(("x", 1.9, 2.3), turns) == "system 2"


def test_word_in_a_pause_goes_to_the_nearest_turn() -> None:
    turns = [Turn(start=0, end=5, speaker=0), Turn(start=6, end=8, speaker=1)]
    assert one(("x", 5.2, 5.4), turns) == "system 1"


def test_far_word_follows_the_previous_word() -> None:
    turns = [Turn(start=0, end=5, speaker=0), Turn(start=6, end=8, speaker=1)]
    out = assign(
        [seg("a b", [("a", 6.5, 7.0), ("b", 10.0, 10.2)])],
        turns,
        "system",
    )
    assert [(s.speaker, s.text) for s in out] == [("system 2", "a b")]


def test_first_far_word_follows_the_next_one() -> None:
    turns = [Turn(start=2, end=5, speaker=0), Turn(start=5, end=8, speaker=1)]
    out = assign([seg("a b", [("a", 0.0, 0.2), ("b", 6.0, 7.0)])], turns, "system")
    assert [s.speaker for s in out] == ["system 2"]


def test_segment_is_cut_where_the_speaker_changes() -> None:
    turns = [Turn(start=0, end=2, speaker=0), Turn(start=2, end=4, speaker=1)]
    words = [("Привет.", 0.2, 1.0), ("Как", 2.2, 2.6), ("дела?", 2.6, 3.4)]
    out = assign([seg("Привет. Как дела?", words)], turns, "system")
    assert [(s.speaker, s.text, s.start, s.end) for s in out] == [
        ("system 1", "Привет.", 0.2, 1.0),
        ("system 2", "Как дела?", 2.2, 3.4),
    ]
    assert [w.text for w in out[1].words] == ["Как", "дела?"]


def test_one_speaker_leaves_segments_alone() -> None:
    segments = [seg("a", [("a", 0.0, 1.0)]), seg("b", [("b", 2.0, 3.0)])]
    turns = [Turn(start=0, end=4, speaker=2)]
    assert assign(segments, turns, "system") == segments
    assert assign(segments, [], "system") == segments


def test_segment_without_words() -> None:
    turns = [Turn(start=0, end=2, speaker=0), Turn(start=2, end=6, speaker=1)]
    seg_a = Segment(start=1.0, end=5.0, text="whole", speaker="system")
    seg_b = Segment(start=9.0, end=9.5, text="far", speaker="system")
    near = Segment(start=6.2, end=6.4, text="near", speaker="system")
    out = assign([seg_a, seg_b, near], turns, "system")
    assert [s.speaker for s in out] == ["system 2", "system 2", "system 2"]
    assert [s.text for s in out] == ["whole", "far", "near"]
