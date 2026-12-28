import AppKit
import SwiftUI

struct WorkspaceBar: View {
    @EnvironmentObject var m: Meeting

    var body: some View {
        HStack(spacing: 8) {
            Image(systemName: "folder").foregroundColor(.secondary).font(.system(size: 12))
            VStack(alignment: .leading, spacing: 2) {
                Text("工作区").font(.caption).foregroundColor(.secondary)
                Text(displayLabel)
                    .font(.system(size: 12, weight: .medium))
                    .foregroundColor(m.workspacePath.isEmpty && !m.globalWorkspacePath.isEmpty ? .secondary : .primary)
                    .lineLimit(1)
                    .truncationMode(.middle)
                    .help(displayHelp)
            }
            Spacer(minLength: 0)
            if !m.workspacePath.isEmpty {
                Button { m.setWorkspace("") } label: {
                    Image(systemName: "xmark.circle").font(.system(size: 12)).foregroundColor(.secondary)
                }.buttonStyle(.plain).help(m.globalWorkspacePath.isEmpty ? "清空频道工作区" : "恢复继承默认工作区").disabled(!m.connected || m.busy)
            }
            Button { pickDirectory() } label: {
                Image(systemName: "folder.badge.plus").font(.system(size: 13)).foregroundColor(ink)
            }.buttonStyle(.plain).help("为当前频道单独设置工作区").disabled(!m.connected || m.busy)
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 8)
        .background(Color.primary.opacity(0.035), in: RoundedRectangle(cornerRadius: 9))
    }

    private var displayLabel: String {
        if !m.workspacePath.isEmpty {
            return (m.workspacePath as NSString).lastPathComponent
        }
        if !m.globalWorkspacePath.isEmpty {
            return "默认 · \((m.globalWorkspacePath as NSString).lastPathComponent)"
        }
        return "未设置（默认主目录）"
    }

    private var displayHelp: String {
        if !m.workspacePath.isEmpty {
            return "当前频道工作区：\(m.workspacePath)"
        }
        if !m.globalWorkspacePath.isEmpty {
            return "继承默认工作区：\(m.globalWorkspacePath)"
        }
        return "默认使用用户主目录，可在左下角设置默认工作区或点右侧为当前频道单独选择"
    }

    private func pickDirectory() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        panel.prompt = "选择工作区"
        let current = m.workspacePath.isEmpty ? m.globalWorkspacePath : m.workspacePath
        if !current.isEmpty {
            panel.directoryURL = URL(fileURLWithPath: current)
        }
        if panel.runModal() == .OK, let url = panel.url {
            m.setWorkspace(url.path)
        }
    }
}

struct PresetsEditor: View {
    @EnvironmentObject var m: Meeting
    @Environment(\.dismiss) private var dismiss
    @State private var selectedId = ""
    @State private var tool = "agy"
    @State private var name = ""
    @State private var model = ""
    @State private var effort = ""
    @State private var displayName = ""
    @State private var defaultCwd = ""
    @State private var sortOrder = 100
    @State private var overrideModels: [String: [CliModelOption]] = [:]
    @State private var refreshedAt: Date?
    @State private var loadingModels = false
    @State private var lastAutoName = ""
    @State private var lastAutoDisplayName = ""

    private static let builtInPresetNames: Set<String> = [
        "Neon High", "Carbon High", "Hydrogen", "Codex", "Kiro", "TRAE"
    ]

    private var models: [CliModelOption] { overrideModels[tool] ?? m.cachedModelsByTool[tool] ?? [] }
    private var currentToolInfo: LauncherTool? { m.toolInfo(tool) }
    private var currentToolAvailable: Bool { m.isToolAvailable(tool) }
    private var effectiveUpdatedAt: Date? {
        if let refreshedAt, let base = m.modelsUpdatedAt {
            return max(refreshedAt, base)
        }
        return refreshedAt ?? m.modelsUpdatedAt
    }

    private var cacheTimeLabel: String {
        guard let updated = effectiveUpdatedAt else { return "尚未缓存" }
        let formatter = DateFormatter()
        formatter.dateFormat = Calendar.current.isDateInToday(updated) ? "HH:mm" : "MM-dd HH:mm"
        return "缓存于 \(formatter.string(from: updated))"
    }

