import AVFoundation
import CoreAudio
import Foundation
import DublerCore
import os

struct TapError: Error, CustomStringConvertible {
    let step: String
    let status: OSStatus
    var description: String { "\(step): OSStatus \(osStatusString(status))" }
}

/// Single-producer/single-consumer float FIFO. The IOProc only copies into it under a short unfair lock;
/// all processing happens on the consumer queue.
final class SampleFIFO: @unchecked Sendable {
    private var storage: [Float]
    private var head = 0, count = 0
    private let lock = OSAllocatedUnfairLock()
    private(set) var overflowed = 0

    init(capacity: Int) { storage = [Float](repeating: 0, count: capacity) }

    func write(_ p: UnsafePointer<Float>, _ n: Int) {
        lock.lock(); defer { lock.unlock() }
        let cap = storage.count
        for i in 0..<n {
            if count == cap { head = (head + 1) % cap; count -= 1; overflowed += 1 }
            storage[(head + count) % cap] = p[i]
            count += 1
        }
    }

    func drain() -> [Float] {
        lock.lock(); defer { lock.unlock() }
        guard count > 0 else { return [] }
        var out = [Float](repeating: 0, count: count)
        let cap = storage.count
        for i in 0..<count { out[i] = storage[(head + i) % cap] }
        head = (head + count) % cap; count = 0
        return out
    }
}

/// Core Audio process tap (macOS 14.4+): CATapDescription → AudioHardwareCreateProcessTap →
/// private aggregate device containing only the tap → IOProc. Delivers mono float at `sampleRate`.
final class ProcessTap {
    private(set) var processObjects: [AudioObjectID]
    private(set) var muted: Bool
    private var tapID = AudioObjectID(kAudioObjectUnknown)
    private var aggregateID = AudioObjectID(kAudioObjectUnknown)
    private var ioProcID: AudioDeviceIOProcID?
    private var description: CATapDescription?
    private(set) var sampleRate: Double = 48000
    private(set) var channels: Int = 2
    private(set) var formatInfo = ""
    let fifo = SampleFIFO(capacity: 48000 * 4)
    private var scratch = [Float](repeating: 0, count: 16384)

    init(processObjects: [AudioObjectID], muted: Bool) {
        self.processObjects = processObjects
        self.muted = muted
    }

    deinit { stop() }

    func start() throws {
        let desc = CATapDescription(stereoMixdownOfProcesses: processObjects)
        desc.name = "Dubler live tap"
        desc.isPrivate = true
        desc.muteBehavior = muted ? .mutedWhenTapped : .unmuted
        description = desc

        var tap = AudioObjectID(kAudioObjectUnknown)
        var st = AudioHardwareCreateProcessTap(desc, &tap)
        guard st == noErr else { throw TapError(step: "AudioHardwareCreateProcessTap", status: st) }
        tapID = tap

        var asbd = AudioStreamBasicDescription()
        var addr = CA.address(kAudioTapPropertyFormat)
        var size = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
        st = AudioObjectGetPropertyData(tapID, &addr, 0, nil, &size, &asbd)
        guard st == noErr else { stop(); throw TapError(step: "kAudioTapPropertyFormat", status: st) }
        sampleRate = asbd.mSampleRate
        channels = Int(max(1, asbd.mChannelsPerFrame))
        let isFloat = asbd.mFormatFlags & kAudioFormatFlagIsFloat != 0
        let nonInterleaved = asbd.mFormatFlags & kAudioFormatFlagIsNonInterleaved != 0
        formatInfo = "\(Int(sampleRate)) Hz, \(channels) ch, \(asbd.mBitsPerChannel)-bit \(isFloat ? "float" : "int"), \(nonInterleaved ? "non-interleaved" : "interleaved")"
        guard isFloat, asbd.mBitsPerChannel == 32 else {
            stop(); throw TapError(step: "unsupported tap format \(formatInfo)", status: -1)
        }

        let aggUID = "dubler.live.\(UUID().uuidString)"
        let dict: [String: Any] = [
            kAudioAggregateDeviceNameKey: "Dubler Live Tap",
            kAudioAggregateDeviceUIDKey: aggUID,
            kAudioAggregateDeviceIsPrivateKey: true,
            kAudioAggregateDeviceIsStackedKey: false,
            kAudioAggregateDeviceTapAutoStartKey: true,
            kAudioAggregateDeviceTapListKey: [[
                kAudioSubTapDriftCompensationKey: true,
                kAudioSubTapUIDKey: desc.uuid.uuidString,
            ]],
        ]
        var agg = AudioObjectID(kAudioObjectUnknown)
        st = AudioHardwareCreateAggregateDevice(dict as CFDictionary, &agg)
        guard st == noErr else { stop(); throw TapError(step: "AudioHardwareCreateAggregateDevice", status: st) }
        aggregateID = agg

        let fifo = self.fifo
        st = AudioDeviceCreateIOProcIDWithBlock(&ioProcID, aggregateID, nil) { [weak self] _, inInput, _, _, _ in
            self?.handle(inInput, fifo: fifo)
        }
        guard st == noErr else { stop(); throw TapError(step: "AudioDeviceCreateIOProcIDWithBlock", status: st) }
        st = AudioDeviceStart(aggregateID, ioProcID)
        guard st == noErr else { stop(); throw TapError(step: "AudioDeviceStart", status: st) }
    }

