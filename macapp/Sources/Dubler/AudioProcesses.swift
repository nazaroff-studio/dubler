import AppKit
import CoreAudio
import Darwin

// MARK: - Core Audio property helpers

enum CA {
    static func address(_ selector: AudioObjectPropertySelector,
                        scope: AudioObjectPropertyScope = kAudioObjectPropertyScopeGlobal) -> AudioObjectPropertyAddress {
        AudioObjectPropertyAddress(mSelector: selector, mScope: scope, mElement: kAudioObjectPropertyElementMain)
    }

    static func get<T>(_ obj: AudioObjectID, _ selector: AudioObjectPropertySelector, default value: T) -> T {
        var addr = address(selector)
        var v = value
        var size = UInt32(MemoryLayout<T>.size)
        let st = AudioObjectGetPropertyData(obj, &addr, 0, nil, &size, &v)
        return st == noErr ? v : value
    }

    static func getArray<T>(_ obj: AudioObjectID, _ selector: AudioObjectPropertySelector, _ zero: T) -> [T] {
        var addr = address(selector)
        var size: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(obj, &addr, 0, nil, &size) == noErr, size > 0 else { return [] }
        var arr = [T](repeating: zero, count: Int(size) / MemoryLayout<T>.size)
        guard AudioObjectGetPropertyData(obj, &addr, 0, nil, &size, &arr) == noErr else { return [] }
        return Array(arr.prefix(Int(size) / MemoryLayout<T>.size))
    }

    static func getString(_ obj: AudioObjectID, _ selector: AudioObjectPropertySelector) -> String? {
        var addr = address(selector)
        var size = UInt32(MemoryLayout<CFString?>.size)
        var s: Unmanaged<CFString>?
        let st = withUnsafeMutablePointer(to: &s) { AudioObjectGetPropertyData(obj, &addr, 0, nil, &size, $0) }
        guard st == noErr, let v = s?.takeRetainedValue() else { return nil }
        return v as String
    }
}

func osStatusString(_ st: OSStatus) -> String {
    let n = UInt32(bitPattern: st)
    let bytes = [UInt8((n >> 24) & 0xff), UInt8((n >> 16) & 0xff), UInt8((n >> 8) & 0xff), UInt8(n & 0xff)]
    if bytes.allSatisfy({ $0 >= 32 && $0 < 127 }) { return "\(st) '\(String(bytes: bytes, encoding: .ascii)!)'" }
    return "\(st)"
}

// MARK: - Audio process objects (macOS 14.4+)

struct AudioProcess {
    let objectID: AudioObjectID
    let pid: pid_t
    let bundleID: String
    let isRunningOutput: Bool
}

/// libquarantine/responsibility: which app is "responsible" for a helper process (Chrome renderer/audio
/// service, Safari's com.apple.WebKit.GPU…). Private but stable; resolved dynamically, optional.
private typealias RespFn = @convention(c) (pid_t) -> pid_t
private let responsibleFn: RespFn? = {
    guard let h = dlopen(nil, RTLD_NOW), let s = dlsym(h, "responsibility_get_pid_responsible_for_pid") else { return nil }
    return unsafeBitCast(s, to: RespFn.self)
}()

func responsiblePID(_ pid: pid_t) -> pid_t {
    guard let f = responsibleFn else { return pid }
    let r = f(pid)
    return r > 0 ? r : pid
}

func parentPID(_ pid: pid_t) -> pid_t {
    var info = kinfo_proc()
    var size = MemoryLayout<kinfo_proc>.size
    var mib: [Int32] = [CTL_KERN, KERN_PROC, KERN_PROC_PID, pid]
    guard sysctl(&mib, 4, &info, &size, nil, 0) == 0 else { return 0 }
    return info.kp_eproc.e_ppid
}

