import AppKit
import Combine
import Foundation
import DublerCore
import SwiftUI

enum Keys {
    static let targetBundle = "targetBundleID"
    static let targetPID = "targetPID"
    static let targetName = "targetName"
    static let mute = "muteOriginal"
    static let dubVolume = "dubVolume"
    static let duck = "duckLevel"
    static let duckBetweenFull = "duckBetweenFull"
    static let subtitles = "subtitles"
    static let wsURL = "wsURL"
    static let helperPath = "helperPath"
    static let helperAutostart = "helperAutostart"
    static let helperPort = "helperPort"
}

final class AppState: ObservableObject {
    let helper = HelperManager()
    private let d = UserDefaults.standard

    @Published var apps: [AppChoice] = []
    @Published var selectedID: String = "" { didSet { saveTarget() } }
    @Published var muteOriginal: Bool { didSet { d.set(muteOriginal, forKey: Keys.mute); session?.setMuteOriginal(muteOriginal) } }
    @Published var dubVolume: Double { didSet { d.set(dubVolume, forKey: Keys.dubVolume); session?.setDubVolume(Float(dubVolume)) } }
    @Published var duckLevel: Double { didSet { d.set(duckLevel, forKey: Keys.duck); pushDuck() } }
    @Published var duckBetweenFull: Bool { didSet { d.set(duckBetweenFull, forKey: Keys.duckBetweenFull); pushDuck() } }
    @Published var subtitles: Bool { didSet { d.set(subtitles, forKey: Keys.subtitles); subtitleWindow.setVisible(subtitles && isRunning) } }
    @Published private(set) var isRunning = false
    @Published private(set) var sessionText = tr("остановлен", "stopped")
    @Published private(set) var lastRU = ""
    @Published private(set) var captureText = ""
    @Published private(set) var permissionProblem = false
    /// Where the models run (GPU server over SSH, or this Mac); edited in the menu, applied with "Apply".
    @Published var backend: BackendConfig = BackendConfig.load()
    @Published private(set) var savedBackend: BackendConfig = BackendConfig.load()
    @Published private(set) var backendError = ""

    private var session: LiveSession?
    private let subtitleWindow = SubtitleWindow()
    private var bag = Set<AnyCancellable>()

    init() {
        d.register(defaults: [
            Keys.mute: true, Keys.dubVolume: 1.0, Keys.duck: 0.15, Keys.duckBetweenFull: true, Keys.subtitles: false,
            Keys.wsURL: "ws://127.0.0.1:18765/api/live", Keys.helperAutostart: true, Keys.helperPort: 8790,
        ])
        muteOriginal = d.bool(forKey: Keys.mute)
        dubVolume = d.double(forKey: Keys.dubVolume)
        duckLevel = d.double(forKey: Keys.duck)
        duckBetweenFull = d.bool(forKey: Keys.duckBetweenFull)
        subtitles = d.bool(forKey: Keys.subtitles)
        selectedID = d.string(forKey: Keys.targetBundle).flatMap { $0.isEmpty ? nil : $0 } ?? ""
        helper.helperPath = { [weak self] in
            let p = self?.d.string(forKey: Keys.helperPath) ?? ""
            return p.isEmpty ? HelperManager.defaultHelperPath : p
        }
        helper.helperBase = URL(string: "http://127.0.0.1:\(d.integer(forKey: Keys.helperPort))")!
        helper.autostart = { [weak self] in self?.d.bool(forKey: Keys.helperAutostart) ?? true }
        helper.objectWillChange.sink { [weak self] in self?.objectWillChange.send() }.store(in: &bag)
        helper.startPolling()
        AppDelegate.onTerminate = { [weak self] in self?.shutdown() }
        refreshApps()
        Log.info("Dubler started; ws=\(wsURLString); helper=\(helper.helperPath())")
    }

    var wsURLString: String { d.string(forKey: Keys.wsURL) ?? "ws://127.0.0.1:18765/api/live" }

    var selectedApp: AppChoice? { apps.first { $0.id == selectedID } }

    func refreshApps() {
        apps = AppCatalog.list()
        if selectedID.isEmpty || selectedApp == nil, let saved = d.string(forKey: Keys.targetBundle), !saved.isEmpty,
           apps.contains(where: { $0.id == saved }) {
            selectedID = saved
        }
    }

    private func saveTarget() {
        guard let a = selectedApp else { return }
        d.set(a.id, forKey: Keys.targetBundle)
        d.set(a.name, forKey: Keys.targetName)
    }

    private func pushDuck() { session?.setDuck(level: Float(duckLevel), betweenFull: duckBetweenFull) }

    func toggle() { isRunning ? stop() : start() }

    func start() {
        refreshApps()
        guard let app = selectedApp, let url = URL(string: wsURLString) else {
            sessionText = tr("выберите приложение", "choose an app")
            return
        }
        permissionProblem = false
        if AudioCapturePermission.status() != .authorized {
            sessionText = tr("запрашиваю доступ к звуку…", "asking for audio access…")
            AudioCapturePermission.request { ok in
                DispatchQueue.main.async {
                    if ok { self.launch(app, url) } else { self.showDenied() }
                }
            }
            return
        }
        launch(app, url)
    }

    private func showDenied() {
        permissionProblem = true
        sessionText = AudioCapturePermission.deniedMessage
        Log.info("audio capture permission denied")
    }

