import AppKit
import SwiftUI

enum MarkdownBlock {
    case heading(level: Int, text: String)
    case codeBlock(language: String, code: String)
    case table(headers: [String], alignments: [HorizontalAlignment], rows: [[String]])
    case blockquote(lines: [String])
    case bulletList(items: [BulletItem])
    case orderedList(items: [OrderedItem])
    case divider
    case paragraph(text: String)

    struct BulletItem {
        let indent: Int
        let checked: Bool?
        let text: String
    }

    struct OrderedItem {
        let indent: Int
        let marker: String
        let text: String
    }
}

enum MarkdownParser {
    private final class CachedBlocks: NSObject {
        let blocks: [MarkdownBlock]
        init(_ blocks: [MarkdownBlock]) { self.blocks = blocks }
    }

    private static let cache: NSCache<NSString, CachedBlocks> = {
        let c = NSCache<NSString, CachedBlocks>()
        c.countLimit = 256
        return c
    }()

    static func parse(_ source: String) -> [MarkdownBlock] {
        let key = source as NSString
        if let hit = cache.object(forKey: key) {
            return hit.blocks
        }
        let blocks = parseUncached(source)
        cache.setObject(CachedBlocks(blocks), forKey: key)
        return blocks
    }

    private static func parseUncached(_ source: String) -> [MarkdownBlock] {
        let normalized = source
            .replacingOccurrences(of: "\r\n", with: "\n")
            .replacingOccurrences(of: "\r", with: "\n")
        let lines = normalized.split(separator: "\n", omittingEmptySubsequences: false).map(String.init)
        var blocks: [MarkdownBlock] = []
        var i = 0

        while i < lines.count {
            let line = lines[i]
            let trimmed = line.trimmingCharacters(in: .whitespaces)

            // 跳过空行
            if trimmed.isEmpty {
                i += 1
                continue
            }

            // 围栏代码块
            if let fence = parseFenceOpen(trimmed) {
                var codeLines: [String] = []
                i += 1
                while i < lines.count {
                    let currentTrimmed = lines[i].trimmingCharacters(in: .whitespaces)
                    if isFenceClose(currentTrimmed, marker: fence.marker, minLength: fence.length) {
                        i += 1
                        break
                    }
                    codeLines.append(lines[i])
                    i += 1
                }
                blocks.append(.codeBlock(language: fence.language, code: codeLines.joined(separator: "\n")))
                continue
            }

            // 标题 (# ~ ######)
            if let heading = parseHeading(trimmed) {
                blocks.append(.heading(level: heading.level, text: heading.text))
                i += 1
                continue
            }

            // 分隔线 (--- / *** / ___)
            if isDivider(trimmed) {
                blocks.append(.divider)
                i += 1
                continue
            }

            // GFM 表格 (表头行 + 分隔行)
            if i + 1 < lines.count,
               trimmed.contains("|"),
               let alignments = parseTableSeparator(lines[i + 1].trimmingCharacters(in: .whitespaces)) {
                let rawHeaders = splitTableRow(trimmed)
                let colCount = max(rawHeaders.count, alignments.count)
                let headers = padCells(rawHeaders, to: colCount)
                let normalizedAlignments = padAlignments(alignments, to: colCount)
                var rows: [[String]] = []
                i += 2
                while i < lines.count {
                    let rowTrimmed = lines[i].trimmingCharacters(in: .whitespaces)
                    if rowTrimmed.isEmpty || !rowTrimmed.contains("|") {
                        break
                    }
                    rows.append(padCells(splitTableRow(rowTrimmed), to: colCount))
                    i += 1
                }
                blocks.append(.table(headers: headers, alignments: normalizedAlignments, rows: rows))
                continue
            }

            // 引用块 (>)
            if trimmed.hasPrefix(">") {
                var quoteLines: [String] = []
                while i < lines.count {
                    let qt = lines[i].trimmingCharacters(in: .whitespaces)
                    guard qt.hasPrefix(">") else { break }
                    var content = String(qt.dropFirst())
                    if content.hasPrefix(" ") { content.removeFirst() }
                    quoteLines.append(content)
                    i += 1
                }
                blocks.append(.blockquote(lines: quoteLines))
                continue
            }

            // 无序列表 / 任务列表
            if let first = parseBulletItem(line) {
                var items: [MarkdownBlock.BulletItem] = [first]
                i += 1
                while i < lines.count {
                    if let next = parseBulletItem(lines[i]) {
                        items.append(next)
                        i += 1
                    } else {
                        break
                    }
                }
                blocks.append(.bulletList(items: items))
                continue
            }

            // 有序列表
            if let first = parseOrderedItem(line) {
                var items: [MarkdownBlock.OrderedItem] = [first]
                i += 1
                while i < lines.count {
                    if let next = parseOrderedItem(lines[i]) {
                        items.append(next)
                        i += 1
                    } else {
                        break
                    }
                }
                blocks.append(.orderedList(items: items))
                continue
            }

            // 普通段落：合并连续非块级行
            var paraLines: [String] = [line]
            i += 1
            while i < lines.count {
                let nextLine = lines[i]
                let nextTrimmed = nextLine.trimmingCharacters(in: .whitespaces)
                if nextTrimmed.isEmpty
                    || parseFenceOpen(nextTrimmed) != nil
                    || parseHeading(nextTrimmed) != nil
                    || isDivider(nextTrimmed)
                    || nextTrimmed.hasPrefix(">")
                    || parseBulletItem(nextLine) != nil
                    || parseOrderedItem(nextLine) != nil {
                    break
                }
                if i + 1 < lines.count,
                   nextTrimmed.contains("|"),
                   parseTableSeparator(lines[i + 1].trimmingCharacters(in: .whitespaces)) != nil {
                    break
                }
                paraLines.append(nextLine)
                i += 1
            }
            blocks.append(.paragraph(text: paraLines.joined(separator: "\n")))
        }

        return blocks
    }

