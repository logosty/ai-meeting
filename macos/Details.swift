import SwiftUI

struct Details: View {
    @EnvironmentObject var m: Meeting
    @State private var cancelling: Job?
    var body: some View {
        ScrollView {
            VStack(alignment:.leading, spacing:13) {
                HStack {
                    Text("频道详情").font(.system(size:16,weight:.semibold))
                    Spacer()
                }.frame(height:30)
                HostSelector()
                WorkspaceBar()
                Divider()
                HStack {
                    Label("自由讨论",systemImage:"bubble.left.and.bubble.right").font(.system(size:13,weight:.medium))
                    Spacer()
                    Toggle("",isOn: Binding(get:{ m.snapshot?.state.free_discussion ?? false },
                          set:{ m.perform("discussion",["enabled":$0]) })).labelsHidden().toggleStyle(.switch)
                        .controlSize(.small).disabled(m.busy || !m.connected)
                }.help("开启后 AI 可以互相接话，每轮有消息上限")
                if let data = m.snapshot, data.state.free_discussion {
                    HStack(spacing:6) {
                        Text("上限").foregroundColor(.secondary)
                        ForEach([10,30,60,100,200],id:\.self) { n in
                            Button("\(n)") { m.perform("discussion",["limit":n]) }
                                .buttonStyle(.plain).foregroundColor(data.history.free_discussion_limit == n ? ink : .secondary)
                                .padding(4).background(Color.primary.opacity(0.05),in:RoundedRectangle(cornerRadius:5))
                        }
                    }.font(.caption)
                    Text("本轮广播 \(data.history.free_discussion_used) / \(data.history.free_discussion_limit)").font(.caption).foregroundColor(.secondary)
                }
                HStack {
                    Label("允许主持自动拉起", systemImage: "bolt.badge.a").font(.system(size: 13, weight: .medium))
                    Spacer()
                    Toggle("", isOn: Binding(get: { m.snapshot?.state.allow_host_spawn ?? true },
                                             set: { m.perform("host-spawn", ["enabled": $0]) }))
                        .labelsHidden().toggleStyle(.switch)
                        .controlSize(.small).disabled(m.busy || !m.connected)
                }.help("开启后，当前频道主持人可通过 am spawn 拉起临时托管 CLI 席位协助干活")
                Divider()
                HStack {
                    Text("进行中的任务").font(.system(size:14,weight:.semibold))
                    Text("\(m.jobs.count)").foregroundColor(.secondary)
                }
                SeatQueues(jobs: m.jobs, cancelling: $cancelling)
                Divider()
                MembersSection()
            }.padding(.horizontal,18).padding(.top,28).padding(.bottom,20)
        }.background(Color.primary.opacity(0.017))
        .alert("确定取消这项任务？",isPresented:Binding(get:{cancelling != nil},set:{if !$0 { cancelling = nil }}),presenting:cancelling) { job in
            Button("保留",role:.cancel) {}
            Button("取消任务",role:.destructive) { m.cancelJob(job) }
        } message: { job in
            Text("\(job.topic)\n将取消整个任务，包括其他参与席位与关联的子任务。")
        }
    }
}

private struct SeatQueues: View {
    struct Entry: Identifiable {
        let task: SeatTask
        let job: Job
        var id: String { task.id }
        var position: Int { task.queue_position ?? 0 }
        var group: Int {
            if position > 0 { return 1 }
            if task.canResume { return 2 }
            if ["DONE", "CANCELLED"].contains(task.execution_state) { return 3 }
            return 0
        }
    }

    @EnvironmentObject var m: Meeting
    let jobs: [Job]
    @Binding var cancelling: Job?

    var body: some View {
        let entries = jobs.flatMap { job in (job.tasks ?? []).map { Entry(task: $0, job: job) } }
        let seats = Dictionary(grouping: entries, by: { $0.task.seat })
        ForEach(seats.keys.sorted(), id: \.self) { seat in
            let rows = (seats[seat] ?? []).sorted { ($0.group, $0.position) < ($1.group, $1.position) }
            let count = rows.filter { $0.position > 0 }.count
            VStack(alignment: .leading, spacing: 8) {
                Text("\(seat) 席 · \(count) 项排队").font(.callout.weight(.semibold))
                ForEach(rows) { row in
                    Divider()
                    rowView(row, count: count, entries: entries)
                }
            }
            .padding(11).background(ink.opacity(0.055), in: RoundedRectangle(cornerRadius: 10))
        }
        // 盲交等待揭晓等阶段可能没有当前阶段的席位任务。
        ForEach(jobs.filter { ($0.tasks ?? []).isEmpty }) { job in
            HStack {
                Text("\(job.stage) · \(job.topic)").lineLimit(3)
                Spacer()
                actions(job)
            }
        }
    }

