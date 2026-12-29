import SwiftUI

let seats = Array("ABCDEFGHIJKLMNOPQRSTUVWXYZ").map(String.init)
private let groups = [
    ("职责", ["主要负责人","执行主力","辅助执行"]),
    ("能力", ["能力顶尖","能力强","擅长常规任务"]),
    ("额度", ["额度紧张","额度充足","额度近乎无限"])
]
private let choices = Set(groups.flatMap { $0.1 })

struct HostSelector: View {
    @EnvironmentObject var m: Meeting
    var body: some View {
        HStack(spacing:9) {
            Image(systemName:"crown.fill").foregroundColor(.orange)
            VStack(alignment:.leading,spacing:3) {
                Text("主持人").font(.caption).foregroundColor(.secondary)
                if let member = m.hostMember,
                   let ide = IdeKind.detect(tool: member.managed?.tool, displayName: member.display_name) {
                    HStack(spacing: 4) {
                        Text("\(m.host) ·")
                        IdeIconBadge(ide: ide, size: 14)
                        Text(ide.shortDisplayName(member.display_name) + (member.active ? "" : "（离线）"))
                    }
                    .fontWeight(.semibold).lineLimit(1).help(m.hostName)
                } else {
                    Text(m.hostName).fontWeight(.semibold).lineLimit(1).help(m.hostName)
                }
            }
            Spacer(minLength:0)
            if m.host.isEmpty {
                Text("点席位皇冠指定").foregroundColor(.secondary).font(.caption)
            } else {
                Button("取消主持") { m.perform("host",["seat":""]) }
                    .buttonStyle(.plain).foregroundColor(ink).disabled(m.busy)
            }
        }.padding(11).background(Color.orange.opacity(0.08),in:RoundedRectangle(cornerRadius:10))
    }
}

struct TagList: View {
    let tags: [String]
    var manual: [String] = []
    var body: some View {
        VStack(alignment:.leading,spacing:5) {
            ForEach(rows.indices,id:\.self) { index in
                HStack(spacing:5) {
                    ForEach(rows[index],id:\.self) { tag in
                        let local = manual.contains(tag)
                        let color = local ? ink : Color.secondary
                        Text(tag).font(.system(size:11,weight:.medium))
                            .foregroundColor(color).padding(.horizontal,6).padding(.vertical,3)
                            .background(color.opacity(0.10),in:RoundedRectangle(cornerRadius:5))
                            .help(local ? "席位标签" : "继承自 IDE 默认标签")
                    }
                }
            }
        }
    }
    private var rows: [[String]] {
        var output = [[String]]()
        var width: CGFloat = 0
        for tag in tags {
            let size = (tag as NSString).size(withAttributes:[.font:NSFont.systemFont(ofSize:11,weight:.medium)]).width + 18
            if output.isEmpty || width + size > 232 {
                output.append([])
                width = 0
            }
            output[output.count - 1].append(tag)
            width += size
        }
        return output
    }
}

