import Foundation
import DublerCore

/// Connection status + the Python helper as a child process (CONTRACT §2). The tunnel itself is the helper's job.
/// Health:  GET :8790/helper/health (helper), GET :18765/api/health (server through the tunnel, independent of helper).
final class HelperManager: ObservableObject {
    enum HelperState: Equatable {
        case unknown
        case ours           // our child answers /helper/health
        case external       // a helper we did not start answers
        case notRunning     // connection refused
        case starting
        case foreign        // :8790 is held by something that is not the dubler helper
    }

    @Published private(set) var helper: HelperState = .unknown
    @Published private(set) var tunnelUp = false
    @Published private(set) var serverUp = false
    @Published private(set) var detail = ""

    var helperPath: () -> String = { HelperManager.defaultHelperPath }
    var autostart: () -> Bool = { true }
    var helperBase = URL(string: "http://127.0.0.1:8790")!
    var serverBase = URL(string: "http://127.0.0.1:18765")!

    private var child: Process?
    private var lastSpawn = Date.distantPast
    private var timer: Timer?
    private let session: URLSession = {
        let c = URLSessionConfiguration.ephemeral
        c.timeoutIntervalForRequest = 2
        c.connectionProxyDictionary = [:]
        return URLSession(configuration: c)
    }()

    static let logURL = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Logs/dubler-tray-helper.log")

    /// Dubler.app/Contents/Resources/dubler (helper, server, scripts; the DMG build), or <repo> baked into
    /// Info.plist by a developer build; fallback: relative to the bundle (…/macapp/build/Dubler.app).
    static var rootPath: String {
        if let root = Bundle.main.object(forInfoDictionaryKey: "DublerRepoRoot") as? String, !root.isEmpty,
           FileManager.default.fileExists(atPath: root + "/helper/run.sh") {
            return root
        }
        if let res = Bundle.main.resourcePath, FileManager.default.fileExists(atPath: res + "/dubler/helper/run.sh") {
            return res + "/dubler"
        }
        let repo = Bundle.main.bundleURL.deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
        return repo.path
    }

    static var defaultHelperPath: String {
        if FileManager.default.fileExists(atPath: rootPath + "/helper/run.sh") { return rootPath + "/helper/run.sh" }
        // …/dubler/macapp/build/Dubler.app → …/dubler
        let repo = Bundle.main.bundleURL.deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
        return repo.appendingPathComponent("helper/run.sh").path
    }

    func startPolling() {
        poll()
        timer = Timer.scheduledTimer(withTimeInterval: 3, repeats: true) { [weak self] _ in self?.poll() }
    }

    func poll() {
        let group = DispatchGroup()
        var helperResult: (HelperState, Bool?)?   // state, tunnel
        var serverOK = false

        group.enter()
        session.dataTask(with: helperBase.appendingPathComponent("helper/health")) { data, resp, err in
            defer { group.leave() }
            if let err = err as? URLError, [.cannotConnectToHost, .networkConnectionLost, .timedOut].contains(err.code) {
                helperResult = (.notRunning, nil); return
            }
            guard let data, let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
                  let tunnel = obj["tunnel"] as? String else {
                helperResult = (err == nil ? .foreign : .notRunning, nil); return
            }
            helperResult = (.external, tunnel == "up")
        }.resume()

        group.enter()
        session.dataTask(with: serverBase.appendingPathComponent("api/health")) { data, _, _ in
            defer { group.leave() }
            if let data, let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] {
                serverOK = (obj["ok"] as? Bool) ?? false
            }
        }.resume()

        group.notify(queue: .main) { [weak self] in
            guard let self else { return }
            var (state, tunnel) = helperResult ?? (.unknown, nil)
            if state == .external, let c = self.child, c.isRunning { state = .ours }
            if state == .notRunning, let c = self.child, c.isRunning { state = .starting }
            self.serverUp = serverOK
            // The tunnel is up if the helper says so or the server answers on the tunnel port.
            let tunnelNow = (tunnel ?? false) || serverOK
            if state != self.helper || tunnelNow != self.tunnelUp || serverOK != self.serverUp {
                Log.info("status: helper=\(state) tunnel=\(tunnelNow) server=\(serverOK)")
            }
            self.tunnelUp = tunnelNow
            self.helper = state
            switch state {
            case .foreign:
                self.detail = tr("порт 8790 занят другим процессом (не dubler helper)", "port 8790 is taken by another process (not the Dubler helper)")
            case .notRunning:
                self.detail = tr("helper не запущен", "helper is not running")
                self.maybeSpawn()
            case .starting: self.detail = tr("helper запускается…", "helper is starting…")
            case .ours: self.detail = tr("helper запущен приложением", "helper started by the app")
            case .external: self.detail = tr("helper запущен отдельно", "helper started separately")
            case .unknown: self.detail = ""
            }
        }
    }

    private func maybeSpawn() {
        guard autostart(), child?.isRunning != true, Date().timeIntervalSince(lastSpawn) > 30 else { return }
        let path = helperPath()
        guard FileManager.default.isExecutableFile(atPath: path) || FileManager.default.fileExists(atPath: path) else {
            detail = tr("helper не найден: \(path)", "helper not found: \(path)")
            Log.info("helper not found at \(path)")
            return
        }
        lastSpawn = Date()
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/sh")
        p.arguments = [path]
        p.currentDirectoryURL = URL(fileURLWithPath: path).deletingLastPathComponent()
        if !FileManager.default.fileExists(atPath: Self.logURL.path) { FileManager.default.createFile(atPath: Self.logURL.path, contents: nil) }
        if let h = try? FileHandle(forWritingTo: Self.logURL) {
            h.seekToEndOfFile()
            p.standardOutput = h; p.standardError = h
        }
        p.terminationHandler = { proc in Log.info("helper exited: status \(proc.terminationStatus)") }
        do {
            try p.run()
            child = p
            helper = .starting
            detail = tr("helper запускается…", "helper is starting…")
            Log.info("spawned helper \(path) pid=\(p.processIdentifier)")
        } catch {
            detail = tr("не удалось запустить helper: \(error.localizedDescription)", "could not start the helper: \(error.localizedDescription)")
            Log.info("helper spawn failed: \(error)")
        }
    }

    /// Apply a new backend: stop our helper and start it again right away (it reads ~/.config/dubler/dubler.env).
    func restart() {
        stopChild()
        lastSpawn = .distantPast
        poll()
    }

    /// Stop only the helper we started (SIGTERM → it closes its ssh tunnel; SIGKILL after 3 s).
    func stopChild() {
        guard let p = child, p.isRunning else { return }
        Log.info("stopping helper pid=\(p.processIdentifier)")
        p.terminate()
        let deadline = Date().addingTimeInterval(3)
        while p.isRunning && Date() < deadline { usleep(50_000) }
        if p.isRunning { kill(p.processIdentifier, SIGKILL) }
        child = nil
    }
}
