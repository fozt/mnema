import CoreML
@preconcurrency import FluidAudio
import Foundation
import MnemaASRProtocol

/// Who speaks when: FluidAudio's Nemotron-3, the "fast128" preset, on a whole track.
struct Diarizer {
    /// The preset's bundle sits in the repository's monolithic/v2, learnable_sil_emb.bin at its root.
    static let config: Nemotron3Config = {
        var config = Nemotron3Config.fast128
        config.modelFileName = "\(config.hubSubdirectory)/\(config.modelFileName)"
        return config
    }()

    private let diarizer: Nemotron3Diarizer

    init(folder: URL) async throws {
        let models = try await Nemotron3Models.load(config: Self.config, directory: folder)
        diarizer = Nemotron3Diarizer(config: Self.config, models: models)
    }

    /// 16 kHz mono samples → turns by start, speakers numbered by who speaks first.
    func turns(_ audio: [Float]) throws -> [SpeakerTurn] {
        let (probabilities, frames) = try diarizer.processComplete(audio)
        let segments = Nemotron3Diarizer.segments(
            probabilities: probabilities, frameCount: frames, numSpeakers: Self.config.numSpeakers, threshold: 0.5)
        return SpeakerTurn.arranged(
            segments.map {
                SpeakerTurn(start: Double($0.startSeconds), end: Double($0.endSeconds), speaker: $0.speakerIndex)
            })
    }
}

/// Voiceprints: WeSpeaker embeddings of a speaker's spans through FluidAudio's embedSpans.
struct Voices {
    private let manager: OfflineDiarizerManager

    init(folder: URL) async throws {
        let cpu = MLModelConfiguration()
        cpu.computeUnits = .cpuOnly  // the filter bank is fastest on the CPU, as FluidAudio loads it
        let fbank = try MLModel(contentsOf: folder.appendingPathComponent("FBank.mlmodelc"), configuration: cpu)
        let embedding = try MLModel(contentsOf: folder.appendingPathComponent("Embedding.mlmodelc"))
        // embedSpans reads only the filter bank and the embedding: the other two models are not downloaded.
        let models = OfflineDiarizerModels(
            segmentationModel: embedding, fbankModel: fbank, embeddingModel: embedding, pldaRhoModel: embedding,
            pldaPsi: [], compilationDuration: 0)
        manager = OfflineDiarizerManager()
        manager.initialize(models: models)
    }

    /// One voiceprint per group of spans, nil where too little speech is left in the track.
    func voiceprints(_ audio: [Float], _ groups: [[VoiceSpan]]) async throws -> [String?] {
        let seconds = Double(audio.count) / Double(Track.rate)
        let kept = groups.map { group in
            Voiceprint.spans(
                group.compactMap { $0.start < seconds ? VoiceSpan(start: $0.start, end: min($0.end, seconds)) : nil })
        }
        let spans = kept.flatMap { $0 ?? [] }
        guard !spans.isEmpty else { return kept.map { _ in nil } }
        let embeddings = try await manager.embedSpans(
            audioSource: ArrayAudioSampleSource(samples: audio), spans: spans.map { $0.start..<$0.end })
        guard embeddings.count == spans.count else {
            throw ASRFailure(.failed, "\(embeddings.count) embeddings for \(spans.count) spans")
        }
        var next = 0
        var result: [String?] = []
        for group in kept {
            guard let group else {
                result.append(nil)
                continue
            }
            result.append(Voiceprint.encode(Array(embeddings[next..<next + group.count])))
            next += group.count
        }
        return result
    }
}