    private static func parseFenceOpen(_ trimmed: String) -> (marker: Character, length: Int, language: String)? {
        guard let first = trimmed.first, first == "`" || first == "~" else { return nil }
        let count = trimmed.prefix(while: { $0 == first }).count
        guard count >= 3 else { return nil }
        let rest = trimmed.dropFirst(count).trimmingCharacters(in: .whitespaces)
        // 反引号围栏的 info string 不能再包含反引号（避免误判行内代码）
        if first == "`" && rest.contains("`") { return nil }
        let lang = rest.split(separator: " ").first.map(String.init) ?? ""
        return (first, count, lang)
    }

    private static func isFenceClose(_ trimmed: String, marker: Character, minLength: Int) -> Bool {
        let count = trimmed.prefix(while: { $0 == marker }).count
        guard count >= minLength else { return false }
        return trimmed.dropFirst(count).trimmingCharacters(in: .whitespaces).isEmpty
    }

    private static func parseHeading(_ trimmed: String) -> (level: Int, text: String)? {
        let hashes = trimmed.prefix(while: { $0 == "#" }).count
        guard (1...6).contains(hashes) else { return nil }
        let after = trimmed.dropFirst(hashes)
        guard after.first == " " || after.first == "\t" else { return nil }
        var title = after.trimmingCharacters(in: .whitespaces)
        // 去掉可选的尾部闭合 #
        while title.hasSuffix("#") {
            let without = title.dropLast()
            if without.isEmpty || without.last == " " || without.last == "\t" {
                title = without.trimmingCharacters(in: .whitespaces)
            } else {
                break
            }
        }
        return (hashes, title)
    }

    private static func isDivider(_ trimmed: String) -> Bool {
        let compact = trimmed.filter { $0 != " " && $0 != "\t" }
        guard compact.count >= 3, let first = compact.first, first == "-" || first == "*" || first == "_" else {
            return false
        }
        return compact.allSatisfy { $0 == first }
    }

