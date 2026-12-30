import AppKit
import SwiftUI

struct Room: Decodable, Equatable, Identifiable {
    let channel_id, name: String
    let active_threads, active_members: Int
    let created_at: String
    let latest_seq: Int?
    var id: String { channel_id }
}

struct UsageInfo: Decodable, Equatable {
    let input_tokens: Int?
    let cached_input_tokens: Int?
    let output_tokens: Int?
    let thought_tokens: Int?
    let credits: Double?
    let context_pct: Double?
    let turns: Int?
    let skip_turns: Int?

    static func formatTokens(_ value: Int) -> String {
        if value >= 1_000_000 {
            let m = Double(value) / 1_000_000.0
            let s = String(format: "%.1f", m)
            return (s.hasSuffix(".0") ? String(s.dropLast(2)) : s) + "M"
        }
        if value >= 1_000 {
            let k = Double(value) / 1_000.0
            let s = String(format: "%.1f", k)
            return (s.hasSuffix(".0") ? String(s.dropLast(2)) : s) + "k"
        }
        return "\(value)"
    }

    var compactText: String {
        if let cr = credits, cr > 0 {
            var text = cr < 0.01 ? String(format: "%.3f 积分", cr) : String(format: "%.2f 积分", cr)
            if let pct = context_pct, pct > 0 {
                text += String(format: " · %.1f%%", pct)
            }
            return text
        }
        let inT = input_tokens ?? 0
        let outT = output_tokens ?? 0
        guard inT > 0 || outT > 0 else { return "" }
        var inPart = "↑\(Self.formatTokens(inT))"
        if let cached = cached_input_tokens, inT > 0 {
            let pct = min(100, Int((Double(cached) * 100.0 / Double(inT)).rounded()))
            if pct > 0 {
                inPart += "(\(pct)%缓存)"
            }
        }
        return "\(inPart) · ↓\(Self.formatTokens(outT))"
    }

    var hasData: Bool { !compactText.isEmpty }

    var detailTooltip: String {
        var parts: [String] = []
        if let cr = credits, cr > 0 {
            parts.append(cr < 0.01 ? String(format: "积分 %.4f", cr) : String(format: "积分 %.3f", cr))
            if let pct = context_pct, pct > 0 {
                parts.append(String(format: "上下文 %.2f%%", pct))
            }
        } else {
            if let inT = input_tokens, inT > 0 {
                var s = "输入 \(inT)"
                if let cached = cached_input_tokens {
                    let pct = min(100, Int((Double(cached) * 100.0 / Double(inT)).rounded()))
                    s += "（缓存命中 \(cached)，\(pct)%）"
                }
                parts.append(s)
            }
            if let outT = output_tokens, outT > 0 {
                parts.append("输出 \(outT)")
            }
            if let thought = thought_tokens, thought > 0 {
                parts.append("思考 \(thought)")
            }
        }
        if let t = turns, t > 0 {
            var s = "共 \(t) 轮"
            if let sk = skip_turns, sk > 0 {
                s += "（跳过 \(sk)）"
            }
            parts.append(s)
        }
        return parts.joined(separator: " · ")
    }
}

struct ManagedInfo: Decodable, Equatable {
    let preset_id, preset_name, tool, model, cwd, phase, last_error, cli_session_id, resume_command: String
    let turn_id, stop_state, last_progress_at: String?
    let elapsed_seconds, idle_seconds: Int?
    let stalled: Bool?
    var stopping: Bool { stop_state == "STOPPING" }
    var lastProgress: Date? { last_progress_at.flatMap(SharedISO8601.parse) }
    var elapsed: String {
        let seconds = elapsed_seconds ?? 0
        return String(format: "%02d:%02d:%02d", seconds / 3600, seconds / 60 % 60, seconds % 60)
    }
    let effort: String?
    let running: Bool
    let usage, turn_usage: UsageInfo?
}

struct CliPreset: Decodable, Equatable, Identifiable {
    let preset_id, name, tool, model, effort, display_name, default_cwd: String
    let sort_order: Int
    var id: String { preset_id }
}

struct CliProxyConfig: Decodable, Equatable {
    let mode, url, no_proxy: String
    let tools: [String]
}

struct LauncherTool: Decodable, Equatable {
    let tool, path: String
    let available: Bool
    let label, binary, hint: String?
}

struct CliModelOption: Decodable, Equatable, Identifiable {
    let id, label: String
    let efforts: [String]?
    let default_effort: String?
}

struct CliModelsResponse: Decodable {
    let tool: String
    let models: [CliModelOption]?
    let models_by_tool: [String: [CliModelOption]]?
    let updated_at: Double?
}

private enum SharedISO8601 {
    static let fractional: ISO8601DateFormatter = {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return formatter
    }()
    static let standard = ISO8601DateFormatter()

    static func parse(_ raw: String) -> Date? {
        fractional.date(from: raw) ?? standard.date(from: raw)
    }
}

