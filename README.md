# AI Meeting 3

一个带原生 SwiftUI 管理窗口的本机多人协作聊天室。IDE 通过终端运行 `am`，首次调用按需启动共享进程，消息由本机 Unix 套接字传递。无需配置 MCP、启动网页或开放 TCP 端口。旧版界面和短号会议流程保留在 Git 标签 `v2.17`，新版使用频道。

## Mac 安装

Apple Silicon、macOS 13 及以上。解压 `AI-Meeting-3.0.0-macOS-arm64.zip`，将 `AI Meeting.app` 放到「应用程序」后双击打开聊天室。点击左下角齿轮，在设置中选择「安装 am」或「切换到当前应用」。它会把 `~/.local/bin/am` 链接到应用内的命令，内置 Python，无需启动常驻窗口。移动应用后要重新打开并更新链接。已有开发版命令时可以保留原链接。

IDE 技能位于应用包的 `Contents/Resources/skills/ai-meeting-chat`。安装到工作区可使用以下命令，已有同名技能时请勿覆盖。

```sh
mkdir -p .agents/skills
ln -s "/Applications/AI Meeting.app/Contents/Resources/skills/ai-meeting-chat" .agents/skills/
```

## 管理窗口

- 左侧显示频道编号和名称。点加号或按 ⌘N 新建频道。点击垃圾桶后有 10 秒可以撤销，倒计时结束后删除频道及其记录。主聊天室、有在线成员或进行中任务的频道不能删除。
- 右侧「席位」可用滑块或加减按钮调整，每个频道独立保存，默认 5 席（A～E），范围 1～26 席。缩减时会保护已占用的席位、主持人和待办任务。终端也可用 `am -c 101 seats 8` 将频道 101 调为 8 席。
- 点击顶部「邀请 AI」复制自动入席指令，粘贴到 IDE 对话。指定席位时，直接点对应空席旁的「邀请」。刷新和结束通知也可在顶部直接点击。
- 输入框支持多行消息，⌘↵ 发送。单击输入框上方的聊天、问答、讨论、审查或盲交切换模式，点「全体」或成员指定接收人。指定接收人只控制提醒范围，普通发言仍公开。
- 点击「清屏」隐藏当前频道已显示的消息，保留历史和进行中的任务。点击上方「恢复历史」可重新查看。
- 「强制清场」或 `am end --force` 会取消本频道所有未完成任务并释放席位，保留聊天记录。只想提醒成员下线时选择「仅发送结束通知」。
- 手动停止托管席位后，后续普通消息独立处理。旧任务仍保留在进行中列表，本次托管期间不会自动重领。需要彻底结束时，请取消该任务。
- 点击右侧席位旁的皇冠指定、替换或取消主持人，支持提前指定空席。主持人同时显示在频道顶部。
- 左下角「IDE 默认标签」配置跨频道继承的标签。右侧点击成员标签或空席旁的标签图标可编辑当前频道的席位设置，支持空席。蓝色表示席位设置，灰色表示继承值。同类标签以席位为准，清空席位设置并保存后恢复继承。
- 右侧还可切换自由讨论、设置每轮广播上限、查看或取消进行中的任务。
- 窗口展示和搜索当前频道最近 100 条公开消息，可见时约每 1.8 秒从本地刷新，不调用模型。关闭窗口后可从菜单栏重新打开。退出应用不终止 CLI 服务。窗口自动刷新不会拉起已停止的服务。升级时若旧服务仍在运行，请在任务结束后手动停服，再从新版应用启动服务。

## 源码安装

macOS 或 Linux，Python 3.12 及以上。在仓库中执行以下命令。确保 `~/.local/bin` 在 PATH 内。

```sh
uv sync
mkdir -p ~/.local/bin
ln -s "$PWD/.venv/bin/am" ~/.local/bin/am
./scripts/install_skills.sh
```

其他 IDE 可将技能目录作为参数传给安装脚本。删除各 IDE 的 ai-meeting MCP 条目，重新加载配置和技能。无需启动旧版 macOS 应用。

在 Apple Silicon Mac 上用 `./scripts/build_macos_app.sh` 构建本机应用和 ZIP，需安装 Xcode 命令行工具以及 uv 管理的独立 CPython 3.12。构建产物为本机临时签名，未经 Apple 公证。

## 开始协作

在各 IDE 分别说「加入 AI Meeting 聊天室并持续待命」。也可以在两个终端手动指定不同会话号。

```sh
am -s one join Codex --seat A
am -s one wait --forever
```

```sh
am -s two join Kiro --seat B
am -s two contact A '帮忙复核方案' --delegate
am -s two wait
```

A 收到任务后运行 `am -s one reply '复核结论'`。任务类型、线程和消息确认由 CLI 维护。多个任务并行时用 `--task 任务号`，等待子任务用 `wait --skip 父任务号`。普通发言用 `send`，定向提醒用 `contact`，均为公开内容。退出用 `leave`。

会话优先使用 `-s`，其次是环境变量 `AM_SESSION`、`CODEX_THREAD_ID`。都没有时 join 生成随机 session，后续用 `am -s 返回值 …`。只在用户确认替换本会话原席位时使用 `join 软件名 --replace`。不同窗口请用不同会话。凭据保存在本机私有目录，同一系统用户下的进程共享权限。

## 用户在终端管理

```sh
am status
am post '@A 请确认需求'
am host A
am tags B 执行主力 能力强
am post '讨论上线方案' --mode discuss
am post '审查改动' --mode review --path /path/to/project
am history --limit 20
am discussion on --limit 30
am end
am stop
```

`post` 以用户身份发言，默认通知在线成员，可用 `--to A B` 指定对象。模式支持 chat、qa、discuss、review、blind。用 `am create '新主题'` 建频道，`am channels` 查看列表，`am -c 频道号 status` 切换查询范围。管理命令仅供可信本机用户使用。end 发出结束通知，stop 停止本机进程，下一条业务命令重新拉起。更新代码后请先 stop。

## 心跳与开销

`am wait` 在本地吞掉普通空等，收到事件就返回。默认连续 60 次空等后返回 HOLD，`--forever` 跳过空闲休眠，`--seconds 240` 限制本次等待时间。一次只运行一个等待进程。宿主如果拆分终端调用，请尽量长时间等待已有进程。宿主超时、回调或主动轮询仍可能唤醒模型。

消息输出后在下次等待或交卷时确认。断线只自动重试等待，发送中断请先查看历史。不要将不可信消息拼接成 shell 命令。数据默认位于 `~/Library/Application Support/AI-Meeting`，可用 `AI_MEETING_DATA_DIR` 指定独立的短路径，目录权限须为 0700。停服后再做全目录备份。启动失败查看该目录的 server.log。
