import SwiftUI

struct Details: View {
    @EnvironmentObject var m: Meeting
    @State private var cancelling: Job?
    var body: some View {
        ScrollView {
            VStack(alignment:.leading, spacing:18) {
                HStack {
                    Text("频道详情").font(.system(size:16,weight:.semibold))
                    Spacer()
                    Button { Task { await m.refresh(start:true) } } label: {
                        Image(systemName:"arrow.clockwise").foregroundColor(.secondary)
                    }.buttonStyle(.plain).help("刷新")
                }.frame(height:30)
                Divider()
                HStack {
                    Label("自由讨论",systemImage:"bubble.left.and.bubble.right").font(.system(size:13,weight:.medium))
                    Spacer()
                    Toggle("",isOn: Binding(get:{ m.snapshot?.state.free_discussion ?? false },
                          set:{ m.perform("discussion",["enabled":$0]) })).labelsHidden().toggleStyle(.switch)
                        .controlSize(.small).disabled(m.busy || !m.connected)
                }.help("开启后 AI 可以互相接话，每轮有消息上限")
                if let data = m.snapshot, data.state.free_discussion {
                    HStack {
                        Text("本轮广播 \(data.history.free_discussion_used) / \(data.history.free_discussion_limit)").font(.caption).foregroundColor(.secondary)
                        Spacer()
                        Menu("上限") {
                            ForEach([10,30,60,100,200],id:\.self) { n in
                                Button("\(n) 条") { m.perform("discussion",["limit":n]) }
                            }
                        }.fixedSize()
                    }
                }
                Divider()
                HStack {
                    Text("成员").font(.system(size:14,weight:.semibold))
                    Text("\(m.members.count)").foregroundColor(.secondary)
                    Spacer()
                    Button { m.panel = .invite } label: { Image(systemName:"person.badge.plus") }.buttonStyle(.plain).foregroundColor(ink).help("邀请成员")
                }
                if m.members.isEmpty {
                    Text("暂无成员入席").font(.system(size:13)).foregroundColor(.secondary)
                }
                ForEach(m.members) { person in
                    HStack(spacing:10) {
                        Avatar(seat:person.seat)
                        VStack(alignment:.leading,spacing:4) {
                            HStack(spacing:4) {
                                Text(person.display_name).fontWeight(.medium).lineLimit(1)
                                if person.is_host { Image(systemName:"crown.fill").foregroundColor(.orange).help("主持人") }
                            }
                            HStack(spacing:5) {
                                Circle().fill(person.active ? (person.status == "WORKING" ? ink : mint) : Color.gray).frame(width:6,height:6)
                                Text(person.active ? (person.status == "WORKING" ? "执行中" : "在线") : "心跳超时").font(.caption).foregroundColor(.secondary)
                            }
                        }
                        Spacer(minLength:0)
                        Menu {
                            Button("指定为接收人") { m.draft.target = person.seat }.disabled(!person.active)
                            Button(person.is_host ? "取消主持" : "设为主持人") { m.perform("host",["seat":person.is_host ? "" : person.seat]) }
                            Button("编辑席位标签…") { m.panel = .tags(person) }
                        } label: { Image(systemName:"ellipsis").frame(width:22,height:24) }
                        .menuStyle(.borderlessButton).menuIndicator(.hidden).fixedSize().disabled(m.busy)
                    }.help(person.tags.joined(separator:" · "))
                }
                Divider()
                HStack {
                    Text("进行中的任务").font(.system(size:14,weight:.semibold))
                    Text("\(m.jobs.count)").foregroundColor(.secondary)
                }
                if m.jobs.isEmpty {
                    Label("暂无进行中的任务",systemImage:"checkmark.circle").font(.system(size:12)).foregroundColor(.secondary)
                }
                ForEach(m.jobs) { job in
                    VStack(alignment:.leading,spacing:9) {
                        HStack {
                            Text(Mode(rawValue:job.kind.lowercased())?.title ?? "委派").font(.caption).foregroundColor(ink)
                            Text(job.stage).font(.caption).foregroundColor(.secondary)
                            Spacer()
                            Menu {
                                Button("复制任务内容") { m.copy(job.topic) }
                                Button("取消任务…", role:.destructive) { cancelling = job }
                            } label: { Image(systemName:"ellipsis") }.menuStyle(.borderlessButton).menuIndicator(.hidden).fixedSize()
                        }
                        Text(job.topic).lineLimit(5).textSelection(.enabled)
                    }.padding(11).background(ink.opacity(0.055), in: RoundedRectangle(cornerRadius:10))
                }
            }.padding(.horizontal,18).padding(.top,28).padding(.bottom,20)
        }.background(Color.primary.opacity(0.017))
        .alert("确定取消这项任务？",isPresented:Binding(get:{cancelling != nil},set:{if !$0 { cancelling = nil }}),presenting:cancelling) { job in
            Button("保留",role:.cancel) {}
            Button("取消任务",role:.destructive) { m.perform("cancel",["thread_id":job.id]) }
        } message: { job in Text(job.topic) }
    }
}