    private static func parseTableSeparator(_ trimmed: String) -> [HorizontalAlignment]? {
        guard trimmed.contains("-") else { return nil }
        let raw = splitTableRow(trimmed)
        guard !raw.isEmpty else { return nil }
        var alignments: [HorizontalAlignment] = []
        for cell in raw {
            let c = cell.trimmingCharacters(in: .whitespaces)
            guard !c.isEmpty else { return nil }
            let left = c.hasPrefix(":")
            let right = c.hasSuffix(":")
            var middle = Substring(c)
            if left { middle = middle.dropFirst() }
            if right { middle = middle.dropLast() }
            guard !middle.isEmpty, middle.allSatisfy({ $0 == "-" }) else { return nil }
            if left && right {
                alignments.append(.center)
            } else if right {
                alignments.append(.trailing)
            } else {
                alignments.append(.leading)
            }
        }
        return alignments
    }

    private static func splitTableRow(_ line: String) -> [String] {
        var s = line.trimmingCharacters(in: .whitespaces)
        if s.hasPrefix("|") { s.removeFirst() }
        if s.hasSuffix("|") && !s.hasSuffix("\\|") { s.removeLast() }
        var cells: [String] = []
        var current = ""
        var escaped = false
        for ch in s {
            if escaped {
                if ch == "|" {
                    current.append("|")
                } else {
                    current.append("\\")
                    current.append(ch)
                }
                escaped = false
            } else if ch == "\\" {
                escaped = true
            } else if ch == "|" {
                cells.append(current.trimmingCharacters(in: .whitespaces))
                current = ""
            } else {
                current.append(ch)
            }
        }
        if escaped { current.append("\\") }
        cells.append(current.trimmingCharacters(in: .whitespaces))
        return cells
    }

    private static func padCells(_ cells: [String], to count: Int) -> [String] {
        if cells.count >= count { return Array(cells.prefix(count)) }
        return cells + Array(repeating: "", count: count - cells.count)
    }

    private static func padAlignments(_ alignments: [HorizontalAlignment], to count: Int) -> [HorizontalAlignment] {
        if alignments.count >= count { return Array(alignments.prefix(count)) }
        return alignments + Array(repeating: .leading, count: count - alignments.count)
    }

    private static func leadingSpaces(_ line: String) -> (spaces: Int, rest: Substring) {
        var spaces = 0
        var idx = line.startIndex
        while idx < line.endIndex {
            let ch = line[idx]
            if ch == " " {
                spaces += 1
            } else if ch == "\t" {
                spaces += 2
            } else {
                break
            }
            idx = line.index(after: idx)
        }
        return (spaces, line[idx...])
    }

    private static func parseBulletItem(_ line: String) -> MarkdownBlock.BulletItem? {
        let (spaces, rest) = leadingSpaces(line)
        guard rest.count >= 2,
              let marker = rest.first,
              marker == "-" || marker == "*" || marker == "+",
              rest[rest.index(after: rest.startIndex)] == " " else {
            return nil
        }
        let body = rest.dropFirst(2).trimmingCharacters(in: .whitespaces)
        let indent = min(spaces / 2, 4)
        if body.hasPrefix("[ ] ") {
            return .init(indent: indent, checked: false, text: String(body.dropFirst(4)))
        }
        if body.hasPrefix("[x] ") || body.hasPrefix("[X] ") {
            return .init(indent: indent, checked: true, text: String(body.dropFirst(4)))
        }
        return .init(indent: indent, checked: nil, text: body)
    }

    private static func parseOrderedItem(_ line: String) -> MarkdownBlock.OrderedItem? {
        let (spaces, rest) = leadingSpaces(line)
        let digits = rest.prefix(while: { $0.isNumber })
        guard !digits.isEmpty else { return nil }
        let afterDigits = rest.dropFirst(digits.count)
        guard afterDigits.count >= 2,
              let punct = afterDigits.first,
              punct == "." || punct == ")",
              afterDigits[afterDigits.index(after: afterDigits.startIndex)] == " " else {
            return nil
        }
        let body = afterDigits.dropFirst(2).trimmingCharacters(in: .whitespaces)
        return .init(indent: min(spaces / 2, 4), marker: "\(digits).", text: body)
    }
}

