import AppKit
import Foundation

let cliArgs = CommandLine.arguments
if cliArgs.contains("--selftest") || cliArgs.contains("--list-audio") || cliArgs.contains("--permission") {
    _ = NSApplication.shared      // AppKit init for NSRunningApplication lookups; no UI
    exit(SelfTest.run(cliArgs))
}
if cliArgs.contains("--snapshot") {
    exit(Snapshot.run(cliArgs))
}
DublerApp.main()