struct PanelView: View {
    let panel: Panel
    @EnvironmentObject var m: Meeting
    @Environment(\.dismiss) private var dismiss
    @State private var text = ""
    @State private var link = LocalPaths.current
    @State private var confirm = false
    @State private var seat = ""
    @State private var copied = false
    private var invite: String {
        if seat.isEmpty { return m.invitation }
        return "请使用 ai-meeting-chat 技能加入 AI Meeting 频道 \(m.room)，指定 \(seat) 席，以 IDE 名称入席，随后在同一频道持续待命。"
    }
    var body: some View {
        VStack(alignment:.leading,spacing:18) {
            switch panel {
            case .create:
                heading("新建频道")
                TextField("频道名称，例如「客户端评审」",text:$text).textFieldStyle(.roundedBorder)
                    .controlSize(.large).onSubmit { create() }
                actions("创建频道",disabled:text.trimmingCharacters(in:.whitespacesAndNewlines).isEmpty) { create() }
            case .tags(let person):
                heading("编辑 \(person.seat) 席标签")
                Text("用空格分隔，最多 6 个。留空可恢复默认标签。").foregroundColor(.secondary)
                TextField("执行主力 能力强 额度充足",text:$text).textFieldStyle(.roundedBorder)
                    .onAppear { text = person.tags.joined(separator:" ") }
                actions("保存") {
                    let tags = text.split { $0.isWhitespace || $0 == "," || $0 == "，" }.map(String.init)
                    m.perform("tags",["seat":person.seat,"tags":tags]) { _ in dismiss() }
                }
            case .invite:
                heading("邀请 AI 加入「\(m.title)」")
                Picker("席位",selection:$seat) {
                    Text("自动分配").tag("")
                    ForEach(Array("ABCDEFGHIJKLMNOPQRSTUVWXYZ").map(String.init).filter { s in !m.members.contains { $0.seat == s } },id:\.self) {
                        Text($0 + " 席").tag($0)
                    }
                }.frame(width:180)
                Text(invite).textSelection(.enabled).lineSpacing(4).padding(14).frame(maxWidth:.infinity,alignment:.leading)
                    .background(ink.opacity(0.08),in:RoundedRectangle(cornerRadius:10))
                Text("将指令粘贴到已安装技能的 IDE 对话中。每个窗口使用独立席位。").foregroundColor(.secondary).fixedSize(horizontal:false,vertical:true)
                actions(copied ? "已复制" : "复制邀请指令") { m.copy(invite); copied = true }
                    .onChange(of: seat) { _ in copied = false }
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
                Text("关闭窗口后可从菜单栏重新打开。退出界面不会中断 AI 的心跳等待。").font(.callout).foregroundColor(.secondary).fixedSize(horizontal:false,vertical:true)
                HStack {
                    Text("AI Meeting " + (Bundle.main.object(forInfoDictionaryKey:"CFBundleShortVersionString") as? String ?? "")).foregroundColor(.secondary)
                    Spacer()
                    Button("完成") { dismiss() }.keyboardShortcut(.defaultAction)
                }
            }
            if let error = m.error { Text(error).foregroundColor(.red) }
        }.padding(26).frame(width:440).disabled(m.busy)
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
}
