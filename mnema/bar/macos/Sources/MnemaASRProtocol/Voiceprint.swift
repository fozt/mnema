// A speaker's voiceprint as Python stores it: the mean WeSpeaker embedding of their spans, a unit
// vector of 256 float16 little-endian, in base64 (the same encoding as mnema/core/voiceprint.py).
import Accelerate
import Foundation

public enum Voiceprint {
    /// Shorter spans carry too little of the voice and are left out.
    public static let shortestSpan = 1.0
    /// Less speech in the spans left: no voiceprint.
    public static let leastSpeech = 5.0

    /// The spans a voiceprint is taken from, nil when they hold too little speech.
    public static func spans(_ group: [VoiceSpan]) -> [VoiceSpan]? {
        let kept = group.filter { $0.duration >= shortestSpan }
        return kept.reduce(0) { $0 + $1.duration } >= leastSpeech ? kept : nil
    }

    /// The mean of the embeddings, scaled to length 1; nil without one or for a zero mean.
    public static func encode(_ embeddings: [[Float]]) -> String? {
        guard let size = embeddings.first?.count, size > 0, embeddings.allSatisfy({ $0.count == size }) else {
            return nil
        }
        var mean = [Float](repeating: 0, count: size)
        for embedding in embeddings {
            vDSP.add(mean, embedding, result: &mean)
        }
        let norm = sqrt(vDSP.sumOfSquares(mean))
        guard norm > 0, norm.isFinite else { return nil }
        var unit = vDSP.divide(mean, norm)
        var halves = [UInt16](repeating: 0, count: size)
        unit.withUnsafeMutableBytes { source in
            halves.withUnsafeMutableBytes { target in
                var from = vImage_Buffer(
                    data: source.baseAddress, height: 1, width: vImagePixelCount(size), rowBytes: size * 4)
                var to = vImage_Buffer(
                    data: target.baseAddress, height: 1, width: vImagePixelCount(size), rowBytes: size * 2)
                _ = vImageConvert_PlanarFtoPlanar16F(&from, &to, vImage_Flags(kvImageNoFlags))
            }
        }
        return halves.map(\.littleEndian).withUnsafeBytes { Data($0) }.base64EncodedString()
    }
}
