// Greedy decoding of a transducer, apart from the networks: which frame is scored next, when the
// prediction changes, and the times of the tokens.

public struct EmittedToken: Equatable, Sendable {
    public let id: Int
    public let frame: Int

    public init(id: Int, frame: Int) {
        self.id = id
        self.frame = frame
    }
}

public enum Transducer {
    /// best: the top token of a frame under the current prediction; predict: the prediction after a
    /// token. The decoder state moves only there: at the start (a blank) and on an emitted token.
    public static func greedy(
        frames: Int, blank: Int, maxSymbols: Int,
        predict: (_ token: Int) throws -> Void, best: (_ frame: Int) throws -> Int
    ) rethrows -> [EmittedToken] {
        guard frames > 0 else { return [] }
        var emitted: [EmittedToken] = []
        try predict(blank)
        for frame in 0..<frames {
            for _ in 0..<maxSymbols {
                let token = try best(frame)
                if token == blank { break }
                emitted.append(EmittedToken(id: token, frame: frame))
                try predict(token)
            }
        }
        return emitted
    }

    /// The longest token: 0.32 s, as Parakeet's.
    private static let longest = 8

    /// The model gives no durations: a token lasts until the next one, so replies break at the same
    /// pauses as Parakeet's. One rule with the server (token_times in mnema/core/gigaam.py).
    public static func times(_ tokens: [EmittedToken], pieces: [String], frameSeconds: Double) -> [TokenTime] {
        tokens.indices.map { i in
            let frame = tokens[i].frame
            let next = i + 1 < tokens.count ? tokens[i + 1].frame : frame + longest
            let end = min(max(next, frame + 1), frame + longest)
            return TokenTime(
                piece: pieces[tokens[i].id], start: Double(frame) * frameSeconds, end: Double(end) * frameSeconds)
        }
    }
}
