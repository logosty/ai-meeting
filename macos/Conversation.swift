import AppKit
import SwiftUI

struct ComposerEditor: NSViewRepresentable {
    @Binding var text: String
    var onSubmit: () -> Void

    func makeCoordinator() -> Coordinator { Coordinator(self) }

    func makeNSView(context: Context) -> NSScrollView {
        let scroll = NSScrollView()
        scroll.drawsBackground = false
        scroll.hasVerticalScroller = true
        scroll.autohidesScrollers = true
        scroll.borderType = .noBorder

        let tv = NSTextView()
        tv.delegate = context.coordinator
        tv.isRichText = false
        tv.importsGraphics = false
        tv.allowsUndo = true
        tv.drawsBackground = false
        tv.backgroundColor = .clear
        tv.font = .systemFont(ofSize: 14)
        tv.textColor = .labelColor
        tv.isAutomaticQuoteSubstitutionEnabled = false
        tv.isAutomaticDashSubstitutionEnabled = false
        tv.textContainerInset = NSSize(width: 0, height: 2)
        tv.textContainer?.lineFragmentPadding = 0
        tv.textContainer?.widthTracksTextView = true
        tv.isVerticallyResizable = true
        tv.isHorizontallyResizable = false
        tv.autoresizingMask = [.width]
        tv.string = text

        scroll.documentView = tv
        return scroll
    }

    func updateNSView(_ scroll: NSScrollView, context: Context) {
        context.coordinator.parent = self
        guard let tv = scroll.documentView as? NSTextView else { return }
        if !tv.hasMarkedText() && tv.string != text {
            tv.string = text
        }
    }

    final class Coordinator: NSObject, NSTextViewDelegate {
        var parent: ComposerEditor
        init(_ parent: ComposerEditor) { self.parent = parent }

        func textDidChange(_ notification: Notification) {
            guard let tv = notification.object as? NSTextView, !tv.hasMarkedText() else { return }
            parent.text = tv.string
        }

        func textView(_ textView: NSTextView, doCommandBy selector: Selector) -> Bool {
            guard selector == #selector(NSResponder.insertNewline(_:)),
                  !textView.hasMarkedText() else {
                return false
            }
            let flags = NSApp.currentEvent?.modifierFlags ?? []
            if flags.contains(.shift) || flags.contains(.option) {
                return false
            }
            parent.onSubmit()
            return true
        }
    }
}

struct Avatar: View {
    let seat: String
    var ide: IdeKind? = nil
    var body: some View {
        let color = seatColor(seat)
        if let ide, let img = ide.icon {
            Image(nsImage: img)
                .resizable()
                .interpolation(.high)
                .aspectRatio(contentMode: .fit)
                .frame(width: 34, height: 34)
                .shadow(color: .black.opacity(0.10), radius: 1.5, y: 0.5)
                .overlay(alignment: .bottomTrailing) {
                    if !seat.isEmpty && seat != "AI" {
                        Text(seat)
                            .font(.system(size: 9.5, weight: .bold, design: .rounded))
                            .foregroundColor(.white)
                            .frame(width: 15, height: 15)
                            .background(color, in: Circle())
                            .overlay(Circle().stroke(paper, lineWidth: 1.5))
                            .offset(x: 3, y: 3)
                    }
                }
        } else {
            Text(seat).font(.system(size: 14, weight: .bold, design:.rounded))
                .foregroundColor(color).frame(width:34,height:34)
                .background(color.opacity(0.13), in: RoundedRectangle(cornerRadius:11))
        }
    }
}

struct Timeline: View {
    private struct BottomAnchorKey: PreferenceKey {
        static let defaultValue: CGFloat = 0
        static func reduce(value: inout CGFloat, nextValue: () -> CGFloat) { value = nextValue() }
    }

    @EnvironmentObject var m: Meeting
    @State private var follow = true
    @State private var lockBottom = false
    @State private var pendingScroll = false
    var visible: [Message] {
        m.search.isEmpty ? m.messages : m.messages.filter {
            $0.content.localizedCaseInsensitiveContains(m.search) || $0.from.localizedCaseInsensitiveContains(m.search)
        }
    }

