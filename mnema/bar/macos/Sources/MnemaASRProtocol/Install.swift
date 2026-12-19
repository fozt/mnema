// Download of a model FluidAudio has no repository for: pinned files from huggingface.co, each
// checked by size and sha256, compiled by Core ML (or published compiled) and placed as a whole
// folder.
import CryptoKit
import Foundation

public struct RemoteFile: Sendable, Equatable {
    /// Path in the repository and in the staging folder.
    public let path: String
    public let bytes: Int64
    public let sha256: String

    public init(_ path: String, _ bytes: Int64, _ sha256: String) {
        self.path = path
        self.bytes = bytes
        self.sha256 = sha256
    }
}

public struct Installer: Sendable {
    let store: ModelStore
    /// Core ML's compiler: an .mlpackage → a temporary .mlmodelc.
    let compile: @Sendable (URL) async throws -> URL
    let configuration: URLSessionConfiguration
    /// Pauses before the next tries of a file; a try that brought bytes starts them over.
    let pauses: [Double]

    public init(
        store: ModelStore, configuration: URLSessionConfiguration = .ephemeral, pauses: [Double] = [1, 3, 10, 30],
        compile: @escaping @Sendable (URL) async throws -> URL
    ) {
        self.store = store
        self.compile = compile
        self.configuration = configuration
        self.pauses = pauses
    }

    /// Finished files and the beginning of an interrupted one stay in the staging folder next to the
    /// target: the next download goes on from there.
    public func install(
        _ spec: ModelSpec, progress: @escaping @Sendable (Double) -> Void, compiling: () -> Void
    ) async throws {
        let fm = FileManager.default
        let staging = store.staging(spec)
        let total = Double(max(1, spec.sources.reduce(0) { $0 + $1.bytes }))
        var done: Int64 = 0
        for file in spec.sources {
            let before = done
            try await fetch(file, of: spec, to: staging.appendingPathComponent(file.path)) {
                progress(Double(before + $0) / total)
            }
            done += file.bytes
            progress(Double(done) / total)
        }

        compiling()
        let ready = staging.appendingPathComponent("ready", isDirectory: true)
        try? fm.removeItem(at: ready)
        try fm.createDirectory(at: ready, withIntermediateDirectories: true)
        for name in spec.files {
            let target = ready.appendingPathComponent(name)
            let downloaded = staging.appendingPathComponent(name)
            try fm.createDirectory(at: target.deletingLastPathComponent(), withIntermediateDirectories: true)
            if name.hasSuffix(".mlmodelc") && !fm.fileExists(atPath: downloaded.path) {
                let package = name.replacingOccurrences(of: ".mlmodelc", with: ".mlpackage")
                let compiled = try await compile(staging.appendingPathComponent(package))
                try fm.moveItem(at: compiled, to: target)
            } else {
                try fm.copyItem(at: downloaded, to: target)
            }
        }
        try Data((spec.revision + "\n").utf8).write(to: ready.appendingPathComponent(ModelStore.marker))
        let folder = store.folder(spec)
        if fm.fileExists(atPath: folder.path) { try fm.removeItem(at: folder) }  // another revision or a broken copy
        try fm.moveItem(at: ready, to: folder)
        try? fm.removeItem(at: staging)
    }

    private func fetch(
        _ file: RemoteFile, of spec: ModelSpec, to target: URL, progress: @escaping @Sendable (Int64) -> Void
    ) async throws {
        let fm = FileManager.default
        if fm.fileExists(atPath: target.path) {
            if try Self.matches(target, file) { return }
            try fm.removeItem(at: target)
        }
        try fm.createDirectory(at: target.deletingLastPathComponent(), withIntermediateDirectories: true)
        let url = URL(string: "https://huggingface.co/\(spec.repo)/resolve/\(spec.revision)/\(file.path)")!
        let partial = target.appendingPathExtension("partial")
        var tries = 0
        while true {
            let had = ModelStore.size(of: partial)
            do {
                if had != file.bytes {
                    try await Transfer(partial, limit: file.bytes, progress: progress).run(url, configuration)
                }
                guard ModelStore.size(of: partial) == file.bytes else {
                    throw ASRFailure(.downloadFailed, "\(file.path) ended early")  // the next try goes on from here
                }
                guard try Self.matches(partial, file) else {
                    try fm.removeItem(at: partial)
                    throw ASRFailure(.downloadFailed, "\(file.path) does not match its checksum")
                }
                try fm.moveItem(at: partial, to: target)
                return
            } catch {
                if Task.isCancelled || Transfer.isFinal(error) { throw error }
                tries = ModelStore.size(of: partial) > had ? 1 : tries + 1
                guard tries <= pauses.count else { throw error }
                try await Task.sleep(nanoseconds: UInt64(pauses[tries - 1] * 1e9))
            }
        }
    }

