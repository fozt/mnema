@preconcurrency import FluidAudio
import Foundation
import MnemaASRProtocol

/// Cohere Transcribe 2.0 nano on CoreML through FluidAudio: one window at a time, 35 s at most.
struct Cohere {
    /// 20 s of dense speech surely fit the decoder's 250 tokens, and long windows lose Japanese and
    /// Chinese sentences (Documentation/ASR/Cohere.md of FluidAudio). Pauses up to 2 s inside a
    /// window cost it no words, a cut at each of them breaks sentences.
    static let windows = WindowLimits(joined: 20, whole: 24, gap: 2, context: 0.4)

    private let models: CoherePipeline.LoadedModels
    private let pipeline = CoherePipeline()
    private let language: CohereAsrConfig.Language?

    /// lang: one of the model's languages, nil for the model to tell it in each window.
    init(folder: URL, lang: String?) async throws {
        language = try Self.language(lang)
        models = try await CoherePipeline.loadModels(
            encoderDir: folder, decoderDir: folder, vocabDir: folder, model: .transcribe2Nano)
        guard models.alignment != nil else { throw ASRFailure(.noModel, "no word times in \(folder.path)") }
    }

    static func language(_ lang: String?) throws -> CohereAsrConfig.Language? {
        guard let lang else { return nil }
        guard let language = CohereAsrConfig.Language(rawValue: lang) else {
            throw ASRFailure(.protocol, "cohere does not recognize \(lang)")
        }
        return language
    }

    /// Words with seconds from the window start.
    func words(_ samples: [Float]) async throws -> [Word] {
        let result = try await pipeline.transcribe(
            audio: samples, models: models, language: language, transcriptMode: .verbatim)
        if result.cappedWindows > 0 { Log.warning("cohere: a window has more words than fit, its end is lost") }
        return WordTimes.words(
            result.text,
            timed: (result.wordTimings ?? []).map { Word(text: $0.word, start: $0.startTime, end: $0.endTime) },
            duration: Double(samples.count) / 16_000)
    }
}