    var body: some View {
        Group {
            if m.snapshot == nil {
                if m.connectionError == nil { ProgressView() } else { Text("暂时无法读取消息").foregroundColor(.secondary) }
            } else if m.messages.isEmpty && m.cleared {
                Label("清屏后暂无新消息",systemImage:"bubble.left").foregroundColor(.secondary)
            } else if m.messages.isEmpty {
                welcome
            } else if visible.isEmpty {
                Label("未找到匹配消息", systemImage:"magnifyingglass").foregroundColor(.secondary)
            } else {
                ScrollViewReader { proxy in
                    GeometryReader { viewport in
                        ScrollView {
                            // 消息上限 100 条，使用 VStack 一次性布局，避免 LazyVStack 长文本测量引发的布局反馈循环
                            VStack(spacing: 18) {
                                if m.messages.count == 100 { Text("最近 100 条公开消息").font(.caption).foregroundColor(.secondary) }
                                ForEach(visible) { message in
                                    Bubble(message:message)
                                }
                                Color.clear.frame(height:1).id("bottom")
                                    .background(GeometryReader { geo in
                                        Color.clear.preference(key: BottomAnchorKey.self, value: geo.frame(in: .named("timeline")).maxY)
                                    })
                            }.padding(.horizontal,22).padding(.vertical,16)
                        }
                        .coordinateSpace(name: "timeline")
                        .onPreferenceChange(BottomAnchorKey.self) { bottomY in
                            // 按实际视口判断底部是否可见（增加容差避免长消息布局微抖误判）
                            guard !pendingScroll else { return }
                            let visible = bottomY <= viewport.size.height + 24
                            if visible != follow { follow = visible }
                        }
                        .onAppear { scrollToBottom(proxy) }
                        .onChange(of:m.messages.last?.seq) { _ in
                            guard lockBottom || follow || m.messages.last?.mine == true else { return }
                            scrollToBottom(proxy)
                        }
                        .onChange(of:m.messages.count) { _ in
                            guard lockBottom else { return }
                            scrollToBottom(proxy)
                        }
                        .overlay(alignment:.bottomTrailing) {
                            HStack(spacing: 6) {
                                Button {
                                    lockBottom.toggle()
                                    if lockBottom { scrollToBottom(proxy) }
                                } label: {
                                    HStack(spacing: 4) {
                                        Image(systemName: "arrow.down.to.line")
                                            .font(.system(size: 11, weight: .semibold))
                                        Text("保持最新")
                                            .font(.system(size: 11, weight: .medium))
                                    }
                                    .padding(.horizontal, 9)
                                    .frame(height: 28)
                                    .foregroundColor(lockBottom ? .white : .secondary)
                                    .background {
                                        if lockBottom {
                                            Capsule().fill(ink)
                                        } else {
                                            Capsule().fill(.regularMaterial)
                                        }
                                    }
                                    .overlay(
                                        Capsule().stroke(lockBottom ? ink.opacity(0.2) : Color.primary.opacity(0.12), lineWidth: 0.5)
                                    )
                                }
                                .buttonStyle(.plain)
                                .help(lockBottom ? "已开启自动滚动到最新消息（点击关闭）" : "开启后收到新消息自动滚到最新位置")
                                if !lockBottom && !follow {
                                    Button { scrollToBottom(proxy) } label: {
                                        Image(systemName:"arrow.down")
                                            .frame(width:28,height:28)
                                            .background(.regularMaterial, in:Circle())
                                            .overlay(Circle().stroke(Color.primary.opacity(0.12), lineWidth: 0.5))
                                    }
                                    .buttonStyle(.plain)
                                    .help("回到最新消息")
                                }
                            }
                            .padding(10)
                        }
                    }
                }
            }
        }.frame(maxWidth:.infinity, maxHeight:.infinity)
    }