    static func matches(_ url: URL, _ file: RemoteFile) throws -> Bool {
        guard ModelStore.size(of: url) == file.bytes else { return false }
        let handle = try FileHandle(forReadingFrom: url)
        defer { try? handle.close() }
        var hash = SHA256()
        while try autoreleasepool(invoking: {
            guard let part = try handle.read(upToCount: 4 << 20), !part.isEmpty else { return false }
            hash.update(data: part)
            return true
        }) {}
        return hash.finalize().map { String(format: "%02x", $0) }.joined() == file.sha256
    }
}

/// One request appended to a partial file from where it ends.
private final class Transfer: NSObject, URLSessionDataDelegate, @unchecked Sendable {
    private struct Refused: Error {
        let status: Int
        let path: String
    }

    private let partial: URL
    private let limit: Int64
    private let progress: @Sendable (Int64) -> Void
    // The session calls the delegate on one serial queue.
    private var handle: FileHandle?
    private var written: Int64 = 0
    private var failure: Error?
    private var finished: CheckedContinuation<Void, Error>?

    init(_ partial: URL, limit: Int64, progress: @escaping @Sendable (Int64) -> Void) {
        self.partial = partial
        self.limit = limit
        self.progress = progress
    }

    /// A refusal that another try would not change: no such file, no access, no space.
    static func isFinal(_ error: Error) -> Bool {
        if let refused = error as? Refused { return [401, 403, 404, 410].contains(refused.status) }
        return DiskSpace.isOut(error)
    }

    func run(_ url: URL, _ configuration: URLSessionConfiguration) async throws {
        if !FileManager.default.fileExists(atPath: partial.path) {
            try Data().write(to: partial)
        }
        let handle = try FileHandle(forWritingTo: partial)
        defer { try? handle.close() }
        self.handle = handle
        written = Int64(try handle.seekToEnd())
        if written > limit { try restart() }
        var request = URLRequest(url: url, timeoutInterval: 60)
        request.setValue("identity", forHTTPHeaderField: "Accept-Encoding")  // sizes as published
        if written > 0 { request.setValue("bytes=\(written)-", forHTTPHeaderField: "Range") }
        let session = URLSession(configuration: configuration, delegate: self, delegateQueue: nil)
        defer { session.finishTasksAndInvalidate() }
        let task = session.dataTask(with: request)
        try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { continuation in
                finished = continuation
                task.resume()
            }
        } onCancel: {
            task.cancel()
        }
    }

    private func restart() throws {
        try handle?.truncate(atOffset: 0)
        written = 0
    }

    func urlSession(
        _ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void
    ) {
        let host = request.url?.host ?? ""  // the file store of Hugging Face
        let known = host == "huggingface.co" || host.hasSuffix(".huggingface.co") || host.hasSuffix(".hf.co")
        guard known, request.url?.scheme == "https" else { return completionHandler(nil) }
        var next = request
        next.setValue(task.originalRequest?.value(forHTTPHeaderField: "Range"), forHTTPHeaderField: "Range")
        completionHandler(next)
    }

    func urlSession(
        _ session: URLSession, dataTask: URLSessionDataTask, didReceive response: URLResponse,
        completionHandler: @escaping (URLSession.ResponseDisposition) -> Void
    ) {
        let http = response as? HTTPURLResponse
        do {
            switch http?.statusCode {
            case 206 where http?.value(forHTTPHeaderField: "Content-Range")?.hasPrefix("bytes \(written)-") == true:
                break
            case 200:
                try restart()  // the whole file again
            default:
                if http?.statusCode == 206 || http?.statusCode == 416 { try restart() }
                throw Refused(status: http?.statusCode ?? 0, path: partial.lastPathComponent)
            }
            completionHandler(.allow)
        } catch {
            failure = error
            completionHandler(.cancel)
        }
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive data: Data) {
        guard failure == nil else { return }
        do {
            guard written + Int64(data.count) <= limit else {
                try restart()
                throw ASRFailure(.downloadFailed, "\(partial.lastPathComponent) is longer than published")
            }
            try handle?.write(contentsOf: data)
            written += Int64(data.count)
            progress(written)
        } catch {
            failure = error
            dataTask.cancel()
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        if let error = failure ?? error {
            finished?.resume(throwing: error)
        } else {
            finished?.resume()
        }
        finished = nil
    }
}

public enum DiskSpace {
    /// The error, or one it wraps, says the disk is full.
    public static func isOut(_ error: Error) -> Bool {
        let ns = error as NSError
        if ns.domain == NSCocoaErrorDomain && ns.code == NSFileWriteOutOfSpaceError { return true }
        if ns.domain == NSPOSIXErrorDomain && ns.code == Int(ENOSPC) { return true }
        return (ns.userInfo[NSUnderlyingErrorKey] as? Error).map(isOut) ?? false
    }
}
