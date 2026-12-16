import AppKit
import CoreAudio
import DublerCore
import Foundation

struct LiveConfig {
    var wsURL: URL
    var target: AppChoice
    var muteOriginal: Bool
    var dubVolume: Float
    var duckLevel: Float
    var duckBetweenFull: Bool
    var title: String
    var exactPIDOnly = false        // selftest: tap only this pid (+ children), not the whole app
    var measureOutput = false
}

/// Live dubbing session: process tap → mono → 16 kHz s16le → 100 ms frames → WebSocket (CONTRACT §5),
/// server `audio` → DubPlayer. Owns reconnects. Callbacks arrive on the main queue.
final class LiveSession: NSObject, URLSessionWebSocketDelegate {
    enum State: Equatable {
        case starting, waitingForAudio, connecting, live, reconnecting(String), failed(String), stopped
    }

    struct Stats {
        var capturedSeconds = 0.0
        var lastSecondRMS: Float = 0
        var maxRMS: Float = 0
        var nonSilentSeconds = 0
        var silentSeconds = 0
        var framesSent = 0
        var bytesSent = 0
        var segments = 0
        var audioMessages = 0
        var lastLag = 0.0
        var serverLag = 0.0
        var session = ""
        var lastError = ""
    }

    let config: LiveConfig
    let queue = DispatchQueue(label: "dubler.live")
    private(set) var state: State = .stopped { didSet { let s = state; DispatchQueue.main.async { self.onState?(s) } } }
    var onState: ((State) -> Void)?
    var onSegment: ((String, String) -> Void)?      // en, ru
    var onStats: ((Stats) -> Void)?
    private(set) var stats = Stats()

    private var tap: ProcessTap?
    private let player: DubPlayer
    private var resampler: StreamingResampler?
    private var packer = FramePacker(sampleRate: LiveProtocol.sampleRate, frameMs: 100)
    private var urlSession: URLSession!
    private var task: URLSessionWebSocketTask?
    private var wsOpen = false
    private var timer: DispatchSourceTimer?
    private var secondAcc: [Float] = []
    private var running = false
    private var reconnectAttempt = 0
    private var lastPing = Date.distantPast
    private var lastRescan = Date()
    private var muted: Bool

    init(config: LiveConfig) {
        self.config = config
        self.muted = config.muteOriginal
        player = DubPlayer(queue: queue)
        super.init()
        urlSession = URLSession(configuration: .ephemeral, delegate: self, delegateQueue: nil)
        player.measureOutput = config.measureOutput
        player.dubVolume = config.dubVolume
        player.duckUnder = config.duckLevel
        player.duckBetween = config.duckBetweenFull ? 1.0 : config.duckLevel
        player.streamNow = { [weak self] in self?.streamNow ?? 0 }
        player.onClipStarted = { [weak self] clip, rate, lag in
            self?.stats.lastLag = lag
            Log.info(String(format: "play clip id=%d t0=%.2f dur=%.2f rate=%.3f lag=%.2f", clip.id, clip.t0, clip.duration, rate, lag))
        }
        player.onClipDropped = { clip, lag in
            Log.info(String(format: "drop stale clip id=%d t0=%.2f lag=%.2f", clip.id, clip.t0, lag))
        }
    }

    /// Stream clock = samples sent in the current WS session / 16 kHz.
    var streamNow: Double { Double(packer.samplesEmitted) / Double(LiveProtocol.sampleRate) }

    // MARK: lifecycle

    func start() {
        queue.async { self.startOnQueue() }
    }

    private func targetObjects() -> [AudioObjectID] {
        let procs = AudioProcesses.all()
        let objs: [AudioProcess]
        if config.exactPIDOnly {
            objs = procs.filter { $0.pid == config.target.pid || parentPID($0.pid) == config.target.pid }
        } else {
            objs = AudioProcesses.objects(for: config.target.pid, bundleID: config.target.bundleID, in: procs)
        }
        return objs.map(\.objectID).sorted()
    }

    private func startOnQueue() {
        running = true
        state = .starting
        if AudioCapturePermission.status() == .denied {
            state = .failed(AudioCapturePermission.deniedMessage)
            running = false
            return
        }
        let objs = targetObjects()
        if objs.isEmpty {
            state = .waitingForAudio
            Log.info("no audio process objects for \(config.target.name) yet; waiting")
        } else {
            do { try startTap(objs) } catch {
                state = .failed(tr("Захват звука не запущен: \(error)", "Audio capture did not start: \(error)"))
                running = false
                return
            }
        }
        let t = DispatchSource.makeTimerSource(queue: queue)
        t.schedule(deadline: .now() + .milliseconds(20), repeating: .milliseconds(20))
        t.setEventHandler { [weak self] in self?.tick() }
        t.resume()
        timer = t
        connect()
    }