    // 延迟到布局完成后再滚动到底部，避免在布局过程中重入
    private func scrollToBottom(_ proxy: ScrollViewProxy) {
        follow = true
        pendingScroll = true
        DispatchQueue.main.async {
            proxy.scrollTo("bottom", anchor: .bottom)
            DispatchQueue.main.async { pendingScroll = false }
        }
    }

    var welcome: some View {
        VStack(spacing: 14) {
            Image(nsImage:NSApp.applicationIconImage).resizable().frame(width:82,height:82)
            Text("邀请 AI 加入频道").font(.system(size:22, weight:.semibold))
            Text("复制邀请指令，粘贴到各个 IDE 的 AI 对话中。\n成员入席后，就能在这里聊天和分配任务。")
                .foregroundColor(.secondary).font(.system(size:14)).lineSpacing(4).multilineTextAlignment(.center)
            Button { m.invite() } label: {
                Label("复制邀请指令",systemImage:"doc.on.doc").font(.system(size:14, weight:.medium))
                    .foregroundColor(.white).padding(.horizontal,20).frame(height:39)
                    .background(ink, in:RoundedRectangle(cornerRadius:10))
            }.buttonStyle(.plain).padding(.top,7).disabled(m.vacant.isEmpty)
        }.padding(20)
    }
}

struct Bubble: View {
    let message: Message
    @EnvironmentObject var m: Meeting
    @State private var copied = false
    @State private var hoveringCopy = false
    private var seatLabel: String { message.seat.flatMap { $0.isEmpty ? nil : $0 } ?? "AI" }
    private var detectedIde: IdeKind? {
        if let ide = IdeKind.detect(tool: nil, displayName: message.from) {
            return ide
        }
        // 仅在当前席位成员名仍与历史消息一致时回退 tool 字段，避免席位换人后误标
        if let seat = message.seat,
           let member = m.members.first(where: { $0.seat == seat && $0.display_name == message.from }) {
            return IdeKind.detect(tool: member.managed?.tool, displayName: message.from)
        }
        return nil
    }
    var body: some View {
        let ide = detectedIde
        Group {
            if message.type == "SYSTEM" || (message.from == "SYSTEM" && (message.seat ?? "").isEmpty) {
                Text("#\(message.seq)  \(message.content)").font(.system(size:12)).multilineTextAlignment(.center)
                    .foregroundColor(.secondary).textSelection(.enabled)
            } else {
                HStack(alignment:.top, spacing:10) {
                    if message.mine { Spacer(minLength:40) }
                    else {
                        Avatar(seat: seatLabel, ide: ide)
                            .help(ide.map { "\($0.label) · \(seatLabel) 席" } ?? seatLabel)
                    }
                    VStack(alignment: message.mine ? .trailing : .leading, spacing:6) {
                        HStack(spacing:8) {
                            Text(ide?.shortDisplayName(message.from) ?? message.from)
                                .font(.system(size:13,weight:.semibold))
                                .help(message.from)
                            if message.type == "PROGRESS" { Text("进度").font(.caption).foregroundColor(.secondary) }
                            if message.type == "RESULT" { Text("交付结果").font(.caption).foregroundColor(mint) }
                            if let targets = message.target_seats, !targets.isEmpty {
                                Text(targets.map { "@\($0)" }.joined(separator: " "))
                                    .font(.system(size:11, weight:.medium))
                                    .foregroundColor(ink)
                                    .padding(.horizontal,6).padding(.vertical,1)
                                    .background(ink.opacity(0.11), in: Capsule())
                            }
                            Text("#\(message.seq)").font(.system(size:11, design:.monospaced)).foregroundColor(.secondary)
                            Text(message.time).font(.system(size:11)).foregroundColor(.secondary)
                        }
                        Group {
                            if message.mine {
                                Text(message.content).font(.system(size:14)).lineSpacing(4)
                                    .textSelection(.enabled).fixedSize(horizontal:false,vertical:true)
                            } else {
                                MarkdownView(content: message.content)
                            }
                        }
                        .padding(.horizontal,13).padding(.vertical,10)
                        .background(message.mine ? ink.opacity(0.12) : Color.primary.opacity(0.055),in:RoundedRectangle(cornerRadius:12))
                        HStack(spacing: 8) {
                            if !message.mine, let usage = message.usage, usage.hasData {
                                HStack(spacing: 4) {
                                    Image(systemName: "sparkles")
                                        .font(.system(size: 9))
                                    Text(usage.compactText)
                                        .font(.system(size: 10.5, design: .monospaced))
                                }
                                .foregroundColor(.secondary.opacity(0.75))
                                .help(usage.detailTooltip)
                            }
                            copyButton
                        }
                        .padding(.leading, message.mine ? 0 : 4)
                        .padding(.trailing, message.mine ? 4 : 0)
                    }
                    if !message.mine { Spacer(minLength:28) }
                }
            }
        }.contextMenu {
            Button("复制消息") { m.copy(message.content) }
            if let seat = message.seat, m.online.contains(where: { $0.seat == seat }) {
                Button("指定给 \(seat) 席") { m.draft.target = seat }
            }
        }
    }

