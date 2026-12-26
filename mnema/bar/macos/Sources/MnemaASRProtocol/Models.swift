// The models mnema-asr knows and the folder rules: the list of recognizers lives here, Python
// reads it with the models operation. Files are FluidAudio's layout, GigaAM's come from
// Install.swift; weights are pinned to a Hugging Face commit, so a fixed app version always loads
// the same files. Telling speakers apart (Nemotron-3) and voiceprints (WeSpeaker) come as one
// download, "speakers": both are published compiled, Installer fetches their bundles as they are.
import Foundation

public struct ModelSpec: Sendable, Equatable {
    public let id: String
    public let title: String
    public let langs: [String]
    /// Hugging Face repository and the commit its files come from.
    public let repo: String
    public let revision: String
    /// Folder of the files, relative to the models folder.
    public let folder: String
    /// What a complete copy holds: compiled CoreML bundles (.mlmodelc) and plain files.
    public let files: [String]
    /// Bytes of these files on Hugging Face.
    public let bytes: Int64
    /// Files Installer downloads and compiles into `files`; empty: FluidAudio downloads the model.
    public var sources: [RemoteFile] = []
    /// The oldest macOS whose Core ML opens the files.
    public var macOS = 14
    /// Other models the download brings along.
    public let parts: [ModelSpec]

    /// Bytes on disk with the parts.
    public var size: Int64 { bytes + parts.reduce(0) { $0 + $1.size } }
}

public enum Catalog {
    /// Speech segments for cloud recognition on a Mac without a server; comes with every
    /// recognizer and alone as "vad". VadManager(modelDirectory: models/vad) adds Models/<repo.folderName>.
    public static let vad = ModelSpec(
        id: "vad", title: "Silero VAD", langs: [],
        repo: "FluidInference/silero-vad-coreml", revision: "b419383c55c110e2c9271fa6ee0ea83d03c70d96",
        folder: "vad/Models/silero-vad",
        files: ["silero-vad-unified-256ms-v6.2.1.mlmodelc"],
        bytes: 1_063_427, parts: [])

    public static let parakeet = ModelSpec(
        id: "parakeet", title: "Parakeet Ultra",
        langs: "bg hr cs da nl en et fi fr de el hu it lv lt mt pl pt ro sk sl es sv ru uk"
            .split(separator: " ").map(String.init),
        repo: "FluidInference/parakeet-ultra-coreml", revision: "95eaa59a39d4394f047a4dc5cce480388a60d1b6",
        folder: "parakeet-ultra",
        files: [
            "Preprocessor.mlmodelc", "Encoder.mlmodelc", "Decoder.mlmodelc", "JointDecisionv3.mlmodelc",
            "parakeet_vocab.json",
        ],
        bytes: 632_314_500, parts: [vad])

    private static let gigaamSources = [
        RemoteFile("tokens.json", 9038, "378b4f20614bff4a70560d1b2b434a78a4d2e38dca24b4a80d8765149acf061d"),
        RemoteFile(
            "GigaAMv4DecoderStep.mlpackage/Manifest.json", 617,
            "17318ef018cd07c2f0e3846df372cb71ffb26428e3900a011372ab292b843395"),
        RemoteFile(
            "GigaAMv4DecoderStep.mlpackage/Data/com.apple.CoreML/model.mlmodel", 4952,
            "6c38066ce00c07e8f7b09204b62dfd0a7a377d59d1c98b8a8bba3791951c9e4b"),
        RemoteFile(
            "GigaAMv4DecoderStep.mlpackage/Data/com.apple.CoreML/weights/weight.bin", 4_594_240,
            "b31da45fb56c79e1b9cb2d39ff63ef907e8eb8d554f21f5506e9bf8ed8f24b46"),
        RemoteFile(
            "GigaAMv4JointStep.mlpackage/Manifest.json", 617,
            "1ae2246d802402d8edff4c3e9c0afe697f3b8e24c54d1c90287ecd7bd84c1cf0"),
        RemoteFile(
            "GigaAMv4JointStep.mlpackage/Data/com.apple.CoreML/model.mlmodel", 2133,
            "37ba1347756fa1c3f248b8eb8490ac05f7b07b1c3852aa4d5ba6d859867054a2"),
        RemoteFile(
            "GigaAMv4JointStep.mlpackage/Data/com.apple.CoreML/weights/weight.bin", 2_711_808,
            "504e10d0822ad73a34702686a08dca7851a3cced785a986521377a12042846dd"),
        RemoteFile(
            "GigaAMv4Encoder.mlpackage/Manifest.json", 617,
            "0630272118ee26be7fcdc12f25ee31ad03b9ed736fccef2ace635fb176894a00"),
        RemoteFile(
            "GigaAMv4Encoder.mlpackage/Data/com.apple.CoreML/model.mlmodel", 1_192_895,
            "8a7ccad1d408d7bd0abf1cb33ea4230cb42e5907792f63e1a82f87f5f2dcc695"),
        RemoteFile(
            "GigaAMv4Encoder.mlpackage/Data/com.apple.CoreML/weights/weight.bin", 474_624_576,
            "4b603bf7fd65eb51f271b4104afcf6345ec6f3c46fc559cb4551a9cd4e9fd6f8"),
    ]

