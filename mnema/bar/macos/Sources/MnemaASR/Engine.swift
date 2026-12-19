import CoreML
@preconcurrency import FluidAudio
import Foundation
import MnemaASRProtocol

/// The operations of the protocol on FluidAudio. Only download touches the network: every other
/// operation runs with ModelHub.offlineMode, so a missing model is no_model, not a silent 600 MB
/// download.
struct Engine: Sendable {
    let store: ModelStore
    let send: @Sendable (Reply) -> Void

    init(store: ModelStore, send: @escaping @Sendable (Reply) -> Void) {
        self.store = store
        self.send = send
        AppLogger.minimumLevel = .info  // debug lines carry transcript text
        ModelHub.offlineMode = true
        // The pinned commits, the default registry: REGISTRY_URL and the like are not honoured.
        ModelRegistry.baseURL = "https://huggingface.co"
        ModelRegistry.revisionOverrides = Dictionary(
            uniqueKeysWithValues: (Catalog.recognizers() + [Catalog.vad]).map { ($0.repo, $0.revision) })
    }

    func run(_ request: Request) async throws -> Reply {
        #if !arch(arm64)
        throw ASRFailure(.unsupportedMac, "CoreML recognition needs Apple Silicon")
        #else
        switch request {
        case .models:
            return .models(store.list())
        case .download(let id):
            try await download(try spec(id))
            return .downloaded
        case .transcribe(let id, let wavs, let lang):
            return .transcribed(try await transcribe(try spec(id), wavs, lang: lang))
        case .speech(let wav):
            return .speech(try await speech(URL(fileURLWithPath: wav)))
        case .diarize(let wav):
            return .turns(try await diarize(URL(fileURLWithPath: wav)))
        case .voices(let wav, let groups):
            return .voices(try await voices(URL(fileURLWithPath: wav), groups))
        }
        #endif
    }

    private func spec(_ id: String) throws -> ModelSpec {
        guard let spec = Catalog.spec(id) else { throw ASRFailure(.protocol, "unknown model \(id)") }
        return spec
    }

    private func requireInstalled(_ spec: ModelSpec) throws {
        guard store.isInstalled(spec) else { throw ASRFailure(.noModel, "\(spec.id) is not downloaded") }
    }

    // MARK: download

    private func download(_ spec: ModelSpec) async throws {
        let lock = try FileLock(store.root.appendingPathComponent(".download.lock"))
        defer { withExtendedLifetime(lock) {} }
        guard !store.isInstalled(spec) else { return }  // the other process has just finished it
        try store.checkSpace(for: spec, available: freeSpace())
        Log.info("downloading \(spec.id) into \(store.root.path)")
        let pending = store.pending(spec)
        let meter = DownloadMeter(pending)
        send(.progress(.download, 0))
        ModelHub.offlineMode = false
        defer { ModelHub.offlineMode = true }
        do {
            for part in pending {
                if part.sources.isEmpty {
                    try await ModelHub.download(repo(part), to: base(part), progressHandler: progress(meter, part.id))
                } else {
                    let installer = Installer(store: store) { try await MLModel.compileModel(at: $0) }
                    try await installer.install(
                        part,
                        progress: { [send] in
                            if let fraction = meter.update(part.id, $0) { send(.progress(.download, fraction)) }
                        }, compiling: { send(.progress(.load, nil)) })
                }
            }
        } catch {
            throw Self.downloadFailure(error)
        }
        ModelHub.offlineMode = true  // the check load below must not fetch anything
        guard store.isInstalled(spec) else {
            throw ASRFailure(.downloadFailed, "incomplete after download: \(store.incomplete(spec))")
        }
        // The first load and the first window compile the model for the Neural Engine or the GPU: done
        // now, the first recording does not wait for it, and a model that does not work shows up here.
        guard spec != Catalog.vad else { return }
        send(.progress(.load, nil))
        do {
            try await warmUp(spec)
        } catch let failure as ASRFailure where failure.code == .unsupportedMac {
            throw failure
        } catch {
            if Self.outOfSpace(error) { throw ASRFailure(.noSpace, "\(error)") }
            throw ASRFailure(.downloadFailed, "the downloaded model does not load: \(error)")
        }
    }

