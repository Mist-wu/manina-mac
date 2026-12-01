# Manina Mac

在 macOS 上运行原版 ESP32 Agent / Manina iOS App 的板端服务。Mac 广播板子的 BLE 服务，接收 iPhone 的 AirPlay 屏幕镜像，再把 H.264 画面和 AAC-ELD 音频送回手机。模型和任务仍由 iOS App 运行。

## 第一次连接

1. 让 Mac 和 iPhone 加入同一局域网，将一个支持 BLE 外设模式、可由 libusb 打开的独立 USB 蓝牙 HCI 适配器接到 Mac。运行 `./build` 和 `./board start`。检查 `./board status` 的 `radio_backend` 和 `advertising`，例如 `usb:0`、`true`。
2. 打开原版 **ESP32 Agent**。首页如果显示「演示数据已打开」，到「设置 → 开发者」关闭「演示数据」，退出 App 后重新打开。[原版 TestFlight](https://testflight.apple.com/join/1xQHgJcA)
3. 在启动后的三分钟内点「连接小板」，选择 **Manina Mac XXXX**。实际后缀见状态中的 `name`。接受 iOS 的蓝牙配对和本地网络授权。`app_connected` 表示 App 已经读到加密网络配置，`authenticated_video` 表示视频回传已通过鉴权。已绑定的手机可在首次配对窗口结束后重连。
4. 在 iPhone「控制中心 → 屏幕镜像」选择 **Manina Mac**。运行 `./board status` 可查看本次启动以来的三个计数：`airplay_control_connections` 是接收器接受的控制连接数，`airplay_mirror_starts` 是镜像启动次数，`airplay_video_frames` 是收到的 H.264 视频帧数。
5. 在 iPhone「设置 → 辅助功能 → 触控」开启「辅助触控」。在 App 中选择蓝牙或 USB 输入，并依提示完成指针校准。

### 蓝牙键鼠

默认后端在独立 USB 蓝牙控制器上同时发布原版 App 的 GATT 服务、标准 HID over GATT 和电池服务。鼠标、键盘、媒体键及 App 控制共用一次 BLE 配对。鼠标报告支持相对和绝对坐标。选定某个控制器可用 `./board start --radio usb:0`。`bluetooth_hid: true` 表示绑定手机在加密连接上订阅了鼠标输入报告。BLE 密钥、手机的通知订阅及当前报告模式保存在本地，供重连使用。[Bumble 的 USB 控制器文档](https://google.github.io/bumble/transports/usb.html)

原版 App 的解除配对操作会先收到板端应答，随后服务断开连接、清除本机保存的 BLE 绑定与通知订阅，并重新开放三分钟配对窗口。iPhone 系统仍保存旧绑定时，可在「设置 → 蓝牙」中忘记该板。

当前测试 Mac 内置 BCM_4388C2 通过 PCIe 连接。实测 macOS CoreBluetooth 拒绝发布标准 HID 服务 0x1812。没有检测到独立 USB 控制器时，默认启动仅运行网络接收器，蓝牙状态显示 `USB Bluetooth controller missing`。接入可供应用使用的控制器后重启服务。[Bumble 的 macOS 平台说明](https://google.github.io/bumble/platforms/macos.html)

`--radio macos` 保留了内置 CoreBluetooth 加经典蓝牙 HID 的诊断模式。这台 iPhone 上，原版 App 在读取加密配置时出现 `Encryption is insufficient.`，随后重连。只有这个诊断模式使用 `./board pair`、`./board target-from-usb` 和手动单次 `./board connect-hid`。默认启动不会启用此模式。

### 有线键鼠

当前 USB HID 输出使用 **CH9329 标准模式键鼠桥**。将桥的 UART 控制端通过 USB 转串口接到 Mac，将桥的 HID USB 端接到 iPhone。Mac 的串口设备名可用 `ls /dev/cu.*` 查看。下面的串口名是示例。

```sh
./board stop
./board start --serial /dev/cu.usbserial-123 --baud 9600
```

在 App 选择 USB。服务校验 CH9329 的回包、校验和及 USB 枚举状态，主机识别成功后才显示 `usb_hid: true`。支持相对与绝对指针、键盘组合键、滚轮、Eject 及 Home。CH9329 的鼠标报告仅支持纵向滚轮。普通 Mac 到 iPhone 的 USB 数据线可以建立信任和开发者连接，不能通过本后端把 Mac 枚举为 USB 键鼠。

这台 iOS 26.7.3 测试机通过普通数据线建立了受信任开发者连接。用于这次测试的开发工具要求 iOS 27.0 或更高版本才能走对应的输入接口，因此尚未验证普通数据线直接控制。当前测试没有接入 CH9329 实物。

## 启动、停止与构建

要在蓝牙配对前单独接收这部 iPhone 的屏幕镜像，先在 iPhone 的「设置 → 无线局域网 → 当前网络 → IP 地址」查看 IPv4。运行 `./board stop`，再运行 `./board start --airplay-peer 手机IPv4`。在手机控制中心选择「屏幕镜像 → Manina Mac」。指定地址仅对本次启动生效，服务只接收来自该地址的 AirPlay。状态显示 `streaming` 表示已经收到视频帧。原版 App 连接后仍使用加密 BLE 配置和经过认证的视频通道。

```sh
./board start
./board status
./board stop
```

`./board run` 在前台运行，Ctrl-C 退出。多个物理网络接口可用时，`./board start --interface en0` 指定 App 应连接的网卡；`--ssid` 可以填写已有 Wi-Fi 名称。更换 App 所在手机前，停止服务再运行 `./board forget`，即可清除服务保存的手机绑定、通知订阅和诊断模式的键鼠目标。macOS 和 iOS 的系统配对记录可在各自的蓝牙设置管理。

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

虚拟 HCI 控制器测试执行完整的 SMP 配对与加密、加密前的拒读、原版 App 通知订阅及请求应答、同一连接的三种 HID 报告、绑定重连和 USB 模式的服务发现。当前机器未接入独立 USB 蓝牙控制器，实机 BLE/HID 互通尚待验证。其他协议测试包括真实 RTSP 配对、认证失败、连接替换、键鼠报告和通过伪终端执行的 CH9329 请求/回包。安装 `ffmpeg` 并将原版仓库放在同级 `esp32-iphone-agent` 目录后，测试还会编译上游 iOS 的 `LanAuth`、`VideoAssembler` 和 `AudioRecord`，解密真实 TCP 测试流并逐帧比对 H.264 解码结果。可通过 `MANINA_UPSTREAM` 指定上游检出目录。此测试不会操作手机。

## 来源与许可

Based on **ESP32 iPhone Agent** by Henry Yuan. 原版协议对照提交为 `0bd58566a8ea1759ce82698e3c8111f6aac59566`。公开发布衍生项目、演示或视频时，请注明原项目与作者。[上游仓库](https://github.com/onehumanbeing/esp32-iphone-agent)

原版 MIT 版权声明见 `LICENSE` 和 `NOTICE`。独立的原生 AirPlay 接收程序及 UxPlay 补丁遵循 GPL-3.0，全文见 `native/LICENSE-UxPlay`。[UxPlay](https://github.com/FDH2/UxPlay)