    public static let gigaam = ModelSpec(
        id: "gigaam", title: "GigaAM", langs: ["ru", "en"],
        repo: "smkrv/gigaam-v4-e2e-rnnt-coreml", revision: "4501b92b55f6a6d22adc2bbd3f58491b999e0d32",
        folder: "gigaam-v4",
        files: [
            "GigaAMv4Encoder.mlmodelc", "GigaAMv4DecoderStep.mlmodelc", "GigaAMv4JointStep.mlmodelc", "tokens.json",
        ],
        bytes: gigaamSources.reduce(0) { $0 + $1.bytes }, sources: gigaamSources, macOS: 15, parts: [vad])

    public static let cohere = ModelSpec(
        id: "cohere", title: "Cohere",
        langs: "ar de el en es fr it ja ko nl pl pt vi zh".split(separator: " ").map(String.init),
        repo: "FluidInference/cohere-transcribe-2.0-nano-coreml",
        revision: "79acae34e5ca9a7f6c21615788db8fd67305423e",
        folder: "cohere-transcribe-2.0-nano/q8",
        files: [
            "cohere_encoder_v3.mlmodelc", "cohere_decoder_cache_external_v4.mlmodelc",
            "cohere_alignment_head.mlmodelc", "vocab.json", "alignment_tokenizer.json",
        ],
        bytes: 585_262_001, parts: [vad])

    private static let nemotron3Sources = [
        RemoteFile(
            "monolithic/v2/Nemotron3Diarizer_fast128.mlmodelc/analytics/coremldata.bin", 243,
            "a71e06616a3ae7bddef06ce5dfc7fe523a286e489f63a8da2fc4f1e940d560a4"),
        RemoteFile(
            "monolithic/v2/Nemotron3Diarizer_fast128.mlmodelc/coremldata.bin", 758,
            "ebcca7245d8d774305752b9f2b79433ad1858f8a06df3b326e0ae6305d981d25"),
        RemoteFile(
            "monolithic/v2/Nemotron3Diarizer_fast128.mlmodelc/model.mil", 502_794,
            "e7c029a46d9f327bec4c47fc34e5d32ee2cec9ce596950af0c403d05146b4ead"),
        RemoteFile(
            "monolithic/v2/Nemotron3Diarizer_fast128.mlmodelc/weights/weight.bin", 198_590_592,
            "e8c90d2d0e16787a420de6805fd5b7a95c116fac0163208b5bc4d8a9ae459ca4"),
        RemoteFile("learnable_sil_emb.bin", 2048, "d4417b3c0eabdf7c47032fac2b5b5a7ee83d819a6ddda8fd8eaf74e2b5cc4ac7"),
    ]

    /// Speaker turns, up to 8 people a track: the "fast128" preset (10 s chunks). On a 28 min call it was
    /// 20 times faster than "low" and kept similar voices apart better than "low" and "offline".
    public static let nemotron3 = ModelSpec(
        id: "nemotron3", title: "Nemotron-3", langs: [],
        repo: "FluidInference/nemotron-3-diarization-coreml", revision: "25a90f97f254428d4b30374b76af9c74fdee8327",
        folder: "nemotron-3-diarization",
        files: ["monolithic/v2/Nemotron3Diarizer_fast128.mlmodelc", "learnable_sil_emb.bin"],
        bytes: nemotron3Sources.reduce(0) { $0 + $1.bytes }, sources: nemotron3Sources, parts: [])