struct MemberLogEntry: Decodable, Equatable, Identifiable {
    let ts, kind, detail: String
    let tool, state, output, status, action, content: String?
    var id: String { "\(ts)|\(kind)|\(state ?? "")|\(detail)" }
    var shortTime: String {
        guard let date = SharedISO8601.parse(ts) else { return "" }
        return date.formatted(date: .omitted, time: .standard)
    }
}

struct MemberLogsResponse: Decodable {
    let member_id, cwd, cli_session_id, resume_command: String
    let running: Bool
    let entries: [MemberLogEntry]
}

struct Member: Decodable, Equatable, Identifiable {
    let member_id: String?
    let seat, display_name, status: String
    let is_host: Bool
    let listening, reachable: Bool?
    let tags, defaults: [String]
    let managed: ManagedInfo?
    var id: String { seat }
    var isListening: Bool { listening == true || managed != nil }
    var isRunningTurn: Bool { managed?.running == true }
    var active: Bool { reachable ?? (status != "STALE") }
    var statusLabel: String {
        if !active { return "心跳超时 · 暂时无法接收提醒" }
        if let managed {
            if managed.stopping { return "正在停止…" }
            if managed.stop_state == "FAILED" { return "停止失败，请查看日志" }
            if managed.stop_state == "STOPPED" && !managed.running { return "本轮已结束 · 托管待命" }
            if !managed.phase.isEmpty { return managed.phase }
            if managed.running { return "执行中 · 托管" }
        }
        if isListening {
            return status == "WORKING" ? "执行中 · 已连接" : (managed != nil ? "托管待命" : "在线待命")
        }
        if status == "WORKING" { return "执行中 · 未等待" }
        if status == "ONLINE" { return "未等待 · 刚活跃" }
        return "已断开 · 心跳超时"
    }
    var statusColor: Color {
        if !active { return .gray }
        if managed?.stalled == true || managed?.stopping == true { return .orange }
        if let managed, !managed.running, !managed.phase.isEmpty { return .orange }
        if status == "WORKING" || isRunningTurn { return ink }
        if isListening { return mint }
        if status == "ONLINE" { return .orange }
        return .gray
    }
}

struct RemovedSeat: Decodable, Equatable, Identifiable {
    let seat, display_name, status: String
    let has_invite: Bool
    var id: String { seat }
}

struct SeatTask: Decodable, Equatable, Identifiable {
    let task_id, seat, execution_state: String
    let queue_position: Int?
    var id: String { task_id }
    var canResume: Bool { execution_state == "PAUSED" || execution_state == "FAILED" }
    var title: String {
        switch execution_state {
        case "QUEUED": return "排队中"
        case "RUNNING": return "执行中"
        case "WAITING": return "等待子任务"
        case "INTERRUPTING": return "中断中"
        case "PAUSED": return "已暂停"
        case "DONE": return "已完成"
        case "CANCELLED": return "已取消"
        case "FAILED": return "执行失败"
        default: return execution_state
        }
    }
}

struct Job: Decodable, Equatable, Identifiable {
    let tasks: [SeatTask]?
    let parent_task_id: String?
    let thread_id, topic, kind, phase: String
    var id: String { thread_id }
    var stage: String {
        ["INDEPENDENT":"独立提交", "DISCUSSION":"讨论中", "QA":"待回复",
         "SYNTHESIZING":"汇总中", "WAITING":"等待中"][phase] ?? phase
    }
}

struct Message: Decodable, Equatable, Identifiable {
    let seq: Int
    let type, from, content, created_at: String
    let seat, thread_id: String?
    let target_seats: [String]?
    let usage: UsageInfo?
    var id: Int { seq }
    var mine: Bool { from == "我" && (seat ?? "").isEmpty }
    var time: String {
        guard let date = SharedISO8601.parse(created_at) else { return "" }
        return date.formatted(date: Calendar.current.isDateInToday(date) ? .omitted : .abbreviated, time: .shortened)
    }
}

struct Snapshot: Decodable, Equatable {
    struct Status: Decodable, Equatable {
        let channel_id, host_seat: String
        let seat_limit: Int
        let seat_tags, ide_defaults: [String:[String]]
        let online_members: [Member]
        let removed_seats: [RemovedSeat]?
        let active_threads: [Job]
        let free_discussion: Bool
        let allow_host_spawn: Bool?
        let workspace_path: String?
        let global_workspace: String?
        let cli_presets: [CliPreset]?
        let launcher_tools: [String:LauncherTool]?
        let cli_models_cache: [String:[CliModelOption]]?
        let cli_models_updated_at: Double?
        let cli_proxy_config: CliProxyConfig?
        let detected_system_proxy: String?
    }
    struct History: Decodable, Equatable {
        let messages: [Message]
        let free_discussion_limit, free_discussion_used, cleared_before_seq: Int
    }
    let rooms: [Room]
    let state: Status
    let history: History
}

struct Receipt: Decodable {
    let channel: Room?
    let warning: String?
    let notified: [String]?
    let released: Int?
    let deleted: Int?
    let join_prompt: String?
    let seat: String?
    let display_name: String?
    let stopped, requested: Bool?
    let stop_state: String?
    let started: Bool?
    let workspace_path: String?
    let reloaded: Int?
    let preset: CliPreset?
}

