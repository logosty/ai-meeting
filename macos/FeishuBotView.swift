import SwiftUI

struct FeishuBotView: View {
    @EnvironmentObject var m: Meeting

    @State private var draft: FeishuBotConfig?
    @State private var adminIdsText = ""
    @State private var readonlyIdsText = ""
    @State private var buildIdsText = ""
    @State private var buildPrefixesText = ""
    @State private var buildEnvsText = ""
    @State private var dirty = false
    @State private var showBindSheet = false
    @State private var bindProfile = "ai-bot"
    @State private var bindAppId = ""
    @State private var bindAppSecret = ""
    @State private var bindBrand = "feishu"

    private var status: FeishuBotStatus? { m.feishuStatus }

    private var statusColor: Color {
        guard let st = status else { return .gray }
        if st.ready { return mint }
        if st.running { return .orange }
        return .gray
    }

    private var statusLabel: String {
        guard m.connected else { return "本地服务未连接" }
        guard let st = status else { return "正在读取状态…" }
        if st.ready { return "飞书长连接已就绪" }
        if st.running { return "正在连接飞书…" }
        return "未启动"
    }

    var body: some View {
        VStack(spacing: 0) {
            headerBar
            Divider()
            if !m.connected {
                VStack(spacing: 12) {
                    Image(systemName: "bolt.slash")
                        .font(.system(size: 32))
                        .foregroundColor(.secondary)
                    Text("本地服务未连接")
                        .font(.headline)
                    Text("请先启动 AI Meeting 本地服务，再配置和启停飞书 Bot。")
                        .font(.callout)
                        .foregroundColor(.secondary)
                    Button("启动本地服务") { m.startService() }
                        .buttonStyle(.borderedProminent)
                        .disabled(m.busy)
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else if draft == nil {
                ProgressView("正在加载飞书 Bot 配置…")
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                ScrollView {
                    VStack(alignment: .leading, spacing: 18) {
                        connectionCard
                        defaultModeCard
                        directBuildCard
                        routingCard
                        recentEventsCard
                    }
                    .padding(22)
                }
            }
        }
        .background(paper)
        .onAppear {
            syncFromStatus(force: true)
            Task {
                await m.refreshFeishuStatus()
                syncFromStatus(force: !dirty)
            }
        }
        .onChange(of: m.feishuStatus) { _ in
            if !dirty {
                syncFromStatus(force: false)
            }
        }
        .sheet(isPresented: $showBindSheet) {
            bindCredentialsSheet
        }
    }

    private var headerBar: some View {
        HStack(spacing: 12) {
            VStack(alignment: .leading, spacing: 4) {
                HStack(spacing: 8) {
                    Text("飞书 Bot")
                        .font(.system(size: 19, weight: .semibold))
                    HStack(spacing: 5) {
                        Circle().fill(statusColor).frame(width: 8, height: 8)
                        Text(statusLabel)
                            .font(.system(size: 12, weight: .medium))
                            .foregroundColor(status?.ready == true ? mint : .secondary)
                    }
                    .padding(.horizontal, 9)
                    .padding(.vertical, 3)
                    .background(statusColor.opacity(0.12), in: Capsule())
                }
                Text("通过飞书 @机器人 或私聊直接调度 AI Meeting 频道与 CLI 模型预设")
                    .font(.system(size: 12))
                    .foregroundColor(.secondary)
            }
            Spacer()
            if dirty {
                Text("有未保存修改")
                    .font(.caption)
                    .foregroundColor(.orange)
            }
            Button {
                Task { await saveDraft() }
            } label: {
                ActionLabel(icon: "checkmark.circle.fill", title: "保存配置")
            }
            .buttonStyle(.plain)
            .disabled(!m.connected || m.feishuBusy || draft == nil)

            if status?.running == true {
                Button { m.restartFeishuBot() } label: {
                    ActionLabel(icon: "arrow.clockwise", title: "重连")
                }
                .buttonStyle(.plain)
                .disabled(!m.connected || m.feishuBusy)

                Button { m.stopFeishuBot() } label: {
                    HStack(spacing: 6) {
                        Image(systemName: "stop.fill")
                        Text("停止")
                    }
                    .font(.system(size: 13, weight: .medium))
                    .padding(.horizontal, 12)
                    .frame(height: 32)
                    .background(Color.red.opacity(0.12), in: RoundedRectangle(cornerRadius: 8))
                    .foregroundColor(.red)
                }
                .buttonStyle(.plain)
                .disabled(!m.connected || m.feishuBusy)
            } else {
                Button { m.startFeishuBot() } label: {
                    HStack(spacing: 6) {
                        Image(systemName: "play.fill")
                        Text("启动长连接")
                    }
                    .font(.system(size: 13, weight: .medium))
                    .padding(.horizontal, 12)
                    .frame(height: 32)
                    .background(mint.opacity(0.14), in: RoundedRectangle(cornerRadius: 8))
                    .foregroundColor(mint)
                }
                .buttonStyle(.plain)
                .disabled(!m.connected || m.feishuBusy)
            }
        }
        .padding(.horizontal, 22)
        .frame(height: 82)
    }

    private var connectionCard: some View {
        cardBox(title: "连接与基础设置", icon: "antenna.radiowaves.left.and.right") {
            if let binding = draftBinding {
                VStack(alignment: .leading, spacing: 12) {
                    if let st = status {
                        HStack(spacing: 12) {
                            statPill(label: "PID", value: st.pid > 0 ? "\(st.pid)" : "-")
                            statPill(label: "处理中", value: "\(st.active_tasks)")
                            statPill(
                                label: "lark-cli",
                                value: st.lark_cli_available ? "可用" : "未找到",
                                tint: st.lark_cli_available ? mint : .red
                            )
                            let boundId = st.bound_app_id ?? ""
                            statPill(
                                label: "应用凭据",
                                value: boundId.isEmpty ? "未绑定" : boundId,
                                tint: boundId.isEmpty ? .orange : mint
                            )
                            Spacer()
                            Button {
                                bindProfile = binding.profile.wrappedValue.isEmpty ? "ai-bot" : binding.profile.wrappedValue
                                bindAppId = boundId
                                bindAppSecret = ""
                                showBindSheet = true
                            } label: {
                                Label(boundId.isEmpty ? "绑定飞书凭据…" : "更换凭据…", systemImage: "key.fill")
                                    .font(.system(size: 12, weight: .medium))
                            }
                            .buttonStyle(.bordered)
                            .disabled(!m.connected || m.feishuBusy || !st.lark_cli_available)
                        }
                        if !st.last_error.isEmpty {
                            HStack(spacing: 8) {
                                Image(systemName: "exclamationmark.triangle.fill")
                                    .foregroundColor(.orange)
                                Text(st.last_error)
                                    .font(.caption)
                                    .foregroundColor(.primary)
                                    .textSelection(.enabled)
                            }
                            .padding(10)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .background(Color.orange.opacity(0.10), in: RoundedRectangle(cornerRadius: 8))
                        }
                    }

                    Toggle("随 AI Meeting 本地服务自动启动飞书长连接", isOn: binding.enabled)
                        .onChange(of: binding.enabled.wrappedValue) { _ in dirty = true }

                    HStack(spacing: 14) {
                        labeledField("lark-cli Profile") {
                            TextField("ai-bot", text: binding.profile)
                                .textFieldStyle(.roundedBorder)
                                .onChange(of: binding.profile.wrappedValue) { _ in dirty = true }
                        }
                        labeledField("机器人显示名") {
                            TextField("AI Meeting 助手", text: binding.bot_name)
                                .textFieldStyle(.roundedBorder)
                                .onChange(of: binding.bot_name.wrappedValue) { _ in dirty = true }
                        }
                    }

                    labeledField("lark-cli 可执行路径") {
                        TextField("/opt/homebrew/bin/lark-cli", text: binding.lark_cli_bin)
                            .textFieldStyle(.roundedBorder)
                            .font(.system(.body, design: .monospaced))
                            .onChange(of: binding.lark_cli_bin.wrappedValue) { _ in dirty = true }
                    }
                }
            }
        }
    }

    private var defaultModeCard: some View {
        cardBox(title: "默认态配置（零心智负担）", icon: "slider.horizontal.3") {
            if let binding = draftBinding {
                VStack(alignment: .leading, spacing: 12) {
                    Text("飞书消息未带任何快捷前缀时，自动投递到以下默认频道并使用默认 CLI 预设（若频道无该预设席位将自动唤起）。")
                        .font(.caption)
                        .foregroundColor(.secondary)

                    HStack(spacing: 14) {
                        labeledField("默认目标频道") {
                            Picker("", selection: binding.default_channel_id) {
                                ForEach(m.rooms) { room in
                                    Text("#\(room.id) · \(room.name)").tag(room.id)
                                }
                            }
                            .labelsHidden()
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .onChange(of: binding.default_channel_id.wrappedValue) { _ in dirty = true }
                        }

                        labeledField("默认 CLI 预设（切换模型 / 思考强度）") {
                            Picker("", selection: binding.default_preset_id) {
                                Text("自动选择首个可用预设").tag("")
                                ForEach(m.cliPresets) { preset in
                                    Text(presetLabel(preset)).tag(preset.preset_id)
                                }
                            }
                            .labelsHidden()
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .onChange(of: binding.default_preset_id.wrappedValue) { _ in dirty = true }
                        }
                    }

                    HStack(spacing: 14) {
                        labeledField("默认超时（秒）") {
                            TextField(
                                "300",
                                value: binding.default_timeout_sec,
                                format: .number
                            )
                            .textFieldStyle(.roundedBorder)
                            .frame(width: 96)
                            .onChange(of: binding.default_timeout_sec.wrappedValue) { _ in dirty = true }
                        }
                        labeledField("空闲自动下线（分，0=关闭）") {
                            TextField(
                                "30",
                                value: binding.seat_idle_timeout_min,
                                format: .number
                            )
                            .textFieldStyle(.roundedBorder)
                            .frame(width: 96)
                            .onChange(of: binding.seat_idle_timeout_min.wrappedValue) { _ in dirty = true }
                        }
                        labeledField("单条回复上限（字）") {
                            TextField(
                                "3500",
                                value: binding.max_reply_chars,
                                format: .number
                            )
                            .textFieldStyle(.roundedBorder)
                            .frame(width: 96)
                            .onChange(of: binding.max_reply_chars.wrappedValue) { _ in dirty = true }
                        }
                        Toggle("群聊中在话题内回复", isOn: binding.reply_in_thread)
                            .padding(.top, 16)
                            .onChange(of: binding.reply_in_thread.wrappedValue) { _ in dirty = true }
                        Spacer()
                    }
                    Text("频道席位已满且需切换新预设时，会自动淘汰该频道最久空闲的托管席位。")
                        .font(.caption2)
                        .foregroundColor(.secondary)

                    Divider()

                    let hasDirectBuildAccess = binding.direct_build_enabled.wrappedValue
                        && (binding.allow_public_build.wrappedValue || !parseIdList(buildIdsText).isEmpty)
                    if parseIdList(adminIdsText).isEmpty && parseIdList(readonlyIdsText).isEmpty && !hasDirectBuildAccess {
                        HStack(spacing: 8) {
                            Image(systemName: "info.circle.fill")
                                .foregroundColor(ink)
                            Text("白名单为空时默认拒绝所有飞书消息。可先启动长连接后给机器人发一条消息，再从下方日志复制你的 open_id 填入白名单。")
                                .font(.caption)
                                .foregroundColor(.secondary)
                        }
                        .padding(9)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(ink.opacity(0.06), in: RoundedRectangle(cornerRadius: 8))
                    }

                    HStack(alignment: .top, spacing: 14) {
                        labeledField("管理员白名单 open_id（完整权限，逗号或换行分隔）") {
                            TextEditor(text: $adminIdsText)
                                .font(.system(size: 12, design: .monospaced))
                                .frame(height: 60)
                                .padding(4)
                                .overlay(RoundedRectangle(cornerRadius: 6).stroke(line))
                                .onChange(of: adminIdsText) { _ in dirty = true }
                        }
                        labeledField("只读白名单 open_id（仅允许只读排查，逗号或换行分隔）") {
                            TextEditor(text: $readonlyIdsText)
                                .font(.system(size: 12, design: .monospaced))
                                .frame(height: 60)
                                .padding(4)
                                .overlay(RoundedRectangle(cornerRadius: 6).stroke(line))
                                .onChange(of: readonlyIdsText) { _ in dirty = true }
                        }
                    }
                }
            }
        }
    }

    private var directBuildCard: some View {
        cardBox(title: "受限直连构建指令（可选 · 不唤起 AI）", icon: "hammer.fill") {
            if let binding = draftBinding {
                VStack(alignment: .leading, spacing: 12) {
                    Toggle("启用受限直连构建指令（非管理员仅允许触发本地构建脚本，绝不唤起 AI 席位）", isOn: binding.direct_build_enabled)
                        .onChange(of: binding.direct_build_enabled.wrappedValue) { _ in dirty = true }

                    if binding.direct_build_enabled.wrappedValue {
                        Text("受限用户仅允许发送匹配前缀的构建指令（以及精简版 /help、/status），其余消息一律拒绝；底层采用非 shell 参数数组直调，同时仅允许 1 个构建任务，冲突自动拒绝。")
                            .font(.caption)
                            .foregroundColor(.secondary)

                        Toggle("允许所有非白名单用户触发直连构建（无需逐个添加 open_id，仍严格禁止唤起 AI）", isOn: binding.allow_public_build)
                            .onChange(of: binding.allow_public_build.wrappedValue) { _ in dirty = true }

                        labeledField("受限构建白名单 open_id（仅允许直连构建，不唤起 AI，逗号或换行分隔）") {
                            TextEditor(text: $buildIdsText)
                                .font(.system(size: 12, design: .monospaced))
                                .frame(height: 54)
                                .padding(4)
                                .overlay(RoundedRectangle(cornerRadius: 6).stroke(line))
                                .onChange(of: buildIdsText) { _ in dirty = true }
                        }

                        labeledField("本地构建脚本路径（.py 或 .sh，留空则不生效）") {
                            TextField("/path/to/build_script.py", text: binding.build_script_path)
                                .textFieldStyle(.roundedBorder)
                                .font(.system(.body, design: .monospaced))
                                .onChange(of: binding.build_script_path.wrappedValue) { _ in dirty = true }
                        }

                        HStack(spacing: 14) {
                            labeledField("触发前缀（逗号分隔）") {
                                TextField("#打包, /打包, #build, /build", text: $buildPrefixesText)
                                    .textFieldStyle(.roundedBorder)
                                    .onChange(of: buildPrefixesText) { _ in dirty = true }
                            }
                            labeledField("允许环境白名单（逗号分隔）") {
                                TextField("dev, beta, online, all", text: $buildEnvsText)
                                    .textFieldStyle(.roundedBorder)
                                    .onChange(of: buildEnvsText) { _ in dirty = true }
                            }
                        }

                        HStack(spacing: 14) {
                            labeledField("默认环境") {
                                TextField("dev", text: binding.build_default_env)
                                    .textFieldStyle(.roundedBorder)
                                    .frame(width: 110)
                                    .onChange(of: binding.build_default_env.wrappedValue) { _ in dirty = true }
                            }
                            labeledField("分支前缀（可留空）") {
                                TextField("origin/", text: binding.build_ref_prefix)
                                    .textFieldStyle(.roundedBorder)
                                    .frame(width: 130)
                                    .font(.system(.body, design: .monospaced))
                                    .onChange(of: binding.build_ref_prefix.wrappedValue) { _ in dirty = true }
                            }
                            labeledField("构建超时（秒）") {
                                TextField("1200", value: binding.build_timeout_sec, format: .number)
                                    .textFieldStyle(.roundedBorder)
                                    .frame(width: 96)
                                    .onChange(of: binding.build_timeout_sec.wrappedValue) { _ in dirty = true }
                            }
                            Spacer()
                        }
                    } else {
                        Text("关闭状态下不会影响任何现有 AI 路由与白名单策略；开启后可安全开放给团队成员自助触发本地构建脚本。")
                            .font(.caption)
                            .foregroundColor(.secondary)
                    }
                }
            }
        }
    }

    private var routingCard: some View {
        cardBox(title: "快捷路由规则（按需切换 CLI / 频道 / 场景）", icon: "arrow.triangle.branch") {
            if let binding = draftBinding {
                VStack(alignment: .leading, spacing: 12) {
                    VStack(alignment: .leading, spacing: 4) {
                        Text("内置单次临时切换语法（无需配置，直接可用）：")
                            .font(.caption.weight(.semibold))
                        Text("• /agy <内容>、/trae <内容>、/codex <内容>、/kiro <内容> — 临时切换到对应 CLI 工具的首选预设")
                            .font(.caption)
                            .foregroundColor(.secondary)
                        Text("• /use <预设名> <内容>（如 /use 大肥鱼-高 帮我分析这个报错）— 临时指定任意 CLI 模型预设")
                            .font(.caption)
                            .foregroundColor(.secondary)
                        Text("• 在飞书里「引用回复」机器人消息 — 自动续接原频道与席位的多轮上下文")
                            .font(.caption)
                            .foregroundColor(.secondary)
                    }
                    .padding(10)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(ink.opacity(0.06), in: RoundedRectangle(cornerRadius: 8))

                    ForEach(Array(binding.routes.wrappedValue.enumerated()), id: \.element.id) { idx, _ in
                        routeRow(index: idx, rules: binding.routes)
                    }

                    Button {
                        addRoute()
                    } label: {
                        Label("新增快捷路由规则", systemImage: "plus.circle")
                            .font(.system(size: 13, weight: .medium))
                    }
                    .buttonStyle(.bordered)
                }
            }
        }
    }

    private func routeRow(index: Int, rules: Binding<[FeishuRouteRule]>) -> some View {
        let ruleBinding = rules[index]
        let prefixTextBinding = Binding<String>(
            get: { ruleBinding.prefixes.wrappedValue.joined(separator: ", ") },
            set: { newVal in
                let parts = newVal
                    .replacingOccurrences(of: "，", with: ",")
                    .split(separator: ",")
                    .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
                    .filter { !$0.isEmpty }
                ruleBinding.prefixes.wrappedValue = parts
                dirty = true
            }
        )
        return VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 10) {
                Toggle("", isOn: ruleBinding.enabled)
                    .labelsHidden()
                    .onChange(of: ruleBinding.enabled.wrappedValue) { _ in dirty = true }
                TextField("规则名称", text: ruleBinding.name)
                    .textFieldStyle(.roundedBorder)
                    .frame(width: 170)
                    .onChange(of: ruleBinding.name.wrappedValue) { _ in dirty = true }
                TextField("触发前缀，如 #打包, #build", text: prefixTextBinding)
                    .textFieldStyle(.roundedBorder)
                Spacer()
                Button(role: .destructive) {
                    rules.wrappedValue.remove(at: index)
                    dirty = true
                } label: {
                    Image(systemName: "trash")
                        .foregroundColor(.secondary)
                }
                .buttonStyle(.plain)
                .help("删除该路由规则")
            }

            HStack(spacing: 12) {
                labeledField("目标频道") {
                    Picker("", selection: ruleBinding.channel_id) {
                        Text("跟随默认频道").tag("")
                        ForEach(m.rooms) { room in
                            Text("#\(room.id) · \(room.name)").tag(room.id)
                        }
                    }
                    .labelsHidden()
                    .onChange(of: ruleBinding.channel_id.wrappedValue) { _ in dirty = true }
                }

                labeledField("目标 CLI 预设") {
                    Picker("", selection: ruleBinding.preset_id) {
                        Text("跟随默认预设").tag("")
                        ForEach(m.cliPresets) { preset in
                            Text(presetLabel(preset)).tag(preset.preset_id)
                        }
                    }
                    .labelsHidden()
                    .onChange(of: ruleBinding.preset_id.wrappedValue) { _ in dirty = true }
                }

                labeledField("超时（秒）") {
                    TextField("600", value: ruleBinding.timeout_sec, format: .number)
                        .textFieldStyle(.roundedBorder)
                        .frame(width: 80)
                        .onChange(of: ruleBinding.timeout_sec.wrappedValue) { _ in dirty = true }
                }

                Toggle("只读护栏", isOn: ruleBinding.readonly_only)
                    .padding(.top, 16)
                    .onChange(of: ruleBinding.readonly_only.wrappedValue) { _ in dirty = true }
            }

            labeledField("附加提示词（可选，命中该前缀时自动注入）") {
                TextField("例如：请执行构建并输出分支、结果与产物路径…", text: ruleBinding.prompt_prefix, axis: .vertical)
                    .textFieldStyle(.roundedBorder)
                    .lineLimit(2...4)
                    .onChange(of: ruleBinding.prompt_prefix.wrappedValue) { _ in dirty = true }
            }
        }
        .padding(12)
        .background(Color.primary.opacity(0.03), in: RoundedRectangle(cornerRadius: 10))
        .overlay(RoundedRectangle(cornerRadius: 10).stroke(line))
    }