    private var refreshHelp: String {
        if let updated = effectiveUpdatedAt {
            let formatted = updated.formatted(date: .omitted, time: .shortened)
            return "立即全量刷新全部已安装 CLI 模型（启动及每 5 小时后台静默刷新 · 上次刷新 \(formatted)）"
        }
        return "立即全量刷新全部已安装 CLI 模型（启动及每 5 小时后台静默刷新）"
    }

    private static let agyEffortSuffixes = ["low", "medium", "high", "xhigh", "max"]

    private static func splitAgyModelEffort(_ rawModel: String) -> (base: String, effort: String) {
        let trimmed = rawModel.trimmingCharacters(in: .whitespacesAndNewlines)
        let lower = trimmed.lowercased()
        for suffix in agyEffortSuffixes {
            let token = "-\(suffix)"
            if lower.hasSuffix(token), trimmed.count > token.count {
                let endIdx = trimmed.index(trimmed.endIndex, offsetBy: -token.count)
                return (String(trimmed[..<endIdx]), suffix)
            }
        }
        return (trimmed, "")
    }

    private var availableEfforts: [String] {
        let trimmedModel = model.trimmingCharacters(in: .whitespacesAndNewlines)
        if tool == "trae" && trimmedModel.caseInsensitiveCompare("auto") == .orderedSame {
            return []
        }
        if let matched = models.first(where: { $0.id == trimmedModel }) {
            return matched.efforts ?? []
        }
        switch tool {
        case "agy":
            return trimmedModel.lowercased().contains("orchestrator") ? [] : ["low", "medium", "high", "xhigh"]
        case "kiro": return ["low", "medium", "high", "xhigh", "max"]
        case "codex": return ["low", "medium", "high", "xhigh"]
        case "trae": return ["low", "medium", "high", "xhigh"]
        default: return []
        }
    }

    private func effortLabel(_ value: String) -> String {
        switch value.lowercased() {
        case "": return "默认"
        case "minimal": return "Minimal"
        case "low": return "Low"
        case "medium": return "Medium"
        case "high": return "High"
        case "xhigh": return "XHigh"
        case "max": return "Max"
        case "ultra": return "Ultra"
        case "persistent": return "Persistent"
        default: return value
        }
    }

    private var autoDisplayPreview: String {
        let trimmedName = name.trimmingCharacters(in: .whitespacesAndNewlines)
        let toolLabel = m.toolDisplayName(tool)
        if trimmedName.isEmpty || trimmedName.caseInsensitiveCompare(toolLabel) == .orderedSame {
            return toolLabel
        }
        return "\(toolLabel) (\(trimmedName))"
    }