    private func rowView(_ row: Entry, count: Int, entries: [Entry]) -> some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack(spacing: 6) {
                Text(row.position > 0 ? "排队 #\(row.position)" : row.task.title)
                    .foregroundColor(row.task.canResume ? .orange : ink)
                    .help(row.id)
                Text(row.job.kind == "DELEGATE" ? "委派" : row.job.stage)
                    .foregroundColor(.secondary)
                Spacer(minLength: 0)
                if row.position > 0 {
                    Button { m.move(row.task, "up") } label: { Image(systemName: "arrow.up") }
                        .disabled(m.busy || !m.connected || row.position == 1).help("上移一位")
                    Button { m.move(row.task, "down") } label: { Image(systemName: "arrow.down") }
                        .disabled(m.busy || !m.connected || row.position == count).help("下移一位")
                } else if row.task.canResume {
                    Button("恢复") { m.resume(row.task) }
                        .disabled(m.busy || !m.connected).help("重新加入队列")
                }
                actions(row.job)
            }.font(.caption).buttonStyle(.plain)
            Text(row.job.topic).lineLimit(4).textSelection(.enabled)
            if let parent = row.job.parent_task_id, !parent.isEmpty {
                let owner = entries.first { $0.id == parent }
                Text("↳ 父任务 · " + (owner.map { "\($0.task.seat) 席 · \($0.job.topic)" } ?? parent))
                    .font(.caption).foregroundColor(.secondary).lineLimit(2)
            }
        }
    }

    private func actions(_ job: Job) -> some View {
        Group {
            Button { m.copy(job.topic) } label: { Image(systemName: "doc.on.doc") }.help("复制任务内容")
            Button { cancelling = job } label: { Image(systemName: "xmark.circle") }
                .help("取消整个任务和关联子任务").disabled(!m.connected || m.controlling.contains(job.id))
        }.buttonStyle(.plain)
    }
}