struct MembersSection: View {
    @EnvironmentObject var m: Meeting
    @State private var preview: Double?
    @State private var removing: Member?
    var body: some View {
        HStack(spacing:8) {
            Text("席位").font(.system(size:14,weight:.semibold))
            Text("\(Int(preview ?? Double(m.capacity)))").monospacedDigit().foregroundColor(ink)
            Button { resize(m.capacity - 1) } label: { Image(systemName:"minus.circle") }
                .disabled(m.capacity <= 1).help("减少一席")
            Slider(value:Binding(get:{preview ?? Double(m.capacity)},set:{preview = $0}),
                   in:1...26, step:1, onEditingChanged:{ editing in
                if !editing, let value = preview { preview = nil; resize(Int(value)) }
            }).controlSize(.small).help("每个频道 1～26 席")
            Button { resize(m.capacity + 1) } label: { Image(systemName:"plus.circle") }
                .disabled(m.capacity >= 26).help("增加一席")
        }.buttonStyle(.plain).disabled(!m.connected || m.busy)
        ForEach(m.members) { person in
            let ide = IdeKind.detect(tool: person.managed?.tool, displayName: person.display_name)
            VStack(alignment:.leading,spacing:8) {
                HStack(alignment:.center, spacing:9) {
                    Avatar(seat:person.seat, ide: ide)
                        .help(ide.map { "\($0.label) · \(person.seat) 席" } ?? "\(person.seat) 席")
                    VStack(alignment:.leading,spacing:3) {
                        HStack(spacing:5) {
                            Text(ide?.shortDisplayName(person.display_name) ?? person.display_name)
                                .font(.system(size:13,weight:.medium)).lineLimit(1)
                                .help(person.display_name)
                            if let managed = person.managed {
                                let effortSuffix = (managed.effort ?? "").isEmpty ? "" : " (\(managed.effort!))"
                                Image(systemName:"terminal").font(.system(size:10)).foregroundColor(ink)
                                    .help("本机 CLI 托管：\(m.toolDisplayName(managed.tool)) · \(managed.model)\(effortSuffix)")
                            }
                            Spacer(minLength:0)
                        }
                        HStack(spacing:5) {
                            Circle().fill(person.statusColor).frame(width:6,height:6)
                            Text(person.statusLabel).font(.caption).foregroundColor(.secondary)
                                .lineLimit(person.managed == nil ? 1 : 3)
                                .fixedSize(horizontal: false, vertical: true)
                                .help(person.statusLabel)
                            Spacer(minLength:0)
                        }
                    }
                }
                if let managed = person.managed {
                    if managed.running || managed.lastProgress != nil {
                        HStack(spacing: 5) {
                            Text(managed.running ? "已用时" : "上轮用时")
                            Text(managed.elapsed).monospacedDigit()
                            Spacer(minLength: 0)
                            if let progress = managed.lastProgress {
                                Text("进展")
                                Text(progress, style: .time).help("最后一次模型或工具进展")
                            }
                        }.font(.caption2).foregroundColor(.secondary)
                    }
                    if let usage = managed.turn_usage, usage.hasData {
                        Text((managed.running ? "本轮 · " : "上轮 · ") + usage.compactText)
                            .font(.caption2).foregroundColor(.secondary).help(usage.detailTooltip)
                    }
                    if let usage = managed.usage, usage.hasData {
                        Text("席位累计 · \(usage.compactText)")
                            .font(.caption2).foregroundColor(.secondary).help(usage.detailTooltip)
                    }
                    if managed.stalled == true {
                        Label("\(managed.idle_seconds ?? 0) 秒无新进展，请检查日志", systemImage: "clock.badge.exclamationmark")
                            .font(.caption).foregroundColor(.orange)
                    }
                    if !managed.last_error.isEmpty {
                        Label(managed.last_error, systemImage: "exclamationmark.triangle")
                            .font(.caption).foregroundColor(.orange)
                            .lineLimit(3).fixedSize(horizontal: false, vertical: true)
                            .help(managed.last_error)
                    }
                } else {
                    Text("外部 IDE · 本机无法直接中断")
                        .font(.caption).foregroundColor(.secondary)
                }
                HStack(spacing:8) {
                    Button { m.draft.target = person.seat } label: {
                        HStack(spacing:3) { Image(systemName:"at"); Text("提及").lineLimit(1) }
                    }.buttonStyle(.plain).foregroundColor(.secondary).fixedSize().help("指定为接收人").disabled(!person.active)
                    Button { m.perform("host",["seat":person.is_host ? "" : person.seat]) } label: {
                        HStack(spacing:3) {
                            Image(systemName:person.is_host ? "crown.fill" : "crown")
                            Text(person.is_host ? "取消" : "主持").lineLimit(1)
                        }.foregroundColor(person.is_host ? Color.orange : Color.secondary)
                    }.buttonStyle(.plain).fixedSize().help(person.is_host ? "取消主持" : "设为主持人").disabled(m.busy)
                    if person.managed != nil, let mid = person.member_id {
                        Button { m.panel = .logs(mid, "\(person.seat) · \(person.display_name)") } label: {
                            HStack(spacing:3) { Image(systemName:"doc.plaintext"); Text("日志").lineLimit(1) }
                        }.buttonStyle(.plain).foregroundColor(.secondary).fixedSize().help("查看托管执行日志")
                        if let info = person.managed, info.running {
                            let stopping = info.stopping || m.controlling.contains(info.turn_id ?? "")
                            Button { m.stopTurn(person) } label: {
                                HStack(spacing:3) { Image(systemName:"stop.circle"); Text(stopping ? "停止中" : "停止").lineLimit(1) }
                                    .foregroundColor(.orange)
                            }.buttonStyle(.plain).fixedSize().help("停止本轮执行（保持在线）").disabled(stopping || !m.connected || info.turn_id == nil)
                        }
                    }
                    Spacer(minLength:0)
                    Button { removing = person } label: {
                        Image(systemName:"person.fill.xmark").foregroundColor(.secondary)
                    }.buttonStyle(.plain).fixedSize().help("移出 \(person.seat) 席并禁止自动重连").disabled(m.busy)
                }.font(.system(size:11))
                Button { m.panel = .tags(person.seat) } label: {
                    if person.tags.isEmpty { Label("添加标签",systemImage:"plus").font(.caption).foregroundColor(ink) }
                    else { TagList(tags:person.tags,manual:m.seatTags[person.seat] ?? []) }
                }.buttonStyle(.plain)
            }
            .padding(9)
            .background(Color.primary.opacity(0.032), in: RoundedRectangle(cornerRadius:10))
        }
        ForEach(m.removedSeats) { removed in
            HStack(spacing:10) {
                Text(removed.seat).font(.system(size:13,weight:.semibold,design:.rounded))
                    .frame(width:27,height:27).background(Color.red.opacity(0.10),in:RoundedRectangle(cornerRadius:8))
                    .foregroundColor(.red)
                VStack(alignment:.leading,spacing:2) {
                    Text(removed.display_name).font(.callout).lineLimit(1)
                    Text(removed.status == "PROTECTED" ? "受保护 · 需邀请码" : "已移出 · 禁重连")
                        .font(.caption).foregroundColor(.secondary)
                }
                Spacer(minLength:0)
                Button("邀请") {
                    m.perform("reinvite",["seat":removed.seat]) { receipt in
                        if let prompt = receipt.join_prompt {
                            m.copy(prompt, "\(removed.seat) 席一次性重邀指令已复制")
                        }
                    }
                }.buttonStyle(.plain).font(.caption).foregroundColor(ink).disabled(!m.connected || m.busy)
                Button("释放") {
                    m.perform("release",["seat":removed.seat]) { _ in
                        m.toast("已释放 \(removed.seat) 席")
                    }
                }.buttonStyle(.plain).font(.caption).foregroundColor(.secondary).disabled(!m.connected || m.busy)
            }
        }
        ForEach(m.vacant,id:\.self) { seat in
            VStack(alignment:.leading,spacing:6) {
                HStack(spacing:9) {
                    Text(seat).font(.system(size:13,weight:.semibold,design:.rounded))
                        .frame(width:27,height:27).background(Color.primary.opacity(0.055),in:RoundedRectangle(cornerRadius:8))
                    Text("空席").foregroundColor(.secondary)
                    Spacer(minLength:0)
                    Button { m.perform("host",["seat":m.host == seat ? "" : seat]) } label: {
                        Image(systemName:m.host == seat ? "crown.fill" : "crown")
                            .foregroundColor(m.host == seat ? .orange : .secondary)
                    }.help(m.host == seat ? "取消主持" : "预设 \(seat) 席主持")
                    Button { m.panel = .tags(seat) } label: { Image(systemName:"tag") }
                        .help("预设 \(seat) 席标签").foregroundColor(.secondary)
                    if !m.cliPresets.isEmpty {
                        Menu {
                            if m.anyToolAvailable {
                                ForEach(m.presetsByTool, id: \.tool) { group in
                                    Section(group.available ? group.label : "\(group.label)（未安装）") {
                                        ForEach(group.presets) { preset in
                                            Button(m.quotaMenuTitle(preset)) {
                                                m.spawn(presetId: preset.preset_id, seat: seat)
                                            }
                                            .disabled(!group.available)
                                        }
                                    }
                                }
                            } else {
                                Text("未检测到可用的 CLI 工具")
                            }
                        } label: {
                            Image(systemName:"bolt.fill")
                                .foregroundColor(m.anyToolAvailable ? ink : .secondary)
                        }
                        .menuStyle(.borderlessButton)
                        .menuIndicator(.hidden)
                        .fixedSize()
                        .disabled(!m.anyToolAvailable || m.availablePresets.isEmpty)
                        .onHover { if $0 { m.refreshQuotas() } }
                        .help("选择 CLI 模型唤起入驻 \(seat) 席")
                    }
                    Button("邀请") { m.invite(seat) }.help("复制 \(seat) 席邀请指令").foregroundColor(ink)
                }.buttonStyle(.plain).disabled(!m.connected || m.busy)
                let tags = m.seatTags[seat] ?? []
                if !tags.isEmpty { TagList(tags:tags,manual:tags) }
            }
        }
        if !m.members.isEmpty {
            Text("蓝色为席位设置，灰色为 IDE 默认").font(.caption).foregroundColor(.secondary)
        }
        Spacer().frame(height:0)
            .alert("确定移出 \(removing?.seat ?? "") 席？",
                   isPresented: Binding(get:{ removing != nil }, set:{ if !$0 { removing = nil } }),
                   presenting: removing) { person in
                Button("取消", role:.cancel) {}
                Button("移出席位", role:.destructive) {
                    var params: [String:Any] = ["seat": person.seat]
                    if let mid = person.member_id { params["member_id"] = mid }
                    m.perform("remove", params) { _ in
                        m.toast("已移出 \(person.seat) 席")
                    }
                }
            } message: { person in
                Text("将下线 \(person.display_name) 并禁止自动重连。之后可在席位栏点「邀请」生成一次性凭证，或点「释放」恢复空席。")
            }
    }
    func resize(_ value:Int) {
        guard value != m.capacity else { return }
        m.perform("seats",["limit":value])
    }
}

