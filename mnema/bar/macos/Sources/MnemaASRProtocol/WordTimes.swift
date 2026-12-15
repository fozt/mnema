// Words of a track from FluidAudio's token times, without FluidAudio: one rule with the server's
// ONNX recognizer (mnema/core/parakeet.py timed_words), pinned by tests/fixtures/word-timings-v1.json.
import Foundation

/// A recognized SentencePiece token and its time in seconds, as FluidAudio's TokenTiming gives it
/// (the word boundary ▁ already a leading space there).
public struct TokenTime: Equatable, Sendable {
    public let piece: String
    public let start: Double
    public let end: Double

    public init(piece: String, start: Double, end: Double) {
        self.piece = piece
        self.start = start
        self.end = end
    }
}

public enum WordTimes {
    /// A word starts at a piece with ▁ or a leading space and spans its pieces; service tokens
    /// (<unk>, <|nospeech|>, <blank>) are neither words nor parts of one.
    public static func words(_ tokens: [TokenTime]) -> [Word] {
        var words: [Word] = []
        var text = ""
        var start = 0.0
        var end = 0.0

        func flush() {
            let word = text.trimmingCharacters(in: .whitespaces)
            if !word.isEmpty { words.append(Word(text: word, start: start, end: end)) }
        }

        for token in tokens {
            if token.piece.hasPrefix("<") && token.piece.hasSuffix(">") { continue }
            let piece = token.piece.replacingOccurrences(of: "\u{2581}", with: " ")
            if piece.isEmpty { continue }
            let new = piece.hasPrefix(" ") || text.isEmpty
            if new && !text.isEmpty {
                flush()
                text = ""
            }
            if new {
                text = piece.hasPrefix(" ") ? String(piece.dropFirst()) : piece
                start = token.start
            } else {
                text += piece
            }
            end = token.end
        }
        flush()
        return words
    }

    // MARK: text with the times of its words (Cohere)

    /// The text of a window as words. `timed` are its words in order, without those the recognizer
    /// cannot time (a lone dash, a word its aligner cannot spell): they take the room between their
    /// neighbours. Chinese and Japanese come timed by pieces and leave as phrases, for words are
    /// joined with spaces later.
    public static func words(_ text: String, timed: [Word], duration: Double) -> [Word] {
        if spaceless(text) { return phrases(text, timed: timed, duration: duration) }
        let parts = text.split(whereSeparator: \.isWhitespace).map(String.init)
        var next = 0
        let times = parts.map { part -> Word? in
            guard next < timed.count, timed[next].text == part else { return nil }
            next += 1
            return timed[next - 1]
        }
        // Timed by pieces all the same: an English sentence in a Japanese recording.
        guard next == timed.count else { return phrases(text, timed: timed, duration: duration) }
        var words: [Word] = []
        var index = 0
        while index < parts.count {
            if let word = times[index] {
                words.append(word)
                index += 1
                continue
            }
            let after = times[index...].firstIndex { $0 != nil } ?? parts.count
            let until = after < parts.count ? times[after]!.start : duration
            let from = words.last?.end ?? (after < parts.count ? max(0, until - longestGuess * Double(after - index)) : 0)
            let step = min(longestGuess, max(0, until - from) / Double(after - index))
            for part in index..<after {
                let start = from + step * Double(part - index)
                words.append(Word(text: parts[part], start: start, end: start + step))
            }
            index = after
        }
        return words
    }

    private static let longestGuess = 0.4
    private static let phraseGap = 0.6

    private static func phrases(_ text: String, timed: [Word], duration: Double) -> [Word] {
        guard !timed.isEmpty else { return [Word(text: text.trimmingCharacters(in: .whitespaces), start: 0, end: duration)] }
        var phrases: [Word] = []
        var rest = text[...]
        var phrase = ""
        var start = timed[0].start
        var end = start

        func flush() {
            let whole = phrase.trimmingCharacters(in: .whitespaces)
            if !whole.isEmpty { phrases.append(Word(text: whole, start: start, end: end)) }
            phrase = ""
        }

        for piece in timed {
            guard let found = rest.range(of: piece.text) else { continue }
            let between = rest[..<found.lowerBound]  // punctuation, pieces without a time
            var ahead = between
            if let mark = between.lastIndex(where: \.isPunctuation) {
                ahead = between[between.index(after: mark)...]
                phrase += between[...mark]
                flush()
            } else if !phrase.isEmpty && piece.start - end > phraseGap {
                flush()
            }
            if phrase.isEmpty { start = piece.start }
            phrase += ahead + piece.text
            end = piece.end
            rest = rest[found.upperBound...]
        }
        phrase += rest
        flush()
        return phrases
    }

    /// Mostly Han or kana: the rule by which FluidAudio times pieces instead of words.
    private static func spaceless(_ text: String) -> Bool {
        let letters = text.unicodeScalars.filter(\.properties.isAlphabetic)
        let spaceless = letters.filter {
            switch $0.value {
            case 0x3040...0x30FF, 0x31F0...0x31FF, 0x3400...0x4DBF, 0x4E00...0x9FFF, 0xF900...0xFAFF,
                0xFF66...0xFF9F, 0x20000...0x2FA1F:
                return true
            default:
                return false
            }
        }
        return 2 * spaceless.count > letters.count
    }
}