    private static let wespeakerSources = [
        RemoteFile(
            "FBank.mlmodelc/analytics/coremldata.bin", 243,
            "0e8bd3a8b82ac123580989f490e4d9245127c535857630b543311268accc3f0a"),
        RemoteFile(
            "FBank.mlmodelc/coremldata.bin", 853,
            "57ac436bb0671cbb5527a339134d695f752eb77f7a18966b93c6835335595759"),
        RemoteFile(
            "FBank.mlmodelc/metadata.json", 3409,
            "2623785f5d186893b82d01e84aa33a7704ef763c3309e02055f22dc9d871ce9a"),
        RemoteFile(
            "FBank.mlmodelc/model.mil", 15667,
            "27aaeb21569e81bdbe2eef87789f50a37cfea800039bd134448a9417de2f30ed"),
        RemoteFile(
            "FBank.mlmodelc/weights/weight.bin", 1_776_896,
            "9e83fdd3ea78064b078069e4d9141603c61c47a27fd19e7e3142ff7476f8db36"),
        RemoteFile(
            "Embedding.mlmodelc/analytics/coremldata.bin", 243,
            "8d6706436639b53830b4dbe8aaf9c9a843f7f582d63e16f3cb8bb7c6ccd58682"),
        RemoteFile(
            "Embedding.mlmodelc/coremldata.bin", 704,
            "4a705bac27d151d9642f37609296042a15602a42253039e0921dc9e75da7e004"),
        RemoteFile(
            "Embedding.mlmodelc/metadata.json", 2818,
            "1854371eb6b438fb8aeac96afb45c999af7902581c06afdfcd7ff3cb1ce66be5"),
        RemoteFile(
            "Embedding.mlmodelc/model.mil", 78432, "22fa958aef72a561c21f874a07cbdcd30fdf40ee961c0bc2fb67c119273b46d3"),
        RemoteFile(
            "Embedding.mlmodelc/weights/weight.bin", 13_412_288,
            "99356b2985b8d43880a657024d941d450b38820451ccff903f76ed4e52d1868b"),
    ]

    /// Voiceprints: WeSpeaker ResNet34 of pyannote Community-1 (CC-BY-4.0), its filter bank apart;
    /// the commit FluidAudio pins.
    public static let wespeaker = ModelSpec(
        id: "wespeaker", title: "WeSpeaker", langs: [],
        repo: "FluidInference/speaker-diarization-coreml", revision: "df2625ac79a7ac6b65ad868fee6d80f320da4232",
        folder: "speaker-diarization", files: ["FBank.mlmodelc", "Embedding.mlmodelc"],
        bytes: wespeakerSources.reduce(0) { $0 + $1.bytes }, sources: wespeakerSources, parts: [])

    /// Who speaks when and their voices: no files of its own, the download brings both models.
    public static let speakers = ModelSpec(
        id: "speakers", title: "Nemotron-3 and WeSpeaker", langs: [], repo: "", revision: "", folder: "speakers",
        files: [], bytes: 0, parts: [nemotron3, wespeaker])

    /// The recognizers this macOS can run, in the order Python shows them.
    public static func recognizers(macOS: Int = currentMacOS) -> [ModelSpec] {
        [parakeet, gigaam, cohere].filter { $0.macOS <= macOS }
    }

    /// What the models operation lists: the recognizers, then the speakers model. Other ids are
    /// unknown for every operation.
    public static func listed(macOS: Int = currentMacOS) -> [ModelSpec] {
        recognizers(macOS: macOS) + [speakers].filter { $0.macOS <= macOS }
    }

    public static func spec(_ id: String, macOS: Int = currentMacOS) -> ModelSpec? {
        (listed(macOS: macOS) + [vad]).first { $0.id == id }
    }

    public static var currentMacOS: Int { ProcessInfo.processInfo.operatingSystemVersion.majorVersion }
}

public struct ModelStore: Sendable {
    /// File with the commit of a folder's files; FluidAudio writes it, Installer too.
    static let marker = ".fluidaudio-revision"

    public let root: URL

    public init(root: URL) {
        self.root = root
    }

    /// ~/Library/Application Support/Mnema/models from HOME: the app and the command share it.
    public static func standard(environment: [String: String] = ProcessInfo.processInfo.environment) -> ModelStore {
        let home = environment["HOME"].map { URL(fileURLWithPath: $0) }
            ?? FileManager.default.homeDirectoryForCurrentUser
        return ModelStore(root: home.appendingPathComponent("Library/Application Support/Mnema/models"))
    }

    public func folder(_ spec: ModelSpec) -> URL {
        root.appendingPathComponent(spec.folder, isDirectory: true)
    }

    /// Where Installer collects a model before it appears in `folder`.
    func staging(_ spec: ModelSpec) -> URL {
        root.appendingPathComponent(spec.folder + ".partial", isDirectory: true)
    }

    /// Files of this model (not its parts) that are missing or not ready to load. A bundle needs
    /// its coremldata.bin and no *.partial of an interrupted download; the commit marker
    /// FluidAudio writes must name the pinned revision, or FluidAudio itself refuses the copy.
    public func incomplete(_ spec: ModelSpec) -> [String] {
        let folder = folder(spec)
        let fm = FileManager.default
        let marker = try? String(contentsOf: folder.appendingPathComponent(Self.marker), encoding: .utf8)
        guard marker?.trimmingCharacters(in: .whitespacesAndNewlines) == spec.revision else {
            return spec.files
        }
        return spec.files.filter { name in
            let path = folder.appendingPathComponent(name)
            guard name.hasSuffix(".mlmodelc") else { return !fm.fileExists(atPath: path.path) }
            return !fm.fileExists(atPath: path.appendingPathComponent("coremldata.bin").path)
                || Self.hasPartial(path)
        }
    }

