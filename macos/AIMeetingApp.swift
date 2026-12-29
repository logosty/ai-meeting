import SwiftUI
import AppKit

@main
struct AIMeetingApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) var delegate
    var body: some Scene {
        Settings { EmptyView() }
            .commands {
                CommandGroup(replacing: .appSettings) {
                    Button("设置…") { delegate.show(); delegate.model.panel = .preferences }
                        .keyboardShortcut(",")
                }
                CommandGroup(replacing: .newItem) {
                    Button("新建频道") { delegate.show(); delegate.model.panel = .create }
                        .keyboardShortcut("n")
                }
            }
    }
}

@MainActor final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, NSMenuDelegate {
    let model = Meeting()
    private var item: NSStatusItem!
    private var serviceMenuItem: NSMenuItem!
    private var window: NSWindow!
    private var polling: Task<Void,Never>?
    private var firstOpen = true

    func applicationDidFinishLaunching(_ notification: Notification) {
        signal(SIGPIPE, SIG_IGN)
        NSApp.setActivationPolicy(.regular)
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1140, height: 738),
                          styleMask: [.titled, .closable, .resizable, .miniaturizable, .fullSizeContentView],
                          backing: .buffered, defer: false)
        window.title = "AI Meeting"
        window.titleVisibility = .hidden
        window.titlebarAppearsTransparent = true
        window.isReleasedWhenClosed = false
        window.isMovableByWindowBackground = true
        window.delegate = self
        window.contentView = NSHostingView(rootView: Workspace().environmentObject(model))
        window.minSize = NSSize(width: 990, height: 610)
        window.center()
        window.setFrameAutosaveName("MeetingWorkspace")
        item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        item.button?.image = NSImage(systemSymbolName: "bubble.left.and.bubble.right.fill", accessibilityDescription: "AI Meeting")
        let menu = NSMenu()
        menu.delegate = self
        let openItem = menu.addItem(withTitle: "打开 AI Meeting", action: #selector(show), keyEquivalent: "")
        openItem.target = self
        serviceMenuItem = menu.addItem(withTitle: "停止本地服务", action: #selector(toggleService), keyEquivalent: "")
        serviceMenuItem.target = self
        let prefsItem = menu.addItem(withTitle: "设置…", action: #selector(preferences), keyEquivalent: "")
        prefsItem.target = self
        menu.addItem(NSMenuItem.separator())
        let quitItem = menu.addItem(withTitle: "退出 AI Meeting", action: #selector(quit), keyEquivalent: "")
        quitItem.target = self
        let quitStopItem = menu.addItem(withTitle: "退出并停止服务", action: #selector(quitAndStopService), keyEquivalent: "")
        quitStopItem.target = self
        item.menu = menu
        show()
    }

    func menuWillOpen(_ menu: NSMenu) {
        serviceMenuItem.title = model.connected ? "停止本地服务" : "启动本地服务"
        serviceMenuItem.isEnabled = !model.busy
    }

    @objc func toggleService() {
        if model.connected {
            model.stopService()
        } else {
            model.startService()
        }
    }

    @objc func quitAndStopService() {
        Task {
            if await model.stopServiceAndWait() {
                polling?.cancel()
                NSApp.terminate(nil)
            } else {
                show()
            }
        }
    }

    @objc func show() {
        NSApp.activate(ignoringOtherApps: true)
        window.makeKeyAndOrderFront(nil)
        if polling == nil {
            // 仅首次打开应用允许按需启动，重开窗口和定时重连只探测已有服务。
            let allowStart = firstOpen
            firstOpen = false
            polling = Task { [weak self] in
                await self?.model.refresh(start: allowStart)
                var ticks = 0
                while !Task.isCancelled {
                    try? await Task.sleep(nanoseconds: 1_800_000_000)
                    guard !Task.isCancelled else { return }
                    ticks += 1
                    if self?.window.isVisible == true && self?.window.isMiniaturized == false && self?.model.serviceStopped != true {
                        if self?.model.connectionError != nil && ticks % 2 != 0 { continue }
                        await self?.model.refresh()
                    }
                }
            }
        }
    }

    @objc func preferences() { show(); model.panel = .preferences }
    @objc func quit() { NSApp.terminate(nil) }
    func windowWillClose(_ notification: Notification) { polling?.cancel(); polling = nil }
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool { show(); return true }
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }
}

let ink = Color(red: 0.19, green: 0.39, blue: 0.89)
let mint = Color(red: 0.08, green: 0.67, blue: 0.46)
let line = Color.primary.opacity(0.09)
let paper = Color(nsColor: .textBackgroundColor)

struct ActionLabel: View {
    let icon: String
    let title: String
    var body: some View {
        HStack(spacing: 6) { Image(systemName: icon); Text(title) }
            .font(.system(size: 13, weight: .medium)).padding(.horizontal, 12).frame(height: 32)
            .background(ink.opacity(0.10), in: RoundedRectangle(cornerRadius: 8)).foregroundColor(ink)
    }
}

struct Workspace: View {
    @EnvironmentObject var m: Meeting
    @State private var searching = false
    @State private var details = true
    @State private var ending = false

    var body: some View {
        HStack(spacing: 0) {
            sidebar.frame(width: 213)
            Divider()
            if m.activeSection == .feishu {
                FeishuBotView()
                    .frame(minWidth: 700, maxWidth: .infinity, maxHeight: .infinity)
            } else {
                VStack(spacing: 0) {
                    header
                    Divider()
                    if let problem = m.connectionError {
                        HStack {
                            Label(problem, systemImage: m.serviceStopped ? "pause.circle" : "exclamationmark.triangle")
                            Spacer()
                            if m.serviceStopped {
                                Button("启动服务") { m.startService() }.disabled(m.busy)
                            } else {
                                Button("重新连接") { Task { await m.refresh(start:true) } }
                            }
                        }.padding(12).background(m.serviceStopped ? Color.primary.opacity(0.06) : Color.orange.opacity(0.1))
                    }
                    if searching {
                        HStack {
                            Image(systemName:"magnifyingglass")
                            TextField("搜索最近 100 条公开消息", text:$m.search).textFieldStyle(.plain)
                            Button("完成") { searching = false; m.search = "" }.buttonStyle(.plain)
                        }.padding(14).background(line.opacity(0.5))
                    }
                    if m.cleared {
                        HStack(spacing: 14) {
                            Label("已隐藏清屏前的消息",systemImage:"clock.arrow.circlepath")
                            Spacer()
                            Button("删除历史") { m.purgeHistory() }
                                .buttonStyle(.plain)
                                .foregroundColor(.red)
                                .disabled(m.busy || !m.connected)
                                .help("永久删除清屏前的历史消息，不可恢复")
                            Button("恢复历史") { m.clearScreen(restore:true) }
                                .buttonStyle(.plain)
                                .foregroundColor(ink)
                                .disabled(m.busy || !m.connected)
                        }.font(.callout).padding(.horizontal,21).padding(.vertical,9).background(ink.opacity(0.06))
                    }
                    Timeline().id(m.room)
                    Composer().padding(.horizontal, 20).padding(.bottom, usageMembers.isEmpty ? 18 : 8)
                    if !usageMembers.isEmpty {
                        usageSummaryBar
                            .padding(.horizontal, 22)
                            .padding(.bottom, 10)
                    }
                }.frame(minWidth: 500, maxWidth: .infinity, maxHeight: .infinity)
                if details {
                    Divider()
                    Details().frame(width: 270)
                }
            }
        }
        .background(paper).ignoresSafeArea(.container, edges: .top).tint(ink)
        .overlay(alignment:.top) {
            if let note = m.notice {
                Text(note).foregroundColor(.white).padding(.horizontal, 15).padding(.vertical, 9)
                    .background(Color.black.opacity(0.84), in: Capsule()).padding(.top, 78).allowsHitTesting(false)
            }
        }
        .sheet(item: $m.panel) { panel in PanelView(panel: panel).environmentObject(m) }
        .alert("操作未完成", isPresented: Binding(get:{ m.error != nil && m.panel == nil }, set:{ if !$0 { m.error = nil } })) {
            Button("好") { m.error = nil }
        } message: { Text(m.error ?? "") }
    }

    var sidebar: some View {
        VStack(alignment:.leading,spacing: 0) {
            HStack(spacing: 10) {
                Image(nsImage: NSApp.applicationIconImage).resizable().frame(width: 39, height: 39)
                Text("AI Meeting").font(.system(size: 18,weight:.bold))
            }.padding(.top, 40).padding(.horizontal, 15)
            HStack {
                Text("频道").font(.system(size:12, weight:.semibold)).foregroundColor(.secondary)
                Spacer()
                Button { m.panel = .create } label: { Image(systemName:"plus").frame(width:22,height:22) }
                    .buttonStyle(.plain).help("新建频道 ⌘N")
            }.padding(.horizontal,20).padding(.top,28).padding(.bottom,8)
            ScrollView {
                VStack(spacing: 4) {
                    ForEach(m.rooms) { room in
                        ChannelRow(channel:room)
                    }
                }.padding(.horizontal,11)
            }
            Button { m.openFeishuSection() } label: {
                HStack(spacing: 8) {
                    Label("飞书 Bot", systemImage: "paperplane.circle.fill")
                        .font(.system(size: 13, weight: m.activeSection == .feishu ? .semibold : .medium))
                    Spacer(minLength: 4)
                    Circle()
                        .fill(feishuDotColor)
                        .frame(width: 7, height: 7)
                }
                .padding(.horizontal, 10)
                .frame(height: 34)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(m.activeSection == .feishu ? ink.opacity(0.14) : Color.clear, in: RoundedRectangle(cornerRadius: 8))
                .foregroundColor(m.activeSection == .feishu ? ink : .primary)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .padding(.horizontal, 11)
            .padding(.top, 6)
            .padding(.bottom, 4)
            .help("切换到飞书 Bot 配置、路由与消息日志")
            Button { m.panel = .defaults } label: {
                Label("IDE 默认标签",systemImage:"tag").font(.system(size:13,weight:.medium))
                    .frame(maxWidth:.infinity,alignment:.leading).contentShape(Rectangle())
            }.buttonStyle(.plain).padding(.horizontal,21).padding(.vertical,10).disabled(!m.connected)
            Button { m.panel = .presets } label: {
                Label("CLI 模型预设",systemImage:"bolt").font(.system(size:13,weight:.medium))
                    .frame(maxWidth:.infinity,alignment:.leading).contentShape(Rectangle())
            }.buttonStyle(.plain).padding(.horizontal,21).padding(.bottom,10).disabled(!m.connected)
            HStack(spacing:6) {
                Button { pickGlobalWorkspace() } label: {
                    HStack(spacing:6) {
                        Label("默认工作区",systemImage:"folder").font(.system(size:13,weight:.medium))
                        Spacer(minLength:4)
                        if !m.globalWorkspacePath.isEmpty {
                            Text((m.globalWorkspacePath as NSString).lastPathComponent)
                                .font(.caption)
                                .foregroundColor(.secondary)
                                .lineLimit(1)
                                .truncationMode(.middle)
                        }
                    }
                    .frame(maxWidth:.infinity,alignment:.leading)
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .help(m.globalWorkspacePath.isEmpty ? "设置所有频道继承的默认工作区" : "当前默认工作区：\(m.globalWorkspacePath)")
                .disabled(!m.connected || m.busy)
                if !m.globalWorkspacePath.isEmpty {
                    Button { m.setGlobalWorkspace("") } label: {
                        Image(systemName:"xmark.circle").font(.system(size:11)).foregroundColor(.secondary)
                    }.buttonStyle(.plain).help("清空默认工作区").disabled(!m.connected || m.busy)
                }
            }.padding(.horizontal,21).padding(.bottom,12)
            Divider().padding(.horizontal,14)
            HStack(spacing:8) {
                Circle().fill(m.connected ? mint : (m.serviceStopped ? Color.gray : Color.orange)).frame(width:8,height:8)
                Text(m.connected ? "本地服务在线" : (m.serviceStopped ? "本地服务已停止" : (m.connectionError == nil ? "正在连接" : "连接已断开")))
                    .font(.system(size:12)).foregroundColor(.secondary).lineLimit(1)
                Spacer(minLength:4)
                if m.connected {
                    Button { m.stopService() } label: {
                        Image(systemName:"stop.circle").font(.system(size:15)).foregroundColor(.secondary)
                    }.buttonStyle(.plain).help("停止本地服务（同时关闭所有托管 CLI）").disabled(m.busy)
                } else {
                    Button { m.startService() } label: {
                        Image(systemName:"play.circle.fill").font(.system(size:15)).foregroundColor(mint)
                    }.buttonStyle(.plain).help("启动本地服务").disabled(m.busy)
                }
                Button { m.panel = .preferences } label: { Image(systemName:"gearshape").font(.system(size:16)) }
                    .buttonStyle(.plain).help("设置 ⌘,")
            }.padding(20)
        }.background(Color(nsColor:.controlBackgroundColor).overlay(ink.opacity(0.045)))
    }

    var header: some View {
        HStack(spacing:12) {
            VStack(alignment:.leading,spacing:4) {
                Text(m.title).font(.system(size:19,weight:.semibold)).lineLimit(1).help(m.title)
                HStack(spacing:6) {
                    Text("频道 \(m.room)  ·  \(m.online.count) 人在线").fixedSize()
                    if !m.host.isEmpty {
                        Image(systemName:"crown.fill").foregroundColor(.orange)
                        if let member = m.hostMember,
                           let ide = IdeKind.detect(tool: member.managed?.tool, displayName: member.display_name) {
                            HStack(spacing: 4) {
                                Text("\(m.host) ·")
                                IdeIconBadge(ide: ide, size: 13)
                                Text(ide.shortDisplayName(member.display_name) + (member.active ? "" : "（离线）"))
                            }
                            .lineLimit(1).help("主持人 " + m.hostName)
                        } else {
                            Text(m.hostName).lineLimit(1).help("主持人 " + m.hostName)
                        }
                    }
                }.font(.system(size:12)).foregroundColor(.secondary)
            }.frame(maxWidth:.infinity,alignment:.leading)
            Menu {
                if m.anyToolAvailable {
                    ForEach(m.presetsByTool, id: \.tool) { group in
                        Section(group.available ? group.label : "\(group.label)（未安装）") {
                            ForEach(group.presets) { preset in
                                Button(m.quotaMenuTitle(preset)) {
                                    m.spawn(presetId: preset.preset_id)
                                }
                                .disabled(!group.available)
                            }
                        }
                    }
                } else {
                    Text("未检测到可用的 CLI 工具")
                }
            } label: {
                ActionLabel(icon:"bolt.fill",title:"唤起 AI")
            }
            .menuStyle(.borderlessButton)
            .menuIndicator(.hidden)
            .fixedSize()
            .task(id: m.connected) {
                if m.connected { m.refreshQuotas() }
            }
            .onHover { if $0 { m.refreshQuotas() } }
            .help(m.anyToolAvailable ? "选择 CLI 模型直接唤起并自动分配空席" : "未检测到可用的 CLI 工具（agy / codex / kiro-cli / traecli）")
            .disabled(!m.connected || m.busy || m.vacant.isEmpty || !m.anyToolAvailable || m.availablePresets.isEmpty)
            Button { m.invite() } label: { ActionLabel(icon:"person.badge.plus",title:"邀请 AI") }
                .fixedSize().help("直接复制邀请指令，自动分配席位").disabled(!m.connected || m.vacant.isEmpty)
            Button { searching.toggle(); m.search = "" } label: { Image(systemName:"magnifyingglass") }.help("搜索消息")
            Button { details.toggle() } label: { Image(systemName:"sidebar.right") }.help("显示或隐藏频道详情")
            Button {
                Task {
                    await m.refresh()
                    if m.connected { m.toast("频道已刷新") }
                }
            } label: { Image(systemName:"arrow.clockwise") }.help("刷新频道")
            Divider().frame(height:18)
            Button { ending = true } label: {
                Label("结束通知",systemImage:"stop.circle").font(.system(size:13,weight:.medium)).fixedSize()
                    .foregroundColor(m.members.isEmpty ? Color.secondary : Color.red)
            }.disabled(m.busy || !m.connected || (m.members.isEmpty && m.jobs.isEmpty))
                .help("通知成员下线，或强制清场并取消未完成任务")
                .confirmationDialog("结束当前频道协作", isPresented: $ending, titleVisibility: .visible) {
                    Button("仅发送结束通知") {
                        m.perform("end") { result in
                            m.toast("已向 " + String(result.notified?.count ?? 0) + " 位成员发送结束通知")
                        }
                    }
                    Button("强制清场并释放席位", role: .destructive) {
                        m.perform("end", ["force": true]) { result in
                            m.toast("已取消未完成任务，释放 " + String(result.released ?? 0) + " 个席位")
                        }
                    }
                    Button("取消", role: .cancel) {}
                } message: {
                    Text("「强制清场」会取消当前频道所有未完成任务，释放全部席位，保留聊天记录。")
                }
        }.font(.system(size:16)).buttonStyle(.plain).padding(.horizontal,22).frame(height:82)
    }

    private var usageMembers: [(member: Member, usage: UsageInfo)] {
        m.online.compactMap { member in
            guard let usage = member.managed?.usage, usage.hasData else { return nil }
            return (member, usage)
        }
    }

    private var usageSummaryBar: some View {
        HStack(spacing: 8) {
            HStack(spacing: 4) {
                Image(systemName: "sparkles")
                    .font(.system(size: 10))
                Text("本会话消耗")
                    .font(.system(size: 11, weight: .medium))
            }
            .foregroundColor(.secondary)
            .fixedSize()
            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: 6) {
                    ForEach(usageMembers, id: \.member.seat) { item in
                        let skipCount = item.usage.skip_turns ?? 0
                        let skipSuffix = skipCount > 0 ? " (\(skipCount)跳过)" : ""
                        Text("\(item.member.seat) · \(item.usage.compactText)\(skipSuffix)")
                            .font(.system(size: 10.5, design: .monospaced))
                            .foregroundColor(.secondary)
                            .padding(.horizontal, 7)
                            .padding(.vertical, 2)
                            .background(Color.primary.opacity(0.05), in: Capsule())
                            .help("\(item.member.seat) \(item.member.display_name)：\(item.usage.detailTooltip)")
                    }
                }
            }
        }
    }

    private var feishuDotColor: Color {
        guard let st = m.feishuStatus else { return .gray.opacity(0.5) }
        if st.ready { return mint }
        if st.running { return .orange }
        return .gray.opacity(0.5)
    }

    private func pickGlobalWorkspace() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        panel.prompt = "设为默认工作区"
        if !m.globalWorkspacePath.isEmpty {
            panel.directoryURL = URL(fileURLWithPath: m.globalWorkspacePath)
        }
        if panel.runModal() == .OK, let url = panel.url {
            m.setGlobalWorkspace(url.path)
        }
    }
}

struct ChannelRow: View {
    @EnvironmentObject var m: Meeting
    let channel: Room
    private var selected: Bool { m.activeSection == .chat && channel.id == m.room }

    var body: some View {
        HStack(spacing:5) {
            if let seconds = m.countdown[channel.id] {
                VStack(alignment:.leading,spacing:3) {
                    Text("#\(channel.id) · \(channel.name)").fontWeight(.medium).lineLimit(1)
                    Text(seconds > 0 ? "\(seconds) 秒后删除记录" : "正在删除").font(.caption).foregroundColor(.secondary)
                }
                Spacer(minLength:0)
                Button("撤销") { m.undoDelete(channel.id) }
                    .buttonStyle(.plain).foregroundColor(ink).disabled(seconds == 0)
            } else {
                Button { m.select(channel.id) } label: {
                    HStack(spacing:7) {
                        Text("#" + channel.id).font(.system(size:12, weight:.medium, design:.monospaced))
                            .foregroundColor(selected ? ink : .secondary).fixedSize()
                        Text(channel.name).lineLimit(1).font(.system(size:14,weight:selected ? .semibold : .regular))
                        Spacer(minLength:0)
                        if channel.active_threads > 0 {
                            Text("\(channel.active_threads)").font(.caption).foregroundColor(ink)
                                .help("进行中的任务")
                        }
                    }.frame(maxHeight:.infinity).contentShape(Rectangle())
                }.buttonStyle(.plain).foregroundColor(selected ? ink : .primary)
                    .help("#\(channel.id) · \(channel.name)")
                if channel.id != "lobby" && channel.id != "bot" {
                    Button { m.delete(channel) } label: {
                        Image(systemName:"trash").font(.system(size:13)).frame(width:23,height:30)
                            .contentShape(Rectangle())
                    }.buttonStyle(.plain).foregroundColor(.secondary).disabled(!m.connected || m.busy)
                        .help("删除频道 #\(channel.id) 及记录，10 秒内可撤销")
                }
            }
        }.padding(.horizontal,9).frame(height:45)
            .background(selected ? ink.opacity(0.12) : Color.clear,in:RoundedRectangle(cornerRadius:9))
    }
}
