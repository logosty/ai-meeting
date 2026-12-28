import SwiftUI

struct QuotaGroup: Decodable {
    struct Window: Decodable {
        let label: String
        let remaining: Int
        let reset: Double?

        var color: Color { remaining < 20 ? .red : remaining < 50 ? .orange : .green }

        func countdown(at now: Date) -> String? {
            guard let reset, reset > 0 else { return nil }
            let minutes = Int(ceil((reset - now.timeIntervalSince1970) / 60))
            guard minutes > 0 else { return "已到重置时间" }
            let days = label == "周" ? minutes / 1440 : 0
            let hours = minutes / 60 - days * 24
            var parts: [String] = []
            if days > 0 { parts.append("\(days)d") }
            if hours > 0 { parts.append("\(hours)h") }
            if minutes % 60 > 0 { parts.append("\(minutes % 60)m") }
            return parts.joined(separator: " ") + " 后重置"
        }
    }
    let name: String
    let windows: [Window]
    let balance: String?
    let remainingPercent: Double?
    let resetDate: String?

    func summary(at now: Date? = nil) -> String {
        var parts = windows.map { window in
            let time = now.flatMap { window.countdown(at: $0) }
            return "\(window.label) \(window.remaining)%" + (time.map { "（\($0)）" } ?? "")
        }
        if let balance { parts.append("\(balance) 积分") }
        if let remainingPercent { parts.append(String(format: "%.1f%%", remainingPercent)) }
        return parts.joined(separator: " · ")
    }

    var color: Color {
        guard let lowest = remainingPercent ?? windows.map({ Double($0.remaining) }).min() else {
            return balance.flatMap { Double($0) } == 0 ? .red : .primary
        }
        return lowest < 20 ? .red : lowest < 50 ? .orange : .green
    }

    var details: String {
        var lines = [name, summary()].filter { !$0.isEmpty }
        if let resetDate { lines.append("套餐重置于 \(resetDate)") }
        for window in windows {
            if let reset = window.reset {
                let date = Date(timeIntervalSince1970: reset)
                lines.append("\(window.label) 重置于 \(date.formatted(date: .abbreviated, time: .shortened))")
            }
        }
        return lines.joined(separator: "\n")
    }
}

struct QuotaSnapshot {
    var groups: [QuotaGroup] = []
    var updated: Date?
    var failed = false
    static func lifetime(_ tool: String) -> TimeInterval { tool == "kiro" ? 1800 : 300 }

    func stale(_ tool: String) -> Bool {
        failed || (updated?.timeIntervalSinceNow ?? 0) < -Self.lifetime(tool)
    }

    func group(tool: String, model: String) -> QuotaGroup? {
        guard tool == "agy" else { return groups.first }
        let id = model.trimmingCharacters(in: .whitespaces).lowercased()
        guard let family = ["gemini", "claude", "gpt"].first(where: { id.hasPrefix($0) }) else { return nil }
        return groups.first { $0.name.lowercased().contains(family) }
    }

    var help: String {
        var lines = groups.map(\.details)
        if let updated {
            lines.append("剩余额度 · 更新于 \(updated.formatted(date: .abbreviated, time: .shortened))")
        }
        if failed { lines.append("刷新失败，请检查 CLI 登录状态或网络") }
        return lines.joined(separator: "\n\n")
    }
}

extension Meeting {
    static let quotaTools = ["agy", "codex", "kiro", "trae"]

    func refreshQuotas(only: String? = nil, force: Bool = false) {
        guard connected else { return }
        let tools = Self.quotaTools.filter { key in
            guard (only == nil || key == only), isToolAvailable(key), !quotaLoading.contains(key) else { return false }
            let interval = quotaCache[key]?.failed == true && key != "kiro" ? 30 : QuotaSnapshot.lifetime(key)
            return force || (quotaAttempts[key]?.timeIntervalSinceNow ?? -.infinity) <= -interval
        }
        // Kiro 需要等待交互终端就绪，单独回传，避免拖慢其他工具。
        if tools.contains("kiro") { queryQuotas(["kiro"], via: kiroQuotaClient) }
        queryQuotas(tools.filter { $0 != "kiro" }, via: quotaClient)
    }

    private func queryQuotas(_ tools: [String], via client: Client) {
        guard !tools.isEmpty else { return }
        quotaLoading.formUnion(tools)
        for key in tools { quotaAttempts[key] = Date() }
        let config = cliProxyConfig
        let proxy: [String: Any] = ["mode": config.mode, "url": config.url, "no_proxy": config.no_proxy, "tools": config.tools]
        Task {
            defer { quotaLoading.subtract(tools) }
            var results: [String: [QuotaGroup]] = [:]
            do {
                let args: [String: Any] = ["tools": tools, "proxy": proxy]
                let data = try JSONSerialization.data(withJSONObject: ["cli-quotas", args])
                results = try await client.call(data, as: [String: [QuotaGroup]].self)
            } catch {
                NSLog("CLI 额度查询失败 %@", error.localizedDescription)
            }
            for key in tools {
                if let groups = results[key], !groups.isEmpty {
                    quotaCache[key] = QuotaSnapshot(groups: groups, updated: Date())
                } else {
                    quotaCache[key, default: QuotaSnapshot()].failed = true
                }
            }
        }
    }

    func quotaMenuTitle(_ preset: CliPreset) -> String {
        guard isToolAvailable(preset.tool), let snapshot = quotaCache[preset.tool],
              let group = snapshot.group(tool: preset.tool, model: preset.model) else { return preset.name }
        return "\(preset.name)    \(group.summary(at: Date()))" + (snapshot.stale(preset.tool) ? "（已过期）" : "")
    }
}

struct QuotaBadge: View {
    @EnvironmentObject var m: Meeting
    let tool: String
    let model: String

    var body: some View {
        let snapshot = m.quotaCache[tool] ?? QuotaSnapshot()
        let group = snapshot.group(tool: tool, model: model)
        let loading = m.quotaLoading.contains(tool)
        let stale = snapshot.stale(tool)
        let now = Date()
        HStack(spacing: 12) {
            Text("剩余额度").foregroundColor(.secondary)
            if let group {
                if stale { Text("已过期").foregroundColor(.secondary) }
                if group.windows.isEmpty {
                    Text(group.summary()).foregroundColor(stale ? .secondary : group.color)
                } else {
                    ForEach(group.windows.indices, id: \.self) { index in
                        let window = group.windows[index]
                        if index > 0 { Divider().frame(height: 13) }
                        HStack(spacing: 6) {
                            Text("\(window.label) \(window.remaining)%")
                                .fontWeight(.semibold)
                                .foregroundColor(stale ? .secondary : window.color)
                            if let time = window.countdown(at: now) {
                                Text(time).foregroundColor(.secondary)
                            }
                        }
                    }
                    if let balance = group.balance { Text("\(balance) 积分") }
                }
            } else {
                Text(loading ? "查询中…" : snapshot.groups.isEmpty ? "额度未知" : "查看各组额度")
                    .foregroundColor(.secondary)
            }
            Spacer(minLength: 0)
            Button { m.refreshQuotas(only: tool, force: true) } label: {
                Image(systemName: "arrow.clockwise")
            }
            .buttonStyle(.plain)
            .disabled(loading)
            .help("刷新当前账号额度")
        }
        .font(.system(size: 12).monospacedDigit())
        .onChange(of: m.quotaMinute) { _ in m.refreshQuotas(only: tool) }
        .help(snapshot.help)
    }
}
