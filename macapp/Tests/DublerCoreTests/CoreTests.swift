import XCTest
@testable import DublerCore

final class PCMTests: XCTestCase {
    func testDownmixStereoAverages() {
        let mono = PCM.downmix(interleaved: [1, 0, 0.5, 0.5, -1, 1], channels: 2)
        XCTAssertEqual(mono, [0.5, 0.5, 0])
    }

    func testDownmixDropsPartialFrame() {
        XCTAssertEqual(PCM.downmix(interleaved: [1, 1, 1], channels: 2), [1])
    }

    func testS16ClipAndRoundTrip() {
        let s = PCM.toS16([0, 1, -1, 2, -2, 0.5])
        XCTAssertEqual(s, [0, 32767, -32767, 32767, -32767, 16384])
        let d = PCM.s16leData([1, -2, 0x1234])
        XCTAssertEqual([UInt8](d), [0x01, 0x00, 0xFE, 0xFF, 0x34, 0x12])
        XCTAssertEqual(PCM.s16FromLE(d), [1, -2, 0x1234])
    }

    func testRMSOfSine() {
        let x = (0..<48000).map { Float(sin(2 * Double.pi * 440 * Double($0) / 48000)) }
        XCTAssertEqual(PCM.rms(x), Float(1 / 2.0.squareRoot()), accuracy: 0.001)
    }
}

final class ResamplerTests: XCTestCase {
    private func sine(_ f: Double, rate: Double, seconds: Double, amp: Float = 0.5) -> [Float] {
        (0..<Int(rate * seconds)).map { amp * Float(sin(2 * Double.pi * f * Double($0) / rate)) }
    }

    /// 48 kHz → 16 kHz in odd-sized chunks: length, amplitude and frequency preserved.
    func testDownsample48to16KeepsTone() {
        let r = StreamingResampler(inRate: 48000, outRate: 16000)
        let input = sine(440, rate: 48000, seconds: 2)
        var out: [Float] = []
        var i = 0
        let chunks = [480, 512, 333, 1024, 7]
        var k = 0
        while i < input.count {
            let n = min(chunks[k % chunks.count], input.count - i)
            out += r.process(Array(input[i..<(i + n)]))
            i += n; k += 1
        }
        XCTAssertEqual(Double(out.count), 32000, accuracy: 40)          // only the kernel tail is held back
        let steady = Array(out[1000..<31000])
        XCTAssertEqual(PCM.rms(steady), 0.5 / Float(2.0.squareRoot()), accuracy: 0.01)
        XCTAssertEqual(PCM.zeroCrossingFrequency(steady, sampleRate: 16000), 440, accuracy: 3)
    }

    /// Non-integer ratio (44.1 kHz) also works.
    func testDownsample44_1to16() {
        let r = StreamingResampler(inRate: 44100, outRate: 16000)
        let out = r.process(sine(1000, rate: 44100, seconds: 1))
        XCTAssertEqual(Double(out.count), 16000, accuracy: 40)
        let steady = Array(out[500..<15000])
        XCTAssertEqual(PCM.rms(steady), 0.3536, accuracy: 0.01)
        XCTAssertEqual(PCM.zeroCrossingFrequency(steady, sampleRate: 16000), 1000, accuracy: 5)
    }

    /// A tone above the output Nyquist (8 kHz) must be suppressed, not aliased.
    func testAntiAliasing() {
        let r = StreamingResampler(inRate: 48000, outRate: 16000)
        let out = r.process(sine(12000, rate: 48000, seconds: 1))
        XCTAssertLessThan(PCM.rms(Array(out[500..<15000])), 0.01)
    }

    func testChunkingIsTransparent() {
        let input = sine(300, rate: 48000, seconds: 0.5)
        let whole = StreamingResampler(inRate: 48000, outRate: 16000).process(input)
        let r = StreamingResampler(inRate: 48000, outRate: 16000)
        var parts: [Float] = []
        for s in stride(from: 0, to: input.count, by: 100) { parts += r.process(Array(input[s..<min(s + 100, input.count)])) }
        XCTAssertEqual(whole.count, parts.count)
        for (a, b) in zip(whole, parts) { XCTAssertEqual(a, b, accuracy: 1e-6) }
    }
}