struct LocalError: LocalizedError {
    let text: String
    var errorDescription: String? { text }
}

enum LocalPaths {
    static let resources = Bundle.main.resourceURL!
    static let cli = resources.appendingPathComponent("am")
    static let bin = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".local/bin")
    static let link = bin.appendingPathComponent("am")
    static var current: String? { try? FileManager.default.destinationOfSymbolicLink(atPath: link.path) }
    static func install() throws {
        if cli.path.contains("/AppTranslocation/") {
            throw LocalError(text: "请先把应用移到「应用程序」再打开")
        }
        let fm = FileManager.default
        try fm.createDirectory(at: bin, withIntermediateDirectories: true)
        if current == nil {
            try fm.createSymbolicLink(at: link, withDestinationURL: cli)
        } else if current != cli.path {
            let temp = bin.appendingPathComponent(UUID().uuidString)
            try fm.createSymbolicLink(at: temp, withDestinationURL: cli)
            defer { try? fm.removeItem(at: temp) }
            guard rename(temp.path, link.path) == 0 else { throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno)) }
        }
    }
}

// 每个通道独占一个按需启动的桥接进程，通道内部串行读写。
actor Client {
    private var process: Process?
    private var input: FileHandle?
    private var output: FileHandle?

    private func launch() throws {
        let child = Process(), commands = Pipe(), replies = Pipe()
        child.executableURL = LocalPaths.resources.appendingPathComponent("runtime/bin/python3.12")
        child.arguments = ["-I", "-B", LocalPaths.resources.appendingPathComponent("bridge.py").path]
        child.standardInput = commands
        child.standardOutput = replies
        try child.run()
        process = child
        input = commands.fileHandleForWriting
        output = replies.fileHandleForReading
    }

    private func reset() {
        process?.terminate()
        process = nil
        input = nil
        output = nil
    }

    func call<T: Decodable>(_ payload: Data, as: T.Type) throws -> T {
        try Task.checkCancellation()
        if process?.isRunning != true { try launch() }
        guard let input, let output else { throw LocalError(text: "本地客户端未启动") }
        do {
            try input.write(contentsOf: payload + Data([10]))
        } catch {
            reset()
            throw error
        }
        var data = Data()
        repeat {
            let part = output.availableData
            if part.isEmpty {
                reset()
                throw LocalError(text: "本地客户端断开，请检查应用安装并重试")
            }
            data.append(part)
        } while data.last != 10
        let decoder = JSONDecoder()
        if let failure = try? decoder.decode([String:String].self, from: data), let text = failure["error"] {
            throw LocalError(text: text)
        }
        return try decoder.decode(T.self, from: data)
    }
}

enum Panel: Identifiable {
    case create, preferences, defaults, presets, tags(String), logs(String, String)
    var id: String { String(describing: self) }
}

enum AppSection: Equatable {
    case chat, feishu
}

struct FeishuRouteRule: Codable, Equatable, Identifiable {
    var id: String
    var name: String
    var enabled: Bool
    var prefixes: [String]
    var channel_id: String
    var preset_id: String
    var timeout_sec: Int
    var readonly_only: Bool
    var prompt_prefix: String
}

struct FeishuBotConfig: Codable, Equatable {
    var enabled: Bool
    var profile: String
    var bot_name: String
    var lark_cli_bin: String
    var default_channel_id: String
    var default_preset_id: String
    var default_timeout_sec: Int
    var seat_idle_timeout_min: Int
    var max_reply_chars: Int
    var max_message_age_sec: Int
    var reply_in_thread: Bool
    var admin_open_ids: [String]
    var readonly_open_ids: [String]
    var direct_build_enabled: Bool
    var allow_public_build: Bool
    var build_open_ids: [String]
    var build_prefixes: [String]
    var build_script_path: String
    var build_allowed_envs: [String]
    var build_default_env: String
    var build_ref_prefix: String
    var build_timeout_sec: Int
    var routes: [FeishuRouteRule]