struct PanelView: View {
    let panel: Panel
    @EnvironmentObject var m: Meeting
    @Environment(\.dismiss) private var dismiss
    @State private var text = ""
    @State private var link = LocalPaths.current
    @State private var confirm = false
    @State private var proxyMode = "system"
    @State private var proxyURL = ""
    @State private var proxyNoProxy = ""
    @State private var proxyTools: Set<String> = Set(Meeting.toolOrder)
    private var width: CGFloat {
        switch panel {
        case .tags, .defaults: return 560
        case .presets: return PresetsEditor.panelWidth
        case .logs: return 620
        case .preferences: return 520
        default: return 440
        }
    }
    var body: some View {
        VStack(alignment:.leading,spacing:18) {
            switch panel {
            case .create:
                heading("新建频道")
                TextField("频道名称，例如「客户端评审」",text:$text).textFieldStyle(.roundedBorder)
                    .controlSize(.large).onSubmit { create() }
                actions("创建频道",disabled:text.trimmingCharacters(in:.whitespacesAndNewlines).isEmpty) { create() }
            case .tags(let seat):
                TagEditor(seat:seat)
            case .defaults:
                TagEditor(seat:nil)
            case .presets:
                PresetsEditor()
            case .logs(let memberId, let title):
                MemberLogsView(memberId: memberId, title: title)
            case .preferences:
                heading("设置")
                Label("本机命令行",systemImage:"terminal").font(.headline)
                Text(link == LocalPaths.cli.path ? "am 已链接到当前应用" : (link == nil ? "尚未链接命令" : "am 已链接到其他位置"))
                Text(link ?? LocalPaths.link.path).font(.system(.caption,design:.monospaced)).foregroundColor(.secondary).textSelection(.enabled)
                if link != LocalPaths.cli.path {
                    Button(link == nil ? "安装 am" : "切换到当前应用…") { if link == nil { install() } else { confirm = true } }
                }
                Divider()
                Label("IDE 技能",systemImage:"puzzlepiece.extension").font(.headline)
                Text("将 ai-meeting-chat 文件夹放入工作区的 .agents/skills 目录，再重新加载 IDE 技能。").foregroundColor(.secondary).fixedSize(horizontal:false,vertical:true)
                Button("在 Finder 中显示技能") {
                    NSWorkspace.shared.activateFileViewerSelecting([LocalPaths.resources.appendingPathComponent("skills/ai-meeting-chat")])
                }
                Divider()
                Label("CLI 代理", systemImage: "network").font(.headline)
                Picker("代理模式", selection: $proxyMode) {
                    Text("跟随系统").tag("system")
                    Text("自定义").tag("custom")
                    Text("关闭").tag("off")
                }
                .pickerStyle(.segmented)
                if proxyMode == "system" {
                    Text(m.detectedSystemProxy.isEmpty ? "当前未检测到可达的系统代理" : "已检测到系统代理：\(m.detectedSystemProxy)")
                        .font(.caption)
                        .foregroundColor(.secondary)
                } else if proxyMode == "custom" {
                    TextField("代理地址，如 http://127.0.0.1:7890", text: $proxyURL)
                        .textFieldStyle(.roundedBorder)
                }
                if proxyMode != "off" {
                    HStack(spacing: 6) {
                        Text("生效工具").font(.caption).foregroundColor(.secondary).fixedSize()
                        ForEach(Meeting.toolOrder, id: \.self) { key in
                            let enabled = proxyTools.contains(key)
                            Button {
                                if enabled { proxyTools.remove(key) } else { proxyTools.insert(key) }
                            } label: {
                                Text(m.toolDisplayName(key))
                                    .font(.caption)
                                    .padding(.horizontal, 8)
                                    .padding(.vertical, 3)
                                    .foregroundColor(enabled ? ink : .secondary)
                                    .background(
                                        (enabled ? ink : Color.primary).opacity(enabled ? 0.14 : 0.055),
                                        in: RoundedRectangle(cornerRadius: 6)
                                    )
                            }
                            .buttonStyle(.plain)
                        }
                    }
                    VStack(alignment: .leading, spacing: 4) {
                        TextField("绕过代理域名（NO_PROXY，逗号分隔）", text: $proxyNoProxy)
                            .textFieldStyle(.roundedBorder)
                        Text("仅保存在本机数据库，自动合并 localhost、内网网段与系统代理例外列表。")
                            .font(.caption)
                            .foregroundColor(.secondary)
                    }
                }
                HStack {
                    Button("保存代理设置") { saveProxy() }
                        .disabled(!m.connected || (proxyMode == "custom" && proxyURL.trimmingCharacters(in: .whitespaces).isEmpty))
                    Spacer()
                }
                Divider()
                Label("后台服务",systemImage:"server.rack").font(.headline)
                Text(m.connected ? "本地服务正在运行" : "本地服务已停止")
                Text("停止服务会同时关闭所有托管 CLI 进程，聊天记录保留在本地数据库中。")
                    .font(.callout).foregroundColor(.secondary).fixedSize(horizontal:false,vertical:true)
                if m.connected {
                    Button("停止本地服务", role: .destructive) { m.stopService() }
                } else {
                    Button("启动本地服务") { m.startService() }
                }
                Divider()
                Text("关闭窗口后可从菜单栏重新打开。退出界面不会中断 AI 的心跳等待。").font(.callout).foregroundColor(.secondary).fixedSize(horizontal:false,vertical:true)
                HStack {
                    Text("AI Meeting " + (Bundle.main.object(forInfoDictionaryKey:"CFBundleShortVersionString") as? String ?? "")).foregroundColor(.secondary)
                    Spacer()
                    Button("完成") { dismiss() }.keyboardShortcut(.defaultAction)
                }
            }
            if let error = m.error { Text(error).foregroundColor(.red) }
        }.padding(26).frame(width:width).disabled(m.busy)
        .onAppear {
            if case .preferences = panel {
                let cfg = m.cliProxyConfig
                proxyMode = cfg.mode
                proxyURL = cfg.url
                proxyNoProxy = cfg.no_proxy
                proxyTools = Set(cfg.tools)
            }
        }
        .onDisappear { m.error = nil }
        .alert("替换现有 am 链接？",isPresented:$confirm) {
            Button("取消",role:.cancel) {}
            Button("替换链接") { install() }
        } message: { Text(link ?? "") }
    }
    func heading(_ title: String) -> some View { Text(title).font(.system(size:19,weight:.semibold)) }
    func actions(_ label:String, disabled:Bool = false, action:@escaping () -> Void) -> some View {
        HStack {
            Spacer()
            Button("关闭") { dismiss() }.keyboardShortcut(.cancelAction)
            Button(label,action:action).keyboardShortcut(.defaultAction).disabled(disabled)
        }
    }
    func create() {
        guard !text.trimmingCharacters(in:.whitespacesAndNewlines).isEmpty else { return }
        m.perform("create",["topic":text]) { receipt in
            if let created = receipt.channel { m.select(created.id) }
            dismiss()
        }
    }
    func install() {
        do { try LocalPaths.install(); link = LocalPaths.current }
        catch { m.error = error.localizedDescription }
    }
    func saveProxy() {
        let params: [String: Any] = [
            "mode": proxyMode,
            "url": proxyURL.trimmingCharacters(in: .whitespacesAndNewlines),
            "no_proxy": proxyNoProxy.trimmingCharacters(in: .whitespacesAndNewlines),
            "tools": Meeting.toolOrder.filter { proxyTools.contains($0) },
        ]
        m.perform("proxy-config", params) { _ in
            m.toast("已保存 CLI 代理设置（新拉起会话与刷新生效）")
        }
    }
}