struct TagEditor: View {
    @EnvironmentObject var m: Meeting
    @Environment(\.dismiss) var dismiss
    let seat: String?
    @State private var name = ""
    @State private var selected = [String]()
    @State private var custom = ""
    @State private var deleting = false

    var trimmed: String { name.trimmingCharacters(in:.whitespacesAndNewlines) }
    var existing: String? { m.defaults.keys.first { $0.lowercased() == trimmed.lowercased() } }
    var extras: [String] {
        var values = [String]()
        for part in custom.split(whereSeparator:{ $0.isWhitespace || $0 == "," || $0 == "，" }) {
            if !values.contains(String(part)) { values.append(String(part)) }
        }
        return values
    }
    var tags: [String] { selected + extras }
    var inherited: [String] {
        guard let seat, let person = m.members.first(where:{ $0.seat == seat }) else { return [] }
        return Array(person.defaults.filter { tag in
            !tags.contains(tag) && !groups.contains { $0.1.contains(tag) && !$0.1.allSatisfy { !tags.contains($0) } }
        }.prefix(max(0,6-tags.count)))
    }
    var validation: String? {
        if tags.count > 6 { return "最多可设置 6 个标签" }
        if extras.contains(where:{ $0.count > 12 }) { return "自定义标签最多 12 个字符" }
        if !choices.isDisjoint(with:extras) { return "请在上方选择预设标签，不要重复填入自定义标签" }
        return nil
    }