    enum CodingKeys: String, CodingKey {
        case enabled, profile, bot_name, lark_cli_bin
        case default_channel_id, default_preset_id, default_timeout_sec
        case seat_idle_timeout_min, max_reply_chars, max_message_age_sec
        case reply_in_thread, admin_open_ids, readonly_open_ids
        case direct_build_enabled, allow_public_build, build_open_ids
        case build_prefixes, build_script_path, build_allowed_envs
        case build_default_env, build_ref_prefix, build_timeout_sec
        case routes
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        enabled = try c.decodeIfPresent(Bool.self, forKey: .enabled) ?? false
        profile = try c.decodeIfPresent(String.self, forKey: .profile) ?? "ai-bot"
        bot_name = try c.decodeIfPresent(String.self, forKey: .bot_name) ?? "AI Meeting 助手"
        lark_cli_bin = try c.decodeIfPresent(String.self, forKey: .lark_cli_bin) ?? "/opt/homebrew/bin/lark-cli"
        default_channel_id = try c.decodeIfPresent(String.self, forKey: .default_channel_id) ?? "bot"
        default_preset_id = try c.decodeIfPresent(String.self, forKey: .default_preset_id) ?? ""
        default_timeout_sec = try c.decodeIfPresent(Int.self, forKey: .default_timeout_sec) ?? 300
        seat_idle_timeout_min = try c.decodeIfPresent(Int.self, forKey: .seat_idle_timeout_min) ?? 30
        max_reply_chars = try c.decodeIfPresent(Int.self, forKey: .max_reply_chars) ?? 3500
        max_message_age_sec = try c.decodeIfPresent(Int.self, forKey: .max_message_age_sec) ?? 300
        reply_in_thread = try c.decodeIfPresent(Bool.self, forKey: .reply_in_thread) ?? false
        admin_open_ids = try c.decodeIfPresent([String].self, forKey: .admin_open_ids) ?? []
        readonly_open_ids = try c.decodeIfPresent([String].self, forKey: .readonly_open_ids) ?? []
        direct_build_enabled = try c.decodeIfPresent(Bool.self, forKey: .direct_build_enabled) ?? false
        allow_public_build = try c.decodeIfPresent(Bool.self, forKey: .allow_public_build) ?? false
        build_open_ids = try c.decodeIfPresent([String].self, forKey: .build_open_ids) ?? []
        build_prefixes = try c.decodeIfPresent([String].self, forKey: .build_prefixes) ?? ["#打包", "/打包", "#build", "/build"]
        build_script_path = try c.decodeIfPresent(String.self, forKey: .build_script_path) ?? ""
        build_allowed_envs = try c.decodeIfPresent([String].self, forKey: .build_allowed_envs) ?? ["dev", "beta", "online", "all"]
        build_default_env = try c.decodeIfPresent(String.self, forKey: .build_default_env) ?? "dev"
        build_ref_prefix = try c.decodeIfPresent(String.self, forKey: .build_ref_prefix) ?? "origin/"
        build_timeout_sec = try c.decodeIfPresent(Int.self, forKey: .build_timeout_sec) ?? 1200
        routes = try c.decodeIfPresent([FeishuRouteRule].self, forKey: .routes) ?? []
    }
}

struct FeishuEventRecord: Decodable, Equatable, Identifiable {
    let ts, message_id, sender_open_id, chat_type, text_preview: String
    let route_name, preset_name, channel_id, seat, thread_id, status, error: String
    var id: String { "\(ts)|\(message_id)" }
    var shortTime: String {
        guard let date = SharedISO8601.parse(ts) else { return "" }
        return date.formatted(date: .omitted, time: .shortened)
    }
}

struct FeishuBotStatus: Decodable, Equatable {
    let ok: Bool
    let running: Bool
    let ready: Bool
    let pid: Int
    let last_error: String
    let started_at: Double
    let restart_count: Int
    let active_tasks: Int
    let lark_cli_available: Bool
    let bound_app_id: String?
    let bot_ready: Bool?
    let config: FeishuBotConfig
    let recent_events: [FeishuEventRecord]
}

enum Mode: String, CaseIterable {
    case chat, qa, discuss, review, blind
    var title: String {
        switch self {
        case .chat: return "聊天"
        case .qa: return "问答"
        case .discuss: return "讨论"
        case .review: return "审查"
        case .blind: return "盲交"
        }
    }
    var icon: String {
        switch self {
        case .chat: return "bubble.left"
        case .qa: return "questionmark.bubble"
        case .discuss: return "person.2"
        case .review: return "doc.text.magnifyingglass"
        case .blind: return "lock"
        }
    }
}

enum SendStrategy: String, CaseIterable {
    case queue, append, priority, replace

    func title(for mode: Mode) -> String {
        switch self {
        case .queue: return mode == .chat ? "普通消息" : "排队执行"
        case .append: return "追加要求"
        case .priority: return "优先执行"
        case .replace: return "替换任务"
        }
    }

    func hint(for mode: Mode) -> String {
        switch self {
        case .queue: return mode == .chat ? "聊天提醒可能中断当前轮次" : "当前任务完成后再执行"
        case .append: return "补充选中席位正在执行的任务"
        case .priority: return "暂停当前任务，稍后可在频道详情恢复"
        case .replace: return "取消当前任务，再执行新任务"
        }
    }

    var requiresManagedSeat: Bool { self == .priority || self == .replace }
}

struct Draft {
    var strategy = SendStrategy.queue
    var text = ""
    var mode = Mode.chat
    var target = ""
    var path = ""
}

