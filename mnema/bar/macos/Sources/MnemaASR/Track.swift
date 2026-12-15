import AVFoundation
import Foundation
import MnemaASRProtocol

/// A WAV Python prepared; one that does not open is bad_audio.
struct Track {
    static let rate = 16_000

    let url: URL
    private let file: AVAudioFile

    init(_ url: URL) throws {
        self.url = url
        do {
            file = try AVAudioFile(forReading: url, commonFormat: .pcmFormatFloat32, interleaved: false)
        } catch {
            throw ASRFailure(.badAudio, "\(url.lastPathComponent): \(error.localizedDescription)")
        }
    }

    var samples: Int { Int(file.length) }

    var duration: Double {
        Double(file.length) / file.processingFormat.sampleRate
    }

    func requireSpeechFormat() throws {
        guard file.processingFormat.sampleRate == Double(Self.rate), file.processingFormat.channelCount == 1 else {
            throw ASRFailure(.badAudio, "\(url.lastPathComponent): not 16 kHz mono")
        }
    }

    func read(_ range: Range<Int>) throws -> [Float] {
        guard let buffer = AVAudioPCMBuffer(
            pcmFormat: file.processingFormat, frameCapacity: AVAudioFrameCount(range.count))
        else { throw ASRFailure(.failed, "no audio buffer") }
        do {
            if file.framePosition != range.lowerBound { file.framePosition = AVAudioFramePosition(range.lowerBound) }
            try file.read(into: buffer, frameCount: AVAudioFrameCount(range.count))
        } catch {
            throw ASRFailure(.badAudio, "\(url.lastPathComponent): \(error)")
        }
        guard let channel = buffer.floatChannelData?[0] else { return [] }
        return Array(UnsafeBufferPointer(start: channel, count: Int(buffer.frameLength)))
    }
}