    private func launch(_ app: AppChoice, _ url: URL) {
        let cfg = LiveConfig(wsURL: url, target: app, muteOriginal: muteOriginal, dubVolume: Float(dubVolume),
                             duckLevel: Float(duckLevel), duckBetweenFull: duckBetweenFull, title: "Live: \(app.name)")
        let s = LiveSession(config: cfg)
        s.onState = { [weak self] st in self?.apply(st) }
        s.onSegment = { [weak self] _, ru in
            self?.lastRU = ru
            self?.subtitleWindow.show(text: ru)
        }
        s.onStats = { [weak self] st in
            guard let self else { return }
            var t = String(format: tr("захват: %.0f с, уровень %.3f", "captured %.0f s, level %.3f"), st.capturedSeconds, st.lastSecondRMS)
            if st.audioMessages > 0 { t += String(format: tr(", фраз %d, отставание %.1f с", ", %d phrases, lag %.1f s"), st.audioMessages, st.lastLag) }
            self.captureText = t
            // Silence for a long time while the app plays sound → most likely TCC denied (tap delivers zeros).
            if st.silentSeconds >= 8 && st.nonSilentSeconds == 0 && (self.selectedApp?.playing ?? false) {
                self.permissionProblem = true
                self.sessionText = tr("тишина при воспроизведении — вероятно, нет доступа к системному звуку. ", "silence while the app plays — most likely no access to system audio. ") + AudioCapturePermission.deniedMessage
            }
        }
        session = s
        isRunning = true
        subtitleWindow.setVisible(subtitles)
        s.start()
    }

    private func apply(_ st: LiveSession.State) {
        switch st {
        case .starting: sessionText = tr("запуск…", "starting…")
        case .waitingForAudio: sessionText = tr("жду звук от приложения…", "waiting for sound from the app…")
        case .connecting: sessionText = tr("подключение к серверу…", "connecting to the server…")
        case .live: sessionText = tr("идёт дубляж", "dubbing")
        case .reconnecting(let why): sessionText = tr("переподключение — \(why)", "reconnecting — \(why)")
        case .failed(let why):
            sessionText = why
            if why == AudioCapturePermission.deniedMessage { permissionProblem = true }
            stop(keepText: true)
        case .stopped: if !permissionProblem { sessionText = tr("остановлен", "stopped") }
        }
    }

    func stop(keepText: Bool = false) {
        let s = session
        s?.onState = nil          // a late `.stopped` must not overwrite an error message
        s?.onStats = nil
        session = nil
        isRunning = false
        subtitleWindow.setVisible(false)
        let text = sessionText
        DispatchQueue.global().async { s?.stop() }
        if keepText { sessionText = text } else { sessionText = tr("остановлен", "stopped") }
    }

    func openLog() { NSWorkspace.shared.open(Log.url) }

    func openPrivacySettings() { NSWorkspace.shared.open(AudioCapturePermission.settingsURL) }

    var backendChanged: Bool { backend != savedBackend }

    /// The server on this Mac is installed (scripts/install_server.sh made ~/.dubler/venv).
    var localInstalled: Bool {
        let home = !savedBackend.home.isEmpty ? savedBackend.home
            : ProcessInfo.processInfo.environment["DUBLER_HOME"]
            ?? FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".dubler").path
        return FileManager.default.isExecutableFile(atPath: home + "/venv/bin/python")
    }

    /// Opens Terminal with scripts/install_server.sh, so the long download (~20 GB) is visible and can be stopped.
    func installLocal() {
        let script = HelperManager.rootPath + "/scripts/install_server.sh"
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/open")
        p.arguments = ["-a", "Terminal", script]
        try? p.run()
    }

    func applyBackend() {
        var c = backend
        c.sshHost = c.sshHost.trimmingCharacters(in: .whitespacesAndNewlines)
        // checked in both modes: the host is saved either way, and a bad one would break the scripts later
        if (c.backend == .remote || !c.sshHost.isEmpty) && !BackendConfig.isValidHost(c.sshHost) {
            backendError = tr("Укажите SSH-хост: user@host или имя из ~/.ssh/config", "Enter the SSH host: user@host or a name from ~/.ssh/config")
            return
        }
        do {
            try c.save()
        } catch {
            backendError = tr("Не удалось сохранить настройки: \(error.localizedDescription)", "Could not save the settings: \(error.localizedDescription)")
            return
        }
        let wasLocal = savedBackend.backend == .local
        backend = c; savedBackend = c; backendError = ""
        if session != nil { stop(keepText: false) }
        if wasLocal && c.backend == .remote { runServerScript("stop") }
        Log.info("backend → \(c.backend.rawValue)")
        helper.restart()
    }

    /// scripts/mac_server.sh (start|stop) for the server on this Mac; runs in the background.
    private func runServerScript(_ cmd: String, wait: Bool = false) {
        let path = HelperManager.rootPath + "/scripts/mac_server.sh"
        guard FileManager.default.fileExists(atPath: path) else { return }
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/bash")
        p.arguments = [path, cmd]
        p.standardOutput = FileHandle.nullDevice; p.standardError = FileHandle.nullDevice
        try? p.run()
        if wait { p.waitUntilExit() }
    }

    func quit() { NSApp.terminate(nil) }   // → applicationWillTerminate → shutdown()

    func shutdown() {
        session?.stop()
        session = nil
        helper.stopChild()
        // The server on this Mac holds several GB of models in memory: free them when Dubler quits.
        if savedBackend.backend == .local { runServerScript("stop", wait: true) }
        Log.info("Dubler quit")
        Log.flush()
    }
}
