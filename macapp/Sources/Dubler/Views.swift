import DublerCore
import AppKit
import SwiftUI

struct DublerApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) var delegate
    @StateObject private var state = AppState()

    var body: some Scene {
        MenuBarExtra {
            MenuView().environmentObject(state)
        } label: {
            MenuBarIcon(active: state.isRunning)
        }
        .menuBarExtraStyle(.window)
    }
}

/// Template (monochrome) menu-bar glyph from Contents/Resources; SF Symbol fallback for `swift run`.
struct MenuBarIcon: View {
    let active: Bool
    var body: some View {
        if let img = NSImage(named: active ? "MenuIconActive" : "MenuIcon") {
            Image(nsImage: Self.template(img))
        } else {
            Image(systemName: active ? "waveform.circle.fill" : "waveform.circle")
        }
    }
    private static func template(_ img: NSImage) -> NSImage {
        img.isTemplate = true
        img.size = NSSize(width: 18, height: 18)
        return img
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    static var onTerminate: (() -> Void)?
    private var sigterm: DispatchSourceSignal?

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        // `kill`/logout → orderly quit, so the helper child is stopped too.
        signal(SIGTERM, SIG_IGN)
        let s = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
        s.setEventHandler { NSApp.terminate(nil) }
        s.resume()
        sigterm = s
    }

    func applicationWillTerminate(_ notification: Notification) {
        AppDelegate.onTerminate?()
    }
}

struct MenuView: View {
    @EnvironmentObject var s: AppState

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Text("Dubler").font(.headline)
                Spacer()
                if s.savedBackend.backend == .remote { statusDot(tr("Туннель", "Tunnel"), s.helper.tunnelUp) }
                statusDot(tr("Сервер", "Server"), s.helper.serverUp)
            }
            if !s.helper.detail.isEmpty {
                Text(s.helper.detail).font(.caption).foregroundStyle(.secondary)
            }
            Divider()

            HStack {
                Picker(tr("Live-дубляж:", "Live dub:"), selection: $s.selectedID) {
                    if s.selectedApp == nil { Text(tr("— выберите приложение —", "— choose an app —")).tag("") }
                    ForEach(s.apps) { a in
                        Text(a.playing ? "\(a.name)  ♪" : a.name).tag(a.id)
                    }
                }
                .disabled(s.isRunning)
                Button { s.refreshApps() } label: { Image(systemName: "arrow.clockwise") }
                    .buttonStyle(.borderless).help(tr("Обновить список (♪ — сейчас звучит)", "Refresh the list (♪ — playing now)"))
                    .disabled(s.isRunning)
            }

            HStack {
                Button(s.isRunning ? tr("Стоп", "Stop") : tr("Старт", "Start")) { s.toggle() }
                    .keyboardShortcut(.defaultAction)
                    .disabled(!s.isRunning && s.selectedApp == nil)
                Text(s.sessionText).font(.caption).foregroundStyle(s.permissionProblem ? .red : .secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if s.permissionProblem {
                Button(tr("Открыть настройки конфиденциальности", "Open Privacy settings")) { s.openPrivacySettings() }
            }
            if s.isRunning && !s.captureText.isEmpty {
                Text(s.captureText).font(.caption2).foregroundStyle(.secondary)
            }
            Divider()

            backendSection
            Divider()

            Toggle(tr("Приглушать оригинал", "Lower the original"), isOn: $s.muteOriginal)
            slider(tr("Громкость дубляжа", "Dub volume"), value: $s.dubVolume, range: 0...1.5)
            slider(tr("Громкость оригинала (под дубляжем)", "Original volume (under the dub)"), value: $s.duckLevel, range: 0...1)
                .disabled(!s.muteOriginal)
            Toggle(tr("Оригинал в паузах — полная громкость", "Full original volume between phrases"), isOn: $s.duckBetweenFull)
                .disabled(!s.muteOriginal)
            Toggle(tr("Субтитры", "Subtitles"), isOn: $s.subtitles)
            if !s.lastRU.isEmpty {
                Text(s.lastRU).font(.callout).lineLimit(3).foregroundStyle(.primary)
            }
            Divider()
            HStack {
                Button(tr("Открыть лог", "Open log")) { s.openLog() }
                Spacer()
                Button(tr("Выход", "Quit")) { s.quit() }.keyboardShortcut("q")
            }
        }
        .padding(14)
        .frame(width: 340)
        .onAppear { if !s.isRunning { s.refreshApps() } }
    }

    /// Where the models run: a GPU server over an SSH tunnel (quiet Mac) or this Mac (fans).
    @ViewBuilder private var backendSection: some View {
        VStack(alignment: .leading, spacing: 6) {
            Picker(tr("Модели работают:", "Models run on:"), selection: $s.backend.backend) {
                Text(tr("GPU-сервер", "GPU server")).tag(BackendConfig.Backend.remote)
                Text(tr("Этот Mac", "This Mac")).tag(BackendConfig.Backend.local)
            }
            .pickerStyle(.segmented)
            if s.backend.backend == .remote {
                TextField(tr("SSH-хост: user@host или имя из ~/.ssh/config", "SSH host: user@host or a ~/.ssh/config name"),
                          text: $s.backend.sshHost)
                    .textFieldStyle(.roundedBorder)
                    .font(.callout.monospaced())
                Text(tr("Тихо: Mac только качает звук и играет дубляж, модели считает сервер через SSH-туннель (только ключ).",
                        "Quiet: the Mac only fetches audio and plays the dub; the server runs the models over an SSH tunnel (key only)."))
                    .font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            } else {
                Text(tr("Без сервера: распознавание, перевод и голос считаются на этом Mac. Нужен Apple Silicon и 32 ГБ памяти; во время дубляжа Mac греется и шумит.",
                        "No server: recognition, translation and voice run on this Mac. Needs Apple Silicon and 32 GB of memory; the Mac gets warm and the fans spin while dubbing."))
                    .font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                if !s.localInstalled {
                    Button(tr("Установить модели (~20 ГБ, Терминал)", "Install the models (~20 GB, Terminal)")) { s.installLocal() }
                }
            }
            if s.backendChanged || !s.backendError.isEmpty {
                HStack {
                    Button(tr("Применить", "Apply")) { s.applyBackend() }
                    if !s.backendError.isEmpty {
                        Text(s.backendError).font(.caption).foregroundStyle(.red).fixedSize(horizontal: false, vertical: true)
                    }
                }
            }
        }
    }

    private func statusDot(_ title: String, _ ok: Bool) -> some View {
        HStack(spacing: 4) {
            Circle().fill(ok ? Color.green : Color.red).frame(width: 8, height: 8)
            Text("\(title): \(ok ? tr("ок", "ok") : tr("нет", "no"))").font(.caption)
        }
    }

    private func slider(_ title: String, value: Binding<Double>, range: ClosedRange<Double>) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text("\(title): \(Int((value.wrappedValue * 100).rounded()))%").font(.caption)
            Slider(value: value, in: range)
        }
    }
}