    private var modelPlaceholder: String {
        switch tool {
        case "codex": return "模型 ID（default 或如 gpt-5.4）"
        case "kiro": return "模型 ID（default 遵循 Kiro 配置）"
        case "trae": return "模型 ID（default 遵循 TRAE 配置）"
        default: return "模型 ID（如 gemini-4-neon）"
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            VStack(alignment: .leading, spacing: 6) {
                HStack(alignment: .center) {
                    Text("CLI 模型预设").font(.system(size: 19, weight: .semibold))
                    Spacer()
                    HStack(spacing: 8) {
                        Text(cacheTimeLabel)
                            .font(.caption)
                            .foregroundColor(.secondary)
                            .monospacedDigit()
                        Button {
                            refreshAllModels()
                        } label: {
                            HStack(spacing: 5) {
                                Image(systemName: "arrow.clockwise").font(.system(size: 11))
                                Text(loadingModels ? "刷新中…" : "全量刷新").font(.caption)
                            }
                        }
                        .disabled(loadingModels || !m.anyToolAvailable)
                        .help(refreshHelp)
                    }
                }
                HStack(spacing: 12) {
                    ForEach(Meeting.toolOrder, id: \.self) { key in
                        let info = m.toolInfo(key)
                        let available = info?.available == true
                        let label = m.toolDisplayName(key)
                        HStack(spacing: 5) {
                            Circle().fill(available ? mint : .orange).frame(width: 7, height: 7)
                            Text(available ? "\(label) 可用" : "\(label) 未装")
                                .font(.caption)
                                .foregroundColor(.secondary)
                        }
                        .help(available ? (info?.path ?? label) : (info?.hint ?? "未检测到 \(key)"))
                    }
                }
            }
            VStack(alignment: .leading, spacing: 6) {
                ForEach(presetRows.indices, id: \.self) { index in
                    HStack(spacing: 6) {
                        ForEach(presetRows[index], id: \.id) { item in
                            switch item {
                            case .preset(let preset):
                                Button(preset.name) { load(preset) }
                                    .tint(selectedId == preset.preset_id ? ink : Color.secondary)
                            case .add:
                                Button("＋ 新增") { resetForNew() }
                            }
                        }
                    }
                }
            }
            Divider()
            VStack(alignment: .leading, spacing: 10) {
                HStack(spacing: 8) {
                    Picker("CLI 工具", selection: $tool) {
                        ForEach(Meeting.toolOrder, id: \.self) { key in
                            Text(m.toolDisplayName(key)).tag(key)
                        }
                    }
                    .pickerStyle(.segmented)
                    .onChange(of: tool) { newTool in
                        handleToolChanged(newTool)
                    }
                    if currentToolAvailable && Meeting.quotaTools.contains(tool) {
                        QuotaBadge(tool: tool, model: model)
                    }
                }
                if !currentToolAvailable, let hint = currentToolInfo?.hint, !hint.isEmpty {
                    Text(hint)
                        .font(.caption)
                        .foregroundColor(.orange)
                        .textSelection(.enabled)
                        .fixedSize(horizontal: false, vertical: true)
                }
                TextField("预设名称（如 Neon High / Codex）", text: $name)
                    .textFieldStyle(.roundedBorder)
                    .onChange(of: name) { _ in
                        if !displayName.isEmpty && (displayName == lastAutoDisplayName || isAutoDisplayName(displayName)) {
                            displayName = ""
                            lastAutoDisplayName = ""
                        }
                    }
                TextField(modelPlaceholder, text: $model).textFieldStyle(.roundedBorder)
                if !models.isEmpty {
                    ScrollView(.vertical) {
                        LazyVGrid(
                            columns: [GridItem(.flexible(), spacing: 6), GridItem(.flexible(), spacing: 6)],
                            spacing: 6
                        ) {
                            ForEach(models) { item in
                                let active = model == item.id
                                Button {
                                    applyModelOption(item)
                                } label: {
                                    Text(item.label)
                                        .font(.caption)
                                        .lineLimit(1)
                                        .truncationMode(.tail)
                                        .frame(maxWidth: .infinity, alignment: .leading)
                                        .padding(.horizontal, 8)
                                        .padding(.vertical, 5)
                                        .foregroundColor(active ? ink : .primary)
                                        .background(
                                            (active ? ink : Color.primary).opacity(active ? 0.14 : 0.055),
                                            in: RoundedRectangle(cornerRadius: 6)
                                        )
                                }
                                .buttonStyle(.plain)
                                .help(item.id)
                            }
                        }
                        .padding(6)
                    }
                    .frame(maxHeight: 160)
                    .background(Color.primary.opacity(0.025), in: RoundedRectangle(cornerRadius: 8))
                }
                if !availableEfforts.isEmpty {
                    HStack(spacing: 6) {
                        Text("思考强度").font(.caption).foregroundColor(.secondary).fixedSize()
                        ScrollView(.horizontal, showsIndicators: false) {
                            HStack(spacing: 5) {
                                ForEach([""] + availableEfforts, id: \.self) { level in
                                    let active = effort == level
                                    Button {
                                        effort = level
                                    } label: {
                                        Text(effortLabel(level))
                                            .font(.caption)
                                            .padding(.horizontal, 9)
                                            .padding(.vertical, 4)
                                            .foregroundColor(active ? ink : .primary)
                                            .background(
                                                (active ? ink : Color.primary).opacity(active ? 0.14 : 0.055),
                                                in: RoundedRectangle(cornerRadius: 6)
                                            )
                                    }
                                    .buttonStyle(.plain)
                                }
                            }
                        }
                    }
                }
                TextField("入席显示名（可选，留空默认：\(autoDisplayPreview)）", text: $displayName).textFieldStyle(.roundedBorder)
                HStack(spacing: 8) {
                    TextField("默认工作区目录（可选）", text: $defaultCwd).textFieldStyle(.roundedBorder)
                    Button("选择") { pickDefaultCwd() }
                }
            }
            HStack {
                if !selectedId.isEmpty {
                    Button("删除预设", role: .destructive) {
                        m.perform("delete-preset", ["preset_id": selectedId]) { _ in
                            resetForNew()
                            m.toast("已删除预设")
                        }
                    }
                }
                Spacer()
                Button("关闭") { dismiss() }.keyboardShortcut(.cancelAction)
                Button("保存预设") { save() }
                    .keyboardShortcut(.defaultAction)
                    .disabled(name.trimmingCharacters(in: .whitespaces).isEmpty || model.trimmingCharacters(in: .whitespaces).isEmpty)
            }
        }
        .onAppear {
            m.refreshQuotas()
            if let first = m.cliPresets.first { load(first) }
        }
    }