    private func warmUp(_ spec: ModelSpec) async throws {
        let folder = store.folder(spec)
        let silence = [Float](repeating: 0, count: 5 * Track.rate)
        switch spec.id {
        case Catalog.gigaam.id: _ = try await GigaAM(folder: folder).tokens(silence)
        case Catalog.cohere.id: _ = try await Cohere(folder: folder, lang: nil).words(silence)
        case Catalog.speakers.id:
            _ = try await Diarizer(folder: store.folder(Catalog.nemotron3)).turns(silence)
            let voices = try await Voices(folder: store.folder(Catalog.wespeaker))
            _ = try await voices.voiceprints(silence, [[VoiceSpan(start: 0, end: 5)]])
        default: _ = try await loadParakeet()
        }
    }

    /// FluidAudio's repository of a model; it downloads into base(spec)/<repo.folderName>.
    private func repo(_ spec: ModelSpec) throws -> Repo {
        let repos: [String: Repo] = [
            Catalog.parakeet.id: .parakeetUltra, Catalog.cohere.id: .cohereTranscribe2NanoCoreml, Catalog.vad.id: .vad,
        ]
        guard let repo = repos[spec.id], repo.remotePath == spec.repo,
            base(spec).appendingPathComponent(repo.folderName).path == store.folder(spec).path
        else { throw ASRFailure(.failed, "FluidAudio has no repository for \(spec.id)") }
        return repo
    }

    private func base(_ spec: ModelSpec) -> URL {
        spec.id == Catalog.vad.id ? vadDirectory.appendingPathComponent("Models") : store.root
    }

    /// Where VadManager looks for Models/silero-vad.
    private var vadDirectory: URL { store.root.appendingPathComponent("vad") }

    /// Bytes of the download phase: FluidAudio reports them as 0…0.5 of a repository load.
    private func progress(_ meter: DownloadMeter, _ id: String) -> ProgressHandler {
        { [send] progress in
            guard case .downloading = progress.phase,
                let fraction = meter.update(id, min(1, progress.fractionCompleted * 2))
            else { return }
            send(.progress(.download, fraction))
        }
    }

    private func freeSpace() throws -> Int64 {
        try FileManager.default.createDirectory(at: store.root, withIntermediateDirectories: true)
        let values = try store.root.resourceValues(forKeys: [.volumeAvailableCapacityForImportantUsageKey])
        return values.volumeAvailableCapacityForImportantUsage ?? Int64.max
    }

    private static func downloadFailure(_ error: Error) -> ASRFailure {
        if let failure = error as? ASRFailure { return failure }
        if outOfSpace(error) { return ASRFailure(.noSpace, "\(error)") }
        return ASRFailure(.downloadFailed, "\(error)")
    }

    private static func outOfSpace(_ error: Error) -> Bool {
        if case DownloadError.downloadFailed(_, let underlying) = error { return outOfSpace(underlying) }
        return DiskSpace.isOut(error)
    }

    // MARK: transcribe

    private func loadParakeet() async throws -> AsrManager {
        let models = try await AsrModels.load(from: store.folder(Catalog.parakeet), version: .ultra)
        // Each worker decodes a window on the shared models; 2 keeps the peak memory down.
        let manager = AsrManager(config: ASRConfig(parallelChunkConcurrency: 2))
        try await manager.loadModels(models)
        return manager
    }

