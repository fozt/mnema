import Testing

@testable import MnemaASRProtocol

private let blank = 9

/// Decodes a script: for every frame, the tokens the network would give before its blank.
private func decode(_ script: [[Int]], maxSymbols: Int = 10) -> (tokens: [EmittedToken], predicted: [Int]) {
    var left = script
    var predicted: [Int] = []
    let tokens = Transducer.greedy(
        frames: script.count, blank: blank, maxSymbols: maxSymbols,
        predict: { predicted.append($0) },
        best: { left[$0].isEmpty ? blank : left[$0].removeFirst() })
    return (tokens, predicted)
}

@Test func tokensKeepTheirFrames() {
    let (tokens, _) = decode([[], [1, 2], [], [3]])
    #expect(
        tokens == [EmittedToken(id: 1, frame: 1), EmittedToken(id: 2, frame: 1), EmittedToken(id: 3, frame: 3)])
}

@Test func onlyEmittedTokensMoveThePrediction() {
    #expect(decode([[], [1], [], [], [2]]).predicted == [blank, 1, 2])
    #expect(decode([[], []]).predicted == [blank])
}

@Test func aFrameGivesNoMoreThanItsLimit() {
    let (tokens, _) = decode([[1, 1, 1, 1, 1], [2]], maxSymbols: 3)
    #expect(tokens.map(\.id) == [1, 1, 1, 2])
    #expect(tokens.map(\.frame) == [0, 0, 0, 1])
}

@Test func noFramesNoTokens() {
    #expect(decode([]).tokens.isEmpty)
}

@Test func aTokenLastsUntilTheNextOneButNotLong() {
    let pieces = ["\u{2581}при", "вет", ",", "\u{2581}мир", "\u{2581}да"]
    let tokens = [(0, 2), (1, 5), (2, 5), (3, 10), (4, 30)].map { EmittedToken(id: $0.0, frame: $0.1) }
    let times = Transducer.times(tokens, pieces: pieces, frameSeconds: 0.04)
    #expect(
        WordTimes.words(times) == [
            Word(text: "привет,", start: 0.08, end: 0.4),  // up to the next word
            Word(text: "мир", start: 0.4, end: 0.72),  // a pause follows: 8 frames
            Word(text: "да", start: 1.2, end: 1.52),
        ])
    #expect(times[1] == TokenTime(piece: "вет", start: 5 * 0.04, end: 6 * 0.04))  // two on one frame
}
