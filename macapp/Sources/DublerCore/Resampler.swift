import Foundation

/// Streaming band-limited resampler (Blackman-windowed sinc, precomputed polyphase table).
/// Arbitrary ratio; when downsampling, the cutoff follows the output Nyquist (anti-aliasing).
/// Feed any chunk sizes; output is continuous across chunks.
public final class StreamingResampler {
    public let inRate: Double
    public let outRate: Double
    private let step: Double          // input samples per output sample
    private let halfWidth: Int        // kernel half width, in input samples
    private let phases: Int = 256
    private var table: [Float]        // [phase][2*halfWidth] taps
    private var buf: [Float]          // input history; buf[0] is input index `base`
    private var pos: Double           // position (in buf) of the next output sample

    public init(inRate: Double, outRate: Double, zeroCrossings: Int = 8, rolloff: Double = 0.92) {
        precondition(inRate > 0 && outRate > 0)
        self.inRate = inRate
        self.outRate = outRate
        step = inRate / outRate
        let cutoff = min(1.0, outRate / inRate) * rolloff   // relative to input Nyquist
        halfWidth = Int((Double(zeroCrossings) / cutoff).rounded(.up))
        let taps = 2 * halfWidth
        table = [Float](repeating: 0, count: phases * taps)
        for p in 0..<phases {
            let frac = Double(p) / Double(phases)
            var row = [Double](repeating: 0, count: taps)
            var sum = 0.0
            for j in 0..<taps {
                // tap j corresponds to input index c - halfWidth + 1 + j; distance d = pos - k
                let d = frac + Double(halfWidth - 1 - j)
                let x = cutoff * d
                let sinc = abs(x) < 1e-9 ? 1.0 : sin(Double.pi * x) / (Double.pi * x)
                let wpos = d / Double(halfWidth)
                let w = abs(wpos) >= 1 ? 0 : 0.42 + 0.5 * cos(Double.pi * wpos) + 0.08 * cos(2 * Double.pi * wpos)
                row[j] = sinc * w
                sum += row[j]
            }
            for j in 0..<taps { table[p * taps + j] = Float(row[j] / sum) }   // unity DC gain
        }
        buf = [Float](repeating: 0, count: halfWidth)   // zero history before the first sample
        pos = Double(halfWidth)                           // first output aligns with first input sample
    }

    public func process(_ input: [Float]) -> [Float] {
        buf.append(contentsOf: input)
        let taps = 2 * halfWidth
        var out: [Float] = []
        out.reserveCapacity(Int(Double(input.count) / step) + 2)
        buf.withUnsafeBufferPointer { b in
            table.withUnsafeBufferPointer { t in
                while true {
                    let c = Int(pos)
                    if c + halfWidth >= b.count { break }
                    let frac = pos - Double(c)
                    var ph = Int((frac * Double(phases)).rounded())
                    var cc = c
                    if ph == phases { ph = 0; cc += 1; if cc + halfWidth >= b.count { break } }
                    let start = cc - halfWidth + 1
                    var acc: Float = 0
                    let row = ph * taps
                    for j in 0..<taps { acc += b[start + j] * t[row + j] }
                    out.append(acc)
                    pos += step
                }
            }
        }
        let drop = Int(pos) - halfWidth
        if drop > 0 {
            buf.removeFirst(min(drop, buf.count))
            pos -= Double(drop)
        }
        return out
    }
}