    private func startTap(_ objs: [AudioObjectID]) throws {
        let tap = ProcessTap(processObjects: objs, muted: muted)
        try tap.start()
        self.tap = tap
        Log.info("tap started for \(config.target.name) pid=\(config.target.pid) objects=\(objs) format: \(tap.formatInfo) muted=\(muted)")
        resampler = StreamingResampler(inRate: tap.sampleRate, outRate: Double(LiveProtocol.sampleRate))
        if !player.isStarted {
            try player.start(duckSampleRate: tap.sampleRate)
            player.isStarted = true
        }
        player.duckEnabled = muted
        if state == .waitingForAudio || state == .starting { state = wsOpen ? .live : .connecting }
    }

    func stop() {
        queue.sync {
            guard running else { return }
            running = false
            timer?.cancel(); timer = nil
            if let t = task {
                if wsOpen { t.send(.string(LiveProtocol.stopMessage)) { _ in } }
                t.cancel(with: .normalClosure, reason: nil)
            }
            task = nil; wsOpen = false
            tap?.stop(); tap = nil
            if player.isStarted { player.stop(); player.isStarted = false }
            state = .stopped
            Log.info(String(format: "session stopped: captured %.1fs, frames %d, segments %d, audio %d, played %d, dropped %d",
                            stats.capturedSeconds, stats.framesSent, stats.segments, stats.audioMessages,
                            player.clipsPlayed, player.clipsDropped))
        }
        urlSession.invalidateAndCancel()
    }

    // MARK: settings changes (main → queue)

    func setMuteOriginal(_ m: Bool) {
        queue.async {
            self.muted = m
            if let tap = self.tap, !tap.setMuted(m) { Log.info("mute change failed; restart session to apply") }
            self.player.duckEnabled = m
        }
    }

    func setDubVolume(_ v: Float) { queue.async { self.player.dubVolume = v } }

    func setDuck(level: Float, betweenFull: Bool) {
        queue.async {
            self.player.duckUnder = level
            self.player.duckBetween = betweenFull ? 1.0 : level
            self.player.refreshDuckLevels()
        }
    }

    var playerStats: (played: Int, dropped: Int, outPeak: Float, outWindows: Int) {
        queue.sync { (player.clipsPlayed, player.clipsDropped, player.outputPeakRMS, player.outputRMSWindows) }
    }

    // MARK: capture pump (queue)

    private func tick() {
        guard running else { return }
        if Date().timeIntervalSince(lastRescan) > 2 { lastRescan = Date(); rescan() }
        guard let tap else { return }
        let mono = tap.fifo.drain()
        if mono.isEmpty { return }
        stats.capturedSeconds += Double(mono.count) / tap.sampleRate
        secondAcc.append(contentsOf: mono)
        let perSecond = Int(tap.sampleRate)
        while secondAcc.count >= perSecond {
            let sec = Array(secondAcc.prefix(perSecond))
            secondAcc.removeFirst(perSecond)
            let r = PCM.rms(sec)
            stats.lastSecondRMS = r
            stats.maxRMS = max(stats.maxRMS, r)
            if r > 0.001 { stats.nonSilentSeconds += 1 } else { stats.silentSeconds += 1 }
            Log.info(String(format: "capture 1s rms=%.4f f0~%.0fHz frames_sent=%d stream=%.1fs ws=%@",
                            r, PCM.zeroCrossingFrequency(sec, sampleRate: tap.sampleRate), stats.framesSent, streamNow,
                            wsOpen ? "open" : "closed"))
            let s = stats
            DispatchQueue.main.async { self.onStats?(s) }
        }
        player.feedOriginal(mono)
        guard let resampler else { return }
        let pcm16 = PCM.toS16(resampler.process(mono))
        guard wsOpen, let task else { return }            // not connected: audio is not buffered (live)
        for frame in packer.push(pcm16) {
            stats.framesSent += 1
            stats.bytesSent += frame.count
            task.send(.data(frame)) { err in if let err { Log.info("ws send error: \(err.localizedDescription)") } }
        }
        if Date().timeIntervalSince(lastPing) > 15 {
            lastPing = Date()
            task.send(.string(LiveProtocol.pingMessage)) { _ in }
        }
    }