    private var recentEventsCard: some View {
        cardBox(title: "最近飞书消息与调度记录", icon: "list.bullet.rectangle") {
            let events = status?.recent_events ?? []
            if events.isEmpty {
                Text("暂无飞书消息记录。启动长连接后，在飞书里 @机器人 或私聊它即可看到实时调度记录。")
                    .font(.callout)
                    .foregroundColor(.secondary)
                    .padding(.vertical, 8)
            } else {
                VStack(spacing: 8) {
                    ForEach(events) { item in
                        HStack(alignment: .top, spacing: 10) {
                            Text(item.shortTime)
                                .font(.system(size: 11, design: .monospaced))
                                .foregroundColor(.secondary)
                                .frame(width: 44, alignment: .leading)
                            VStack(alignment: .leading, spacing: 4) {
                                HStack(spacing: 6) {
                                    eventBadge(item.status)
                                    Text(item.route_name)
                                        .font(.caption.weight(.semibold))
                                    if !item.preset_name.isEmpty {
                                        Text("· \(item.preset_name)")
                                            .font(.caption)
                                            .foregroundColor(.secondary)
                                    }
                                    if !item.channel_id.isEmpty {
                                        Text("· #\(item.channel_id)\(item.seat.isEmpty ? "" : " \(item.seat)席")")
                                            .font(.caption)
                                            .foregroundColor(.secondary)
                                    }
                                }
                                Text(item.text_preview)
                                    .font(.callout)
                                    .lineLimit(2)
                                if !item.error.isEmpty {
                                    Text(item.error)
                                        .font(.caption)
                                        .foregroundColor(.red)
                                        .lineLimit(2)
                                }
                            }
                            Spacer(minLength: 8)
                            if item.status == "DENIED", !item.sender_open_id.isEmpty {
                                Button("复制 open_id") {
                                    m.copy(item.sender_open_id, "已复制 open_id，可粘贴到白名单")
                                }
                                .buttonStyle(.bordered)
                                .controlSize(.small)
                            } else if !item.channel_id.isEmpty {
                                Button("查看频道") {
                                    m.jumpToChannel(item.channel_id)
                                }
                                .buttonStyle(.bordered)
                                .controlSize(.small)
                            }
                        }
                        .padding(10)
                        .background(Color.primary.opacity(0.025), in: RoundedRectangle(cornerRadius: 8))
                    }
                }
            }
        }
    }

