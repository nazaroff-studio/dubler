import AVFoundation
import DublerCore
import Foundation

/// AVAudioEngine output: dub clips (FIFO, AVAudioUnitTimePitch for catch-up) + optional ducked original.
/// All public methods must be called on `queue`.
final class DubPlayer {
    let queue: DispatchQueue
    private let engine = AVAudioEngine()
    private let dubNode = AVAudioPlayerNode()
    private let timePitch = AVAudioUnitTimePitch()
    private let duckNode = AVAudioPlayerNode()
    private var dubFormat: AVAudioFormat?
    private var duckFormat: AVAudioFormat?
    private var queueClips = ClipQueue()
    private var playing = false
    private var duckScheduled = 0           // buffers in flight on duckNode
    private var duckPending: [Float] = []

    /// stream clock provider (seconds of audio sent in the current WS session)
    var streamNow: () -> Double = { 0 }
    var onClipStarted: ((DubClip, Double, Double) -> Void)?   // clip, rate, lag
    var onClipDropped: ((DubClip, Double) -> Void)?
    var onDubActive: ((Bool) -> Void)?

    // stats
    private(set) var clipsPlayed = 0
    private(set) var clipsDropped = 0
    private(set) var outputPeakRMS: Float = 0
    private(set) var outputRMSWindows = 0          // 100-ms windows with RMS > 0.005 at the mixer
    var measureOutput = false
    var isStarted = false

    var dubVolume: Float = 1.0 { didSet { dubNode.volume = dubVolume } }
    /// Level of the replayed original while a dub phrase plays / between phrases.
    var duckUnder: Float = 0.15
    var duckBetween: Float = 1.0
    var duckEnabled = false { didSet { if !duckEnabled { duckNode.volume = 0; duckPending.removeAll() } else { applyDuck() } } }

    init(queue: DispatchQueue) {
        self.queue = queue
        engine.attach(dubNode)
        engine.attach(timePitch)
        engine.attach(duckNode)
    }

    func start(duckSampleRate: Double) throws {
        let dubFmt = AVAudioFormat(standardFormatWithSampleRate: 24000, channels: 1)!
        let duckFmt = AVAudioFormat(standardFormatWithSampleRate: duckSampleRate, channels: 1)!
        dubFormat = dubFmt; duckFormat = duckFmt
        engine.connect(dubNode, to: timePitch, format: dubFmt)
        engine.connect(timePitch, to: engine.mainMixerNode, format: dubFmt)
        engine.connect(duckNode, to: engine.mainMixerNode, format: duckFmt)
        if measureOutput {
            let fmt = engine.mainMixerNode.outputFormat(forBus: 0)
            engine.mainMixerNode.installTap(onBus: 0, bufferSize: AVAudioFrameCount(fmt.sampleRate / 10), format: fmt) { [weak self] buf, _ in
                guard let ch = buf.floatChannelData else { return }
                let n = Int(buf.frameLength)
                var acc: Float = 0
                for i in 0..<n { acc += ch[0][i] * ch[0][i] }
                let rms = n > 0 ? (acc / Float(n)).squareRoot() : 0
                self?.queue.async {
                    guard let self else { return }
                    self.outputPeakRMS = max(self.outputPeakRMS, rms)
                    if rms > 0.005 { self.outputRMSWindows += 1 }
                }
            }
        }
        dubNode.volume = dubVolume
        duckNode.volume = 0
        engine.prepare()
        try engine.start()
        dubNode.play()
        duckNode.play()
    }

    func stop() {
        dubNode.stop(); duckNode.stop()
        if measureOutput { engine.mainMixerNode.removeTap(onBus: 0) }
        engine.stop()
        queueClips.clear(); playing = false; duckScheduled = 0; duckPending.removeAll()
    }

    /// New WS session: stream clock restarts, old clips are meaningless.
    func resetStream() {
        queueClips.clear()
    }

    func enqueue(_ clip: DubClip) {
        queueClips.enqueue(clip)
        pump()
    }

    var queued: Int { queueClips.count }

    private func pump() {
        guard !playing, let fmt = dubFormat else { return }
        let now = streamNow()
        let next = queueClips.next(streamNow: now)
        for d in next.dropped { clipsDropped += 1; onClipDropped?(d, now - d.t0) }
        guard let clip = next.clip else { return }
        // Resample to the node format if the server used another rate (sr is in the message).
        var floats = PCM.fromS16(clip.samples)
        if clip.sampleRate != fmt.sampleRate {
            let r = StreamingResampler(inRate: clip.sampleRate, outRate: fmt.sampleRate)
            floats = r.process(floats + [Float](repeating: 0, count: Int(clip.sampleRate / 10)))
        }
        guard let buf = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: AVAudioFrameCount(max(1, floats.count))) else { return }
        buf.frameLength = AVAudioFrameCount(floats.count)
        floats.withUnsafeBufferPointer { src in buf.floatChannelData![0].update(from: src.baseAddress!, count: floats.count) }
        timePitch.rate = Float(next.rate)
        playing = true
        clipsPlayed += 1
        onClipStarted?(clip, next.rate, now - clip.t0)
        setDubActive(true)
        dubNode.scheduleBuffer(buf, completionCallbackType: .dataPlayedBack) { [weak self] _ in
            self?.queue.async {
                guard let self else { return }
                self.playing = false
                self.pump()
                if !self.playing { self.setDubActive(false) }
            }
        }
    }

    // MARK: ducked original

    private var dubActive = false
    private func setDubActive(_ a: Bool) {
        guard a != dubActive else { return }
        dubActive = a
        onDubActive?(a)
        applyDuck()
    }

    private func applyDuck() {
        guard duckEnabled else { duckNode.volume = 0; return }
        duckNode.volume = dubActive ? duckUnder : duckBetween
    }

    func refreshDuckLevels() { applyDuck() }

    /// Captured original (mono, tap rate). Played ~50 ms chunks; never more than ~300 ms queued (no drift build-up).
    func feedOriginal(_ samples: [Float]) {
        guard duckEnabled, let fmt = duckFormat else { return }
        duckPending.append(contentsOf: samples)
        let chunk = Int(fmt.sampleRate / 20)
        while duckPending.count >= chunk {
            if duckScheduled >= 6 { duckPending.removeFirst(chunk); continue }   // output fell behind: drop
            guard let buf = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: AVAudioFrameCount(chunk)) else { return }
            buf.frameLength = AVAudioFrameCount(chunk)
            duckPending.withUnsafeBufferPointer { src in buf.floatChannelData![0].update(from: src.baseAddress!, count: chunk) }
            duckPending.removeFirst(chunk)
            duckScheduled += 1
            duckNode.scheduleBuffer(buf, completionCallbackType: .dataConsumed) { [weak self] _ in
                self?.queue.async { self?.duckScheduled -= 1 }
            }
        }
    }
}