    func load(_ values: [String]) {
        selected = values.filter(choices.contains)
        custom = values.filter { !choices.contains($0) }.joined(separator:" ")
        m.error = nil
    }
    func save(_ values: [String]) {
        if let seat {
            m.perform("tags",["seat":seat,"tags":values]) { _ in dismiss(); m.toast("已更新 \(seat) 席标签") }
        } else {
            m.perform("ide-tags",["ide_name":trimmed,"tags":values]) { _ in
                dismiss()
                m.toast(values.isEmpty ? "已移除 \(trimmed) 默认标签" : "已保存 \(trimmed) 默认标签")
            }
        }
    }
    var body: some View {
        VStack(alignment:.leading,spacing:17) {
            Text(seat.map { "编辑 \($0) 席标签" } ?? "IDE 默认标签").font(.system(size:19,weight:.semibold))
            if seat == nil {
                Text("所有频道共用。IDE 名称忽略大小写，带别名的成员也会继承。").foregroundColor(.secondary)
                HStack {
                    TextField("输入 IDE 名称，如 Codex",text:$name).textFieldStyle(.roundedBorder)
                        .onChange(of:name) { _ in
                            if let existing { load(m.defaults[existing] ?? []) }
                        }
                }
                ScrollView(.horizontal,showsIndicators:false) {
                    HStack {
                        ForEach(m.defaults.keys.sorted(),id:\.self) { key in
                            Button(key) { name = key; load(m.defaults[key] ?? []) }.tint(existing == key ? ink : Color.secondary)
                        }
                        Button("＋ 新增") { name = ""; load([]) }
                    }
                }
            } else {
                Text("仅当前频道生效。同类标签以席位为准，未设置的类别继承 IDE 默认值。")
                    .foregroundColor(.secondary).fixedSize(horizontal:false,vertical:true)
            }
            Divider()
            HStack {
                Text("快捷组合").fontWeight(.medium)
                ForEach(0..<3,id:\.self) { i in
                    Button(["负责人 · 顶尖 · 紧张","主力 · 强 · 充足","辅助 · 常规 · 近乎无限"][i]) {
                        selected = groups.map { $0.1[i] }
                    }.controlSize(.small)
                }
            }
            ForEach(groups.indices,id:\.self) { index in
                let group = groups[index]
                HStack(spacing:8) {
                    Text(group.0).foregroundColor(.secondary).frame(width:58,alignment:.leading)
                    ForEach(group.1,id:\.self) { option in
                        Button {
                            let remove = selected.contains(option)
                            selected.removeAll { group.1.contains($0) }
                            if !remove { selected.append(option) }
                        } label: {
                            Text(option).font(.system(size:13,weight:.medium)).frame(width:125,height:31)
                                .foregroundColor(selected.contains(option) ? ink : Color.primary)
                                .background(selected.contains(option) ? ink.opacity(0.13) : Color.primary.opacity(0.055),in:RoundedRectangle(cornerRadius:7))
                        }.buttonStyle(.plain)
                    }
                }
            }
            TextField("自定义标签，用空格或逗号分隔",text:$custom).textFieldStyle(.roundedBorder)
            if !inherited.isEmpty {
                HStack { Text("继承").foregroundColor(.secondary); TagList(tags:inherited) }
            }
            if let validation { Text(validation).foregroundColor(.red) }
            Divider()
            HStack {
                if seat != nil { Button("清空席位设置") { load([]) } }
                else if existing != nil { Button("删除配置",role:.destructive) { deleting = true } }
                Spacer()
                Text("\(tags.count) / 6").foregroundColor(.secondary)
                Button("取消") { dismiss() }.keyboardShortcut(.cancelAction)
                Button("保存") { save(tags) }.keyboardShortcut(.defaultAction)
                    .disabled(validation != nil || (seat == nil && (trimmed.isEmpty || tags.isEmpty)))
            }
        }
        .onAppear {
            if let seat { load(m.seatTags[seat] ?? []) }
            else if let first = m.defaults.keys.sorted().first { name = first; load(m.defaults[first] ?? []) }
        }
        .alert("删除 \(trimmed) 的默认标签？",isPresented:$deleting) {
            Button("取消",role:.cancel) {}
            Button("删除",role:.destructive) { save([]) }
        } message: { Text("所有频道将停止继承该配置，手动设置的席位标签会保留。") }
    }
}