/// Small floating, click-through-able subtitle panel showing the latest `ru` text.
final class SubtitleWindow {
    private var panel: NSPanel?
    private let model = SubtitleModel()

    final class SubtitleModel: ObservableObject { @Published var text = "" }

    struct SubtitleView: View {
        @ObservedObject var model: SubtitleModel
        var body: some View {
            Text(model.text.isEmpty ? "…" : model.text)
                .font(.system(size: 20, weight: .medium))
                .foregroundStyle(.white)
                .multilineTextAlignment(.center)
                .padding(.horizontal, 16).padding(.vertical, 10)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .background(Color.black.opacity(0.65), in: RoundedRectangle(cornerRadius: 12))
        }
    }

    private func make() -> NSPanel {
        let screen = NSScreen.main?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        let size = NSSize(width: min(900, screen.width - 80), height: 90)
        let p = NSPanel(contentRect: NSRect(x: screen.midX - size.width / 2, y: screen.minY + 60, width: size.width, height: size.height),
                        styleMask: [.nonactivatingPanel, .borderless, .resizable], backing: .buffered, defer: false)
        p.level = .floating
        p.isOpaque = false
        p.backgroundColor = .clear
        p.hasShadow = false
        p.isMovableByWindowBackground = true
        p.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        p.contentView = NSHostingView(rootView: SubtitleView(model: model))
        return p
    }

    func setVisible(_ v: Bool) {
        if v {
            if panel == nil { panel = make() }
            panel?.orderFrontRegardless()
        } else {
            panel?.orderOut(nil)
            model.text = ""
        }
    }

    func show(text: String) { model.text = text }
}
