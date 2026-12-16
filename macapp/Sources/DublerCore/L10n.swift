import Foundation

/// Dubler speaks English or Russian, following the language of macOS (or the one chosen for Dubler alone
/// in System Settings → General → Language & Region → Applications). Both texts sit side by side in the
/// code, so they cannot drift apart and interpolated values stay in place:
///
///     tr("идёт дубляж", "dubbing")
///
/// `DUBLER_LANG=ru|en` overrides it (screenshots, tests).
public enum L10n {
    public enum Language: String, Sendable { case ru, en }

    nonisolated(unsafe) public static var language: Language = detect()

    public static var isRussian: Bool { language == .ru }

    static func detect() -> Language {
        if let forced = ProcessInfo.processInfo.environment["DUBLER_LANG"].flatMap(Language.init(rawValue:)) {
            return forced
        }
        let bundled = Set(Bundle.main.localizations).isSuperset(of: ["ru", "en"])
        let first = (bundled ? Bundle.main.preferredLocalizations.first : nil)
            ?? Locale.preferredLanguages.first
            ?? "en"
        return first.hasPrefix("ru") ? .ru : .en
    }
}

/// Russian or English text, by the current language (see `L10n`).
@inline(__always)
public func tr(_ ru: @autoclosure () -> String, _ en: @autoclosure () -> String) -> String {
    L10n.isRussian ? ru() : en()
}
