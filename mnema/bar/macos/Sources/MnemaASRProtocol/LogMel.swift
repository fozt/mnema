// Features of GigaAM-v4, as its own extractor makes them (torchaudio, 16 kHz): 64 HTK mel bins
// over a 320-sample Hann window every 160 samples, no centering, natural log. The reference values
// are tests/fixtures/gigaam-features-v1.json, shared with the ONNX side.
import Accelerate

public final class LogMel {
    public static let sampleRate = 16000
    public static let bins = 64
    public static let window = 320
    public static let hop = 160

    /// Frequencies of the transform, the zero and the Nyquist one included.
    private static let bands = window / 2 + 1

    private let transform: vDSP_DFT_Setup
    private let hann: [Float]
    /// bins × bands
    private let filters: [Float]

    public init() {
        // 320 = 5 · 2⁶, a length vDSP supports
        transform = vDSP_DFT_zrop_CreateSetup(nil, vDSP_Length(Self.window), .FORWARD)!
        hann = (0..<Self.window).map { Float(0.5 - 0.5 * cos(2 * Double.pi * Double($0) / Double(Self.window))) }
        filters = Self.melFilters()
    }

    deinit {
        vDSP_DFT_DestroySetup(transform)
    }

    /// Whole windows only: the tail shorter than a hop is dropped.
    public static func frames(_ samples: Int) -> Int {
        samples < window ? 0 : (samples - window) / hop + 1
    }

    /// bins × frames values, a row per mel bin.
    public func features(_ samples: [Float]) -> [Float] {
        let frames = Self.frames(samples.count)
        guard frames > 0 else { return [] }
        let half = Self.window / 2
        var power = [Float](repeating: 0, count: Self.bands * frames)
        var frame = [Float](repeating: 0, count: Self.window)
        var even = [Float](repeating: 0, count: half)
        var odd = even, real = even, imaginary = even
        for t in 0..<frames {
            samples.withUnsafeBufferPointer {
                vDSP_vmul($0.baseAddress! + t * Self.hop, 1, hann, 1, &frame, 1, vDSP_Length(Self.window))
            }
            for i in 0..<half {
                even[i] = frame[2 * i]
                odd[i] = frame[2 * i + 1]
            }
            vDSP_DFT_Execute(transform, even, odd, &real, &imaginary)
            // vDSP gives twice the spectrum, with the Nyquist value in place of the zero imaginary part
            power[t] = real[0] * real[0] / 4
            power[half * frames + t] = imaginary[0] * imaginary[0] / 4
            for k in 1..<half {
                power[k * frames + t] = (real[k] * real[k] + imaginary[k] * imaginary[k]) / 4
            }
        }
        var mel = [Float](repeating: 0, count: Self.bins * frames)
        vDSP_mmul(
            filters, 1, power, 1, &mel, 1,
            vDSP_Length(Self.bins), vDSP_Length(frames), vDSP_Length(Self.bands))
        vDSP.clip(mel, to: 1e-9...1e9, result: &mel)
        vForce.log(mel, result: &mel)
        return mel
    }

    /// Triangles between points evenly spaced on the HTK mel scale from 0 to 8 kHz, not normalized.
    private static func melFilters() -> [Float] {
        let nyquist = Double(sampleRate) / 2
        let top = 2595 * log10(1 + nyquist / 700)
        let points = (0..<bins + 2).map { 700 * (pow(10, top * Double($0) / Double(bins + 1) / 2595) - 1) }
        var filters = [Float](repeating: 0, count: bins * bands)
        for bin in 0..<bins {
            let (low, center, high) = (points[bin], points[bin + 1], points[bin + 2])
            for band in 0..<bands {
                let frequency = nyquist * Double(band) / Double(bands - 1)
                let height = min((frequency - low) / (center - low), (high - frequency) / (high - center))
                filters[bin * bands + band] = Float(max(0, height))
            }
        }
        return filters
    }
}
