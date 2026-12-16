import Foundation

/// Small PCM helpers shared by the capture path, the player and the tests.
public enum PCM {
    /// Interleaved multi-channel float → mono (arithmetic mean of channels).
    public static func downmix(interleaved samples: UnsafeBufferPointer<Float>, channels: Int) -> [Float] {
        precondition(channels > 0)
        let frames = samples.count / channels
        if channels == 1 { return Array(samples.prefix(frames)) }
        var out = [Float](repeating: 0, count: frames)
        let scale = 1.0 / Float(channels)
        for f in 0..<frames {
            var acc: Float = 0
            let base = f * channels
            for c in 0..<channels { acc += samples[base + c] }
            out[f] = acc * scale
        }
        return out
    }

    public static func downmix(interleaved samples: [Float], channels: Int) -> [Float] {
        samples.withUnsafeBufferPointer { downmix(interleaved: $0, channels: channels) }
    }

    /// Float [-1, 1] → Int16 with clipping and rounding.
    public static func toS16(_ samples: [Float]) -> [Int16] {
        samples.map { v in
            let c = max(-1.0, min(1.0, v))
            return Int16((c * 32767.0).rounded())
        }
    }

    public static func fromS16(_ samples: [Int16]) -> [Float] {
        samples.map { Float($0) / 32768.0 }
    }

    /// Int16 → little-endian bytes (s16le).
    public static func s16leData(_ samples: [Int16]) -> Data {
        var d = Data(count: samples.count * 2)
        d.withUnsafeMutableBytes { raw in
            let p = raw.bindMemory(to: Int16.self)
            for i in 0..<samples.count { p[i] = samples[i].littleEndian }
        }
        return d
    }

    /// s16le bytes → Int16 (an odd trailing byte is ignored).
    public static func s16FromLE(_ data: Data) -> [Int16] {
        let n = data.count / 2
        var out = [Int16](repeating: 0, count: n)
        data.withUnsafeBytes { raw in
            for i in 0..<n {
                let lo = UInt16(raw[2 * i]), hi = UInt16(raw[2 * i + 1])
                out[i] = Int16(bitPattern: lo | (hi << 8))
            }
        }
        return out
    }

    public static func rms(_ samples: [Float]) -> Float {
        guard !samples.isEmpty else { return 0 }
        var acc: Double = 0
        for v in samples { acc += Double(v) * Double(v) }
        return Float((acc / Double(samples.count)).squareRoot())
    }

    public static func rms(_ samples: [Int16]) -> Float {
        guard !samples.isEmpty else { return 0 }
        var acc: Double = 0
        for v in samples { let f = Double(v) / 32768.0; acc += f * f }
        return Float((acc / Double(samples.count)).squareRoot())
    }

    /// Frequency estimate from zero crossings (for tone checks in tests/selftest).
    public static func zeroCrossingFrequency(_ samples: [Float], sampleRate: Double) -> Double {
        guard samples.count > 2 else { return 0 }
        var crossings = 0
        for i in 1..<samples.count where (samples[i - 1] < 0) != (samples[i] < 0) { crossings += 1 }
        return Double(crossings) / 2.0 / (Double(samples.count) / sampleRate)
    }
}
