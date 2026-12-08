# TKG880 出厂测试工具

仓库副本已清空配置样例及默认密码，请在工位配置中填写实际凭据。生产记录、station.json、生成的 EXE 和 ADB 分发包不入库。Windows 单文件构建前需在 adb/ 放置官方平台工具的 adb.exe、AdbWinApi.dll、AdbWinUsbApi.dll；bin/ 内 ARM 程序通过 board/build.sh 生成。HAL 仍从独立维护的 tk8710_hal 源码构建。

## 工位操作

1. 启动 `TKG880_FactoryTool.exe`。点击“工位配置”，按页填写并保存参数。配置保存在程序旁的 `station.json`。各工位实例使用独立生产编号段和记录目录。
2. PCB 页选择 USB ADB 或网线 SSH。USB 方式点击“刷新 ADB”选择设备。网线方式通过发现 GWID 查询 IP，并经 SSH 校验板端 GWID 和硬件序列号。当前 SDK 的默认发现 GWID 为 `9999999999999991`，可在工位配置或 PCB 页改用实际烧录值。发现重复 GWID 时，仅接入一台使用该默认编号的板后再测。
   4G 方式先在本机穿透工具中启动对应 GWID，回到 PCB 页选择“4G 穿透 SSH”，填写网关 GWID 和该行的 Shell Link（例如 `127.0.0.1:10022`），并保持穿透连接到测试完成。SSH 使用 Shell Link 的端口以及工位配置的账号和凭据。测试和服务恢复完成后，工具会在板端下发 FRP 切换。旧穿透断开后，用本轮日志中的 GWID 新建穿透连接。
3. PCB 页录入工位获配的起始 MAC 和产测日期（默认当天）。测试项目默认全选，可逐项取消。勾选 GPS UART 或 TK8710 外部脉冲同步时，点击“烧录并测试”会提示接好 GPS 天线。两项都勾选时，GPS UART 通过后执行同步自检，结果见 `pps-sync.log`。中断和硬复位自检的读数见 `irq-reset.log`。十一项全部通过并完成恢复后，程序把产测日期写入 Excel，并按日期对应的 ISO 周接续编号。部分测试保存本轮记录，使用原设备和原编号继续测试。
   网线和 4G 方式会写入并回读 GWID 和持久化 MAC，运行中的 MAC 在板卡重启后生效。未结算的烧录编号按板卡序列号保存。复测沿用该板编号，新板会避开已分配的 MAC。
4. 整机页输入待测网关 GWID，选择连接方式并按提示准备射频工装。网线 SSH 使用 UDP 发现服务查找 IP。4G 穿透 SSH 使用穿透工具提供的 Shell Link，测试期间保持穿透工具运行。Desense 和三频点 ACM 默认全选，可逐项取消。上位机通过 SSH 回读 GWID，暂停业务守护并执行所选测试。4G 模式下板端保留 4G 和 FRP 连接。两项都用独立 ARM 程序和本地时钟，无需 NS、MQTT 或测试终端。
5. PCB 和整机为独立工位。组装后输入整机 GWID 即可测试，无需导入或关联 PCB 结果。程序分别在 `records/<GWID>/PCB/` 和 `records/<GWID>/整机/` 下创建每轮目录，保存 `run.log`、`summary.json`、原始数据及图表。缺少 GWID 时归入 `records/_未识别/`。

## 工位配置

