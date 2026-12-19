import CryptoKit
import Foundation
import Testing

@testable import MnemaASRProtocol

/// huggingface.co of the tests: what it answers to each path, and what it was asked.
final class FakeHub: URLProtocol {
    nonisolated(unsafe) static var files: [String: Data] = [:]
    /// Paths whose next answer ends after this many bytes.
    nonisolated(unsafe) static var cut: [String: Int] = [:]
    nonisolated(unsafe) static var asked: [(path: String, range: String?)] = []

    static var configuration: URLSessionConfiguration {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [FakeHub.self]
        return configuration
    }

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func stopLoading() {}

    override func startLoading() {
        let url = request.url!
        let range = request.value(forHTTPHeaderField: "Range")
        let path = url.host! + url.path
        Self.asked.append((path, range))
        func answer(_ status: Int, _ headers: [String: String] = [:]) {
            let response = HTTPURLResponse(url: url, statusCode: status, httpVersion: "HTTP/1.1", headerFields: headers)!
            client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        }
        guard let whole = Self.files[path] else {
            answer(404)
            client?.urlProtocolDidFinishLoading(self)
            return
        }
        let from = range.flatMap { Int($0.dropFirst("bytes=".count).dropLast()) } ?? 0
        var body = whole.dropFirst(from)
        answer(from > 0 ? 206 : 200, from > 0 ? ["Content-Range": "bytes \(from)-\(whole.count - 1)/\(whole.count)"] : [:])
        if let cut = Self.cut.removeValue(forKey: path) {
            body = body.prefix(cut)
        }
        client?.urlProtocol(self, didLoad: Data(body))
        client?.urlProtocolDidFinishLoading(self)
    }
}

/// Serialized: the fake hub is one for all.
@Suite(.serialized) struct InstallTests {
    let store: ModelStore
    let weights = Data((0..<5000).map { UInt8($0 % 251) })
    let spec: ModelSpec
    let root = "huggingface.co/someone/model/resolve/abc/"

    init() throws {
        store = try temporaryStore()
        let contents = ["Net.mlpackage/weights/weight.bin": weights, "tokens.json": Data("[]".utf8)]
        let sources = contents.keys.sorted().map { path in
            let hash = SHA256.hash(data: contents[path]!).map { String(format: "%02x", $0) }.joined()
            return RemoteFile(path, Int64(contents[path]!.count), hash)
        }
        spec = ModelSpec(
            id: "net", title: "Net", langs: [], repo: "someone/model", revision: "abc", folder: "net",
            files: ["Net.mlmodelc", "tokens.json"], bytes: 5002, sources: sources, parts: [])
        FakeHub.files = Dictionary(uniqueKeysWithValues: contents.map { (root + $0.key, $0.value) })
        FakeHub.cut = [:]
        FakeHub.asked = []
    }

    /// The compiler of the tests: a bundle with the weights it was given.
    func installer(pauses: [Double] = []) -> Installer {
        Installer(store: store, configuration: FakeHub.configuration, pauses: pauses) { package in
            let fm = FileManager.default
            let bundle = fm.temporaryDirectory.appendingPathComponent("\(UUID().uuidString).mlmodelc")
            try fm.createDirectory(at: bundle, withIntermediateDirectories: true)
            try fm.copyItem(
                at: package.appendingPathComponent("weights/weight.bin"), to: bundle.appendingPathComponent("weight.bin"))
            try Data("x".utf8).write(to: bundle.appendingPathComponent("coremldata.bin"))
            return bundle
        }
    }

    func install(_ installer: Installer) async throws {
        try await installer.install(spec, progress: { _ in }, compiling: {})
    }

    func names(_ url: URL) throws -> [String] {
        try FileManager.default.contentsOfDirectory(atPath: url.path).sorted()
    }

