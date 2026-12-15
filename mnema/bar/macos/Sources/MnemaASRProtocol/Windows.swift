// Windows of a track for the recognizers that take a limited stretch of audio (GigaAM, Cohere),
// cut by the speech finder. Pure: samples at 16 kHz in, sample ranges out.
import Foundation

/// Energy of a track by 20 ms frames: where to cut a speech that is longer than a window. Three
/// hours take 2 MB.
public struct Loudness: Sendable {
    public static let frame = 320
    private var energy: [Float] = []
    private var sum: Float = 0
    private var filled = 0

    public init() {}

    public mutating func append(_ samples: [Float]) {
        for sample in samples {
            sum += sample * sample
            filled += 1
            if filled == Self.frame {
                energy.append(sum)
                sum = 0
                filled = 0
            }
        }
    }

    /// The middle of the quietest 100 ms inside a range of samples, the middle of a range too short
    /// to hold them. The later of equal ones: the window before it comes out fuller.
    func quietest(in range: Range<Int>) -> Int {
        let width = 5
        let first = (range.lowerBound + Self.frame - 1) / Self.frame
        let last = min(range.upperBound / Self.frame, energy.count) - width
        guard first <= last else { return range.lowerBound + range.count / 2 }
        var best = first
        var lowest = Float.infinity
        for start in first...last {
            let level = energy[start..<start + width].reduce(0, +)
            if level <= lowest {
                lowest = level
                best = start
            }
        }
        return best * Self.frame + width * Self.frame / 2
    }
}

public struct WindowLimits: Sendable {
    /// Neighbouring speech joins a window while it stays this long.
    public let joined: Int
    /// One speech up to this length stays whole; context comes on top of it.
    public let whole: Int
    /// A longer silence is never sent to the recognizer.
    public let gap: Int
    /// Audio kept around the speech, never past the middle of the silence to the next window.
    public let context: Int

    public init(joined: Double, whole: Double, gap: Double, context: Double) {
        func samples(_ seconds: Double) -> Int { Int(seconds * 16_000) }
        self.joined = samples(joined)
        self.whole = samples(whole)
        self.gap = samples(gap)
        self.context = samples(context)
    }
}

public enum SpeechWindows {
    /// Windows in the order of the track; they never overlap, so no word comes out twice.
    public static func plan(
        _ speech: [SpeechSegment], total: Int, loudness: Loudness, limits: WindowLimits
    ) -> [Range<Int>] {
        var windows: [Range<Int>] = []
        for piece in pieces(speech, total: total, loudness: loudness, whole: limits.whole) {
            if let last = windows.last, piece.lowerBound - last.upperBound <= limits.gap,
                piece.upperBound - last.lowerBound <= limits.joined
            {
                windows[windows.count - 1] = last.lowerBound..<piece.upperBound
            } else {
                windows.append(piece)
            }
        }
        return windows.indices.map { index in
            let window = windows[index]
            let before = index == 0 ? window.lowerBound : (window.lowerBound - windows[index - 1].upperBound) / 2
            let after =
                index == windows.count - 1
                ? total - window.upperBound : (windows[index + 1].lowerBound - window.upperBound) / 2
            return window.lowerBound - min(limits.context, before)..<window.upperBound + min(limits.context, after)
        }
    }

    /// The speech inside the track, a stretch longer than `whole` cut at the quietest point of the
    /// second half of each window.
    private static func pieces(
        _ speech: [SpeechSegment], total: Int, loudness: Loudness, whole: Int
    ) -> [Range<Int>] {
        var pieces: [Range<Int>] = []
        for segment in speech {
            var start = max(segment.start, pieces.last?.upperBound ?? 0)
            let end = min(segment.end, total)
            while end - start > whole {
                // the rest keeps at least a second: a word or two alone recognizes badly
                let limit = max(start + whole / 2 + 1, min(start + whole, end - 16_000))
                let cut = loudness.quietest(in: start + whole / 2..<limit)
                pieces.append(start..<cut)
                start = cut
            }
            if end > start { pieces.append(start..<end) }
        }
        return pieces
    }
}
