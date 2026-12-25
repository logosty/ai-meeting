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

@MainActor final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate {
    let model = Meeting()
    private var item: NSStatusItem!
    private var window: NSWindow!
    private var polling: Task<Void,Never>?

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
        for (title, selector) in [("打开 AI Meeting", #selector(show)), ("设置…", #selector(preferences)), ("退出 AI Meeting", #selector(quit))] {
            let action = menu.addItem(withTitle: title, action: selector, keyEquivalent: "")
            action.target = self
        }
        item.menu = menu
        show()
    }

    @objc func show() {
        NSApp.activate(ignoringOtherApps: true)
        window.makeKeyAndOrderFront(nil)
        if polling == nil {
            polling = Task { [weak self] in
                await self?.model.refresh(start: true)
                var ticks = 0
                while !Task.isCancelled {
                    try? await Task.sleep(nanoseconds: 1_800_000_000)
                    guard !Task.isCancelled else { return }
                    ticks += 1
                    if self?.window.isVisible == true && self?.window.isMiniaturized == false {
                        let shouldRetry = self?.model.connectionError != nil && ticks % 2 == 0
                        await self?.model.refresh(start: shouldRetry)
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
            VStack(spacing: 0) {
                header
                Divider()
                if let problem = m.connectionError {
                    HStack {
                        Label(problem, systemImage: "exclamationmark.triangle")
                        Spacer()
                        Button("重新连接") { Task { await m.refresh(start:true) } }
                    }.padding(12).background(Color.orange.opacity(0.1))
                }
                if searching {
                    HStack {
                        Image(systemName:"magnifyingglass")
                        TextField("搜索最近 100 条公开消息", text:$m.search).textFieldStyle(.plain)
                        Button("完成") { searching = false; m.search = "" }.buttonStyle(.plain)
                    }.padding(14).background(line.opacity(0.5))
                }
                if m.cleared {
                    HStack {
                        Label("已隐藏清屏前的消息",systemImage:"clock.arrow.circlepath")
                        Spacer()
                        Button("恢复历史") { m.clearScreen(restore:true) }.buttonStyle(.plain).foregroundColor(ink)
                    }.font(.callout).padding(.horizontal,21).padding(.vertical,9).background(ink.opacity(0.06))
                }
                Timeline().id(m.room)
                Composer().padding(.horizontal, 20).padding(.bottom, 18)
            }.frame(minWidth: 500, maxWidth: .infinity, maxHeight: .infinity)
            if details {
                Divider()
                Details().frame(width: 270)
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
            Button { m.panel = .defaults } label: {
                Label("IDE 默认标签",systemImage:"tag").font(.system(size:13,weight:.medium))
                    .frame(maxWidth:.infinity,alignment:.leading).contentShape(Rectangle())
            }.buttonStyle(.plain).padding(.horizontal,21).padding(.vertical,10).disabled(!m.connected)
            Button { m.panel = .presets } label: {
                Label("CLI 模型预设",systemImage:"bolt").font(.system(size:13,weight:.medium))
                    .frame(maxWidth:.infinity,alignment:.leading).contentShape(Rectangle())
            }.buttonStyle(.plain).padding(.horizontal,21).padding(.bottom,12).disabled(!m.connected)
            Divider().padding(.horizontal,14)
            HStack(spacing:8) {
                Circle().fill(m.connected ? mint : Color.orange).frame(width:8,height:8)
                Text(m.connected ? "本地服务在线" : (m.connectionError == nil ? "正在连接" : "连接已断开")).font(.system(size:12)).foregroundColor(.secondary)
                Spacer()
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
                        Text(m.hostName).lineLimit(1).help("主持人 " + m.hostName)
                    }
                }.font(.system(size:12)).foregroundColor(.secondary)
            }.frame(maxWidth:.infinity,alignment:.leading)
            Menu {
                if m.agyAvailable {
                    ForEach(m.cliPresets) { preset in
                        Button(preset.name) {
                            m.spawn(presetId: preset.preset_id)
                        }
                    }
                } else {
                    Text("未检测到 agy 命令")
                }
            } label: {
                ActionLabel(icon:"bolt.fill",title:"唤起 AI")
            }
            .menuStyle(.borderlessButton)
            .menuIndicator(.hidden)
            .fixedSize()
            .help(m.agyAvailable ? "选择 CLI 模型直接唤起并自动分配空席" : "未检测到 agy 命令")
            .disabled(!m.connected || m.busy || m.vacant.isEmpty || !m.agyAvailable || m.cliPresets.isEmpty)
            Button { m.invite() } label: { ActionLabel(icon:"person.badge.plus",title:"邀请 AI") }
                .fixedSize().help("直接复制邀请指令，自动分配席位").disabled(!m.connected || m.vacant.isEmpty)
            Button { searching.toggle(); m.search = "" } label: { Image(systemName:"magnifyingglass") }.help("搜索消息")
            Button { details.toggle() } label: { Image(systemName:"sidebar.right") }.help("显示或隐藏频道详情")
            Button {
                Task {
                    await m.refresh(start:true)
                    if m.connected { m.toast("频道已刷新") }
                }
            } label: { Image(systemName:"arrow.clockwise") }.help("刷新频道")
            Divider().frame(height:18)
            Button { ending = true } label: {
                Label("结束通知",systemImage:"stop.circle").font(.system(size:13,weight:.medium)).fixedSize()
                    .foregroundColor(m.members.isEmpty ? Color.secondary : Color.red)
            }.disabled(m.busy || !m.connected || m.members.isEmpty)
                .help("通知在线成员下线，或强制清场释放所有残留席位")
                .confirmationDialog("结束当前频道协作", isPresented: $ending, titleVisibility: .visible) {
                    Button("仅发送结束通知") {
                        m.perform("end") { result in
                            m.toast("已向 " + String(result.notified?.count ?? 0) + " 位成员发送结束通知")
                        }
                    }
                    Button("强制清场并释放席位", role: .destructive) {
                        m.perform("end", ["force": true]) { result in
                            m.toast("已通知并释放 " + String(result.released ?? 0) + " 个席位")
                        }
                    }
                    Button("取消", role: .cancel) {}
                } message: {
                    Text("「强制清场」会立即下线所有未离席成员（包括心跳超时的残留席位），保留聊天记录。")
                }
        }.font(.system(size:16)).buttonStyle(.plain).padding(.horizontal,22).frame(height:82)
    }
}

struct ChannelRow: View {
    @EnvironmentObject var m: Meeting
    let channel: Room
    private var selected: Bool { channel.id == m.room }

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
                if channel.id != "lobby" {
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
