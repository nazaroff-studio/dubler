import Foundation

/// A dubbed phrase received from the server (`audio` message), decoded to mono Int16.
public struct DubClip: Equatable {
    public let id: Int
    public let t0: Double          // stream time of the phrase start, seconds from the first sent sample
    public let sampleRate: Double
    public let samples: [Int16]

    public init(id: Int, t0: Double, sampleRate: Double, samples: [Int16]) {
        self.id = id; self.t0 = t0; self.sampleRate = sampleRate; self.samples = samples
    }

    public var duration: Double { Double(samples.count) / sampleRate }
}

/// CONTRACT §5: play FIFO; if behind the stream by more than `speedupLag` — speed up (pitch kept) up to
/// `maxRate`; phrases more stale than `dropLag` are skipped. Lag = stream "now" (samples sent / 16 kHz) − clip t0.
public struct PlaybackPolicy: Equatable {
    public enum Decision: Equatable {
        case play(rate: Double)
        case drop
    }

    public var speedupLag: Double = 6.0
    public var dropLag: Double = 15.0
    public var maxRate: Double = 1.15
    /// Lag range over which the rate ramps 1.0 → maxRate (avoids a sudden jump at 6 s).
    public var rampSeconds: Double = 2.0

    public init() {}

    public func lag(clipT0: Double, streamNow: Double) -> Double { streamNow - clipT0 }

    public func decide(clipT0: Double, streamNow: Double) -> Decision {
        let lag = lag(clipT0: clipT0, streamNow: streamNow)
        if lag > dropLag { return .drop }
        if lag <= speedupLag { return .play(rate: 1.0) }
        let k = min(1.0, (lag - speedupLag) / rampSeconds)
        return .play(rate: 1.0 + k * (maxRate - 1.0))
    }
}

/// FIFO of clips with the policy applied at dequeue time (one clip scheduled at a time).
public struct ClipQueue {
    public private(set) var clips: [DubClip] = []
    public var policy: PlaybackPolicy

    public init(policy: PlaybackPolicy = PlaybackPolicy()) { self.policy = policy }

    public var count: Int { clips.count }

    public mutating func enqueue(_ clip: DubClip) { clips.append(clip) }

    public mutating func clear() { clips.removeAll() }

    public struct Next {
        public let clip: DubClip?
        public let rate: Double
        public let dropped: [DubClip]
    }

    /// Next playable clip and its rate; stale clips are removed and returned in `dropped`.
    public mutating func next(streamNow: Double) -> Next {
        var dropped: [DubClip] = []
        while !clips.isEmpty {
            let c = clips.removeFirst()
            switch policy.decide(clipT0: c.t0, streamNow: streamNow) {
            case .drop: dropped.append(c)
            case .play(let rate): return Next(clip: c, rate: rate, dropped: dropped)
            }
        }
        return Next(clip: nil, rate: 1.0, dropped: dropped)
    }
}
