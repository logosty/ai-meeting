import AppKit
import Foundation
import WebKit

private let serverHost = "127.0.0.1"
private let serverPort = 8765
private let serverURL = URL(string: "http://\(serverHost):\(serverPort)/?app=1")!
private let healthURL = URL(string: "http://\(serverHost):\(serverPort)/health")!
private let mcpURLString = "http://\(serverHost):\(serverPort)/mcp"

final class AIMeetingAppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, WKNavigationDelegate {
    private var window: NSWindow!
    private var webView: WKWebView!
    private var statusItem: NSStatusItem!
    private var statusMenuItem: NSMenuItem!
    private var healthTimer: Timer?
    private var backendProcess: Process?
    private var backendOnline = false

    func applicationDidFinishLaunching(_ notification: Notification) {
        setupMainMenu()
        setupStatusBar()
        setupWindow()
        ensureBackendRunning(showRetryIfNeeded: true)
        healthTimer = Timer.scheduledTimer(withTimeInterval: 5.0, repeats: true) { [weak self] _ in
            self?.refreshHealthStatus()
        }
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        // 关闭主窗口后保留菜单栏常驻
        return false
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if !flag {
            showWindow()
        }
        return true
    }

    func applicationWillTerminate(_ notification: Notification) {
        healthTimer?.invalidate()
        // 默认不强杀守护后端，避免打断正在 IDE 中保持心跳的 AI 连接
    }

    private func projectRoot() -> String {
        if let env = ProcessInfo.processInfo.environment["AI_MEETING_HOME"], !env.isEmpty {
            return env
        }
        if let root = Bundle.main.object(forInfoDictionaryKey: "AIMeetingProjectRoot") as? String, !root.isEmpty {
            return root
        }
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        return "\(home)/code/ai-meeting"
    }

    private func dataDirURL() -> URL {
        let home = FileManager.default.homeDirectoryForCurrentUser
        return home.appendingPathComponent("Library/Application Support/AI-Meeting")
    }

