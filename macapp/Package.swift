// swift-tools-version:6.0
import PackageDescription

let package = Package(
    name: "Dubler",
    platforms: [.macOS("14.4")],
    products: [
        .executable(name: "Dubler", targets: ["Dubler"]),
    ],
    targets: [
        // Pure logic: DSP (downmix/resample/s16), frame packing, playback policy, protocol. Unit-tested.
        .target(name: "DublerCore"),
        // Menu-bar app + headless selftest: Core Audio process tap, WebSocket, AVAudioEngine.
        .executableTarget(
            name: "Dubler",
            dependencies: ["DublerCore"],
            linkerSettings: [
                .linkedFramework("CoreAudio"),
                .linkedFramework("AVFoundation"),
                .linkedFramework("AppKit"),
                .linkedFramework("SwiftUI"),
            ]
        ),
        .testTarget(name: "DublerCoreTests", dependencies: ["DublerCore"]),
    ],
    swiftLanguageModes: [.v5]
)