enum AudioProcesses {
    static func all() -> [AudioProcess] {
        let ids = CA.getArray(AudioObjectID(kAudioObjectSystemObject), kAudioHardwarePropertyProcessObjectList, AudioObjectID(0))
        return ids.map { id in
            AudioProcess(
                objectID: id,
                pid: CA.get(id, kAudioProcessPropertyPID, default: pid_t(-1)),
                bundleID: CA.getString(id, kAudioProcessPropertyBundleID) ?? "",
                isRunningOutput: CA.get(id, kAudioProcessPropertyIsRunningOutput, default: UInt32(0)) != 0)
        }
    }

    /// Process objects that belong to an app: same pid, responsible pid, ancestor pid, or bundle-id prefix.
    static func objects(for appPID: pid_t, bundleID: String?, in procs: [AudioProcess] = all()) -> [AudioProcess] {
        procs.filter { p in
            if p.pid == appPID { return true }
            if responsiblePID(p.pid) == appPID { return true }
            if let b = bundleID, !b.isEmpty, p.bundleID == b || p.bundleID.hasPrefix(b + ".") { return true }
            var cur = p.pid
            for _ in 0..<6 {   // ancestor walk (helpers are children of the main app)
                let pp = parentPID(cur)
                if pp <= 1 { break }
                if pp == appPID { return true }
                cur = pp
            }
            return false
        }
    }

    static func translate(pid: pid_t) -> AudioObjectID? {
        var addr = CA.address(kAudioHardwarePropertyTranslatePIDToProcessObject)
        var p = pid
        var obj = AudioObjectID(kAudioObjectUnknown)
        var size = UInt32(MemoryLayout<AudioObjectID>.size)
        let st = AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &addr,
                                            UInt32(MemoryLayout<pid_t>.size), &p, &size, &obj)
        return st == noErr && obj != kAudioObjectUnknown ? obj : nil
    }
}

// MARK: - App choices for the picker

struct AppChoice: Hashable, Identifiable {
    let pid: pid_t
    let bundleID: String
    let name: String
    let playing: Bool
    var id: String { bundleID.isEmpty ? "pid:\(pid)" : bundleID }
}

enum AppCatalog {
    /// Regular (Dock) apps + any other process that is currently producing audio; playing first.
    static func list() -> [AppChoice] {
        let procs = AudioProcesses.all()
        let me = getpid()
        var out: [AppChoice] = []
        var seen = Set<pid_t>()
        for app in NSWorkspace.shared.runningApplications where app.activationPolicy == .regular && app.processIdentifier != me {
            let objs = AudioProcesses.objects(for: app.processIdentifier, bundleID: app.bundleIdentifier, in: procs)
            out.append(AppChoice(pid: app.processIdentifier, bundleID: app.bundleIdentifier ?? "",
                                 name: app.localizedName ?? app.bundleIdentifier ?? "pid \(app.processIdentifier)",
                                 playing: objs.contains { $0.isRunningOutput }))
            seen.insert(app.processIdentifier)
            objs.forEach { seen.insert($0.pid) }
        }
        for p in procs where p.isRunningOutput && !seen.contains(p.pid) && p.pid != me {
            let resp = responsiblePID(p.pid)
            if seen.contains(resp) { continue }
            let name = NSRunningApplication(processIdentifier: p.pid)?.localizedName ?? processName(p.pid) ?? "pid \(p.pid)"
            out.append(AppChoice(pid: p.pid, bundleID: p.bundleID, name: name, playing: true))
            seen.insert(p.pid)
        }
        return out.sorted { ($0.playing ? 0 : 1, $0.name.lowercased()) < ($1.playing ? 0 : 1, $1.name.lowercased()) }
    }

    /// Resolve a saved choice (by bundle id, else pid) against currently running apps.
    static func resolve(bundleID: String, pid: pid_t) -> AppChoice? {
        let apps = list()
        if !bundleID.isEmpty, let a = apps.first(where: { $0.bundleID == bundleID }) { return a }
        return apps.first { $0.pid == pid }
    }

    static func processName(_ pid: pid_t) -> String? {
        var buf = [CChar](repeating: 0, count: 1024)
        guard proc_name(pid, &buf, UInt32(buf.count)) > 0 else { return nil }
        return String(cString: buf)
    }
}
