import Foundation

/// CONTRACT §5 messages (WebSocket /api/live).
public enum LiveProtocol {
    public static let sampleRate = 16000

    public static func startMessage(title: String, app: String) -> String {
        json(["type": "start", "sample_rate": sampleRate, "title": title, "app": app])
    }

    public static let stopMessage = #"{"type":"stop"}"#
    public static let pingMessage = #"{"type":"ping"}"#

    static func json(_ obj: [String: Any]) -> String {
        let d = try! JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys])
        return String(decoding: d, as: UTF8.self)
    }
}

public enum ServerMessage: Equatable {
    case ready(session: String)
    case segment(id: Int, t0: Double, t1: Double, en: String, ru: String)
    case audio(DubClip, dur: Double)
    case status(lag: Double, queue: Int)
    case error(String)
    case pong
    case unknown(String)

    public static func parse(_ text: String) -> ServerMessage? {
        guard let obj = (try? JSONSerialization.jsonObject(with: Data(text.utf8))) as? [String: Any],
              let type = obj["type"] as? String else { return nil }
        func num(_ k: String) -> Double? { (obj[k] as? NSNumber)?.doubleValue }
        func int(_ k: String) -> Int? { (obj[k] as? NSNumber)?.intValue }
        func str(_ k: String) -> String { obj[k] as? String ?? "" }
        switch type {
        case "ready": return .ready(session: str("session"))
        case "segment":
            return .segment(id: int("id") ?? -1, t0: num("t0") ?? 0, t1: num("t1") ?? 0, en: str("en"), ru: str("ru"))
        case "audio":
            guard let b64 = obj["pcm_b64"] as? String, let data = Data(base64Encoded: b64) else { return nil }
            let sr = num("sr") ?? 24000
            let clip = DubClip(id: int("id") ?? -1, t0: num("t0") ?? 0, sampleRate: sr, samples: PCM.s16FromLE(data))
            return .audio(clip, dur: num("dur") ?? clip.duration)
        case "status": return .status(lag: num("lag") ?? 0, queue: int("queue") ?? 0)
        case "error": return .error(str("message"))
        case "pong": return .pong
        default: return .unknown(type)
        }
    }
}