struct InlineMarkdownText: View {
    let text: String
    var fontSize: CGFloat = 14
    var baseWeight: Font.Weight = .regular
    var color: Color = .primary

    private var attributed: AttributedString? {
        let options = AttributedString.MarkdownParsingOptions(
            interpretedSyntax: .inlineOnlyPreservingWhitespace,
            failurePolicy: .returnPartiallyParsedIfPossible
        )
        guard var attr = try? AttributedString(markdown: text, options: options) else {
            return nil
        }
        for run in attr.runs {
            let range = run.range
            if let intent = run.inlinePresentationIntent, intent.contains(.code) {
                attr[range].font = .system(size: max(11, fontSize - 1), design: .monospaced)
                attr[range].backgroundColor = Color.primary.opacity(0.075)
            }
            if run.link != nil {
                attr[range].foregroundColor = ink
            }
        }
        return attr
    }

    var body: some View {
        Group {
            if let attributed {
                Text(attributed)
            } else {
                Text(text)
            }
        }
        .font(.system(size: fontSize, weight: baseWeight))
        .foregroundColor(color)
        .lineSpacing(4)
        .textSelection(.enabled)
        .fixedSize(horizontal: false, vertical: true)
    }
}

struct MarkdownView: View {
    let content: String

    var body: some View {
        let blocks = MarkdownParser.parse(content)
        VStack(alignment: .leading, spacing: 8) {
            ForEach(Array(blocks.enumerated()), id: \.offset) { _, block in
                renderBlock(block)
            }
        }
        .textSelection(.enabled)
        .fixedSize(horizontal: false, vertical: true)
    }

    @ViewBuilder
    private func renderBlock(_ block: MarkdownBlock) -> some View {
        switch block {
        case .heading(let level, let text):
            let size: CGFloat = {
                switch level {
                case 1: return 19
                case 2: return 17
                case 3: return 15.5
                default: return 14.5
                }
            }()
            InlineMarkdownText(text: text, fontSize: size, baseWeight: .semibold)
                .padding(.top, level <= 2 ? 4 : 2)

        case .paragraph(let text):
            InlineMarkdownText(text: text)

        case .divider:
            Divider()
                .padding(.vertical, 2)

        case .blockquote(let lines):
            HStack(alignment: .top, spacing: 10) {
                RoundedRectangle(cornerRadius: 1.5)
                    .fill(ink.opacity(0.45))
                    .frame(width: 3)
                VStack(alignment: .leading, spacing: 4) {
                    ForEach(Array(lines.enumerated()), id: \.offset) { _, line in
                        if line.trimmingCharacters(in: .whitespaces).isEmpty {
                            Spacer().frame(height: 2)
                        } else {
                            InlineMarkdownText(text: line, fontSize: 13.5, color: .secondary)
                        }
                    }
                }
            }
            .padding(.vertical, 2)

        case .bulletList(let items):
            VStack(alignment: .leading, spacing: 4) {
                ForEach(Array(items.enumerated()), id: \.offset) { _, item in
                    HStack(alignment: .top, spacing: 7) {
                        if let checked = item.checked {
                            Image(systemName: checked ? "checkmark.square.fill" : "square")
                                .font(.system(size: 12))
                                .foregroundColor(checked ? mint : .secondary)
                                .padding(.top, 3)
                        } else {
                            Text(item.indent == 0 ? "•" : "◦")
                                .font(.system(size: 14, weight: .medium))
                                .foregroundColor(.secondary)
                                .frame(width: 10, alignment: .center)
                        }
                        InlineMarkdownText(text: item.text)
                    }
                    .padding(.leading, CGFloat(item.indent) * 16)
                }
            }

        case .orderedList(let items):
            VStack(alignment: .leading, spacing: 4) {
                ForEach(Array(items.enumerated()), id: \.offset) { _, item in
                    HStack(alignment: .top, spacing: 6) {
                        Text(item.marker)
                            .font(.system(size: 13.5, design: .monospaced))
                            .foregroundColor(.secondary)
                            .frame(minWidth: 18, alignment: .trailing)
                        InlineMarkdownText(text: item.text)
                    }
                    .padding(.leading, CGFloat(item.indent) * 16)
                }
            }

        case .codeBlock(let language, let code):
            MarkdownCodeBlock(language: language, code: code)

        case .table(let headers, let alignments, let rows):
            MarkdownTable(headers: headers, alignments: alignments, rows: rows)
        }
    }
}