final class FramePackerTests: XCTestCase {
    func testExact1600SampleFramesWithCarry() {
        var p = FramePacker(sampleRate: 16000, frameMs: 100)
        XCTAssertEqual(p.frameSamples, 1600)
        XCTAssertTrue(p.push([Int16](repeating: 1, count: 1000)).isEmpty)
        let f = p.push([Int16](repeating: 2, count: 2500))   // 3500 total → 2 frames, 300 carried
        XCTAssertEqual(f.count, 2)
        XCTAssertEqual(f.map(\.count), [3200, 3200])
        XCTAssertEqual(p.pending.count, 300)
        XCTAssertEqual(p.samplesEmitted, 3200)
        // order preserved: frame 0 = 1000×1 then 600×2
        let s0 = PCM.s16FromLE(f[0])
        XCTAssertEqual(s0[999], 1); XCTAssertEqual(s0[1000], 2)
        p.reset()
        XCTAssertEqual(p.samplesEmitted, 0); XCTAssertTrue(p.pending.isEmpty)
    }
}

final class PolicyTests: XCTestCase {
    func testDecisions() {
        let p = PlaybackPolicy()
        XCTAssertEqual(p.decide(clipT0: 10, streamNow: 14), .play(rate: 1.0))
        XCTAssertEqual(p.decide(clipT0: 10, streamNow: 16), .play(rate: 1.0))          // exactly 6 s
        if case .play(let r) = p.decide(clipT0: 10, streamNow: 17) { XCTAssertEqual(r, 1.075, accuracy: 1e-9) } else { XCTFail() }
        XCTAssertEqual(p.decide(clipT0: 10, streamNow: 20), .play(rate: 1.15))
        XCTAssertEqual(p.decide(clipT0: 10, streamNow: 25), .play(rate: 1.15))          // exactly 15 s: still played
        XCTAssertEqual(p.decide(clipT0: 10, streamNow: 25.01), .drop)
    }

    func testQueueDropsStaleAndKeepsFifo() {
        var q = ClipQueue()
        func clip(_ id: Int, _ t0: Double) -> DubClip { DubClip(id: id, t0: t0, sampleRate: 24000, samples: [0]) }
        q.enqueue(clip(1, 0)); q.enqueue(clip(2, 3)); q.enqueue(clip(3, 13)); q.enqueue(clip(4, 14))
        let n = q.next(streamNow: 20)
        XCTAssertEqual(n.dropped.map(\.id), [1, 2])
        XCTAssertEqual(n.clip?.id, 3)
        XCTAssertEqual(n.rate, 1.075, accuracy: 1e-9)
        let n2 = q.next(streamNow: 20)
        XCTAssertEqual(n2.clip?.id, 4); XCTAssertEqual(n2.rate, 1.0)
        XCTAssertNil(q.next(streamNow: 20).clip)
    }
}

final class ProtocolTests: XCTestCase {
    func testStartMessage() {
        let s = LiveProtocol.startMessage(title: "T", app: "Google Chrome")
        let o = try! JSONSerialization.jsonObject(with: Data(s.utf8)) as! [String: Any]
        XCTAssertEqual(o["type"] as? String, "start")
        XCTAssertEqual(o["sample_rate"] as? Int, 16000)
        XCTAssertEqual(o["app"] as? String, "Google Chrome")
    }

    func testParseAudioAndSegment() {
        let pcm = PCM.s16leData([100, -100, 7]).base64EncodedString()
        let a = ServerMessage.parse(#"{"type":"audio","id":7,"t0":12.4,"sr":24000,"pcm_b64":"\#(pcm)","dur":4.9}"#)
        guard case .audio(let clip, let dur)? = a else { return XCTFail("\(String(describing: a))") }
        XCTAssertEqual(clip.id, 7); XCTAssertEqual(clip.t0, 12.4); XCTAssertEqual(clip.samples, [100, -100, 7]); XCTAssertEqual(dur, 4.9)
        XCTAssertEqual(ServerMessage.parse(#"{"type":"segment","id":7,"t0":1,"t1":2,"en":"hi","ru":"привет"}"#),
                       .segment(id: 7, t0: 1, t1: 2, en: "hi", ru: "привет"))
        XCTAssertEqual(ServerMessage.parse(#"{"type":"status","lag":3.8,"queue":1}"#), .status(lag: 3.8, queue: 1))
        XCTAssertEqual(ServerMessage.parse(#"{"type":"pong"}"#), .pong)
        XCTAssertNil(ServerMessage.parse("not json"))
    }
}
