import Accelerate
@preconcurrency import CoreML
import Foundation
import MnemaASRProtocol

/// GigaAM-v4 (Russian and English, with punctuation) on CoreML: a Zapformer encoder over a fixed
/// 30 s window and a greedy RNN-T decoder.
struct GigaAM {
    static let maxSamples = 30 * LogMel.sampleRate

    private let runner: Runner

    /// Folder with compiled GigaAMv4Encoder/DecoderStep/JointStep.mlmodelc and tokens.json
    init(folder: URL) async throws {
        guard #available(macOS 15, *) else {  // the published models use operations of macOS 15
            throw ASRFailure(.unsupportedMac, "GigaAM needs macOS 15 or later")
        }
        func model(_ name: String, _ units: MLComputeUnits) async throws -> MLModel {
            let configuration = MLModelConfiguration()
            configuration.computeUnits = units
            return try await MLModel.load(
                contentsOf: folder.appendingPathComponent("GigaAMv4\(name).mlmodelc"), configuration: configuration)
        }
        let pieces = try JSONDecoder().decode(
            [String].self, from: Data(contentsOf: folder.appendingPathComponent("tokens.json")))
        guard pieces.count == Runner.blank else {
            throw ASRFailure(.failed, "tokens.json has \(pieces.count) pieces, not \(Runner.blank)")
        }
        // Measured on an M1 Pro, macOS 15: the GPU repeats the original; the Neural Engine loses words
        // (FLEURS ru: WER 5.5 % against 3.3 %); for the CPU the first load had not finished in 30 minutes.
        runner = try Runner(
            encoder: try await model("Encoder", .cpuAndGPU), decoder: try await model("DecoderStep", .cpuOnly),
            joint: try await model("JointStep", .cpuOnly), pieces: pieces)
    }

    /// One window of at most 30 s, 16 kHz mono → tokens with seconds from the window start
    func tokens(_ samples: [Float]) async throws -> [TokenTime] {
        guard samples.count <= Self.maxSamples else {
            throw ASRFailure(.failed, "a window of \(samples.count) samples is longer than 30 s")
        }
        return try await runner.tokens(samples)
    }
}