    /// Realtime thread: downmix whatever buffers arrive (interleaved or not) into mono and push to the FIFO.
    private func handle(_ abl: UnsafePointer<AudioBufferList>, fifo: SampleFIFO) {
        let list = UnsafeMutableAudioBufferListPointer(UnsafeMutablePointer(mutating: abl))
        var totalCh = 0
        var frames = Int.max
        for b in list where b.mData != nil && b.mNumberChannels > 0 {
            let ch = Int(b.mNumberChannels)
            totalCh += ch
            frames = min(frames, Int(b.mDataByteSize) / 4 / ch)
        }
        guard totalCh > 0, frames > 0, frames != Int.max else { return }
        let n = min(frames, scratch.count)
        let scale = 1.0 / Float(totalCh)
        scratch.withUnsafeMutableBufferPointer { out in
            for i in 0..<n { out[i] = 0 }
            for b in list where b.mData != nil && b.mNumberChannels > 0 {
                let ch = Int(b.mNumberChannels)
                let p = b.mData!.assumingMemoryBound(to: Float.self)
                for i in 0..<n {
                    var acc: Float = 0
                    for c in 0..<ch { acc += p[i * ch + c] }
                    out[i] += acc * scale
                }
            }
            fifo.write(out.baseAddress!, n)
        }
    }

    /// Change muting on the fly by updating the tap description.
    func setMuted(_ m: Bool) -> Bool { update(processes: processObjects, muted: m) }

    /// Follow new audio helper processes of the target app (e.g. Chrome starts its audio service lazily).
    func setProcesses(_ objs: [AudioObjectID]) -> Bool { update(processes: objs, muted: muted) }

    private func update(processes: [AudioObjectID], muted m: Bool) -> Bool {
        guard tapID != kAudioObjectUnknown, let desc = description else { return false }
        desc.processes = processes
        desc.muteBehavior = m ? .mutedWhenTapped : .unmuted
        var addr = CA.address(kAudioTapPropertyDescription)
        var ref: CATapDescription? = desc
        let st = withUnsafeMutablePointer(to: &ref) {
            AudioObjectSetPropertyData(tapID, &addr, 0, nil, UInt32(MemoryLayout<CATapDescription?>.size), $0)
        }
        if st == noErr { muted = m; processObjects = processes }
        else { Log.info("tap update failed: \(osStatusString(st))") }
        return st == noErr
    }

    func stop() {
        if aggregateID != kAudioObjectUnknown {
            if let p = ioProcID {
                AudioDeviceStop(aggregateID, p)
                AudioDeviceDestroyIOProcID(aggregateID, p)
                ioProcID = nil
            }
            AudioHardwareDestroyAggregateDevice(aggregateID)
            aggregateID = AudioObjectID(kAudioObjectUnknown)
        }
        if tapID != kAudioObjectUnknown {
            AudioHardwareDestroyProcessTap(tapID)
            tapID = AudioObjectID(kAudioObjectUnknown)
        }
    }
}

// MARK: - TCC "audio capture" permission (kTCCServiceAudioCapture)

/// The public API has no preflight for system-audio capture; TCC.framework's SPI is resolved dynamically
/// (same approach as Apple-adjacent samples). Absent SPI → `.unknown` (the tap then shows silence if denied).
enum AudioCapturePermission {
    enum Status: String { case authorized, denied, unknown }

    private typealias PreflightFn = @convention(c) (CFString, CFDictionary?) -> Int
    private typealias RequestFn = @convention(c) (CFString, CFDictionary?, @escaping @convention(block) (Bool) -> Void) -> Void
    private static let handle = dlopen("/System/Library/PrivateFrameworks/TCC.framework/Versions/A/TCC", RTLD_NOW)
    private static let service = "kTCCServiceAudioCapture" as CFString

    static func status() -> Status {
        guard let h = handle, let s = dlsym(h, "TCCAccessPreflight") else { return .unknown }
        switch unsafeBitCast(s, to: PreflightFn.self)(service, nil) {
        case 0: return .authorized
        case 1: return .denied
        default: return .unknown
        }
    }

    static func request(_ done: @escaping (Bool) -> Void) {
        guard let h = handle, let s = dlsym(h, "TCCAccessRequest") else { done(true); return }
        unsafeBitCast(s, to: RequestFn.self)(service, nil) { ok in done(ok) }
    }

    static var deniedMessage: String {
        tr("Нет доступа к захвату звука. Системные настройки → Конфиденциальность и безопасность → " +
           "«Запись экрана и системного звука» → раздел «Только запись системного звука» → включите Dubler, затем перезапустите Старт.",
           "No access to audio capture. System Settings → Privacy & Security → Screen & System Audio Recording → " +
           "System Audio Recording Only → turn on Dubler, then press Start again.")
    }
    static let settingsURL = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_AudioCapture")!
}
