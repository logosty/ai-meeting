import SwiftUI

struct Avatar: View {
    let seat: String
    var body: some View {
        let colors = [ink, .purple, .teal, .orange, .pink]
        let color = colors[max(0,Int(seat.utf8.first ?? 65)-65) % colors.count]
        Text(seat).font(.system(size: 14, weight: .bold, design:.rounded))
            .foregroundColor(color).frame(width:34,height:34)
            .background(color.opacity(0.13), in: RoundedRectangle(cornerRadius:11))
    }
}

struct Timeline: View {
    @EnvironmentObject var m: Meeting
    @State private var follow = true
    var visible: [Message] {
        m.search.isEmpty ? m.messages : m.messages.filter {
            $0.content.localizedCaseInsensitiveContains(m.search) || $0.from.localizedCaseInsensitiveContains(m.search)
        }
    }

    var body: some View {
        Group {
            if m.snapshot == nil {
                if m.connectionError == nil { ProgressView() } else { Text("暂时无法读取消息").foregroundColor(.secondary) }
            } else if m.messages.isEmpty {
                welcome
            } else if visible.isEmpty {
                Label("未找到匹配消息", systemImage:"magnifyingglass").foregroundColor(.secondary)
            } else {
                ScrollViewReader { proxy in
                    ScrollView {
                        LazyVStack(spacing: 18) {
                            if m.messages.count == 100 { Text("最近 100 条公开消息").font(.caption).foregroundColor(.secondary) }
                            ForEach(visible) { message in
                                Bubble(message:message)
                            }
                            Color.clear.frame(height:1).id("bottom").onAppear { follow = true }.onDisappear { follow = false }
                        }.padding(.horizontal,22).padding(.vertical,16)
                    }
                    .onAppear { proxy.scrollTo("bottom",anchor:.bottom) }
                    .onChange(of:m.messages.last?.seq) { _ in
                        if follow || m.messages.last?.mine == true { proxy.scrollTo("bottom",anchor:.bottom) }
                    }
                    .overlay(alignment:.bottomTrailing) {
                        if !follow {
                            Button { proxy.scrollTo("bottom",anchor:.bottom) } label: {
                                Image(systemName:"arrow.down").frame(width:30,height:30).background(.regularMaterial, in:Circle())
                            }.buttonStyle(.plain).padding(10).help("回到最新消息")
                        }
                    }
                }
            }
        }.frame(maxWidth:.infinity, maxHeight:.infinity)
    }

    var welcome: some View {
        VStack(spacing: 14) {
            Image(nsImage:NSApp.applicationIconImage).resizable().frame(width:82,height:82)
            Text("邀请 AI 加入频道").font(.system(size:22, weight:.semibold))
            Text("复制邀请指令，粘贴到各个 IDE 的 AI 对话中。\n成员入席后，就能在这里聊天和分配任务。")
                .foregroundColor(.secondary).font(.system(size:14)).lineSpacing(4).multilineTextAlignment(.center)
            Button { m.copy(m.invitation,"邀请指令已复制，粘贴到 IDE 对话中即可") } label: {
                Label("复制邀请指令",systemImage:"doc.on.doc").font(.system(size:14, weight:.medium))
                    .foregroundColor(.white).padding(.horizontal,20).frame(height:39)
                    .background(ink, in:RoundedRectangle(cornerRadius:10))
            }.buttonStyle(.plain).padding(.top,7)
        }.padding(20)
    }
}

struct Bubble: View {
    let message: Message
    @EnvironmentObject var m: Meeting
    var body: some View {
        Group {
            if message.type == "SYSTEM" || (message.from == "SYSTEM" && (message.seat ?? "").isEmpty) {
                Text(message.content).font(.system(size:12)).multilineTextAlignment(.center)
                    .foregroundColor(.secondary).textSelection(.enabled)
            } else {
                HStack(alignment:.top, spacing:10) {
                    if message.mine { Spacer(minLength:40) }
                    else { Avatar(seat: message.seat.flatMap { $0.isEmpty ? nil : $0 } ?? "AI") }
                    VStack(alignment: message.mine ? .trailing : .leading, spacing:6) {
                        HStack(spacing:8) {
                            Text(message.from).font(.system(size:13,weight:.semibold))
                            if message.type == "RESULT" { Text("交付结果").font(.caption).foregroundColor(mint) }
                            Text(message.time).font(.system(size:11)).foregroundColor(.secondary)
                        }
                        Text(message.content).font(.system(size:14)).lineSpacing(4)
                            .textSelection(.enabled).fixedSize(horizontal:false,vertical:true)
                            .padding(.horizontal,13).padding(.vertical,10)
                            .background(message.mine ? ink.opacity(0.12) : Color.primary.opacity(0.055),in:RoundedRectangle(cornerRadius:12))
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
}

struct Composer: View {
    @EnvironmentObject var m: Meeting
    @FocusState private var typing: Bool
    var canSend: Bool { m.connected && !m.busy && !m.draft.text.trimmingCharacters(in:.whitespacesAndNewlines).isEmpty }
    var body: some View {
        VStack(alignment:.leading, spacing:10) {
            HStack(spacing:16) {
                Menu {
                    ForEach(Mode.allCases, id:\.self) { mode in
                        Button { m.draft.mode = mode } label: { Label(mode.title,systemImage:mode.icon) }
                    }
                } label: { Label(m.draft.mode.title,systemImage:m.draft.mode.icon).foregroundColor(ink) }
                Divider().frame(height:14)
                Menu {
                    Button("全体在线成员") { m.draft.target = "" }
                    ForEach(m.online) { member in
                        Button("\(member.seat) · \(member.display_name)") { m.draft.target = member.seat }
                    }
                } label: {
                    Label(m.draft.target.isEmpty ? "全体成员" : "\(m.draft.target) 席",systemImage:"at")
                }
                Spacer()
                if m.draft.mode != .chat { Text("派发任务").font(.caption).foregroundColor(.secondary) }
            }.menuStyle(.borderlessButton).fixedSize(horizontal:false,vertical:true)
            if m.draft.mode == .review {
                TextField("审查路径（可选）",text:$m.draft.path).textFieldStyle(.roundedBorder)
            }
            TextField(m.draft.mode == .chat ? "输入消息，使用 @A 提醒指定成员" : "输入\(m.draft.mode.title)任务的目标和要求",
                      text:$m.draft.text,axis:.vertical)
                .lineLimit(2...7).textFieldStyle(.plain).font(.system(size:14)).focused($typing)
            HStack(spacing:12) {
                Text("⌘ ↵ 发送").font(.system(size:11)).foregroundColor(.secondary)
                Spacer()
                Button { m.send(); typing = true } label: {
                    Label(m.draft.mode == .chat ? "发送" : "派发", systemImage:"paperplane.fill")
                        .font(.system(size:13,weight:.semibold)).foregroundColor(.white)
                        .padding(.horizontal,14).frame(height:32).background(ink.opacity(canSend ? 1 : 0.45),in:RoundedRectangle(cornerRadius:8))
                }.buttonStyle(.plain).keyboardShortcut(.return,modifiers:.command).disabled(!canSend)
            }
        }.padding(14).background(paper,in:RoundedRectangle(cornerRadius:14))
        .overlay(RoundedRectangle(cornerRadius:14).stroke(typing ? ink.opacity(0.6) : Color.primary.opacity(0.16)))
        .shadow(color:.black.opacity(0.045),radius:6,y:2)
    }
}