    private enum PresetChip: Identifiable {
        case preset(CliPreset)
        case add
        var id: String {
            switch self {
            case .preset(let p): return p.preset_id
            case .add: return "__add__"
            }
        }
        var label: String {
            switch self {
            case .preset(let p): return p.name
            case .add: return "＋ 新增"
            }
        }
    }

    private var presetRows: [[PresetChip]] {
        let items: [PresetChip] = m.cliPresets.map(PresetChip.preset) + [.add]
        var output = [[PresetChip]]()
        var width: CGFloat = 0
        for item in items {
            let size = (item.label as NSString).size(withAttributes: [.font: NSFont.systemFont(ofSize: 13)]).width + 32
            if output.isEmpty || width + size > 500 {
                output.append([])
                width = 0
            }
            output[output.count - 1].append(item)
            width += size
        }
        return output
    }

    private func load(_ preset: CliPreset) {
        selectedId = preset.preset_id
        tool = preset.tool
        name = preset.name
        if preset.tool == "agy" && preset.effort.isEmpty {
            let split = Self.splitAgyModelEffort(preset.model)
            model = split.base
            effort = split.effort
        } else {
            model = preset.model
            effort = preset.effort
        }
        displayName = preset.display_name
        defaultCwd = preset.default_cwd
        sortOrder = preset.sort_order
        lastAutoName = Self.builtInPresetNames.contains(preset.name) ? preset.name : ""
        lastAutoDisplayName = isAutoDisplayName(preset.display_name) ? preset.display_name : ""
        m.error = nil
    }

    private func resetForNew() {
        selectedId = ""
        name = ""
        model = tool == "agy" ? "" : "default"
        effort = ""
        displayName = ""
        defaultCwd = ""
        sortOrder = 100
        lastAutoName = ""
        lastAutoDisplayName = ""
        m.error = nil
    }

    private func handleToolChanged(_ newTool: String) {
        if selectedId.isEmpty && model.trimmingCharacters(in: .whitespaces).isEmpty && newTool != "agy" {
            model = "default"
        }
    }

    private func shortModelName(from item: CliModelOption) -> String {
        var result = item.label.trimmingCharacters(in: .whitespacesAndNewlines)
        if result.hasPrefix("Gemini ") {
            result.removeFirst("Gemini ".count)
        }
        result = result.replacingOccurrences(of: "(", with: "").replacingOccurrences(of: ")", with: "")
        let parts = result.split(whereSeparator: \.isWhitespace).map(String.init)
        return parts.joined(separator: " ")
    }

    private func isAutoDisplayName(_ value: String) -> Bool {
        let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.isEmpty { return true }
        for label in Meeting.toolLabels.values {
            if trimmed == label || (trimmed.hasPrefix("\(label) (") && trimmed.hasSuffix(")")) {
                return true
            }
        }
        return false
    }

    private func applyModelOption(_ item: CliModelOption) {
        let suggestedName = shortModelName(from: item)
        let trimmedName = name.trimmingCharacters(in: .whitespacesAndNewlines)
        let matchesKnownModel = models.contains {
            trimmedName == $0.label || trimmedName == shortModelName(from: $0)
        }
        let matchesCurrentModelSlug = !model.isEmpty && trimmedName.caseInsensitiveCompare(model) == .orderedSame
        let shouldRename = trimmedName.isEmpty
            || trimmedName == lastAutoName
            || Self.builtInPresetNames.contains(trimmedName)
            || matchesKnownModel
            || matchesCurrentModelSlug

        model = item.id
        if let supported = item.efforts, !supported.isEmpty {
            if !effort.isEmpty && !supported.contains(effort) {
                effort = ""
            }
        } else if !effort.isEmpty {
            effort = ""
        }
        if shouldRename {
            name = suggestedName
            lastAutoName = suggestedName
        }

        // 不再向入席显示名填入原始长标签；若此前是自动填充值则清空，默认跟随预设名称。
        let trimmedDisplay = displayName.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmedDisplay.isEmpty && (trimmedDisplay == lastAutoDisplayName || isAutoDisplayName(trimmedDisplay)) {
            displayName = ""
            lastAutoDisplayName = ""
        }
    }