| 配置 | 用途 |
| --- | --- |
| `gps` | UART 间隔、超时、最低在用卫星数及最低平均 SNR。版本查询最多 3 次，有效应答后再采样。限值按 10 条中最小值比较。PPS 是可选项。启用时确认工装已使 AG32 输出同步脉冲，并填写周期、偏差及最小边沿数。 |
| `i2c_bus` | 8 路 1255 模块的 I²C 总线号。 |
| `gateway_id_suffix` | GWID 的后 4 位，默认 `"0880"`。接受 4 位十六进制字符串，写入时统一为大写。 |
| `pcb_mqtt` | PCB 烧录使用的 MQTT 地址、端口、账号及密码。页面遮蔽密码，运行日志仅显示地址、端口和账号。烧录时写入并回读 `/etc/config.json`。 |
| `network` | 整机默认 GWID、UDP 发现端口和单播扫描网段、SSH 端口与用户名。SSH 可使用工位已有的私钥、SSH agent 或密码环境变量。首次连接后记录主机公钥，密钥变化时报告连接失败。 |
| `ethernet.peer` | 网线 SSH 测试使用的 eth0 同网段对端 IPv4，留空时尝试默认网关。USB ADB 和 4G 穿透 SSH 只判定 eth0 状态和 MAC 是否可读，链路、IPv4 和路由作为参考记录。 |
| `registers` | 空配置自动使用已验证摘要的板载 `/userdata/Test8710W_R_Reg --testreg`，核对八组错误计数。该程序会调用 eFuse 流程，其异常单列。自定义程序需配置路径、SHA-256、参数和成功日志正则。 |
| `desense` | 频段、步进模式、扫频轮数、单轮超时、同频同天线多轮平均后的噪底上限。 |
| `acm` | 三个不同的测试频点，单位 Hz，范围 470000000–510000000，默认 470000000、490000000、509000000。另可设置周期触发间隔、每频点超时和最大 I/Q 样本方差。 |

GPS、Desense 和 ACM 的限值由工艺填写，缺失时记为“待判定”。ACM 优先读取本机 `/userdata/TxDC/txadc.txt`，缺少该文件时使用内置的默认 TX DC 参数，来源记入本轮日志。PCB 逐路检查 1255 的 EEPROM 校准字，原始回包和判定写入 `rf-eeprom.log`。

在「工位配置 → 射频」设置两个 Desense 门限。默认 470–510 MHz、500 kHz 步进、5 轮，先对每个频点和通道的 dBm/Hz 读数取算术平均。判定排除最靠近 480 MHz 的 3 个采样点，默认是 479.5、480、480.5 MHz。最大噪底取剩余频点和所有通道里的最大值。最差通道频带均值先对各通道的剩余频点取均值，再取 8 路中的最大值。任一已设置指标超限即失败，两项都设置且达标才通过。

ACM 在每个频点等 HAL 初始化成功，再采集周期触发的 100 组八路因子。初始化允许 HAL 重试，初始因子保留在原始日志中。板端周期计数达到 100 或上位机收到 100 组完整周期因子时，记录采集成功。通过门限只比较 100 组完整周期因子各通道的 I、Q 样本方差（分母为 99）。因子回传不足时重读一次，仍不足则该频点方差待判定。

整机页的「查看图表」显示最近一次有图表的整机记录。Desense 绘制八路多轮平均扫频曲线，标出判定排除范围。ACM 在每个配置频点各用一张图叠加八路 I/Q 散点，双轴统一为 −2 到 2。收到 100 组完整因子后生成该频点的八路 I/Q 方差图。PNG 文件随记录写入 `charts/`，工位门限已设置时标在图上。

## 构建

在 WSL 中加载 RK3506 ARM SDK 后执行以下命令。示例从本工程目录启动。

```bash
source ~/arm-buildroot-linux-gnueabihf_sdk-buildroot/environment-setup
bash board/build.sh /mnt/d/CodexWorkSpace/tk8710_hal_v1.6
```

该命令创建独立射频测试程序 `bin/factory_acm`、`bin/factory_desense` 和 PCB 所需的 ARM 辅助程序。构建需要 HAL 工程中的 TRM 和扫频服务改动，产测专用配置由对应程序的构建参数启用。

Windows 端从本工程目录执行以下命令。

```powershell
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
python main.py
python -m PyInstaller --noconfirm build.spec
```

产物位于 `dist/TKG880_FactoryTool.exe`。板端程序由对应工位通过 ADB 或 SSH 上传。同一块板由 `/userdata/tkg880-factory.active` 保护。本轮测试结束后工具自动清理板端状态，恢复本轮暂停的服务，并单独记录业务联网状态。
