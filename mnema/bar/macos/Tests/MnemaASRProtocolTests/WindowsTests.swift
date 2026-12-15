import Foundation
import Testing

@testable import MnemaASRProtocol

private let rate = 16_000
private let limits = WindowLimits(joined: 25, whole: 28, gap: 2, context: 0.5)

private func samples(_ seconds: Double) -> Int { Int(seconds * Double(rate)) }

private func speech(_ spans: (Double, Double)...) -> [SpeechSegment] {
    spans.map { SpeechSegment(start: samples($0.0), end: samples($0.1)) }
}

/// Even loudness with quiet spots at these seconds, 0.2 s each.
private func loudness(_ seconds: Double, quiet: [Double] = []) -> Loudness {
    var audio = [Float](repeating: 0.1, count: samples(seconds))
    for spot in quiet {
        for index in samples(spot)..<samples(spot + 0.2) { audio[index] = 0.001 }
    }
    var loudness = Loudness()
    for start in stride(from: 0, to: audio.count, by: 4096) {  // chunks of the speech finder
        loudness.append(Array(audio[start..<min(start + 4096, audio.count)]))
    }
    return loudness
}

private func plan(_ speech: [SpeechSegment], _ seconds: Double, quiet: [Double] = []) -> [Range<Double>] {
    SpeechWindows.plan(speech, total: samples(seconds), loudness: loudness(seconds, quiet: quiet), limits: limits)
        .map { Double($0.lowerBound) / Double(rate)..<Double($0.upperBound) / Double(rate) }
}

@Test func silenceHasNoWindows() {
    #expect(plan([], 60).isEmpty)
}

@Test func neighboursShareAWindowAndLongSilenceIsNotSent() {
    #expect(plan(speech((1, 5), (6, 12), (30, 31)), 60) == [0.5..<12.5, 29.5..<31.5])
}

@Test func joinedWindowStaysWithinItsLength() {
    #expect(plan(speech((0, 10), (11, 20), (21, 30)), 30) == [0..<20.5, 20.5..<30])
}

/// Context never reaches into the next window: no word is heard twice.
@Test func contextStopsHalfwayToTheNextWindow() {
    #expect(plan(speech((0, 24), (24.5, 40)), 40.25) == [0..<24.25, 24.25..<40.25])
}

@Test func longSpeechIsCutAtItsQuietestPoint() {
    let windows = plan(speech((0, 68)), 68, quiet: [9, 20, 41])
    #expect(windows.count == 3)
    #expect((20..<20.2).contains(windows[0].upperBound))
    #expect((41..<41.2).contains(windows[1].upperBound))
}

/// Whatever the speech finder says, the windows follow each other, cover the speech and fit 30 s.
@Test func windowsCoverTheSpeechInOrder() {
    let spans = speech((0.3, 3), (3.1, 29), (29.05, 120), (121, 121.4), (150, 178.1), (178.3, 207), (299, 305))
    let seconds = 300.0
    let windows = plan(spans, seconds, quiet: [50, 77, 160])
    for (window, next) in zip(windows, windows.dropFirst()) { #expect(window.upperBound <= next.lowerBound) }
    for window in windows {
        #expect(window.upperBound - window.lowerBound <= 30)
        #expect(window.lowerBound >= 0 && window.upperBound <= seconds)
    }
    for span in spans {
        let start = Double(span.start) / Double(rate)
        let end = min(Double(span.end) / Double(rate), seconds)
        let covered = windows.reduce(0.0) { $0 + max(0, min($1.upperBound, end) - max($1.lowerBound, start)) }
        #expect(abs(covered - (end - start)) < 0.001)
    }
}