    private func save() {
        let params: [String: Any] = [
            "preset_id": selectedId,
            "name": name.trimmingCharacters(in: .whitespacesAndNewlines),
            "tool": tool,
            "model": model.trimmingCharacters(in: .whitespacesAndNewlines),
            "effort": effort.trimmingCharacters(in: .whitespacesAndNewlines),
            "display_name": displayName.trimmingCharacters(in: .whitespacesAndNewlines),
            "default_cwd": defaultCwd.trimmingCharacters(in: .whitespacesAndNewlines),
            "sort_order": sortOrder,
        ]
        m.perform("save-preset", params) { receipt in
            if let saved = receipt.preset {
                load(saved)
            }
            m.toast("已保存预设")
        }
    }

    private func pickDefaultCwd() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        if panel.runModal() == .OK, let url = panel.url {
            defaultCwd = url.path
        }
    }

    private func refreshAllModels() {
        m.refreshQuotas(force: true)
        loadingModels = true
        Task {
            do {
                let fetched = try await m.refreshAllModels()
                overrideModels = fetched
                refreshedAt = Date()
                if fetched.values.allSatisfy({ $0.isEmpty }) {
                    m.toast("未获取到模型列表，请确认各 CLI 登录状态")
                } else {
                    m.toast("已全量刷新模型列表")
                }
            } catch {
                m.error = error.localizedDescription
            }
            loadingModels = false
        }
    }
}

struct MemberLogsView: View {
    @EnvironmentObject var m: Meeting
    @Environment(\.dismiss) private var dismiss
    let memberId: String
    let title: String
    @State private var logs: MemberLogsResponse?
    @State private var loading = false
    @State private var loadError: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                VStack(alignment: .leading, spacing: 2) {
                    Text("\(title) · 托管日志").font(.system(size: 18, weight: .semibold))
                    if let cwd = logs?.cwd, !cwd.isEmpty {
                        Text(cwd).font(.caption).foregroundColor(.secondary).lineLimit(1).truncationMode(.middle)
                    }
                }
                Spacer()
                if let resume = logs?.resume_command, !resume.isEmpty {
                    Button("复制 resume") { m.copy(resume, "已复制终端接管命令") }
                }
                Button { load() } label: { Image(systemName: "arrow.clockwise") }
                    .buttonStyle(.plain).disabled(loading).help("刷新日志")
            }
            if let loadError {
                Text(loadError).foregroundColor(.red).font(.caption)
            }
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 8) {
                    if let entries = logs?.entries, !entries.isEmpty {
                        ForEach(entries) { entry in
                            VStack(alignment: .leading, spacing: 3) {
                                HStack(spacing: 6) {
                                    Text(entry.shortTime).font(.system(size: 10, design: .monospaced)).foregroundColor(.secondary)
                                    Text(entry.tool ?? entry.kind).font(.system(size: 11, weight: .semibold)).foregroundColor(ink)
                                    if let state = entry.state, !state.isEmpty {
                                        Text(state).font(.system(size: 10)).foregroundColor(.secondary)
                                    }
                                }
                                Text(entry.detail).font(.system(size: 12, design: .monospaced)).textSelection(.enabled)
                                if let output = entry.output, !output.isEmpty {
                                    Text(output).font(.system(size: 11, design: .monospaced))
                                        .foregroundColor(.secondary).textSelection(.enabled).lineLimit(8)
                                }
                            }
                            .padding(8)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .background(Color.primary.opacity(0.035), in: RoundedRectangle(cornerRadius: 7))
                        }
                    } else if loading {
                        ProgressView().frame(maxWidth: .infinity).padding()
                    } else {
                        Text("暂无执行日志").foregroundColor(.secondary).frame(maxWidth: .infinity).padding()
                    }
                }
            }.frame(height: 360)
            HStack {
                if logs?.running == true {
                    Label("本轮执行中", systemImage: "circle.fill").font(.caption).foregroundColor(ink)
                }
                Spacer()
                Button("关闭") { dismiss() }.keyboardShortcut(.cancelAction)
            }
        }
        .onAppear { load() }
    }

    private func load() {
        loading = true
        loadError = nil
        Task {
            do { logs = try await m.fetchLogs(memberId: memberId) }
            catch { loadError = error.localizedDescription }
            loading = false
        }
    }
}
