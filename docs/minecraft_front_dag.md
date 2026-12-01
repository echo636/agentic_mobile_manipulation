# Minecraft 独立规划顾问开关实验

2026 年 12 月 1 日，两个独立的生存世界使用同一工单、种子 301、初始库存、朝向、技能说明和交货箱裁判。先跑开启组，退出后再跑关闭组。任务要求尽早把恰好 8 块石头、1 颗绿宝石放入出生点旁的箱子。玩家有 8 块圆石和 1 份煤，另一个箱子有绿宝石，每块石头熔炼需约 10 秒。世界在模型推理时继续运行。

## 代码来源与接口

对照依据是 BEHAVIOR 实验 `front_dag_1201/physical_protocol.json` 的 `front` 发布包。其记录的源代码 SHA-256 为 `4cd30cf52d04e8feca74c6190d23a1b15918e46c090be4613693d662613807dc`，归档 SHA-256 为 `7e0285a404100f8c4da2c4cd1c8da49787c02eb8d3beb5c9ae0e91f80959e7a9`。该发布在业务工作树之外。本次从归档抽取代码，逐个校验了 194 个 Python 源文件。实验入口冻结在 Minecraft 独立分支 `feat/minecraft-front-dag@3286dd0`。游戏服务器端代码冻结在 `7046dd3`。

两组执行大脑都是 `gpt-6.2-sol/low`，使用 YYF 路由，玩家在 Cuberite #445 的 Minecraft Java 1.12.2 协议环境操作。执行大脑接收当前前向 RGB 或容器界面、自己的库存和公开动作回执。它直接控制行走键、鼠标、快捷栏、GUI 像素和等待。两组均可主动调阅已见的画面，均使用 Minecraft 玩家技能说明，回合未设置动作数或总时间上限。

- **开启顾问**。执行大脑初始化后调用 `plan_task`。原发布的 `planner_server` 把任务、玩家报告、当前 RGB、已保存的图和近期公开反馈交给独立的 `gpt-6-astra/xhigh` 会话。顾问返回剩余工序、必要依赖、建议下一段工作和记忆。执行大脑用 `update_plan` 选择可做的节点，随后才可 `act` 或 `look`。它可以修改工序、依赖和完成证据，也可以重新咨询。普通更新由执行大脑自己处理。游戏控制权始终在执行大脑。
- **关闭顾问**。保留相同的 `initialize`、`look`、`act`、`finish`、`list_skills`、`read_skill`。执行大脑自行决定工作顺序。
- **移植边界**。本次直接运行冻结包的顾问提示、输出 schema、DAG 状态管理、输入门控和独立模型调用。针对 Minecraft 更换了执行端提示、技能、相机和工具实现；沿用了 Minecraft 的模型控制器、协议客户端和独立裁判。BEHAVIOR 的机器人专用账号仅用于机器人。此前 Minecraft A/B 的 `plan_task_graph` 是执行进程中的 Python 求解器；该批两组顾问调用次数都是零。

## 实测

| 指标 | 开启顾问 | 关闭顾问 |
|---|---:|---:|
| 裁判终态（石头，绿宝石） | 通过（8，1） | 通过（8，1） |
| 首次足量交货，距起点游戏 tick | 6,239 | 5,535 |
| 到终局复核，实际墙钟秒 | 325.73 | 284.23 |
| Agent Step（act 和 look） | 32 | 33 |
| 实际行程（格） | 14.28 | 14.19 |
| 取到绿宝石时熔炉已运行 | 否 | 否 |
| 顾问调用 / 执行大脑更新 DAG | 1 / 5 | 0 / 0 |

开启组顾问看到 1 张真实前向观测，独立客户端返回有效的 4 节点 DAG，用时 46.17 秒。它建议先启动熔炉，将取绿宝石列为独立工序。执行大脑在寻找熔炉时先发现了物资箱，随即切换节点并取了绿宝石，再去点炉；它后来把两件物品的交付合并了。关闭组也先取到了绿宝石。两个回合中的首次取货都发生在点炉前。开启组多用 704 个游戏 tick 才达到交货条件，终局复核晚 41.50 秒；两组实际操作步数和路程接近。单任务、单种子、每组一次，不能估计平均效果，也无法将墙钟差值单独归因给顾问耗时。

## 复现与证据

在有 MCP 依赖及项目 YYF 配置的控制器主机上，使用 `scripts/minecraft/run_harness.py --tier advisor-on --control direct --planner-release <解包的actor目录> --output <新的本地目录> -- <游戏命令>`。关闭组使用 `--tier advisor-off`。每一局的游戏命令都应提供独立新世界、本机可写的输出目录和相同的 `rgb_game.py --player-views --record-replay --measure-work --case smelt_and_fetch`，其余安装和资产参数见批次脚本。用 `scripts/minecraft/efficiency_metrics.py` 读取本局控制器目录及服务端 server.log，获得 tick、里程和熔炼重叠指标。

批次运行记录在控制器本地 `operations_spool/minecraft_front_dag_20261201/`，包含预注册、源码文件哈希、启动脚本、每次咨询及公开返回、动作事件、验证结果和回放。玩家在 S134 主机运行，控制器在 V05。顾问的工具和配置记录在开启组的 `brain/mcp_preflight.json`、`brain/planner/events.jsonl` 及 `brain/planner/calls/*/client_result.json`。关闭组可用工具记录在自身的 `brain/mcp_preflight.json`。两组初态都由独立裁判确认交货箱为空，终态均复核箱内种类、数量和多余物品。这是项目自建的调度任务，成绩只对应该环境和实例。[逐步操作、DAG 与整局回放](http://10.76.5.241:18872/front-dag/)
