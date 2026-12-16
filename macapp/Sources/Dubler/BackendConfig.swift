import Foundation

/// Where the models run, kept in ~/.config/dubler/dubler.env (the file helper/run.sh and the scripts read).
/// Only DUBLER_BACKEND and DUBLER_SSH_HOST are edited here; every other line of the file is kept as it is.
/// No secrets go here: the SSH host is an address or a ~/.ssh/config alias, authentication is by key.
struct BackendConfig: Equatable {
    enum Backend: String { case remote, local }

    var backend: Backend = .remote
    var sshHost: String = ""
    /// DUBLER_HOME from the file (read only): where the server on this Mac keeps its venvs and models.
    var home: String = ""

    static let url = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".config/dubler/dubler.env")

    static func load() -> BackendConfig {
        var c = BackendConfig()
        guard let text = try? String(contentsOf: url, encoding: .utf8) else { return c }
        for line in text.split(separator: "\n", omittingEmptySubsequences: false) {
            guard let (k, v) = parse(String(line)) else { continue }
            if k == "DUBLER_BACKEND", let b = Backend(rawValue: v) { c.backend = b }
            if k == "DUBLER_SSH_HOST" { c.sshHost = v }
            if k == "DUBLER_HOME" {
                c.home = v.replacingOccurrences(of: "$HOME", with: FileManager.default.homeDirectoryForCurrentUser.path)
                    .replacingOccurrences(of: "~", with: FileManager.default.homeDirectoryForCurrentUser.path)
            }
        }
        return c
    }

    /// An SSH destination: [user@]host, [user@][IPv6] or a ~/.ssh/config alias. No port (ssh would take
    /// "host:2222" as a host name; set Port in ~/.ssh/config), no spaces, quotes or shell characters.
    static func isValidHost(_ h: String) -> Bool {
        h.count <= 253 && !h.hasPrefix("-") &&
            h.range(of: #"^([A-Za-z0-9._-]+@)?([A-Za-z0-9._-]+|\[[0-9A-Fa-f:.]+\])$"#, options: .regularExpression) != nil
    }

    func save() throws {
        let fm = FileManager.default
        try fm.createDirectory(at: Self.url.deletingLastPathComponent(), withIntermediateDirectories: true)
        var lines = (try? String(contentsOf: Self.url, encoding: .utf8))?.components(separatedBy: "\n") ?? []
        if lines.last == "" { lines.removeLast() }
        set(&lines, "DUBLER_BACKEND", backend.rawValue)
        set(&lines, "DUBLER_SSH_HOST", sshHost)
        try (lines.joined(separator: "\n") + "\n").write(to: Self.url, atomically: true, encoding: .utf8)
        try? fm.setAttributes([.posixPermissions: 0o600], ofItemAtPath: Self.url.path)
    }

    private func set(_ lines: inout [String], _ key: String, _ value: String) {
        // single-quoted: the file is sourced by sh, so the value must never be read as shell code
        let row = "\(key)='\(value.replacingOccurrences(of: "'", with: ""))'"
        if let i = lines.firstIndex(where: { Self.parse($0)?.0 == key }) { lines[i] = row } else { lines.append(row) }
    }

    private static func parse(_ line: String) -> (String, String)? {
        let t = line.trimmingCharacters(in: .whitespaces)
        guard !t.hasPrefix("#"), let eq = t.firstIndex(of: "=") else { return nil }
        let k = String(t[..<eq]).replacingOccurrences(of: "export ", with: "").trimmingCharacters(in: .whitespaces)
        var v = String(t[t.index(after: eq)...]).trimmingCharacters(in: .whitespaces)
        if let hash = v.range(of: " #") { v = String(v[..<hash.lowerBound]).trimmingCharacters(in: .whitespaces) }
        v = v.trimmingCharacters(in: CharacterSet(charactersIn: "\"'"))
        return (k, v)
    }
}