    private var copyButton: some View {
        Button {
            m.copy(message.content)
            copied = true
            DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) {
                copied = false
            }
        } label: {
            Image(systemName: copied ? "checkmark" : "doc.on.doc")
                .font(.system(size: 11))
                .foregroundColor(copied ? mint : .secondary.opacity(hoveringCopy ? 0.95 : 0.55))
                .padding(4)
                .background(
                    hoveringCopy ? Color.primary.opacity(0.06) : Color.clear,
                    in: RoundedRectangle(cornerRadius: 5)
                )
        }
        .buttonStyle(.plain)
        .onHover { hoveringCopy = $0 }
        .help(copied ? "已复制" : "复制消息内容")
    }
}

struct Composer: View {
    @EnvironmentObject var m: Meeting
    @FocusState private var typing: Bool
    var canSend: Bool {
        m.connected && !m.busy && !m.draft.text.trimmingCharacters(in:.whitespacesAndNewlines).isEmpty
            && (m.draft.strategy != .append || !m.draft.target.isEmpty)
    }

    private var strategyMenu: some View {
        Menu {
            ForEach(SendStrategy.allCases, id: \.self) { strategy in
                if !strategy.requiresManagedSeat || m.draft.mode != .chat {
                    Button {
                        m.draft.strategy = strategy
                        typing = true
                    } label: {
                        Label(strategy.title(for: m.draft.mode),
                              systemImage: strategy == m.draft.strategy ? "checkmark" : "circle")
                    }
                }
            }
        } label: {
            Text(m.draft.strategy.title(for: m.draft.mode))
                .foregroundColor(m.draft.strategy == .replace ? .red : ink)
        }
        .menuStyle(.borderlessButton)
        .fixedSize()
        .disabled(m.busy)
        .help(m.draft.strategy.hint(for: m.draft.mode))
    }

    private var strategyHint: String {
        let strategy = m.draft.strategy
        if strategy == .append && m.draft.target.isEmpty { return "请先选择一个席位，再追加要求" }
        if strategy.requiresManagedSeat {
            return strategy.hint(for: m.draft.mode) + "（仅限托管席位）"
        }
        return strategy.hint(for: m.draft.mode)
    }