/// Owns the arrays the networks read and write, the same ones on every call: one window at a time.
private actor Runner {
    static let blank = 1024
    private static let maxSymbols = 10
    private static let frameSeconds = 0.04
    private static let melFrames = 2999
    private static let encoderFrames = 750
    private static let encoderSize = 768
    private static let stateSize = 320

    private let encoder: MLModel
    private let decoder: MLModel
    private let joint: MLModel
    private let pieces: [String]
    private let logMel = LogMel()

    private let features: MLMultiArray
    private let length: MLMultiArray
    private let encoderInput: MLFeatureProvider
    /// encoderFrames × encoderSize
    private var encoded = [Float](repeating: 0, count: encoderFrames * encoderSize)

    private let token: MLMultiArray
    /// The LSTM reads one state and writes the other; current is the one to read.
    private let states: [(h: MLMultiArray, c: MLMultiArray)]
    private let decoderInputs: [MLFeatureProvider]
    private let decoderOptions: [MLPredictionOptions]
    private var current = 0

    private let frame: MLMultiArray
    private let logits: MLMultiArray
    private let jointInput: MLFeatureProvider
    private let jointOptions = MLPredictionOptions()

    init(encoder: MLModel, decoder: MLModel, joint: MLModel, pieces: [String]) throws {
        self.encoder = encoder
        self.decoder = decoder
        self.joint = joint
        self.pieces = pieces

        features = try Self.zeros([1, LogMel.bins, Self.melFrames])
        length = try Self.zeros([1], .int32)
        encoderInput = try MLDictionaryFeatureProvider(dictionary: ["features": features, "length": length])

        token = try Self.zeros([1, 1], .int32)
        let prediction = try Self.zeros([1, Self.stateSize])
        let shape = [1, 1, Self.stateSize]
        states = [(try Self.zeros(shape), try Self.zeros(shape)), (try Self.zeros(shape), try Self.zeros(shape))]
        decoderInputs = try states.map { [token] in
            try MLDictionaryFeatureProvider(dictionary: ["token": token, "h_in": $0.h, "c_in": $0.c])
        }
        decoderOptions = states.reversed().map {
            let options = MLPredictionOptions()
            options.outputBackings = ["dec_out": prediction, "h_out": $0.h, "c_out": $0.c]
            return options
        }

        frame = try Self.zeros([1, Self.encoderSize])
        logits = try Self.zeros([1, Self.blank + 1])
        jointInput = try MLDictionaryFeatureProvider(dictionary: ["enc_t": frame, "dec_t": prediction])
        jointOptions.outputBackings = ["logits": logits]
    }

    func tokens(_ samples: [Float]) throws -> [TokenTime] {
        let mel = logMel.features(samples)
        guard !mel.isEmpty else { return [] }
        let frames = try encode(mel, frames: mel.count / LogMel.bins)
        for array in [states[0].h, states[0].c] {
            vDSP_vclr(Self.floats(array), 1, vDSP_Length(array.count))
        }
        current = 0
        let emitted = try Transducer.greedy(
            frames: frames, blank: Self.blank, maxSymbols: Self.maxSymbols, predict: predict, best: best)
        return Transducer.times(emitted, pieces: pieces, frameSeconds: Self.frameSeconds)
    }

    /// Fills encoded; returns how many of its frames are speech, not padding.
    private func encode(_ mel: [Float], frames: Int) throws -> Int {
        let input = Self.floats(features)
        vDSP_vclr(input, 1, vDSP_Length(features.count))
        mel.withUnsafeBufferPointer {
            for bin in 0..<LogMel.bins {
                (input + bin * Self.melFrames).update(from: $0.baseAddress! + bin * frames, count: frames)
            }
        }
        length.dataPointer.assumingMemoryBound(to: Int32.self).pointee = Int32(frames)
        let output = try encoder.prediction(from: encoderInput)
        guard let result = output.featureValue(for: "encoded")?.multiArrayValue, result.dataType == .float16,
            result.shape.map(\.intValue) == [1, Self.encoderSize, Self.encoderFrames],
            result.strides[2].intValue == 1
        else { throw ASRFailure(.failed, "unexpected output of the GigaAM encoder") }
        var rows = [Float](repeating: 0, count: encoded.count)
        let stride = result.strides[1].intValue * MemoryLayout<UInt16>.stride  // rows may be padded
        result.withUnsafeBytes { half in
            rows.withUnsafeMutableBytes { float in
                var source = vImage_Buffer(
                    data: UnsafeMutableRawPointer(mutating: half.baseAddress!), height: vImagePixelCount(Self.encoderSize),
                    width: vImagePixelCount(Self.encoderFrames), rowBytes: stride)
                var target = vImage_Buffer(
                    data: float.baseAddress!, height: vImagePixelCount(Self.encoderSize),
                    width: vImagePixelCount(Self.encoderFrames),
                    rowBytes: Self.encoderFrames * MemoryLayout<Float>.stride)
                vImageConvert_Planar16FtoPlanarF(&source, &target, 0)
            }
        }
        vDSP_mtrans(rows, 1, &encoded, 1, vDSP_Length(Self.encoderFrames), vDSP_Length(Self.encoderSize))
        return min((frames + 3) / 4, Self.encoderFrames)
    }

    private func predict(_ next: Int) throws {
        token.dataPointer.assumingMemoryBound(to: Int32.self).pointee = Int32(next)
        _ = try decoder.prediction(from: decoderInputs[current], options: decoderOptions[current])
        current = 1 - current
    }

    private func best(_ index: Int) throws -> Int {
        encoded.withUnsafeBufferPointer {
            Self.floats(frame).update(from: $0.baseAddress! + index * Self.encoderSize, count: Self.encoderSize)
        }
        _ = try joint.prediction(from: jointInput, options: jointOptions)
        var top: Float = 0
        var best: vDSP_Length = 0
        vDSP_maxvi(Self.floats(logits), 1, &top, &best, vDSP_Length(logits.count))
        return Int(best)
    }

    private static func zeros(_ shape: [Int], _ type: MLMultiArrayDataType = .float32) throws -> MLMultiArray {
        let array = try MLMultiArray(shape: shape.map { NSNumber(value: $0) }, dataType: type)
        memset(array.dataPointer, 0, array.count * 4)  // float32 or int32
        return array
    }

    private static func floats(_ array: MLMultiArray) -> UnsafeMutablePointer<Float> {
        array.dataPointer.assumingMemoryBound(to: Float.self)
    }
}
