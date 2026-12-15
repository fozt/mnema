import Foundation
import Testing

@testable import MnemaASRProtocol

/// tests/fixtures/gigaam-features-v1.json: what the model's own extractor gives for a short signal.
private struct Reference: Decodable {
    let samples: [Float]
    let frames: Int
    let mel: [[Float]]  // a row per frame

    static func load() throws -> Reference {
        let url = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
            .appendingPathComponent("tests/fixtures/gigaam-features-v1.json")
        return try JSONDecoder().decode(Reference.self, from: Data(contentsOf: url))
    }
}

@Test func featuresMatchTheModelsExtractor() throws {
    let reference = try Reference.load()
    let mel = LogMel().features(reference.samples)
    #expect(LogMel.frames(reference.samples.count) == reference.frames)
    try #require(mel.count == LogMel.bins * reference.frames)
    var worst: Float = 0
    for (t, row) in reference.mel.enumerated() {
        for (bin, value) in row.enumerated() {
            worst = max(worst, abs(mel[bin * reference.frames + t] - value))
        }
    }
    #expect(worst < 0.01)
}

@Test(arguments: [(0, 0), (319, 0), (320, 1), (479, 1), (480, 2), (480_000, 2999)])
func framesAreWholeWindows(samples: Int, frames: Int) {
    #expect(LogMel.frames(samples) == frames)
    #expect(LogMel().features([Float](repeating: 0, count: samples)).count == frames * LogMel.bins)
}

@Test func silenceIsTheFloor() {
    #expect(LogMel().features([Float](repeating: 0, count: 320)).allSatisfy { abs($0 - log(1e-9)) < 1e-4 })
}
