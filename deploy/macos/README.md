# NT01 macOS 台架

开发机执行 `source plugbench/deploy/macos/client.env` 后，`nt01 run` 的状态查询与队列提交都指向 Mac。客户端通过同一主机的 SSH 和 rsync 将镜像送入独立目录并取回按 run tag 归档的证据。可用 SSH config 选择用户名。Mac 端默认根目录为 /Volumes/data/plugbench，可用 PLUGBENCH_REMOTE_ROOT 覆盖。

Mac 使用用户 LaunchAgent dev.plugbench.qvanise，在 jlw 图形登录会话中运行。plist 的 PATH 包含 Android platform-tools。tools/edl/.venv 提供 Python 和 libusb 绑定，tools/edl 保存原有台架的 Sahara 工具。运行日志在 runtime/daemon.log、runtime/daemon.err。FaceTime HD Camera 由独立的 dev.plugbench.camera LaunchAgent 在任务运行时采集。图形登录用户须允许 Plugbench Camera 使用相机，历史帧由原有的任务相机接口提供。

首次用已启动的 Android 连接。适配器记住匹配 NT01 序列号的 USB locationID，后续用于识别无序列号的 EDL 和 iOS 调试端口。如果高速和超高速对应不同位置，实测确认后通过 PLUGBENCH_MAC_USB_PORTS 配置逗号分隔的两个 0x 开头的八位十六进制位置。真实转储、CDC 连续读和复位回 Android 需要实机往返验收。
