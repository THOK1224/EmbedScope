# EmbedScope 1.0.0 验证记录

2026-12-30，Windows 10 x64，Python 3.12.10，PySide6 Essentials 6.12.1，PyQtGraph 0.14.0，pyelftools 0.33，MCP SDK 2.4.1，PyInstaller 6.22.3。GUI 与独立转接程序均已在本机打包和启动。真实探针、板卡、目标固件、驱动组合均未测。未执行真实目标写入、控制或 harness 注册。

## 已执行的检查

在 `O:\VS Code Community\SCM Tool\EmbedScope` 运行，回归使用隔离数据目录。

```powershell
.\.venv\Scripts\python.exe -m pip check --disable-pip-version-check
.\.venv\Scripts\python.exe -m compileall -q app mcp tests
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\build.ps1
.\.venv\Scripts\python.exe -X utf8 -u tests\package_check.py
.\.venv\Scripts\python.exe -X utf8 -u tests\package_check.py 'O:\VS Code Community\agent\mcp\embedscope-mcp\embedscope_mcp.exe'
```

- pip 依赖一致，编译检查通过，最终 18 项自动测试通过。`local\unittest.txt` 记录逐项结果。
- 打包通过。第一次构建因 PyInstaller 以生成的 spec 文件为基准解析资源路径而失败，已改为绝对路径。提示缺失可选的 `pyqtgraph.opengl`，本工具使用二维绘图，已验证实际曲线显示。新构建可指定 `-OutputDir`，避免覆盖旧包。
- 包内入口和独立目录下的 stdio EXE 均实测通过 SDK 握手，协议 2025-11-25，共 23 个工具。最终测试使用外部目录入口。另验证 GUI 未启动时返回 unavailable，普通启动时 CPU 为 offline、会话空、无授权。正常关闭后窗口进程退出。测试不依赖注册客户端。
- Windows Qt 隐藏窗口渲染已检查四页。源码目录下 `local\registers.png`、`local\memory.png`、`local\waveform.png`、`local\snapshots.png` 为界面实拍。截图与下方采样统计来自不同轮次。
- 用本机 `arm-none-eabi-gcc` 编译两个 C 源文件，`arm-none-eabi-nm` 核对静态地址。MotorHandler.speed 位于 `0x20000004`，AdcBuffer[2] 位于 `0x20000010`，两个 LocalValue 位于 `0x20000018` 和 `0x2000001C`。已测数组越界、同名歧义、卸载映射停止采集、损坏文件和改扩展名的 SVD。
- 本机 Keil 目录的 STM32F100、101、102、103、105 和 STM32G431、441、471、473、474 共 10 份 SVD 均可解析。F103xx 解析出 722 个寄存器，离线核对 GPIOA.ODR 和保护范围。其他 SVD 能解析不等于可以连接对应实板。
- 用配套 OpenOCD 0.12.0（2026-01-21，Sysprogs）解析三种接口和两种协议的配置，脚本测试替代了 init，不访问真实探针。另起一个 `noinit` 进程，在回环 TCP 上实测 Tcl 标识、version、空响应及 shutdown。该步骤只验证 RPC 通道。
- 通过 Get-FileHash 核对随包文件。OpenOCD 来自 `O:\VS Code Community\SCM Tool\OpenOCD-20260121-0.12.0`，可执行文件 SHA256 为 `B51D742973528628B85BBDA349A33CF32B58096497532D2B7B82E521795A12A0`。配置为项目 `runtime\attach.cfg` 与对应 interface 和 swj-dp 脚本。
- 调试时发现 SQLite 在退出后未立即释放文件，已显式关闭连接。测试脚本曾出现参数名与载荷字段冲突，已改名并重跑。寄存器在未读状态下不再允许按位或枚举编辑普通配置。断线、撤权和丢回包测试均使用模拟器。

## 模拟联合采集

打包主程序从含空格的绝对路径启动，工作目录也含空格。`--demo` 连接 DEMO-01，独立 MCP 端用 SDK 提交请求，核对寄存器、RAM、统计、分页样本、通信变化日志、两次快照和退出记录。原始测试数据在源码项目 `local\simulation.json`，每组含 samples 和 io。下表来自 `local\check_external.txt` 的一次运行。时间为软件观察值，未扣除 GUI 和操作系统调度开销。

| 模拟对象 | 时长 | 请求周期 | 实际均值 | 最大间隔 | 每通道有效 | 每通道漏采 | 读取失败 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 单通道 RAM | 1 s | 20 ms | 19.776 ms | 32 ms | 50 | 0 | 0 |
| 同一寄存器两个位域 | 1 s | 20 ms | 20.167 ms | 32 ms | 49 | 0 | 0 |
| 三个 RAM 地址 | 10 s | 20 ms | 20.107 ms | 62 ms | 496 | 3 | 0 |

count 包含漏采的调度位置，valid 只计成功样本。任务起止与调度刻度未必对齐，不能简单用时长除以周期判断每次样本数。仿真有漏采，不能作为实机吞吐承诺。

## 与 SPEC 验收项的对应关系

| 用例 | 已验证部分 | 尚待验证 |
| --- | --- | --- |
| UI-01、UI-02 | 侧栏与日志独立恢复、隐藏重启、重复打开单一标签、关监控页持续采样 | 多显示器切换和全部 DPI 组合 |
| DEV-01、DEV-02 | 双模拟探针、运行与暂停保持、手选冲突拦截 | 真实 USB 序列号、芯片识别、连接是否干扰运行 |
| FILE-01、FILE-02 | SVD、ELF、AXF、损坏和重名样本、结构体偏移与数组下标 | 特定用户固件与厂商描述完整性 |
| REG-01、REG-02、MEM-01 | 位编辑、枚举、审批、基值变化、读清零、只写、W1C、8/16/32 位、字节序和 BIN | 真实预留 RAM 及安全外设的授权读写 |
| MON-01 至 MON-04 | 同轮合并、统计缺样、触发片段、过载停止和模拟掉线 | 实机吞吐、长时负载、物理切线 |
| SNAP-01、LOG-01 | 掩码 2、bit 1、跳过项、离线对比、请求和来源查询、隐藏期间日志 | 大容量日志滚动和磁盘故障实测 |
| MCP-01 至 MCP-03 | 拒绝、范围授权、跨界、失效、回包丢失无重复写入、客户端退出、桌面审批 | 真实客户端注册与实板联合调试 |
| ERR-01、PKG-01 | 异常注入、重新连接、含空格目录、打包 EXE、脚本加载、正常退出 | 真实端口占用、驱动异常、探针释放以及不同 Windows 环境 |

## 实机验收前提

需要已接线的板卡、完整芯片型号、探针型号与固件版本、系统驱动、协议与配置速率。先确认实物与映射，再用可独立观察的计数核对运行态。读写验证还需要明确允许操作的 RAM 范围或测试外设，以及用户对具体实机操作的授权。未完成这些步骤前，实机结果一律标为未测。

