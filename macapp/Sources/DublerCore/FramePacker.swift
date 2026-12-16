import Foundation

/// Packs a continuous Int16 stream into fixed-size s16le frames (CONTRACT §5: ~100 ms binary frames).
/// The remainder is carried over to the next push; `samplesEmitted / sampleRate` is the stream clock.
public struct FramePacker {
    public let frameSamples: Int
    public private(set) var pending: [Int16] = []
    public private(set) var samplesEmitted: Int = 0

    public init(sampleRate: Int = 16000, frameMs: Int = 100) {
        frameSamples = sampleRate * frameMs / 1000
    }

    public mutating func push(_ samples: [Int16]) -> [Data] {
        pending.append(contentsOf: samples)
        var frames: [Data] = []
        var offset = 0
        while pending.count - offset >= frameSamples {
            frames.append(PCM.s16leData(Array(pending[offset..<(offset + frameSamples)])))
            offset += frameSamples
        }
        if offset > 0 {
            pending.removeFirst(offset)
            samplesEmitted += offset
        }
        return frames
    }

    public mutating func reset() {
        pending.removeAll()
        samplesEmitted = 0
    }
}
