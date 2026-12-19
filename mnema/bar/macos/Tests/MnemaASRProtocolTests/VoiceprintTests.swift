import Foundation
import Testing

@testable import MnemaASRProtocol

private func decoded(_ text: String) throws -> [Float] {
    let data = try #require(Data(base64Encoded: text))
    #expect(data.count == 512)
    return stride(from: 0, to: data.count, by: 2).map { i in
        let bits = UInt16(data[i]) | UInt16(data[i + 1]) << 8
        return Float(Float16(bitPattern: bits))
    }
}

/// Only spans of a second or longer count, and they must hold five seconds of speech.
@Test func aVoiceprintNeedsFiveSecondsOfLongSpans() {
    let long = [VoiceSpan(start: 0, end: 3), VoiceSpan(start: 10, end: 12.5), VoiceSpan(start: 20, end: 20.9)]
    #expect(Voiceprint.spans(long) == [VoiceSpan(start: 0, end: 3), VoiceSpan(start: 10, end: 12.5)])
    // 5.9 s of speech, but only 2 s of it in spans long enough
    let short =
        [VoiceSpan(start: 0, end: 2)] + (0..<5).map { VoiceSpan(start: Double($0) * 2 + 3, end: Double($0) * 2 + 3.78) }
    #expect(Voiceprint.spans(short) == nil)
    #expect(Voiceprint.spans([VoiceSpan(start: 0, end: 4.99)]) == nil)
    #expect(Voiceprint.spans([VoiceSpan(start: 1, end: 6)]) == [VoiceSpan(start: 1, end: 6)])
    #expect(Voiceprint.spans([]) == nil)
}

/// The mean of the span embeddings as a unit vector, 256 halves little-endian in base64.
@Test func aVoiceprintIsTheUnitMeanInHalves() throws {
    let zeros = [Float](repeating: 0, count: 254)
    let voice = try #require(Voiceprint.encode([[2, 0] + zeros, [0, 2] + zeros]))
    let vector = try decoded(voice)
    #expect(abs(vector[0] - 0.7071) < 1e-3 && abs(vector[1] - 0.7071) < 1e-3)
    #expect(vector.dropFirst(2).allSatisfy { $0 == 0 })
    let norm = sqrt(vector.reduce(0) { $0 + $1 * $1 })
    #expect(abs(norm - 1) < 1e-3)
}

@Test func noEmbeddingIsNoVoiceprint() {
    #expect(Voiceprint.encode([]) == nil)
    #expect(Voiceprint.encode([[Float](repeating: 0, count: 256)]) == nil)
}
