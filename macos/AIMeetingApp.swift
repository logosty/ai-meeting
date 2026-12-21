import AppKit
import Foundation

// Finder 入口只负责把命令链接到当前账户。首次业务调用才启动聊天室。
let files = FileManager.default
let app = NSApplication.shared
app.setActivationPolicy(.regular)
app.activate(ignoringOtherApps: true)
let source = Bundle.main.resourceURL!.appendingPathComponent("am")
let bin = files.homeDirectoryForCurrentUser.appendingPathComponent(".local/bin")
let target = bin.appendingPathComponent("am")

func alert(_ title: String, _ detail: String, action: String = "好") -> Bool {
    let dialog = NSAlert()
    dialog.messageText = title
    dialog.informativeText = detail
    dialog.addButton(withTitle: action)
    if action != "好" {
        dialog.addButton(withTitle: "取消")
    }
    return dialog.runModal() == .alertFirstButtonReturn
}

do {
    let link = try? files.destinationOfSymbolicLink(atPath: target.path)
    if source.path.contains("/AppTranslocation/") {
        _ = alert("请先移动应用", "把 AI Meeting 拖到「应用程序」后再打开。")
    } else if link == source.path {
        _ = alert("AI Meeting 已安装", "在终端运行 am status 查看席位，或让 IDE 加入聊天室。")
    } else if link == nil && files.fileExists(atPath: target.path) {
        _ = alert("已有同名命令", "未覆盖现有文件 " + target.path)
    } else {
        let detail = "将 " + target.path + " 指向此应用内的 CLI。请保留应用位置。"
            + (link.map { "\n当前链接指向 " + $0 } ?? "")
        if alert("安装 AI Meeting 命令", detail, action: link == nil ? "安装" : "替换链接") {
            try files.createDirectory(at: bin, withIntermediateDirectories: true)
            if link == nil {
                try files.createSymbolicLink(at: target, withDestinationURL: source)
            } else {
                let temp = bin.appendingPathComponent(UUID().uuidString)
                try files.createSymbolicLink(at: temp, withDestinationURL: source)
                defer { try? files.removeItem(at: temp) }
                guard rename(temp.path, target.path) == 0 else {
                    throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
                }
            }
            _ = alert("安装完成", "在终端运行 ~/.local/bin/am status。若已将 ~/.local/bin 加入 PATH，可直接运行 am。")
        }
    }
} catch {
    _ = alert("无法安装命令", error.localizedDescription)
}