@MainActor final class Meeting: ObservableObject {
    private let client = Client()
    private let controlClient = Client()
    private let queryClient = Client()
    @Published private(set) var controlling = Set<String>()
    // 额度查询可能等待外部 CLI，避免占用聊天与派单的串行通道。
    let quotaClient = Client()
    let kiroQuotaClient = Client()
    @Published var quotaCache: [String: QuotaSnapshot] = [:]
    @Published var quotaLoading = Set<String>()
    @Published var quotaMinute = Int(Date().timeIntervalSince1970 / 60)
    var quotaAttempts: [String: Date] = [:]
    private var refreshing = false
    private var drafts: [String: Draft] = [:]
    @Published var room = "lobby"
    @Published var snapshot: Snapshot?
    @Published var draft = Draft()
    @Published var busy = false
    @Published var serviceStopped = false
    @Published var panel: Panel?
    @Published var activeSection: AppSection = .chat
    @Published var feishuStatus: FeishuBotStatus?
    @Published var feishuBusy = false
    @Published var error: String?
    @Published var connectionError: String?
    @Published var notice: String?
    @Published var search = ""
    @Published var rooms: [Room] = []
    @Published private(set) var countdown: [String:Int] = [:]
    private var serviceGeneration = 0
    private var deletions: [String:Task<Void,Never>] = [:]
    var title: String { rooms.first { $0.id == room }?.name ?? "主聊天室" }
    var workspacePath: String { snapshot?.state.workspace_path ?? "" }
    var globalWorkspacePath: String { snapshot?.state.global_workspace ?? "" }
    static let toolOrder = ["agy", "codex", "kiro", "trae"]
    static let toolLabels: [String:String] = [
        "agy": "Antigravity",
        "codex": "Codex",
        "kiro": "Kiro",
        "trae": "TRAE",
    ]
    var cliPresets: [CliPreset] { snapshot?.state.cli_presets ?? [] }
    var launcherTools: [String:LauncherTool] { snapshot?.state.launcher_tools ?? [:] }
    var cachedModelsByTool: [String:[CliModelOption]] { snapshot?.state.cli_models_cache ?? [:] }
    var modelsUpdatedAt: Date? {
        guard let ts = snapshot?.state.cli_models_updated_at, ts > 0 else { return nil }
        return Date(timeIntervalSince1970: ts)
    }
    var cliProxyConfig: CliProxyConfig {
        snapshot?.state.cli_proxy_config ?? CliProxyConfig(mode: "system", url: "", no_proxy: "", tools: Self.toolOrder)
    }
    var detectedSystemProxy: String { snapshot?.state.detected_system_proxy ?? "" }
    func toolInfo(_ tool: String) -> LauncherTool? { launcherTools[tool] }
    func isToolAvailable(_ tool: String) -> Bool { launcherTools[tool]?.available == true }
    func toolDisplayName(_ tool: String) -> String {
        if let label = launcherTools[tool]?.label, !label.isEmpty { return label }
        return Self.toolLabels[tool] ?? tool.uppercased()
    }
    var orderedTools: [String] {
        var result = Self.toolOrder.filter { tool in
            launcherTools[tool] != nil || cliPresets.contains { $0.tool == tool }
        }
        if result.isEmpty { result = Self.toolOrder }
        for key in launcherTools.keys.sorted() where !result.contains(key) {
            result.append(key)
        }
        return result
    }
    var availablePresets: [CliPreset] { cliPresets.filter { isToolAvailable($0.tool) } }
    var anyToolAvailable: Bool { orderedTools.contains { isToolAvailable($0) } }
    var presetsByTool: [(tool: String, label: String, available: Bool, presets: [CliPreset])] {
        orderedTools.compactMap { key in
            let list = cliPresets.filter { $0.tool == key }
            guard !list.isEmpty else { return nil }
            return (tool: key, label: toolDisplayName(key), available: isToolAvailable(key), presets: list)
        }
    }
    var agyTool: LauncherTool? { launcherTools["agy"] }
    var agyAvailable: Bool { agyTool?.available == true }
    var members: [Member] { snapshot?.state.online_members ?? [] }
    var removedSeats: [RemovedSeat] { snapshot?.state.removed_seats ?? [] }
    var online: [Member] { members.filter(\.active) }
    var jobs: [Job] { snapshot?.state.active_threads ?? [] }
    var messages: [Message] { snapshot?.history.messages ?? [] }
    var connected: Bool { !serviceStopped && snapshot != nil && connectionError == nil }
    var host: String { snapshot?.state.host_seat ?? "" }
    var hostMember: Member? { members.first { $0.seat == host } }
    var hostName: String {
        guard !host.isEmpty else { return "未指定" }
        guard let member = hostMember else { return "\(host) 席 · 待入席" }
        return "\(host) · \(member.display_name)" + (member.active ? "" : "（离线）")
    }
    var seatTags: [String:[String]] { snapshot?.state.seat_tags ?? [:] }
    var defaults: [String:[String]] { snapshot?.state.ide_defaults ?? [:] }
    var capacity: Int { snapshot?.state.seat_limit ?? 5 }
    var cleared: Bool { (snapshot?.history.cleared_before_seq ?? 0) > 0 }
    var vacant: [String] {
        seats.prefix(capacity).filter { seat in
            !members.contains { $0.seat == seat } && !removedSeats.contains { $0.seat == seat }
        }
    }