    /// Follow the app's audio helper processes (new ones appear lazily) or start the tap once audio exists.
    private func rescan() {
        let objs = targetObjects()
        guard !objs.isEmpty else { return }
        if let tap {
            if objs != tap.processObjects.sorted() {
                Log.info("target process objects changed \(tap.processObjects) → \(objs): \(tap.setProcesses(objs) ? "updated" : "update failed")")
            }
        } else {
            do { try startTap(objs) } catch {
                state = .failed(tr("Захват звука не запущен: \(error)", "Audio capture did not start: \(error)"))
            }
        }
    }

    // MARK: WebSocket

    private func connect() {
        guard running else { return }
        if case .failed = state { return }
        let t = urlSession.webSocketTask(with: config.wsURL)
        t.maximumMessageSize = 64 * 1024 * 1024    // audio clips are base64 JSON (default limit is 1 MB)
        task = t
        if tap != nil { state = reconnectAttempt == 0 ? .connecting : state }
        t.resume()
        receive(t)
    }

    func urlSession(_ session: URLSession, webSocketTask: URLSessionWebSocketTask, didOpenWithProtocol protocol: String?) {
        queue.async {
            guard webSocketTask === self.task, self.running else { return }
            self.packer.reset()
            self.resampler = self.tap.map { StreamingResampler(inRate: $0.sampleRate, outRate: Double(LiveProtocol.sampleRate)) }
            self.player.resetStream()
            let start = LiveProtocol.startMessage(title: self.config.title, app: self.config.target.name)
            webSocketTask.send(.string(start)) { err in
                self.queue.async {
                    if let err { Log.info("start send failed: \(err)"); return }
                    self.wsOpen = true
                    self.reconnectAttempt = 0
                    if self.tap != nil { self.state = .live }
                    Log.info("ws open \(self.config.wsURL) → start sent: \(start)")
                }
            }
        }
    }

    func urlSession(_ session: URLSession, webSocketTask: URLSessionWebSocketTask,
                    didCloseWith closeCode: URLSessionWebSocketTask.CloseCode, reason: Data?) {
        queue.async { self.handleDisconnect(webSocketTask, tr("закрыто сервером (\(closeCode.rawValue))", "closed by the server (\(closeCode.rawValue))")) }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        guard let error else { return }
        var why = error.localizedDescription
        if let http = task.response as? HTTPURLResponse { why = "HTTP \(http.statusCode)" }
        queue.async { self.handleDisconnect(task, why) }
    }

    private func handleDisconnect(_ t: URLSessionTask, _ why: String) {
        guard t === task, running else { return }
        wsOpen = false
        task = nil
        reconnectAttempt += 1
        let delay = min(10.0, 1.5 * Double(reconnectAttempt))
        Log.info("ws disconnected: \(why); reconnect in \(delay)s")
        state = .reconnecting(tr("сервер: \(why)", "server: \(why)"))
        queue.asyncAfter(deadline: .now() + delay) { [weak self] in self?.connect() }
    }

    private func receive(_ t: URLSessionWebSocketTask) {
        t.receive { [weak self] result in
            guard let self else { return }
            self.queue.async {
                guard t === self.task else { return }
                switch result {
                case .failure: return               // handled by didCompleteWithError / didClose
                case .success(.string(let s)): self.handle(text: s)
                case .success(.data(let d)): self.handle(text: String(decoding: d, as: UTF8.self))
                @unknown default: break
                }
                self.receive(t)
            }
        }
    }

    private func handle(text: String) {
        guard let msg = ServerMessage.parse(text) else { Log.info("bad message: \(text.prefix(200))"); return }
        switch msg {
        case .ready(let s):
            stats.session = s
            Log.info("server ready, session \(s)")
        case let .segment(id, t0, t1, en, ru):
            stats.segments += 1
            Log.info(String(format: "segment %d [%.2f–%.2f] en=%@ | ru=%@", id, t0, t1, en, ru))
            DispatchQueue.main.async { self.onSegment?(en, ru) }
        case let .audio(clip, dur):
            stats.audioMessages += 1
            Log.info(String(format: "audio id=%d t0=%.2f sr=%.0f dur=%.2f samples=%d rms=%.3f now=%.2f",
                            clip.id, clip.t0, clip.sampleRate, dur, clip.samples.count, PCM.rms(clip.samples), streamNow))
            player.enqueue(clip)
        case let .status(lag, q):
            stats.serverLag = lag
            Log.info(String(format: "server status lag=%.2f queue=%d", lag, q))
        case .error(let m):
            Log.info("server error: \(m)")
            stats.lastError = m
        case .pong: break
        case .unknown(let t): Log.info("unknown message type \(t)")
        }
        let s = stats
        DispatchQueue.main.async { self.onStats?(s) }
    }
}
