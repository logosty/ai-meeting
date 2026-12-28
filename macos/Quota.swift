import SwiftUI

struct QuotaGroup: Decodable {
    struct Window: Decodable {
        let label: String
        let remaining: Int
        let reset: Double?
    }
    let name: String
    let windows: [Window]
    let balance: String?

    var summary: String {
        var parts = windows.map { "\($0.label) \($0.remaining)%" }
        if let balance { parts.append("\(balance) 积分") }
        return parts.joined(separator: " · ")
    }

    var color: Color {
        guard let lowest = windows.map(\.remaining).min() else {
            return balance.flatMap { Double($0) } == 0 ? .red : .primary
        }
        return lowest < 20 ? .red : lowest < 50 ? .orange : .green
    }

    var details: String {
        var lines = [name, summary].filter { !$0.isEmpty }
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
    var stale: Bool { failed || (updated?.timeIntervalSinceNow ?? 0) < -300 }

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
    static let quotaTools = ["agy", "codex", "trae"]

    func refreshQuotas(only: String? = nil, force: Bool = false) {
        guard connected else { return }
        let tools = Self.quotaTools.filter { key in
            guard (only == nil || key == only), isToolAvailable(key), !quotaLoading.contains(key) else { return false }
            let interval: TimeInterval = quotaCache[key]?.failed == true ? 30 : 300
            return force || (quotaAttempts[key]?.timeIntervalSinceNow ?? -.infinity) <= -interval
        }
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
                results = try await quotaClient.call(data, as: [String: [QuotaGroup]].self)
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
        return "\(preset.name)    \(group.summary)" + (snapshot.stale ? "（已过期）" : "")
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
        HStack(spacing: 5) {
            if let group {
                Text((snapshot.stale ? "旧 " : "") + group.summary)
                    .foregroundColor(snapshot.stale ? .secondary : group.color)
            } else {
                Text(loading ? "查询中…" : snapshot.groups.isEmpty ? "额度未知" : "查看各组额度")
                    .foregroundColor(.secondary)
            }
            Button { m.refreshQuotas(only: tool, force: true) } label: {
                Image(systemName: "arrow.clockwise")
            }
            .buttonStyle(.plain)
            .disabled(loading)
            .help("刷新当前账号额度")
        }
        .font(.caption.monospacedDigit())
        .fixedSize()
        .help(snapshot.help)
    }
}