    func clearScreen(restore: Bool = false) {
        guard let seq = restore ? 0 : messages.last?.seq else { return }
        perform("clear", ["through":seq]) { _ in
            self.search = ""
            self.toast(restore ? "已恢复频道历史" : "已清屏，历史消息仍保留")
        }
    }

    func purgeHistory() {
        guard connected, !busy, cleared else { return }
        perform("purge-history") { receipt in
            self.search = ""
            let count = receipt.deleted ?? 0
            self.toast(count > 0 ? "已永久删除 \(count) 条历史消息" : "已清理历史记录")
        }
    }

    func invite(_ seat: String = "") {
        let target = seat.isEmpty ? "自动分配席位" : "指定 \(seat) 席"
        copy("频道 \(room)-\(title)讨论\n请使用 ai-meeting-chat 技能加入 AI Meeting 频道 \(room)，\(target)，以你的 IDE 名称入席，随后在同一频道持续待命。",
             (seat.isEmpty ? "" : "\(seat) 席") + "邀请指令已复制，粘贴到 IDE 对话中即可")
    }

    func copy(_ text: String, _ note: String = "已复制") {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(text, forType: .string)
        toast(note)
    }

    func toast(_ text: String) {
        notice = text
        Task {
            try? await Task.sleep(nanoseconds: 2_500_000_000)
            if notice == text { notice = nil }
        }
    }

    func undoDelete(_ id: String) {
        deletions.removeValue(forKey:id)?.cancel()
        countdown[id] = nil
    }

    func delete(_ target: Room) {
        guard connected, !busy, target.id != "lobby", target.id != "bot", countdown[target.id] == nil,
              let seq = target.latest_seq else { return }
        guard target.active_members == 0 && target.active_threads == 0 else {
            toast("请先让成员离席并结束任务，再删除频道")
            return
        }
        if room == target.id { select("lobby") }
        let id = target.id
        countdown[id] = 10
        deletions[id] = Task {
            for seconds in (0..<10).reversed() {
                do { try await Task.sleep(nanoseconds: 1_000_000_000) }
                catch { return }
                guard !Task.isCancelled else { return }
                countdown[id] = seconds
            }
            guard !serviceStopped, !Task.isCancelled else { return }
            defer {
                if !Task.isCancelled {
                    countdown[id] = nil
                    deletions[id] = nil
                }
            }
            do {
                // 始终使用点击时的频道和消息版本，切换频道不改变删除目标。
                let args: [String:Any] = ["channel_id":id, "created_at":target.created_at, "latest_seq":seq]
                let request = try JSONSerialization.data(withJSONObject:["delete",args])
                _ = try await client.call(request, as:Receipt.self)
                guard !Task.isCancelled else { return }
                drafts[id] = nil
                rooms.removeAll { $0.id == id && $0.created_at == target.created_at }
                toast("已删除频道 #\(id)")
            } catch {
                guard !Task.isCancelled else { return }
                self.error = "频道 #\(id) · \(error.localizedDescription)"
            }
            await refresh()
        }
    }

    func select(_ value: String) {
        activeSection = .chat
        guard room != value, !busy, countdown[value] == nil else { return }
        drafts[room] = draft
        room = value
        draft = drafts[value] ?? Draft()
        snapshot = nil
        search = ""
        Task { await refresh() }
    }

    func openFeishuSection() {
        activeSection = .feishu
        if connected {
            Task { await refreshFeishuStatus() }
        }
    }

    func jumpToChannel(_ channelId: String) {
        let target = rooms.contains(where: { $0.id == channelId }) ? channelId : "lobby"
        select(target)
    }

    func refreshFeishuStatus() async {
        guard !serviceStopped else { return }
        do {
            let data = try JSONSerialization.data(withJSONObject: ["feishu-status", [:]])
            let status = try await client.call(data, as: FeishuBotStatus.self)
            if feishuStatus != status { feishuStatus = status }
        } catch {
            // 仅静默忽略轮询期的偶发失败，手动操作会弹窗报错。
        }
    }

    func startFeishuBot() {
        guard connected, !feishuBusy else { return }
        feishuBusy = true
        Task {
            defer { feishuBusy = false }
            do {
                let data = try JSONSerialization.data(withJSONObject: ["feishu-start", [:]])
                feishuStatus = try await client.call(data, as: FeishuBotStatus.self)
                toast("飞书 Bot 长连接已启动")
            } catch {
                self.error = error.localizedDescription
            }
        }
    }

    func stopFeishuBot() {
        guard connected, !feishuBusy else { return }
        feishuBusy = true
        Task {
            defer { feishuBusy = false }
            do {
                let data = try JSONSerialization.data(withJSONObject: ["feishu-stop", [:]])
                feishuStatus = try await client.call(data, as: FeishuBotStatus.self)
                toast("飞书 Bot 已停止")
            } catch {
                self.error = error.localizedDescription
            }
        }
    }

    func restartFeishuBot() {
        guard connected, !feishuBusy else { return }
        feishuBusy = true
        Task {
            defer { feishuBusy = false }
            do {
                let data = try JSONSerialization.data(withJSONObject: ["feishu-restart", [:]])
                feishuStatus = try await client.call(data, as: FeishuBotStatus.self)
                toast("飞书 Bot 正在重新连接")
            } catch {
                self.error = error.localizedDescription
            }
        }
    }