    func recipient(_ seat: String, _ title: String, ide: IdeKind? = nil, tooltip: String? = nil) -> some View {
        Button { m.draft.target = seat } label: {
            Group {
                if let ide {
                    HStack(spacing: 4) {
                        Text("\(seat) ·")
                        IdeIconBadge(ide: ide, size: 13)
                        Text(title)
                    }
                } else {
                    Text(title)
                }
            }
            .font(.system(size:12,weight:.medium)).lineLimit(1).padding(.horizontal,9).frame(height:23)
            .foregroundColor(m.draft.target == seat ? ink : .secondary)
            .background(m.draft.target == seat ? ink.opacity(0.11) : Color.primary.opacity(0.045),in:Capsule())
        }.buttonStyle(.plain)
        .help(tooltip ?? title)
    }
    var body: some View {
        VStack(alignment:.leading, spacing:10) {
            HStack(spacing:3) {
                ForEach(Mode.allCases,id:\.self) { mode in
                    Button {
                        if mode != m.draft.mode {
                            m.draft.mode = mode
                            m.draft.strategy = .queue
                        }
                        typing = true
                    } label: {
                        HStack(spacing:4) {
                            Image(systemName:mode.icon)
                            Text(mode.title)
                        }.font(.system(size:13,weight:.medium)).fixedSize().padding(.horizontal,7).frame(height:29)
                            .foregroundColor(m.draft.mode == mode ? ink : .secondary)
                            .background(m.draft.mode == mode ? ink.opacity(0.11) : Color.clear,in:RoundedRectangle(cornerRadius:7))
                            .contentShape(Rectangle())
                    }
                }
                Spacer(minLength:0)
                Button { m.clearScreen() } label: {
                    Label("清屏",systemImage:"eraser").fixedSize().foregroundColor(.secondary)
                }.disabled(m.messages.isEmpty || !m.connected || m.busy).help("隐藏已显示的消息，保留任务和历史")
            }.buttonStyle(.plain)
            if !m.online.isEmpty || !m.draft.target.isEmpty {
                HStack(spacing:6) {
                    Image(systemName:"at").foregroundColor(.secondary)
                    recipient("", "全体")
                    ScrollView(.horizontal,showsIndicators:false) {
                        HStack(spacing:6) {
                            ForEach(m.online) { member in
                                let ide = IdeKind.detect(tool: member.managed?.tool, displayName: member.display_name)
                                let title = ide.map { $0.shortDisplayName(member.display_name) } ?? (member.seat + " · " + member.display_name)
                                recipient(member.seat, title, ide: ide, tooltip: "\(member.seat) · \(member.display_name)")
                            }
                            if !m.draft.target.isEmpty && !m.online.contains(where: { $0.seat == m.draft.target }) {
                                Text("\(m.draft.target) 席已离线").foregroundColor(.orange)
                            }
                        }
                    }.frame(height:25)
                }
            }
            if m.draft.strategy != .queue {
                Text(strategyHint).font(.caption)
                    .foregroundColor(m.draft.strategy == .replace ? .red : .secondary)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
            if m.draft.mode == .review && m.draft.strategy != .append {
                TextField("审查路径（可选）",text:$m.draft.path).textFieldStyle(.roundedBorder)
            }
            ZStack(alignment: .topLeading) {
                if m.draft.text.isEmpty {
                    Text(m.draft.strategy == .append ? "输入当前任务的补充要求" :
                        (m.draft.mode == .chat ? "输入消息，使用 @A 提醒指定成员" : "输入\(m.draft.mode.title)任务的目标和要求"))
                        .font(.system(size: 14))
                        .foregroundColor(.secondary.opacity(0.65))
                        .padding(.top, 2)
                        .allowsHitTesting(false)
                }
                ComposerEditor(text: $m.draft.text) {
                    if canSend { m.send() }
                }
                .frame(minHeight: 44, maxHeight: 112)
                .focused($typing)
            }
            HStack(spacing:12) {
                Text("↵ 发送 · ⇧↵ 换行").font(.system(size:11)).foregroundColor(.secondary)
                Spacer()
                strategyMenu
                Button { m.send(); typing = true } label: {
                    Label(m.draft.mode == .chat || m.draft.strategy == .append ? "发送" : "派发", systemImage:"paperplane.fill")
                        .font(.system(size:13,weight:.semibold)).foregroundColor(.white)
                        .padding(.horizontal,14).frame(height:32).background(ink.opacity(canSend ? 1 : 0.45),in:RoundedRectangle(cornerRadius:8))
                }.buttonStyle(.plain).keyboardShortcut(.return,modifiers:.command).disabled(!canSend)
            }
        }.padding(14).background(paper,in:RoundedRectangle(cornerRadius:14))
        .overlay(RoundedRectangle(cornerRadius:14).stroke(typing ? ink.opacity(0.6) : Color.primary.opacity(0.16)))
        .shadow(color:.black.opacity(0.045),radius:6,y:2)
    }
}