    private func transcribe(_ spec: ModelSpec, _ wavs: [String], lang: String?) async throws -> [[Word]] {
        guard spec != Catalog.vad else { throw ASRFailure(.protocol, "\(spec.id) does not recognize") }
        if spec == Catalog.cohere { _ = try Cohere.language(lang) }
        try requireInstalled(spec)
        let tracks = try wavs.map { try Track(URL(fileURLWithPath: $0)) }
        send(.progress(.load, nil))
        let folder = store.folder(spec)
        switch spec.id {
        case Catalog.gigaam.id:
            let model = try await loaded { try await GigaAM(folder: folder) }
            return try await byWindows(tracks, Self.gigaamWindows) { WordTimes.words(try await model.tokens($0)) }
        case Catalog.cohere.id:
            let model = try await loaded { try await Cohere(folder: folder, lang: lang) }
            return try await byWindows(tracks, Cohere.windows, model.words)
        default:
            return try await byParakeet(tracks, try await loaded(loadParakeet))
        }
    }

    /// The encoder takes 30 s, with the context; joined across longer pauses, the model loses words.
    /// The same as on the server (windows in mnema/core/gigaam.py).
    private static let gigaamWindows = WindowLimits(joined: 25, whole: 28, gap: 1, context: 0.5)

    private func loaded<Model>(_ load: () async throws -> Model) async throws -> Model {
        do {
            return try await load()
        } catch let failure as ASRFailure {
            throw failure
        } catch {
            throw Self.loadFailure(error)
        }
    }

    /// FluidAudio cuts the track itself and reads it from the disk.
    private func byParakeet(_ tracks: [Track], _ manager: AsrManager) async throws -> [[Word]] {
        var result: [[Word]] = []
        for (index, track) in tracks.enumerated() {
            send(.progress(.recognize, Double(index) / Double(tracks.count)))
            guard track.duration >= ASRConstants.minimumAudioDurationSeconds else {
                result.append([])  // too short to hold a word
                continue
            }
            let windows = WindowCount()
            await manager.setWindowHandler { [send] window in
                let done = windows.finished()
                let share = Double(done) / Double(max(window.windowCount, done))
                send(.progress(.recognize, (Double(index) + share) / Double(tracks.count)))
            }
            var state = TdtDecoderState.make(decoderLayers: await manager.decoderLayerCount)
            let started = Date()
            let asr: ASRResult
            do {
                asr = try await manager.transcribe(track.url, decoderState: &state)
            } catch ASRError.invalidAudioData {
                throw ASRFailure(.badAudio, "\(track.url.lastPathComponent): no audio samples")
            }
            let words = WordTimes.words(
                (asr.tokenTimings ?? []).map { TokenTime(piece: $0.token, start: $0.startTime, end: $0.endTime) })
            Self.report(track, words, since: started)
            result.append(words)
        }
        await manager.setWindowHandler(nil)
        return result
    }

    /// Recognizers that take a limited stretch of audio: only the speech is read and sent, window by
    /// window, so a track of hours never sits in memory.
    private func byWindows(
        _ tracks: [Track], _ limits: WindowLimits, _ recognize: ([Float]) async throws -> [Word]
    ) async throws -> [[Word]] {
        let vad = try await loadVad(threshold: 0.5)  // quiet speech is worth a window
        var result: [[Word]] = []
        for (index, track) in tracks.enumerated() {
            func show(_ share: Double) { send(.progress(.recognize, (Double(index) + share) / Double(tracks.count))) }
            let started = Date()
            show(0)
            var loudness = Loudness()
            let speech = try await findSpeech(track, vad) { samples, share in
                loudness.append(samples)
                show(Self.searchShare * (share * 100).rounded() / 100)
            }
            let windows = SpeechWindows.plan(speech, total: track.samples, loudness: loudness, limits: limits)
            var words: [Word] = []
            for (done, window) in windows.enumerated() {
                let offset = Double(window.lowerBound) / Double(Track.rate)
                words += try await recognize(track.read(window)).map {
                    Word(text: $0.text, start: $0.start + offset, end: $0.end + offset)
                }
                show(Self.searchShare + (1 - Self.searchShare) * Double(done + 1) / Double(windows.count))
            }
            Self.report(track, words, since: started)
            result.append(words)
        }
        return result
    }

    /// Part of a track's progress that goes to the search for speech.
    private static let searchShare = 0.1