    func saveFeishuConfig(_ config: FeishuBotConfig) async -> Bool {
        guard connected, !feishuBusy else { return false }
        feishuBusy = true
        defer { feishuBusy = false }
        do {
            let encoded = try JSONEncoder().encode(config)
            let obj = try JSONSerialization.jsonObject(with: encoded)
            let data = try JSONSerialization.data(withJSONObject: ["feishu-save-config", ["config": obj]])
            feishuStatus = try await client.call(data, as: FeishuBotStatus.self)
            toast("飞书 Bot 配置已保存")
            return true
        } catch {
            self.error = error.localizedDescription
            return false
        }
    }

    func bindFeishuCredentials(profile: String, appId: String, appSecret: String, brand: String = "feishu") async -> Bool {
        guard connected, !feishuBusy else { return false }
        feishuBusy = true
        defer { feishuBusy = false }
        do {
            let args: [String: Any] = [
                "profile": profile,
                "app_id": appId,
                "app_secret": appSecret,
                "brand": brand,
            ]
            let data = try JSONSerialization.data(withJSONObject: ["feishu-bind-credentials", args])
            feishuStatus = try await client.call(data, as: FeishuBotStatus.self)
            toast("已安全写入本机 lark-cli 凭据库")
            return true
        } catch {
            self.error = error.localizedDescription
            return false
        }
    }

    func refresh(start: Bool = false) async {
        guard !serviceStopped else { return }
        let minute = Int(Date().timeIntervalSince1970 / 60)
        if quotaMinute != minute { quotaMinute = minute }
        let generation = serviceGeneration
        if refreshing { return }
        refreshing = true
        let id = room
        defer {
            refreshing = false
            if generation == serviceGeneration && room != id { Task { await refresh() } }
        }
        do {
            let args: [String:Any] = ["channel_id": id, "start": start]
            let data = try JSONSerialization.data(withJSONObject: ["snapshot", args])
            let response = try await client.call(data, as: Snapshot.self)
            guard generation == serviceGeneration, room == id else { return }
            if connectionError != nil { connectionError = nil }
            if rooms != response.rooms { rooms = response.rooms }
            if response.state.channel_id != id { select(response.state.channel_id); return }
            if snapshot != response { snapshot = response }
            await refreshFeishuStatus()
        } catch {
            if generation == serviceGeneration && room == id {
                let text = error.localizedDescription
                if text.contains("服务已停止") || text.contains("服务未运行") {
                    snapshot = nil
                }
                connectionError = text
            }
        }
    }

    private func beginStopping() {
        serviceGeneration += 1
        serviceStopped = true
        for task in deletions.values { task.cancel() }
        deletions.removeAll()
        countdown.removeAll()
    }

    func stopService() {
        Task { _ = await stopServiceAndWait() }
    }

    func stopServiceAndWait() async -> Bool {
        guard !busy else {
            error = "有操作正在进行，请稍后再停止服务"
            return false
        }
        busy = true
        defer { busy = false }
        beginStopping()
        do {
            let data = try JSONSerialization.data(withJSONObject: ["stop-service", [:]])
            let receipt = try await client.call(data, as: Receipt.self)
            guard receipt.stopped == true else { throw LocalError(text: "未确认本地服务已停止") }
            snapshot = nil
            connectionError = "本地服务已停止"
            toast("本地服务已停止")
            return true
        } catch {
            serviceStopped = false
            connectionError = error.localizedDescription
            self.error = error.localizedDescription
            return false
        }
    }

    func startService() {
        guard !busy else { return }
        busy = true
        serviceStopped = false
        Task {
            do {
                let data = try JSONSerialization.data(withJSONObject: ["start-service", [:]])
                _ = try await client.call(data, as: Receipt.self)
                busy = false
                connectionError = nil
                await refresh()
                if connected { toast("本地服务已启动") }
            } catch {
                busy = false
                self.error = error.localizedDescription
            }
        }
    }

    func spawn(presetId: String, seat: String = "") {
        guard connected, !busy else { return }
        var args: [String:Any] = ["preset_id": presetId]
        if !seat.isEmpty { args["seat"] = seat }
        perform("spawn", args) { receipt in
            let who = receipt.display_name ?? "CLI"
            let whereSeat = receipt.seat.map { " \($0) 席" } ?? ""
            self.toast("已唤起 \(who) 入席\(whereSeat)")
        }
    }

    func setWorkspace(_ path: String) {
        perform("workspace", ["workspace_path": path]) { receipt in
            let value = receipt.workspace_path ?? path
            let count = receipt.reloaded ?? 0
            let suffix = count > 0 ? "（已同步 \(count) 个托管成员）" : ""
            if value.isEmpty {
                self.toast("已恢复继承默认工作区" + suffix)
            } else {
                self.toast("已设置工作区：\((value as NSString).lastPathComponent)" + suffix)
            }
        }
    }

