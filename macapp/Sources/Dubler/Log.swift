import Foundation

/// Append-only log: ~/Library/Logs/Dubler.log (+ stderr when running headless).
enum Log {
    static let url: URL = {
        let dir = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Logs")
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        return dir.appendingPathComponent("Dubler.log")
    }()
    static var echoToStderr = false
    private static let queue = DispatchQueue(label: "dubler.log")
    private static let fmt: DateFormatter = {
        let f = DateFormatter(); f.dateFormat = "yyyy-MM-dd HH:mm:ss.SSS"; return f
    }()

    static func info(_ msg: @autoclosure () -> String) {
        let line = "\(fmt.string(from: Date())) \(msg())\n"
        queue.async {
            if echoToStderr { FileHandle.standardError.write(Data(line.utf8)) }
            if let h = try? FileHandle(forWritingTo: url) {
                h.seekToEndOfFile(); h.write(Data(line.utf8)); try? h.close()
            } else {
                try? Data(line.utf8).write(to: url)
            }
        }
    }

    static func flush() { queue.sync {} }
}
