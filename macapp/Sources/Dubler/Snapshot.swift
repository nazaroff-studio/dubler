import AppKit
import SwiftUI

/// `Dubler --snapshot out.png [--seconds 6]`: draws the real menu (live state: helper, server, apps) in an
/// offscreen window and saves it as PNG at 2×. Used for the README screenshots; needs no screen access.
enum Snapshot {
    static func run(_ args: [String]) -> Int32 {
        guard let i = args.firstIndex(of: "--snapshot"), i + 1 < args.count else { return 2 }
        let out = URL(fileURLWithPath: args[i + 1])
        let wait = args.firstIndex(of: "--seconds").flatMap { Double(args[$0 + 1]) } ?? 6
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        let state = AppState()
        let host = NSHostingView(rootView: MenuView().environmentObject(state).background(Color(nsColor: .windowBackgroundColor)))
        let win = NSWindow(contentRect: NSRect(x: -4000, y: -4000, width: 340, height: 600),
                           styleMask: [.borderless], backing: .buffered, defer: false)
        win.contentView = host
        win.orderFrontRegardless()
        var code: Int32 = 1
        DispatchQueue.main.asyncAfter(deadline: .now() + wait) {
            host.layoutSubtreeIfNeeded()
            let size = host.fittingSize
            win.setContentSize(size)
            host.frame = NSRect(origin: .zero, size: size)
            host.layoutSubtreeIfNeeded()
            if let rep = host.bitmapImageRepForCachingDisplay(in: host.bounds) {
                host.cacheDisplay(in: host.bounds, to: rep)
                if let png = rep.representation(using: .png, properties: [:]) {
                    try? png.write(to: out)
                    code = 0
                }
            }
            state.helper.stopChild()   // not shutdown(): that would also stop the server on this Mac
            exit(code)
        }
        app.run()
        return code
    }
}
