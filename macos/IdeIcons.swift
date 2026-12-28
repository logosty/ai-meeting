import AppKit
import SwiftUI

func seatColor(_ seat: String) -> Color {
    let colors = [ink, .purple, .teal, .orange, .pink]
    return colors[max(0, Int(seat.utf8.first ?? 65) - 65) % colors.count]
}

enum IdeKind: String, CaseIterable {
    case agy, codex, kiro, trae

    var label: String {
        switch self {
        case .agy: return "Antigravity"
        case .codex: return "Codex"
        case .kiro: return "Kiro"
        case .trae: return "TRAE"
        }
    }

    private static var cache: [IdeKind: NSImage] = [:]

    var icon: NSImage? {
        if let cached = Self.cache[self] { return cached }
        let url = LocalPaths.resources.appendingPathComponent("ide-icons/\(rawValue).png")
        guard let image = NSImage(contentsOf: url) else { return nil }
        Self.cache[self] = image
        return image
    }

    private static let prefixMap: [(prefix: String, kind: IdeKind)] = [
        ("antigravity", .agy),
        ("trae code", .trae),
        ("trae-code", .trae),
        ("traecode", .trae),
        ("trae cn", .trae),
        ("trae-cn", .trae),
        ("traecn", .trae),
        ("traecli", .trae),
        ("kiro-cli", .kiro),
        ("kiro cli", .kiro),
        ("codex", .codex),
        ("kiro", .kiro),
        ("trae", .trae),
        ("agy", .agy),
    ]

    private static let boundaryChars = Set<Character>([" ", "\t", "(", "（", "-", "_", "·", "/", ":"])

    private static func matchPrefix(_ trimmed: String) -> (kind: IdeKind, rest: String)? {
        let lower = trimmed.lowercased()
        for entry in prefixMap {
            guard lower.hasPrefix(entry.prefix) else { continue }
            let endIdx = trimmed.index(trimmed.startIndex, offsetBy: entry.prefix.count)
            if endIdx == trimmed.endIndex || boundaryChars.contains(trimmed[endIdx]) {
                return (entry.kind, String(trimmed[endIdx...]))
            }
        }
        return nil
    }

    static func detect(tool: String?, displayName: String) -> IdeKind? {
        if let tool = tool?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(), !tool.isEmpty {
            switch tool {
            case "agy", "antigravity": return .agy
            case "codex": return .codex
            case "kiro", "kiro-cli": return .kiro
            case "trae", "traecli": return .trae
            default: break
            }
        }
        let trimmed = displayName.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        return matchPrefix(trimmed)?.kind
    }

    func shortDisplayName(_ raw: String) -> String {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let matched = Self.matchPrefix(trimmed), matched.kind == self else { return raw }
        var rest = matched.rest.trimmingCharacters(in: .whitespacesAndNewlines)
        // 去掉前缀后紧随的分隔符
        while let first = rest.first, ["-", "·", ":", "/", "_"].contains(first) {
            rest.removeFirst()
            rest = rest.trimmingCharacters(in: .whitespacesAndNewlines)
        }
        // 剥离成对最外层括号
        if (rest.hasPrefix("(") && rest.hasSuffix(")")) || (rest.hasPrefix("（") && rest.hasSuffix("）")) {
            let inner = String(rest.dropFirst().dropLast()).trimmingCharacters(in: .whitespacesAndNewlines)
            if !inner.isEmpty {
                rest = inner
            }
        }
        return rest.isEmpty ? raw : rest
    }
}

struct IdeIconBadge: View {
    let ide: IdeKind
    var size: CGFloat = 14

    var body: some View {
        if let img = ide.icon {
            Image(nsImage: img)
                .resizable()
                .interpolation(.high)
                .aspectRatio(contentMode: .fit)
                .frame(width: size, height: size)
                .shadow(color: .black.opacity(0.08), radius: 0.5, y: 0.5)
        }
    }
}