    private func setupMainMenu() {
        let mainMenu = NSMenu()
        let appMenuItem = NSMenuItem()
        mainMenu.addItem(appMenuItem)
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "打开聊天室窗口", action: #selector(showWindow), keyEquivalent: "o")
        appMenu.addItem(withTitle: "刷新页面", action: #selector(reloadWebView), keyEquivalent: "r")
        appMenu.addItem(NSMenuItem.separator())
        appMenu.addItem(withTitle: "隐藏窗口到菜单栏", action: #selector(hideWindow), keyEquivalent: "w")
        appMenu.addItem(withTitle: "退出 AI Meeting", action: #selector(quitApp), keyEquivalent: "q")
        appMenuItem.submenu = appMenu

        // 支持常用编辑快捷键（粘贴密码/复制话术）
        let editMenuItem = NSMenuItem()
        mainMenu.addItem(editMenuItem)
        let editMenu = NSMenu(title: "编辑")
        editMenu.addItem(withTitle: "撤销", action: Selector(("undo:")), keyEquivalent: "z")
        editMenu.addItem(withTitle: "全选", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editMenu.addItem(withTitle: "复制", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "剪切", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "粘贴", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenuItem.submenu = editMenu

        NSApp.mainMenu = mainMenu
    }

    private func setupStatusBar() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        updateStatusIcon(online: false)

        let menu = NSMenu()
        statusMenuItem = NSMenuItem(title: "服务状态：检测中...", action: nil, keyEquivalent: "")
        statusMenuItem.isEnabled = false
        menu.addItem(statusMenuItem)
        menu.addItem(NSMenuItem.separator())
        menu.addItem(withTitle: "打开聊天室窗口", action: #selector(showWindow), keyEquivalent: "")
        menu.addItem(withTitle: "复制 MCP 地址", action: #selector(copyMCPAddress), keyEquivalent: "")
        menu.addItem(NSMenuItem.separator())
        menu.addItem(withTitle: "启动 / 重启本地服务", action: #selector(restartBackend), keyEquivalent: "")
        menu.addItem(withTitle: "打开数据与日志目录", action: #selector(openDataDir), keyEquivalent: "")
        menu.addItem(NSMenuItem.separator())
        menu.addItem(withTitle: "退出 AI Meeting", action: #selector(quitApp), keyEquivalent: "")
        statusItem.menu = menu
    }

    private func updateStatusIcon(online: Bool) {
        backendOnline = online
        if let button = statusItem.button {
            let symbolName = online ? "bubble.left.and.bubble.right.fill" : "bubble.left.and.bubble.right"
            if let img = NSImage(systemSymbolName: symbolName, accessibilityDescription: "AI Meeting") {
                img.isTemplate = true
                button.image = img
                button.title = online ? "" : " !"
            } else {
                button.title = online ? "AI" : "AI!"
            }
        }
        statusMenuItem?.title = online ? "服务状态：运行中 (127.0.0.1:\(serverPort))" : "服务状态：未连接"
    }

    private func setupWindow() {
        let rect = NSRect(x: 0, y: 0, width: 1280, height: 820)
        window = NSWindow(
            contentRect: rect,
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.title = "AI Meeting"
        window.minSize = NSSize(width: 420, height: 520)
        window.center()
        window.delegate = self

        let config = WKWebViewConfiguration()
        config.websiteDataStore = .default()
        webView = WKWebView(frame: rect, configuration: config)
        webView.autoresizingMask = [.width, .height]
        webView.navigationDelegate = self
        window.contentView = webView

        showWindow()
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        // 点红叉隐藏到菜单栏，避免误关闭
        window.orderOut(nil)
        return false
    }

    @objc private func showWindow() {
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    @objc private func hideWindow() {
        window.orderOut(nil)
    }

    @objc private func reloadWebView() {
        webView.load(URLRequest(url: serverURL))
    }

    @objc private func copyMCPAddress() {
        let pb = NSPasteboard.general
        pb.clearContents()
        pb.setString(mcpURLString, forType: .string)
    }

    @objc private func openDataDir() {
        let dir = dataDirURL()
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        NSWorkspace.shared.open(dir)
    }

    @objc private func restartBackend() {
        runCLI(args: ["stop"]) { [weak self] _ in
            self?.startBackendDaemon()
        }
    }

    @objc private func quitApp() {
        NSApp.terminate(nil)
    }

    private func checkHealth(completion: @escaping (Bool) -> Void) {
        var req = URLRequest(url: healthURL)
        req.timeoutInterval = 1.2
        URLSession.shared.dataTask(with: req) { _, resp, _ in
            let ok = (resp as? HTTPURLResponse)?.statusCode == 200
            DispatchQueue.main.async {
                completion(ok)
            }
        }.resume()
    }

    private func refreshHealthStatus() {
        checkHealth { [weak self] ok in
            self?.updateStatusIcon(online: ok)
        }
    }

    private func ensureBackendRunning(showRetryIfNeeded: Bool) {
        checkHealth { [weak self] ok in
            guard let self else { return }
            self.updateStatusIcon(online: ok)
            if ok {
                self.webView.load(URLRequest(url: serverURL))
            } else {
                self.webView.loadHTMLString(
                    """
                    <html><body style="font-family:-apple-system,sans-serif;display:flex;align-items:center;justify-content:center;height:100vh;margin:0;background:#f4f6f9;color:#1c2430">
                    <div style="text-align:center"><h2>正在启动 AI Meeting 本地服务...</h2><p style="color:#606d80">监听地址：http://\(serverHost):\(serverPort)</p></div>
                    </body></html>
                    """,
                    baseURL: nil
                )
                self.startBackendDaemon()
                if showRetryIfNeeded {
                    self.pollUntilReady(remaining: 25)
                }
            }
        }
    }

    private func runCLI(args: [String], completion: @escaping (Int32) -> Void) {
        let cliPath = "\(projectRoot())/.venv/bin/ai-meeting"
        guard FileManager.default.isExecutableFile(atPath: cliPath) else {
            DispatchQueue.main.async { completion(-1) }
            return
        }
        DispatchQueue.global(qos: .userInitiated).async {
            let proc = Process()
            proc.executableURL = URL(fileURLWithPath: cliPath)
            proc.arguments = args
            proc.currentDirectoryURL = URL(fileURLWithPath: self.projectRoot())
            do {
                try proc.run()
                proc.waitUntilExit()
                DispatchQueue.main.async { completion(proc.terminationStatus) }
            } catch {
                DispatchQueue.main.async { completion(-1) }
            }
        }
    }

    private func startBackendDaemon() {
        runCLI(args: ["start", "--daemon"]) { [weak self] _ in
            self?.pollUntilReady(remaining: 20)
        }
    }

    private func pollUntilReady(remaining: Int) {
        checkHealth { [weak self] ok in
            guard let self else { return }
            if ok {
                self.updateStatusIcon(online: true)
                self.webView.load(URLRequest(url: serverURL))
            } else if remaining > 0 {
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) { [weak self] in
                    self?.pollUntilReady(remaining: remaining - 1)
                }
            } else {
                self.updateStatusIcon(online: false)
                self.webView.loadHTMLString(
                    """
                    <html><body style="font-family:-apple-system,sans-serif;display:flex;align-items:center;justify-content:center;height:100vh;margin:0;background:#f4f6f9;color:#1c2430">
                    <div style="text-align:center;max-width:480px;padding:24px">
                      <h2>未能连接到本地服务</h2>
                      <p style="color:#606d80">请确认项目路径 <code>\(self.projectRoot())</code> 下已执行 <code>uv sync</code>，或通过顶部菜单栏点击「启动 / 重启本地服务」。</p>
                    </div>
                    </body></html>
                    """,
                    baseURL: nil
                )
            }
        }
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)
let delegate = AIMeetingAppDelegate()
app.delegate = delegate
app.run()