    @Test func onlyTheCompiledModelStays() async throws {
        #expect(!store.isInstalled(spec))
        try await install(installer())
        #expect(store.isInstalled(spec))
        #expect(try names(store.folder(spec)) == [".fluidaudio-revision", "Net.mlmodelc", "tokens.json"])
        #expect(try names(store.root) == ["net"])
        let compiled = try Data(contentsOf: store.folder(spec).appendingPathComponent("Net.mlmodelc/weight.bin"))
        #expect(compiled == weights)
    }

    /// A broken connection: the next download asks only for what is missing.
    @Test func interruptedDownloadGoesOn() async throws {
        let path = root + "Net.mlpackage/weights/weight.bin"
        FakeHub.cut = [path: 2000]
        await #expect(throws: (any Error).self) { try await install(installer()) }
        #expect(!store.isInstalled(spec))
        #expect(store.remaining(spec) == 3002 + 5002)  // the rest and the compiled copy
        try await install(installer())
        #expect(store.isInstalled(spec))
        #expect(FakeHub.asked.filter { $0.path == path }.map(\.range) == [nil, "bytes=2000-"])
    }

    @Test func brokenConnectionIsTriedAgain() async throws {
        FakeHub.cut = [root + "Net.mlpackage/weights/weight.bin": 100]
        try await install(installer(pauses: [0]))
        #expect(store.isInstalled(spec))
    }

    /// Other bytes of the same size never reach the models folder, and do not stay to be resumed.
    @Test func wrongChecksumIsRefused() async throws {
        let path = root + "Net.mlpackage/weights/weight.bin"
        FakeHub.files[path] = Data(count: weights.count)
        do {
            try await install(installer())
            Issue.record("installed")
        } catch let failure as ASRFailure {
            #expect(failure.code == .downloadFailed)
        }
        #expect(!FileManager.default.fileExists(atPath: store.folder(spec).path))
        FakeHub.files[path] = weights
        try await install(installer())
        #expect(store.isInstalled(spec))
    }

    @Test func missingFileIsNotTriedAgain() async throws {
        FakeHub.files = [:]
        await #expect(throws: (any Error).self) { try await install(installer(pauses: [0, 0, 0])) }
        #expect(FakeHub.asked.count == 1)
    }

    /// A model published already compiled: its bundle files are fetched as they are, nothing compiles.
    @Test func aCompiledBundleIsPlacedAsDownloaded() async throws {
        let store = try temporaryStore()
        let contents = [
            "deep/v2/Net.mlmodelc/coremldata.bin": Data("x".utf8),
            "deep/v2/Net.mlmodelc/weights/weight.bin": Data((0..<300).map { UInt8($0 % 7) }),
            "silence.bin": Data([1, 2, 3, 4]),
        ]
        let sources = contents.keys.sorted().map { path in
            let hash = SHA256.hash(data: contents[path]!).map { String(format: "%02x", $0) }.joined()
            return RemoteFile(path, Int64(contents[path]!.count), hash)
        }
        let spec = ModelSpec(
            id: "compiled", title: "Compiled", langs: [], repo: "someone/compiled", revision: "def",
            folder: "compiled", files: ["deep/v2/Net.mlmodelc", "silence.bin"], bytes: 305, sources: sources, parts: [])
        FakeHub.files = Dictionary(
            uniqueKeysWithValues: contents.map { ("huggingface.co/someone/compiled/resolve/def/" + $0.key, $0.value) })
        FakeHub.cut = [:]
        let installer = Installer(store: store, configuration: FakeHub.configuration, pauses: []) { _ in
            Issue.record("compiled")
            throw ASRFailure(.failed, "no compiler")
        }
        try await installer.install(spec, progress: { _ in }, compiling: {})
        #expect(store.isInstalled(spec))
        let weights = store.folder(spec).appendingPathComponent("deep/v2/Net.mlmodelc/weights/weight.bin")
        #expect(try Data(contentsOf: weights) == contents["deep/v2/Net.mlmodelc/weights/weight.bin"])
        #expect(!FileManager.default.fileExists(atPath: store.root.appendingPathComponent("compiled.partial").path))
    }
}
