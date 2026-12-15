import Foundation
import Testing

@testable import MnemaASRProtocol

/// tests/fixtures/word-timings-v1.json: the same file the Python side reads.
let wordTimings: [String: Any] = {
    let url = URL(fileURLWithPath: #filePath)
        .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
        .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
        .appendingPathComponent("tests/fixtures/word-timings-v1.json")
    let data = try! Data(contentsOf: url)
    return try! JSONSerialization.jsonObject(with: data) as! [String: Any]
}()

/// The fixture's token times; normalized: ▁ as FluidAudio's TokenTiming gives it, a space.
func fixtureTokens(normalized: Bool) -> [TokenTime] {
    (wordTimings["tokens"] as! [[String: Any]]).compactMap { token in
        guard let start = token["start"] as? Double, let end = token["end"] as? Double else {
            return nil  // <unk>: FluidAudio drops it before timing
        }
        let piece = token["piece"] as! String
        return TokenTime(
            piece: normalized ? piece.replacingOccurrences(of: "\u{2581}", with: " ") : piece,
            start: start, end: end)
    }
}

@Test(arguments: [true, false]) func tokenTimesBecomeTheFixtureWords(normalized: Bool) {
    let expected = (wordTimings["words"] as! [[String: Any]]).map {
        Word(text: $0["text"] as! String, start: $0["start"] as! Double, end: $0["end"] as! Double)
    }
    #expect(WordTimes.words(fixtureTokens(normalized: normalized)) == expected)
}

@Test func noTokensNoWords() {
    #expect(WordTimes.words([]).isEmpty)
    #expect(WordTimes.words([TokenTime(piece: "<|nospeech|>", start: 0, end: 0.08)]).isEmpty)
}

private func word(_ text: String, _ start: Double, _ end: Double) -> Word {
    Word(text: text, start: start, end: end)
}

/// A lone dash or a word the aligner cannot spell has no time of its own: it stays in the text,
/// between its neighbours.
@Test func untimedWordsStandBetweenTheirNeighbours() {
    let timed = [word("Well,", 1, 1.3), word("yes.", 2.3, 2.6)]
    let words = WordTimes.words(" Well, – 東京 yes. …", timed: timed, duration: 10)
    #expect(words.map(\.text) == ["Well,", "–", "東京", "yes.", "…"])
    #expect(words[0] == timed[0] && words[3] == timed[1])
    for (word, next) in zip(words, words.dropFirst()) { #expect(word.start <= word.end && word.end <= next.start) }
    #expect(words[4].end <= 10)
}

@Test func textWithoutAnyTimesStaysInTheWindow() {
    let words = WordTimes.words("one two", timed: [], duration: 0.5)
    #expect(words == [word("one", 0, 0.25), word("two", 0.25, 0.5)])
    #expect(WordTimes.words("", timed: [], duration: 3).isEmpty)
}

/// Japanese comes timed by pieces and leaves as phrases: at punctuation and at pauses.
@Test func spacelessTextBecomesPhrases() {
    let timed = [
        word("今日", 0.2, 0.5), word("は", 0.5, 0.6), word("天気", 0.7, 1.0), word("が", 1.0, 1.1),
        word("いい", 2.4, 2.8),
    ]
    let words = WordTimes.words("今日は、天気がいい。", timed: timed, duration: 4)
    #expect(words == [word("今日は、", 0.2, 0.6), word("天気が", 0.7, 1.1), word("いい。", 2.4, 2.8)])
    // 预 has no time of its own: it opens the phrase it belongs to
    let chinese = WordTimes.words("首先,预算", timed: [word("首先", 0, 0.4), word("算", 0.9, 1.1)], duration: 2)
    #expect(chinese == [word("首先,", 0, 0.4), word("预算", 0.9, 1.1)])
}

/// With Japanese asked for, an English sentence is timed by pieces too: its words stay whole.
@Test func wordsTimedByPiecesStayWhole() {
    let timed = [word("Pro", 0, 0.2), word("ject", 0.2, 0.5), word("plan", 0.6, 0.9)]
    #expect(WordTimes.words("Project plan.", timed: timed, duration: 2) == [word("Project plan.", 0, 0.9)])
}
