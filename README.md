# Manina Mac

在 macOS 上运行原版 ESP32 Agent / Manina iOS App 的板端服务。Mac 广播板子的 BLE 服务，接收 iPhone 的 AirPlay 屏幕镜像，再把 H.264 画面和 AAC-ELD 音频送回手机。模型和任务仍由 iOS App 运行。

## 第一次连接

1. 让 Mac 和 iPhone 加入同一局域网。在本仓库运行 `./board start`。首次运行时允许 macOS 的蓝牙权限。
2. 在 iPhone 打开原版 **ESP32 Agent**。首页如果显示「演示数据已打开」，请到 App 的「设置 → 开发者」关闭「演示数据」，从多任务界面退出 App 后重新打开。可从上游取得原版 App。[原版 TestFlight](https://testflight.apple.com/join/1xQHgJcA)
3. 在 App 的板子列表选择 **Manina Mac XXXX**。实际后缀见 `./board status` 的 `name`。接受 iOS 的蓝牙配对和本地网络授权。状态中的 `app_connected` 表示加密 BLE 配置读取成功，`authenticated_video` 表示手机已经接通局域网回传。
4. 在 iPhone「控制中心 → 屏幕镜像」选择 **Manina Mac**。看到 `airplay: streaming` 表示收到了 H.264 帧。键鼠的连接状态单独显示。
5. 在 iPhone「设置 → 辅助功能 → 触控」开启「辅助触控」。在原版 App 中选择蓝牙或 USB 输入，并依提示完成指针校准。

### 蓝牙键鼠

Mac 通过系统的 IOBluetooth Classic HID 发布键盘、相对鼠标和消费控制报告。App 的控制通道使用定制 BLE GATT。已配对的手机可以通过 `./board pair` 选择。如果 iPhone 已用数据线信任本机，运行 `./board target-from-usb` 可按手机报告的蓝牙地址选择，适合 Mac 配过多台设备的情况。这个命令需要 Homebrew 的 `libimobiledevice`。

选好手机并在 App 中选用蓝牙输入后，运行 `./board connect-hid` 发起一次键鼠连接。服务启动、轮询状态和连接失败都不会自动发起配对。首次连接时可在 iPhone 的「设置 → 辅助功能 → 触控 → 辅助触控 → 设备 → 蓝牙设备」选择 Mac。系统列表可能显示 Mac 的电脑名。`bluetooth_attempts` 是当前目标的主动连接尝试次数，`bluetooth_hid: true` 表示控制和中断两个 L2CAP 通道都已打开。`bluetooth_detail` 显示连接阶段或系统错误。原版 App 首次读取加密配置时，iOS 也可能显示板子的 BLE 配对确认。

### 有线键鼠

当前 USB HID 输出使用 **CH9329 标准模式键鼠桥**。将桥的 UART 控制端通过 USB 转串口接到 Mac，将桥的 HID USB 端接到 iPhone。Mac 的串口设备名可用 `ls /dev/cu.*` 查看。下面的串口名是示例。

```sh
./board stop
./board start --serial /dev/cu.usbserial-123 --baud 9600
```

在 App 选择 USB。服务校验 CH9329 的回包、校验和及 USB 枚举状态，主机识别成功后才显示 `usb_hid: true`。支持相对与绝对指针、键盘组合键、滚轮、Eject 及 Home。CH9329 的鼠标报告仅支持纵向滚轮。普通 Mac 到 iPhone 的 USB 数据线可以建立信任和开发者连接，不能通过本后端把 Mac 枚举为 USB 键鼠。

这台 iOS 26.7.3 测试机通过普通数据线建立了受信任开发者连接。用于这次测试的开发工具要求 iOS 27.0 或更高版本才能走对应的输入接口，因此尚未验证普通数据线直接控制。当前测试没有接入 CH9329 实物。

## 启动、停止与构建

```sh
./board start
./board status
./board stop
```

`./board run` 在前台运行，Ctrl-C 退出。多个物理网络接口可用时，`./board start --interface en0` 指定 App 应连接的网卡；`--ssid` 可以填写已有 Wi-Fi 名称。BLE 控制和 Classic HID 使用各自的配对记录。更换 App 所在手机前，停止服务再运行 `./board forget`，即可清除服务记住的 App 和键鼠目标。macOS 和 iOS 的系统配对记录可在各自的蓝牙设置管理。

构建使用 Xcode Command Line Tools、Homebrew、Python 3.11 或更新版本。首次构建需要网络。已装好工具后运行以下命令。

```sh
brew install cmake pkgconf libplist openssl@3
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

协议测试包括真实 RTSP 配对、认证失败、连接替换、键鼠报告和通过伪终端执行的 CH9329 请求/回包。安装 `ffmpeg` 并将原版仓库放在同级 `esp32-iphone-agent` 目录后，测试还会编译上游 iOS 的 `LanAuth`、`VideoAssembler` 和 `AudioRecord`，解密真实 TCP 测试流并逐帧比对 H.264 解码结果。可通过 `MANINA_UPSTREAM` 指定上游检出目录。此测试不会操作手机。

## 来源与许可

Based on **ESP32 iPhone Agent** by Henry Yuan. 原版协议对照提交为 `0bd58566a8ea1759ce82698e3c8111f6aac59566`。公开发布衍生项目、演示或视频时，请注明原项目与作者。[上游仓库](https://github.com/onehumanbeing/esp32-iphone-agent)

原版 MIT 版权声明见 `LICENSE` 和 `NOTICE`。独立的原生 AirPlay 接收程序及 UxPlay 补丁遵循 GPL-3.0，全文见 `native/LICENSE-UxPlay`。[UxPlay](https://github.com/FDH2/UxPlay)
