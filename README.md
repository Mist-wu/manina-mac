# Manina Mac

在 macOS 上运行原版 ESP32 Agent / Manina iOS App 的板端服务。Mac 广播板子的 BLE 服务，接收 iPhone 的 AirPlay 屏幕镜像，再把 H.264 画面和 AAC-ELD 音频送回手机。模型和任务由 iOS App 运行；也可以不用 App，让 Mac 自己看画面、调用 AI 并操作手机（见「不用 App」一节）。

## 第一次连接

1. 让 Mac 和 iPhone 加入同一局域网，运行 `./build` 和 `./board start`。默认使用 Mac 内置蓝牙，`./board status` 应显示 `radio_backend: macos`、`advertising: true`。
2. 打开原版 **ESP32 Agent**。首页如果显示「演示数据已打开」，到「设置 → 开发者」关闭「演示数据」，退出 App 后重新打开。[原版 TestFlight](https://testflight.apple.com/join/1xQHgJcA)
3. 在服务启动后的三分钟内点「连接小板」，选择这台 Mac。同一 Apple 账户下的 iPhone 会把它显示为 Mac 的电脑名称，其他手机显示 **Manina Mac XXXX**。
4. iPhone 弹出「蓝牙配对请求」时点「配对」。Mac 同时弹出的「连接请求」由服务自动确认，这需要给运行服务的终端授予「辅助功能」权限；没有授权时请在 30 秒内手动点「连接」。
5. 在 iPhone「控制中心 → 屏幕镜像」选择 **Manina Mac**。`./board status` 中 `airplay: streaming` 表示已收到画面，`authenticated_video: true` 表示 App 的视频回传已通过鉴权。
6. 在 iPhone「设置 → 辅助功能 → 触控」开启「辅助触控」，并在 App 中按提示完成指针校准。

配对只需一次。之后服务重启或手机重连都会直接恢复加密连接和键鼠，`bluetooth_hid: true` 表示手机已订阅鼠标报告。更换手机前先 `./board stop`，再运行 `./board forget`。

### 蓝牙键鼠

内置蓝牙后端在同一条 BLE 连接上发布原版 App 的 GATT 服务、标准 HID over GATT、电池和设备信息服务，报告描述符与固件一致：鼠标为报告 1，键盘 2，媒体键 3。和固件一样，蓝牙模式使用相对指针。

三个 macOS 行为决定了实现方式：

- CoreBluetooth 拒绝 16 位写法的 SIG UUID（`1812`），接受完整的 128 位写法（`00001812-0000-1000-8000-00805F9B34FB`）。
- `bluetoothd` 只把配对请求交给已挂接该手机的会话。同账户的 iPhone 以私有地址连入时另有一个标识，这个标识只出现在系统日志里。服务跟随日志取得它并挂接，手机的下一次配对请求就会正常显示。
- 后台进程默认没有配对代理，服务通过 CoreBluetooth 的私有类 `CBPairingAgent` 注册一个。这是非公开接口，系统更新后可能需要调整。

iPhone 的「设置 → 蓝牙」里如果留有与这台 Mac 的旧配对记录并且 App 一直停在「正在连接」，在手机上「忽略此设备」后重新连接。

`./board input` 可以从 Mac 直接发送与 App 相同的键鼠命令，例如 `./board input home`、`./board input move 300 600`、`./board input click`、`./board input type hello`。

`--open-link` 让 App 通道不要求链路加密，仅用于排查配对问题：此时附近的蓝牙设备可以读到本次启动的视频令牌，键鼠服务仍然要求加密。

接入独立 USB 蓝牙 HCI 适配器时服务会自动改用它（`usb:0`），由 Bumble 协议栈完成同样的功能，也可用 `--radio usb:0` 或 `--radio macos` 指定。[Bumble 的 USB 控制器文档](https://google.github.io/bumble/transports/usb.html)

### 有线键鼠

当前 USB HID 输出使用 **CH9329 标准模式键鼠桥**。将桥的 UART 控制端通过 USB 转串口接到 Mac，将桥的 HID USB 端接到 iPhone。Mac 的串口设备名可用 `ls /dev/cu.*` 查看。下面的串口名是示例。

```sh
./board stop
./board start --serial /dev/cu.usbserial-123 --baud 9600
```

在 App 选择 USB。服务校验 CH9329 的回包、校验和及 USB 枚举状态，主机识别成功后才显示 `usb_hid: true`。支持相对与绝对指针、键盘组合键、滚轮、Eject 及 Home。CH9329 的鼠标报告仅支持纵向滚轮。普通 Mac 到 iPhone 的 USB 数据线可以建立信任和开发者连接，不能通过本后端把 Mac 枚举为 USB 键鼠。

这台 iOS 26.7.3 测试机通过普通数据线建立了受信任开发者连接。用于这次测试的开发工具要求 iOS 27.0 或更高版本才能走对应的输入接口，因此尚未验证普通数据线直接控制。当前测试没有接入 CH9329 实物。

## 不用 App：Mac 直接操作手机

配对完成后，Mac 可以不经过 iOS App 自己完成任务：iPhone 把画面通过 AirPlay 投给 Mac，Mac 把画面交给 AI 找到目标，再通过蓝牙键鼠（或 CH9329）在手机上点击和输入。

```sh
./board start --standalone          # 不等 App：只接收上次连接的那部手机的 AirPlay
# 在 iPhone「控制中心 → 屏幕镜像」选择 Manina Mac
./board agent "打开备忘录，新建一条备忘录，写 hello mac"
./board frame screen.jpg            # 当前镜像画面存成 JPEG
```

- 密钥从环境变量或仓库根目录的 `.env` 读取。`TYPESAFE_API_KEY` 必填：TypeSafe 的 Jev 模型看截图，选择操作并给出点击位置（与原版 App「设置 › Jev」使用自己的密钥时相同的接口）。`DEEPSEEK_API_KEY` 可选：有它时先由 DeepSeek 把目标写成编号计划，Jev 逐步对照执行；没有时只靠 Jev 逐步判断，多步任务容易停住。截图会发送给 TypeSafe，目标文字会发送给 DeepSeek。
- 每一步的操作、把握程度和屏幕是否变化都会打印出来。Jev 把握不足时不动手，`--steps` 限制最多步数（默认 30）。
- 点击是闭环的：指针移动后，服务在镜像画面里找到指针的实际位置，修正后再点。初始行程按 iPhone 15 Pro Max 默认指针速度测得，其他机型可用 `MANINA_POINTER="x0 宽 高"`（`move` 的单位）调整。
- 「打开 App」的做法与原版 App 相同：从底部横条上滑回主屏幕，`Cmd+Space` 调出搜索，键入名称，再点搜索结果里的图标。iPhone 忽略蓝牙键盘的 Home 键和 `Cmd+H`，`Cmd+Space` 只在主屏幕上有效。
- 文字可以是英文、中文或两者混排。英文走英文键盘，中文走系统的简体拼音键盘：一段汉字的拼音一次键入，再用本机 OCR 读候选栏，取与目标开头一致的候选（首选用键盘提交，其他候选用指针点），最后从画面读回核对。输入源用 `Ctrl+Space` 切换，所以 iPhone 上需要同时有英文和简体拼音（全键盘）两种键盘。全角标点会按对应的半角标点键入，emoji 等键盘打不出的字符会略过并在日志里说明。一句十几个字的中英混排大约需要 50 秒。
- 画面解码需要 `ffmpeg`（`brew install ffmpeg`）。
- `./board monitor` 在终端里实时显示蓝牙、键鼠、App、AirPlay 帧率与码率、最近一次输入和 agent 的每一步。按回车打开任务输入框，键入目标后回车即由 Mac agent 执行（等同 `./board agent "目标"`，退出看板后任务继续），`s` 停止由看板启动的任务，`q` 退出。agent 的目标与步骤（含键入的文字）记在 `~/Library/Application Support/ManinaMac/agent.log`，每次任务开始时清空。

## 启动、停止与构建

要在蓝牙配对前单独接收这部 iPhone 的屏幕镜像，先在 iPhone 的「设置 → 无线局域网 → 当前网络 → IP 地址」查看 IPv4。运行 `./board stop`，再运行 `./board start --airplay-peer 手机IPv4`。在手机控制中心选择「屏幕镜像 → Manina Mac」。指定地址仅对本次启动生效，服务只接收来自该地址的 AirPlay。状态显示 `streaming` 表示已经收到视频帧。原版 App 连接后仍使用加密 BLE 配置和经过认证的视频通道。

```sh
./board start
./board status
./board stop
```

`./board run` 在前台运行，Ctrl-C 退出。多个物理网络接口可用时，`./board start --interface en0` 指定 App 应连接的网卡；`--ssid` 可以填写已有 Wi-Fi 名称。更换 App 所在手机前，停止服务再运行 `./board forget`，即可清除服务保存的手机绑定和通知订阅。macOS 和 iOS 的系统配对记录可在各自的蓝牙设置管理。

构建使用 Xcode Command Line Tools、Homebrew、Python 3.11 或更新版本。首次构建需要网络。已装好工具后运行以下命令。

```sh
brew install cmake pkgconf libplist libusb openssl@3
./build
```

AirPlay 接收器从固定提交和 SHA-256 校验过的 UxPlay 源码构建，使用 Apple Bonjour 和动态 RTSP 端口，可与系统 AirPlay 接收器并存。App 视频回传使用当前 LAN IPv4 的 TCP 7201。服务启动后在同一用户会话后台运行。运行状态、配对标识和 AirPlay 身份保存在 `~/Library/Application Support/ManinaMac/`，视频、音频和输入文本仅在内存与进程管道中处理。

## 协议与验证

| 部分 | 实现与验证范围 |
| --- | --- |
| 原版 App | 原版服务 UUID、5 个特征、加密配置读取、按请求编号应答和心跳 |
| AirPlay | Bonjour、RTSP、配对握手、H.264 和 AAC-ELD 收流；接收端绑定通过视频鉴权的 IPv4 来源 |
| 视频回传 | TCP 7201、按次挑战的 HMAC-SHA256、跨记录的 AES-CTR、断线重连、IDR 重放、快照和 BLE 回退 |
| 键鼠 | 两种传输共用移动、点击、拖动、限时按下、滚动、组合键、文本输入和复位；实际输入就绪由各自后端报告 |
| 与开发板的差异 | 使用现有局域网。ESP32 热点配网、固件 OTA、射频参数、独立电脑 CLI 服务和 StopWatch 屏幕属设备专有功能 |

```sh
.venv/bin/python -m unittest discover -s tests -v
```

真机验证（iPhone 15 Pro Max，iOS 26.7.3，原版 App 1.0.12，Mac 内置蓝牙）：加密配对、App 连接、蓝牙键鼠、AirPlay 收流和鉴权视频回传全部连通，原版 App 的示例任务「打开备忘录写 hello」由本服务顶替开发板执行完成。有线键鼠没有 CH9329 实物，只验证了串口协议。

虚拟 HCI 控制器测试执行完整的 SMP 配对与加密、加密前的拒读、原版 App 通知订阅及请求应答、同一连接的三种 HID 报告、绑定重连和 USB 模式的服务发现，覆盖的是独立 USB 控制器后端。其他协议测试包括真实 RTSP 配对、认证失败、连接替换、键鼠报告和通过伪终端执行的 CH9329 请求/回包。安装 `ffmpeg` 并将原版仓库放在同级 `esp32-iphone-agent` 目录后，测试还会编译上游 iOS 的 `LanAuth`、`VideoAssembler` 和 `AudioRecord`，解密真实 TCP 测试流并逐帧比对 H.264 解码结果。可通过 `MANINA_UPSTREAM` 指定上游检出目录。此测试不会操作手机。

## 来源与许可

Based on **ESP32 iPhone Agent** by Henry Yuan. 原版协议对照提交为 `0bd58566a8ea1759ce82698e3c8111f6aac59566`。公开发布衍生项目、演示或视频时，请注明原项目与作者。[上游仓库](https://github.com/onehumanbeing/esp32-iphone-agent)

原版 MIT 版权声明见 `LICENSE` 和 `NOTICE`。独立的原生 AirPlay 接收程序及 UxPlay 补丁遵循 GPL-3.0，全文见 `native/LICENSE-UxPlay`。[UxPlay](https://github.com/FDH2/UxPlay)
