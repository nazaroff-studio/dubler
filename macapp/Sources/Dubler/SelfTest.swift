import AppKit
import Foundation

/// Headless checks without the menu:
///   Dubler --selftest --pid <pid> [--seconds 10] [--ws ws://127.0.0.1:PORT/api/live] [--no-mute]
///          [--dub-volume 0.3] [--app-mode] [--report <file>]
///   Dubler --list-audio            print Core Audio process objects and their app grouping
///   Dubler --permission            print TCC audio-capture status (and request it with --request)
/// Exit code 0 = captured non-silent audio (and, with --ws, received + played at least one clip).
enum SelfTest {
    static func run(_ args: [String]) -> Int32 {
        Log.echoToStderr = true
        func val(_ k: String) -> String? { args.firstIndex(of: k).flatMap { $0 + 1 < args.count ? args[$0 + 1] : nil } }
        var report = ""
        func out(_ s: String) { print(s); fflush(stdout); report += s + "\n"; Log.info("[selftest] " + s) }
        defer {
            if let path = val("--report") { try? report.write(toFile: path, atomically: true, encoding: .utf8) }
            Log.flush()
        }

        if args.contains("--list-audio") {
            for p in AudioProcesses.all() {
                let name = AppCatalog.processName(p.pid) ?? "?"
                out("obj=\(p.objectID) pid=\(p.pid) name=\(name) bundle=\(p.bundleID) output=\(p.isRunningOutput) responsible=\(responsiblePID(p.pid)) ppid=\(parentPID(p.pid))")
            }
            for a in AppCatalog.list() {
                let objs = AudioProcesses.objects(for: a.pid, bundleID: a.bundleID).map { "\($0.objectID)/\($0.pid)" }
                out("app \(a.name) [\(a.bundleID)] pid=\(a.pid) playing=\(a.playing) objects=\(objs)")
            }
            return 0
        }

        if args.contains("--permission") {
            out("audio capture permission: \(AudioCapturePermission.status().rawValue)")
            if args.contains("--request") {
                let sem = DispatchSemaphore(value: 0)
                AudioCapturePermission.request { ok in out("request result: \(ok)"); sem.signal() }
                _ = sem.wait(timeout: .now() + 120)
                out("audio capture permission now: \(AudioCapturePermission.status().rawValue)")
            }
            return 0
        }

        guard let pidS = val("--pid"), let pid = pid_t(pidS) else { out("need --pid <pid>"); return 2 }
        let seconds = Double(val("--seconds") ?? "10") ?? 10
        let wsString = val("--ws")
        let mute = !args.contains("--no-mute")
        let name = NSRunningApplication(processIdentifier: pid)?.localizedName ?? AppCatalog.processName(pid) ?? "pid \(pid)"
        out("selftest: target \(name) pid=\(pid), \(seconds)s, mute=\(mute), ws=\(wsString ?? "none")")
        out("audio capture permission (TCC preflight): \(AudioCapturePermission.status().rawValue)")
        let appMode = args.contains("--app-mode")   // group helper processes like the menu does
        let objs = appMode ? AudioProcesses.objects(for: pid, bundleID: NSRunningApplication(processIdentifier: pid)?.bundleIdentifier)
                           : AudioProcesses.all().filter { $0.pid == pid || parentPID($0.pid) == pid }
        out("process objects: \(objs.map { "obj=\($0.objectID) pid=\($0.pid) \($0.bundleID) output=\($0.isRunningOutput)" })")

        let cfg = LiveConfig(
            wsURL: URL(string: wsString ?? "ws://127.0.0.1:9/none")!,
            target: AppChoice(pid: pid, bundleID: "", name: name, playing: true),
            muteOriginal: mute, dubVolume: Float(val("--dub-volume") ?? "0.3") ?? 0.3,
            duckLevel: 0.15, duckBetweenFull: false, title: "selftest",
            exactPIDOnly: !appMode, measureOutput: true)
        let session = LiveSession(config: cfg)
        var lastState = LiveSession.State.stopped
        session.onState = { st in lastState = st; out("state: \(st)") }
        session.start()
        let deadline = Date().addingTimeInterval(seconds)
        var toggleAt = val("--toggle-mute-at").flatMap(Double.init).map { Date().addingTimeInterval($0) }
        while Date() < deadline {
            if let t = toggleAt, Date() >= t {
                toggleAt = nil
                out("toggling mute → \(!mute)")
                session.setMuteOriginal(!mute)
            }
            RunLoop.main.run(until: Date().addingTimeInterval(0.2))
            if case .failed = lastState { break }
        }
        // let the last clip finish
        RunLoop.main.run(until: Date().addingTimeInterval(0.5))
        let st = session.stats
        let ps = session.playerStats
        session.stop()
        RunLoop.main.run(until: Date().addingTimeInterval(0.3))

        out(String(format: "RESULT captured=%.1fs nonSilentSeconds=%d silentSeconds=%d maxRMS=%.4f framesSent=%d bytesSent=%d (=%.1fs @16k)",
                   st.capturedSeconds, st.nonSilentSeconds, st.silentSeconds, st.maxRMS, st.framesSent, st.bytesSent,
                   Double(st.bytesSent) / 32000))
        out(String(format: "RESULT server: session=%@ segments=%d audio=%d played=%d dropped=%d lastLag=%.2f outputPeakRMS=%.4f outputActiveWindows=%d",
                   st.session, st.segments, st.audioMessages, ps.played, ps.dropped, st.lastLag, ps.outPeak, ps.outWindows))
        if case .failed(let why) = lastState { out("FAILED: \(why)"); return 3 }
        if st.nonSilentSeconds == 0 {
            out("FAIL: captured only silence. If the target was playing, the audio-capture permission is most likely denied " +
                "for the responsible app (TCC delivers zeros instead of an error).")
            return 4
        }
        if wsString != nil && (st.audioMessages == 0 || ps.played == 0) { out("FAIL: no dub clip received/played"); return 5 }
        out("OK")
        return 0
    }
}