    private static func report(_ track: Track, _ words: [Word], since started: Date) {
        Log.info(
            "\(track.url.lastPathComponent): \(words.count) words, \(String(format: "%.1f", track.duration)) s "
                + "in \(String(format: "%.1f", Date().timeIntervalSince(started))) s")
    }

    private static func loadFailure(_ error: Error) -> ASRFailure {
        switch error {
        case DownloadError.modelMissing, DownloadError.networkDisabled, AsrModelsError.modelNotFound:
            return ASRFailure(.noModel, "\(error)")
        default:
            return ASRFailure(.failed, "the model does not load: \(error)")
        }
    }

    // MARK: speakers

    /// Turns of a track; the model is never downloaded here, a missing one is no_model.
    private func diarize(_ url: URL) async throws -> [SpeakerTurn] {
        try requireInstalled(Catalog.nemotron3)
        let audio = try samples(url)
        send(.progress(.load, nil))
        let model = try await loaded { try await Diarizer(folder: store.folder(Catalog.nemotron3)) }
        send(.progress(.diarize, nil))
        let started = Date()
        let turns = try model.turns(audio)
        Log.info(
            "\(url.lastPathComponent): \(Set(turns.map(\.speaker)).count) speakers, \(turns.count) turns "
                + "in \(String(format: "%.1f", Date().timeIntervalSince(started))) s")
        return turns
    }

    private func voices(_ url: URL, _ groups: [[VoiceSpan]]) async throws -> [String?] {
        try requireInstalled(Catalog.wespeaker)
        let audio = try samples(url)
        send(.progress(.load, nil))
        let model = try await loaded { try await Voices(folder: store.folder(Catalog.wespeaker)) }
        return try await model.voiceprints(audio, groups)
    }

    /// The whole track as 16 kHz mono, whatever its format.
    private func samples(_ url: URL) throws -> [Float] {
        do {
            return try AudioConverter().resampleAudioFile(url)
        } catch {
            throw ASRFailure(.badAudio, "\(url.lastPathComponent): \(error.localizedDescription)")
        }
    }

    // MARK: speech

    private func speech(_ url: URL) async throws -> [SpeechSegment] {
        try requireInstalled(Catalog.vad)
        let track = try Track(url)
        return try await findSpeech(track, try await loadVad()) { [send] _, share in
            send(.progress(.recognize, (share * 100).rounded() / 100))
        }
    }

    private func loadVad(threshold: Float = VadConfig.default.defaultThreshold) async throws -> VadManager {
        try await loaded {
            try await VadManager(config: VadConfig(defaultThreshold: threshold), modelDirectory: vadDirectory)
        }
    }

    /// Raw segments of FluidAudio's silero VAD, reading the WAV in its 4096-sample chunks: a long
    /// track never sits in memory whole. `heard` gets every chunk and the share of the track done.
    private func findSpeech(
        _ track: Track, _ vad: VadManager, heard: ([Float], Double) -> Void
    ) async throws -> [SpeechSegment] {
        try track.requireSpeechFormat()
        let total = track.samples
        var state = await vad.makeStreamState()
        var segments: [SpeechSegment] = []
        var start: Int?
        var position = 0
        while position < total {
            let chunk = try track.read(position..<min(position + VadManager.chunkSize, total))
            guard !chunk.isEmpty else { break }
            position += chunk.count
            let result = try await vad.processStreamingChunk(chunk, state: state)
            state = result.state
            if let event = result.event {
                if event.isStart {
                    start = event.sampleIndex
                } else if let begin = start {
                    segments.append(SpeechSegment(start: begin, end: min(event.sampleIndex, total)))
                    start = nil
                }
            }
            heard(chunk, Double(position) / Double(total))
        }
        if let begin = start {
            segments.append(SpeechSegment(start: begin, end: total))
        }
        return segments
    }
}

/// Windows decoded so far; their handler runs on several workers.
final class WindowCount: @unchecked Sendable {
    private var count = 0
    private let lock = NSLock()

    func finished() -> Int {
        lock.lock()
        defer { lock.unlock() }
        count += 1
        return count
    }
}