private struct MarkdownCodeBlock: View {
    let language: String
    let code: String
    @State private var copied = false

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack {
                Text(language.isEmpty ? "code" : language)
                    .font(.system(size: 11, weight: .medium, design: .monospaced))
                    .foregroundColor(.secondary)
                Spacer()
                Button {
                    NSPasteboard.general.clearContents()
                    NSPasteboard.general.setString(code, forType: .string)
                    copied = true
                    DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) {
                        copied = false
                    }
                } label: {
                    HStack(spacing: 3) {
                        Image(systemName: copied ? "checkmark" : "doc.on.doc")
                            .font(.system(size: 10))
                        Text(copied ? "已复制" : "复制")
                            .font(.system(size: 11))
                    }
                    .foregroundColor(copied ? mint : .secondary)
                }
                .buttonStyle(.plain)
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 6)
            .background(Color.primary.opacity(0.05))

            Divider().opacity(0.6)

            ScrollView(.horizontal, showsIndicators: false) {
                Text(code)
                    .font(.system(size: 12.5, design: .monospaced))
                    .textSelection(.enabled)
                    .padding(10)
            }
        }
        .background(Color.primary.opacity(0.035))
        .clipShape(RoundedRectangle(cornerRadius: 8))
        .overlay(
            RoundedRectangle(cornerRadius: 8)
                .stroke(Color.primary.opacity(0.10), lineWidth: 0.5)
        )
    }
}

private struct MarkdownTable: View {
    let headers: [String]
    let alignments: [HorizontalAlignment]
    let rows: [[String]]

    var body: some View {
        ScrollView(.horizontal, showsIndicators: false) {
            Grid(alignment: .leading, horizontalSpacing: 0, verticalSpacing: 0) {
                GridRow {
                    ForEach(Array(headers.enumerated()), id: \.offset) { col, header in
                        let align = alignments[col]
                        InlineMarkdownText(text: header, fontSize: 13, baseWeight: .semibold)
                            .multilineTextAlignment(textAlignment(for: align))
                            .frame(maxWidth: .infinity, alignment: frameAlignment(for: align))
                            .padding(.horizontal, 10)
                            .padding(.vertical, 7)
                    }
                }
                .background(Color.primary.opacity(0.06))

                ForEach(Array(rows.enumerated()), id: \.offset) { rowIdx, row in
                    Divider().opacity(0.55)
                    GridRow {
                        ForEach(Array(row.enumerated()), id: \.offset) { col, cell in
                            let align = alignments[col]
                            InlineMarkdownText(text: cell, fontSize: 13)
                                .multilineTextAlignment(textAlignment(for: align))
                                .frame(maxWidth: .infinity, alignment: frameAlignment(for: align))
                                .padding(.horizontal, 10)
                                .padding(.vertical, 6)
                        }
                    }
                    .background(rowIdx % 2 == 1 ? Color.primary.opacity(0.025) : Color.clear)
                }
            }
        }
        .background(paper.opacity(0.55))
        .clipShape(RoundedRectangle(cornerRadius: 8))
        .overlay(
            RoundedRectangle(cornerRadius: 8)
                .stroke(Color.primary.opacity(0.12), lineWidth: 0.5)
        )
    }

    private func frameAlignment(for alignment: HorizontalAlignment) -> Alignment {
        switch alignment {
        case .center: return .center
        case .trailing: return .trailing
        default: return .leading
        }
    }

    private func textAlignment(for alignment: HorizontalAlignment) -> TextAlignment {
        switch alignment {
        case .center: return .center
        case .trailing: return .trailing
        default: return .leading
        }
    }
}