    /// The model and its parts whose own files are not all there: what a download fetches.
    public func pending(_ spec: ModelSpec) -> [ModelSpec] {
        (incomplete(spec).isEmpty ? [] : [spec]) + spec.parts.flatMap(pending)
    }

    public func isInstalled(_ spec: ModelSpec) -> Bool {
        pending(spec).isEmpty
    }

    public func list(macOS: Int = Catalog.currentMacOS) -> [ModelInfo] {
        Catalog.listed(macOS: macOS).map {
            ModelInfo(id: $0.id, title: $0.title, langs: $0.langs, size: $0.size, installed: isInstalled($0))
        }
    }

    /// Bytes still to download: what is already on disk (finished files and partial ones the
    /// download resumes) is not counted again. A model of Installer needs room for two
    /// copies: the downloaded and the compiled one, then the compiled one and Core ML's cache.
    public func remaining(_ spec: ModelSpec) -> Int64 {
        pending(spec).reduce(0) { sum, part in
            guard !part.sources.isEmpty else { return sum + max(0, part.bytes - Self.bytes(in: folder(part))) }
            return sum + max(0, part.bytes - Self.bytes(in: staging(part))) + part.bytes
        }
    }

    /// The download fits on the disk, with a margin for the rest of the system.
    public func checkSpace(for spec: ModelSpec, available: Int64) throws {
        let needed = remaining(spec)
        guard needed == 0 || available >= needed + Self.spaceMargin else {
            throw ASRFailure(.noSpace, "needs \(needed) bytes, \(available) free")
        }
    }

    static let spaceMargin: Int64 = 64 << 20

    private static func hasPartial(_ url: URL) -> Bool {
        let items = FileManager.default.enumerator(at: url, includingPropertiesForKeys: nil)
        while let item = items?.nextObject() as? URL {
            if item.pathExtension == "partial" { return true }
        }
        return false
    }

    /// Size of a file, 0 without one.
    static func size(of url: URL) -> Int64 {
        let attributes = try? FileManager.default.attributesOfItem(atPath: url.path)
        return (attributes?[.size] as? NSNumber)?.int64Value ?? 0
    }

    private static func bytes(in url: URL) -> Int64 {
        let items = FileManager.default.enumerator(at: url, includingPropertiesForKeys: [.fileSizeKey])
        var total: Int64 = 0
        while let item = items?.nextObject() as? URL {
            total += Int64((try? item.resourceValues(forKeys: [.fileSizeKey]).fileSize) ?? 0)
        }
        return total
    }
}

/// One download fraction for the models being fetched, weighted by their sizes; it never goes back.
public final class DownloadMeter: @unchecked Sendable {
    private let sizes: [String: Int64]
    private let total: Int64
    private var done: [String: Double] = [:]
    private var shown = -1.0
    private let lock = NSLock()

    public init(_ models: [ModelSpec]) {
        sizes = Dictionary(models.map { ($0.id, $0.bytes) }, uniquingKeysWith: { first, _ in first })
        total = max(1, sizes.values.reduce(0, +))
    }

    /// The fraction to show after part `id` reached `fraction`, or nil when it would not move.
    public func update(_ id: String, _ fraction: Double) -> Double? {
        lock.lock()
        defer { lock.unlock() }
        guard sizes[id] != nil else { return nil }
        done[id] = max(done[id] ?? 0, min(max(fraction, 0), 1))
        let overall = sizes.reduce(0.0) { $0 + Double($1.value) * (done[$1.key] ?? 0) } / Double(total)
        guard overall > shown + 0.001 || (overall >= 1 && shown < 1) else { return nil }
        shown = overall
        return overall
    }
}

/// An exclusive lock on a file: the app and the command never download into one folder at once.
public final class FileLock {
    private let fd: Int32

    /// Blocks until the lock is free.
    public init(_ url: URL) throws {
        try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        fd = open(url.path, O_RDWR | O_CREAT | O_CLOEXEC, 0o644)
        guard fd >= 0 else { throw ASRFailure(.failed, "cannot open \(url.path): errno \(errno)") }
        while flock(fd, LOCK_EX) != 0 {
            guard errno == EINTR else {
                close(fd)
                throw ASRFailure(.failed, "cannot lock \(url.path): errno \(errno)")
            }
        }
    }

    deinit {
        close(fd)  // closing the descriptor drops the lock
    }
}