    func setGlobalWorkspace(_ path: String) {
        perform("global-workspace", ["workspace_path": path]) { receipt in
            let value = receipt.workspace_path ?? path
            let count = receipt.reloaded ?? 0
            let suffix = count > 0 ? "（已同步 \(count) 个托管成员）" : ""
            if value.isEmpty {
                self.toast("已清空默认工作区" + suffix)
            } else {
                self.toast("已设置默认工作区：\((value as NSString).lastPathComponent)" + suffix)
            }
        }
    }

    func stopTurn(_ member: Member) {
        guard let mid = member.member_id, let info = member.managed, info.running, !info.stopping,
              let turn = info.turn_id, !turn.isEmpty else { return }
        control("stop-turn", ["member_id": mid, "turn_id": turn], key: turn) { receipt in
            if receipt.requested == true || receipt.stop_state == "STOPPING" {
                self.toast("已请求停止 \(member.seat) 席，等待轮次结束")
            } else if receipt.stop_state == "FAILED" {
                self.error = "停止失败，请查看席位日志"
            } else {
                self.toast("该轮次已结束")
            }
        }
    }

    func cancelJob(_ job: Job) {
        control("cancel", ["thread_id": job.id], key: job.id) { _ in self.toast("已取消任务") }
    }

    private func control(_ op: String, _ params: [String:Any], key: String,
                         success: @escaping (Receipt) -> Void) {
        guard !serviceStopped, controlling.insert(key).inserted else { return }
        let generation = serviceGeneration
        Task {
            defer { controlling.remove(key) }
            do {
                let data = try JSONSerialization.data(withJSONObject: [op, params])
                let receipt = try await controlClient.call(data, as: Receipt.self)
                guard generation == serviceGeneration else { return }
                success(receipt)
            } catch {
                if generation == serviceGeneration { self.error = error.localizedDescription }
            }
            await refresh()
        }
    }

    func move(_ task: SeatTask, _ direction: String) {
        perform("move-task", ["task_id": task.id, "direction": direction])
    }

    func fetchLogs(memberId: String) async throws -> MemberLogsResponse {
        let data = try JSONSerialization.data(withJSONObject: ["member-logs", ["member_id": memberId, "limit": 120]])
        return try await queryClient.call(data, as: MemberLogsResponse.self)
    }

    func fetchModels(tool: String = "agy", refresh: Bool = false) async throws -> [CliModelOption] {
        let data = try JSONSerialization.data(withJSONObject: ["cli-models", ["tool": tool, "refresh": refresh]])
        return try await queryClient.call(data, as: CliModelsResponse.self).models ?? []
    }

    func refreshAllModels() async throws -> [String: [CliModelOption]] {
        let data = try JSONSerialization.data(withJSONObject: ["cli-models", ["tool": "", "refresh": true]])
        let response = try await queryClient.call(data, as: CliModelsResponse.self)
        await refresh(start: false)
        return response.models_by_tool ?? [:]
    }

    func perform(_ op: String, _ params: [String:Any] = [:], success: @escaping (Receipt) -> Void = { _ in }) {
        guard !busy, !serviceStopped else { return }
        busy = true
        var args = params
        if !["create", "cancel", "ide-tags", "save-preset", "delete-preset", "cli-models", "stop-turn", "member-logs", "global-workspace", "proxy-config"].contains(op) {
            args["channel_id"] = room
        }
        Task {
            do {
                let data = try JSONSerialization.data(withJSONObject: [op, args])
                let receipt = try await client.call(data, as: Receipt.self)
                busy = false
                success(receipt)
                await refresh()
            } catch {
                busy = false
                self.error = error.localizedDescription
            }
        }
    }

    func resume(_ task: SeatTask) {
        guard task.canResume, connected else { return }
        perform("resume-task", ["task_id": task.id]) { result in
            self.toast(result.warning ?? "\(task.seat) 席任务已重新排队")
        }
    }

    func send() {
        let body = draft.text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !body.isEmpty, connected, !busy else { return }
        if draft.mode != .chat && online.isEmpty { error = "请先邀请 AI 入席，再派发任务。"; return }
        let strategy = draft.strategy
        if strategy == .append && draft.target.isEmpty {
            error = "请先选择要追加要求的席位。"
            return
        }
        let mode: Mode = strategy == .append ? .chat : draft.mode
        var args: [String:Any] = ["text": body, "mode": mode.rawValue, "strategy": strategy.rawValue]
        if !draft.target.isEmpty { args["target_seats"] = [draft.target] }
        if mode == .review { args["target_path"] = draft.path }
        let original = draft.text
        perform("post", args) { result in
            if self.draft.text == original { self.draft.text = "" }
            // 切换策略仅影响本次发送，避免下一次无意取消正在执行的任务。
            if self.draft.strategy == strategy { self.draft.strategy = .queue }
            if let warning = result.warning { self.toast(warning) }
            else if result.notified?.isEmpty == true { self.toast("已记录，当前没有可通知的席位") }
        }
    }
}