    private func eventBadge(_ status: String) -> some View {
        let color: Color = {
            switch status {
            case "DONE": return mint
            case "RUNNING": return ink
            case "TIMEOUT": return .orange
            case "DENIED": return .gray
            default: return .red
            }
        }()
        return Text(status)
            .font(.system(size: 10, weight: .semibold, design: .monospaced))
            .padding(.horizontal, 6)
            .padding(.vertical, 2)
            .background(color.opacity(0.14), in: Capsule())
            .foregroundColor(color)
    }

    private func cardBox<Content: View>(title: String, icon: String, @ViewBuilder content: () -> Content) -> some View {
        VStack(alignment: .leading, spacing: 12) {
            Label(title, systemImage: icon)
                .font(.system(size: 14, weight: .semibold))
            content()
        }
        .padding(16)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color(nsColor: .controlBackgroundColor), in: RoundedRectangle(cornerRadius: 12))
        .overlay(RoundedRectangle(cornerRadius: 12).stroke(line))
    }

    private func labeledField<Content: View>(_ label: String, @ViewBuilder content: () -> Content) -> some View {
        VStack(alignment: .leading, spacing: 5) {
            Text(label)
                .font(.caption)
                .foregroundColor(.secondary)
            content()
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func statPill(label: String, value: String, tint: Color = .primary) -> some View {
        HStack(spacing: 5) {
            Text(label).font(.caption).foregroundColor(.secondary)
            Text(value).font(.system(size: 12, weight: .semibold, design: .monospaced)).foregroundColor(tint)
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 5)
        .background(Color.primary.opacity(0.05), in: Capsule())
    }

    private func presetLabel(_ preset: CliPreset) -> String {
        let eff = preset.effort.isEmpty ? "" : " · \(preset.effort)"
        return "\(preset.name) (\(preset.tool) · \(preset.model)\(eff))"
    }

    private var draftBinding: Binding<FeishuBotConfig>? {
        guard draft != nil else { return nil }
        return Binding(
            get: { draft! },
            set: { draft = $0 }
        )
    }

    private func parseIdList(_ raw: String) -> [String] {
        raw
            .replacingOccurrences(of: "，", with: ",")
            .components(separatedBy: CharacterSet(charactersIn: ",\n\r "))
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
    }

    private func syncFromStatus(force: Bool) {
        guard let cfg = status?.config else { return }
        if force || draft == nil {
            draft = cfg
            adminIdsText = cfg.admin_open_ids.joined(separator: "\n")
            readonlyIdsText = cfg.readonly_open_ids.joined(separator: "\n")
            buildIdsText = cfg.build_open_ids.joined(separator: "\n")
            buildPrefixesText = cfg.build_prefixes.joined(separator: ", ")
            buildEnvsText = cfg.build_allowed_envs.joined(separator: ", ")
            dirty = false
        }
    }

    private func addRoute() {
        guard var current = draft else { return }
        let newRule = FeishuRouteRule(
            id: "route-\(UUID().uuidString.prefix(8).lowercased())",
            name: "新快捷路由",
            enabled: true,
            prefixes: ["#新规则"],
            channel_id: "",
            preset_id: "",
            timeout_sec: 300,
            readonly_only: false,
            prompt_prefix: ""
        )
        current.routes.append(newRule)
        draft = current
        dirty = true
    }

    private var bindCredentialsSheet: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                Label("绑定飞书应用凭据", systemImage: "key.fill")
                    .font(.headline)
                Spacer()
            }
            Text("凭据会通过标准输入安全写入本机 lark-cli 命名 Profile（macOS 钥匙串），不覆盖你的默认 lark-cli 账号，AI Meeting 不保存明文密钥。")
                .font(.caption)
                .foregroundColor(.secondary)

            labeledField("lark-cli Profile 名称") {
                TextField("ai-bot", text: $bindProfile)
                    .textFieldStyle(.roundedBorder)
            }
            labeledField("平台版本") {
                Picker("", selection: $bindBrand) {
                    Text("飞书（中国大陆 feishu）").tag("feishu")
                    Text("Lark（国际版 lark）").tag("lark")
                }
                .labelsHidden()
                .pickerStyle(.segmented)
            }
            labeledField("App ID") {
                TextField("cli_xxxxxxxxxxxxxxxx", text: $bindAppId)
                    .textFieldStyle(.roundedBorder)
                    .font(.system(.body, design: .monospaced))
            }
            labeledField("App Secret") {
                SecureField("粘贴飞书开放平台的 App Secret", text: $bindAppSecret)
                    .textFieldStyle(.roundedBorder)
                    .font(.system(.body, design: .monospaced))
            }

            HStack {
                Spacer()
                Button("取消") {
                    bindAppSecret = ""
                    showBindSheet = false
                }
                Button("保存并绑定") {
                    let p = bindProfile.trimmingCharacters(in: .whitespacesAndNewlines)
                    let aid = bindAppId.trimmingCharacters(in: .whitespacesAndNewlines)
                    let sec = bindAppSecret.trimmingCharacters(in: .whitespacesAndNewlines)
                    Task {
                        let ok = await m.bindFeishuCredentials(profile: p, appId: aid, appSecret: sec, brand: bindBrand)
                        bindAppSecret = ""
                        if ok {
                            showBindSheet = false
                            syncFromStatus(force: true)
                        }
                    }
                }
                .buttonStyle(.borderedProminent)
                .disabled(
                    m.feishuBusy
                        || bindProfile.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                        || bindAppId.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                        || bindAppSecret.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                )
            }
            .padding(.top, 4)
        }
        .padding(20)
        .frame(width: 440)
    }

    private func saveDraft() async {
        guard var current = draft else { return }
        current.admin_open_ids = parseIdList(adminIdsText)
        current.readonly_open_ids = parseIdList(readonlyIdsText)
        current.build_open_ids = parseIdList(buildIdsText)
        current.build_prefixes = parseCommaList(buildPrefixesText)
        current.build_allowed_envs = parseCommaList(buildEnvsText)
        let ok = await m.saveFeishuConfig(current)
        if ok {
            dirty = false
            syncFromStatus(force: true)
        }
    }

    private func parseCommaList(_ raw: String) -> [String] {
        raw
            .replacingOccurrences(of: "，", with: ",")
            .split(separator: ",")
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
    }
}
