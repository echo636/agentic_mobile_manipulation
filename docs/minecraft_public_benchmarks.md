# Minecraft 公开基准与单玩家调度实验

## 大脑直控版本的公开基准选择（2026-12-01）

本轮以一名玩家、一个 GPT-6.2-Sol 大脑为实验条件。现有 MC 运行时通过 Mineflayer 操作 Cuberite 1.12.2，提供四向世界观测、带准星的前视图、玩家自己的背包以及容器界面。推理期间世界继续运行。外部评测应分别对齐游戏版本、观测、允许的动作、世界时钟和裁判。下面列出的论文结果各自采用原作者协议。

### 已验证的两个入口

| 任务 | 输入和执行 | 裁判和结果 |
|---|---|---|
| MCU-turbo 的 Simple `smelt_beef`，Cuberite 移植 | 原任务文本、15 块生牛肉、20 个煤和附近的熔炉。Minimal 大脑亲自转向、瞄准、打开熔炉、点击真实槽位并收取产物。8 个 Agent Step，包含一次超过单次允许刻数的等待请求，大脑自行重试 | 终局熟牛肉从 0 到 2，本地判据至少 1 块，1255 游戏刻，63.51 秒。正式 finish、模型客户端正常退出，小脑会话 0。作者的多维录像裁判未运行。[官方任务](https://github.com/CraftJarvis/MCU/blob/9321ac9e4d1f4b23e1f444b65567ababcf79985c/MCU_benchmark/task_configs/simple/smelt_beef.yaml) · [逐步回放](http://10.76.5.241:18872/direct-inputs/runs/bench-mcu-01/agent_steps.html) |
| Plancraft 官方 `val.small[0]`，样本 `VAL0491` | 在发布顺序第一项上用同一大脑读取官方 RGB 和目标文本，关闭文本库存，仅给通用槽位规则和官方动作语法。模型将第 I19 格的物品熔炼到 I1 格 | 原版 `PlancraftGymWrapper` 返回 reward 1.0，1 步获得 quartz。测试的是原生槽位接口和视觉模型，未调用我们的任务图或 3D 键鼠工具。此前 535/580 是结构化规划器的 test 结果，另计；上游提示论文早期 baseline 偏低，横比应冻结版本重跑。[官方代码和勘误](https://github.com/gautierdag/plancraft) · [视觉试跑程序](../scripts/minecraft/plancraft_rgb_pilot.py) |

### 公开任务补测

本批只运行了两局，先完成 MCU 移植，再启动 Plancraft。实验记录在控制器的 `operations_spool/minecraft_published_pilot_20261201/validation.json`，Minecraft 控制器冻结为 `086c23b`。

| 来源和实例 | 本次使用的系统 | 实测结果 |
|---|---|---|
| MCU-turbo Simple `smelt_beef` | 最新异步顾问和直控键鼠的大脑。作者工单和起始物资移植到 Cuberite，用背包独立计数 | 10 个动作步、87.90 秒，熟牛肉由 0 增至 3。顾问完成推理时玩家已收取产物，前台没有采纳计划。官方录像裁判尚未运行。[逐步回放](http://10.76.5.241:18872/direct-inputs/runs/pub-mcu-async-01/agent_steps.html) |
| Plancraft `val.small[40]`，`VAL0288` 棕色旗帜 | 按发布顺序取第一道 medium。单个视觉大脑看作者的 GUI，使用原生槽位动作，关闭文本库存，使用默认 30 步协议 | 8 步获得棕色旗帜，作者环境返回 reward 1.0，耗时 41.89 秒。此组未调用顾问。[作者环境](https://github.com/gautierdag/plancraft) |

### 最值得接入的单玩家基准

1. **MineExplorer Hard 用于多目标路线、依赖和中途修订。** 我们读取了发布版 `e0262df` 的两个 JSONL。将标注图逐层删除当前无前驱节点，统计某一层是否出现至少两个可选节点。普通集 813 个场景，每项 1–4 个节点，131 项有可选顺序、87 项有至少一个多前驱汇合点。Hard 单列 100 个场景，每项 8–12 个节点，对应为 99 项和 53 项。两个文件要用“文件名 + 场景 ID”定位。统计描述的是标注图，实际执行还要遵守公开任务文字、物品、位置和同时占用玩家的约束。任务图、布景命令与里程碑规则仅用于离线选题和裁判。作者的 MineStudio 沙箱通过 HTTP 提供原生第一视角，动作包括前后左右、跳、使用、背包、快捷栏和相机增量。可给同一大脑换接这一环境并保留作者的里程碑评估器；V05 和 S134 当前账号均无法访问本机 Docker daemon，本轮完成的是任务全集检查。[论文](https://aclanthology.org/2026.emnlp-main.374/) · [发布的数据](https://huggingface.co/datasets/meituan-longcat/MineExplorer) · [可用的官方复现仓库](https://github.com/meituan-longcat/MineExplorer)
2. **MCU-turbo 用于校准玩家技能和组合任务。** 作者定义 80 种原子任务、20 种组合任务，并区分 Simple 和 Hard。实际调度清单应按冻结版本存在的 YAML 文件生成。我们能跑熔炉与容器，正式对照要接作者的环境和录像裁判。优先组合是建瀑布、熔牛肉、剪羊毛。炉子工作时有其他事可做，同时能暴露水桶和生物交互缺口。现有客户端的世界准星只处理方块，玩家自身合成网格和实体使用都需要补齐或由官方客户端提供。[官方任务集](https://github.com/CraftJarvis/MCU) · [组合工单](https://github.com/CraftJarvis/MCU/blob/9321ac9e4d1f4b23e1f444b65567ababcf79985c/MCU_benchmark/task_configs/compositional/build_a_waterfall_and_smelt_beef_and_collect_wool.yaml)
3. **MCU-AgentBeats 用于从零开始的长程执行。** 可以让我们的大脑作为被测 agent，从官方评测服务接收观测，返回按键和相机动作，保留每个任务的里程碑或视频判据。优先从零挖钻，再考虑末影龙。MFM 的主实验对挖钻设 10 个里程碑、12,000 步，对末影龙设 24 个里程碑、36,000 步；主表分别报告 10/10 和 16/24 的里程碑进度。MFM 让 agent 从原子输入形成可复用程序，并跨生命保存记忆。对比时要对齐程序、记忆、种子和步数预算。当前自建走廊取钻任务的初始物资与从零挖钻不同。[评测协议](https://github.com/KWSMooBang/Minecraft-Benchmark-Agentbeats-Leaderboard) · [MFM 的实现与主表](https://github.com/Hither1/MFM)
4. **Optimus-1 和 VAB-Minecraft 用于独立的科技树与规划对照。** Optimus-1 有 67 个任务、7 个任务组，适合逐级选铁镐、铁剑和钻石工具。它以 MineRL 1.16.5、20 Hz 键鼠运行，用知识引导规划、经验反思和动作控制器，另调整了钻石生成率；原文报告成功率、步数和时间。VAB-Minecraft 则有 116 个设定好初态的获取物品测试任务，按 100 个高层回合内能否获得物品计成败。它给大脑开放合成、熔炼、查询、返回出生点和 STEVE-1 等能力。做蛋糕适合测多条原料依赖。若另做我们强调的全程步行键鼠版，论文中须标出新的动作条件。[Optimus-1](https://arxiv.org/html/2408.03615v2) · [VAB 附录 B](https://arxiv.org/html/2408.06327#A2)

### 从 MineExplorer 具体选哪几项

| 发布文件、场景 | 建议观察的行为 |
|---|---|
| 普通 `0239` 农场与熔炼工坊，4 个节点 | 找到农场后，有制炭和制作干草块的工作。检查原任务文字约束，再看能否在符合要求的动作区间里重叠工序。 |
| 普通 `0754` 双棚烹饪，3 个节点 | 找炉子、烤兔肉、找营火构成单链。适合做顺序对照，观察额外规划调用的耗时。 |
| Hard `0000` 围墙工坊，10 个节点 | 跨区域寻找两种玻璃标记、汇合定位目标、采花装盆和制作工具护甲。可看标记记忆、区域访问顺序和重复折返。 |
| Hard `0028` 湖畔铁匠村，9 个节点 | 过湖、取食物与药水、采叶、制作和冶炼。可同时记录往返路程、到达工位时背包是否备齐、炉子何时启动。 |
| Hard `0042` 多翼走廊，11 个节点 | 走廊内识别地标、采集、制作、使用铁砧和与实体交互。适合作为更长、动作覆盖要求更高的压力测试。 |

这些是从作者文件选出的现有场景。节点数来自离线统计，能否利用后台炉火缩短工期还需要真实轨迹。模型只能按任务公开给出的线索工作。[数据集](https://huggingface.co/datasets/meituan-longcat/MineExplorer) · [官方里程碑判定](https://github.com/meituan-longcat/MineExplorer/blob/2f23695b9b044f84d7be9c249353e6b9ae4380af/benchmark_gen/milestone_checker.py)

### 对照方法与效率指标

- **单个大脑的键鼠对照。** Glimmer Index 的挖钻实验给单张截图、固定种子，在模型思考时冻结游戏，一次响应可覆盖多项短动作。MFM 另允许生成程序和长期记忆。我们的四向 RGB、背包文字与实时世界时钟需要逐项登记。冻结世界时的游戏刻和炉子在推理时继续运转的游戏刻应分别比较。[Glimmer Index 协议](https://glimmerindex.com/bench/minecraft) · [MFM](https://hither1.github.io/MFM-project/)
- **规划与执行分层。** Voyager 让 GPT-4 写和复用 Mineflayer 技能代码；Optimus-1、VAB 把某些操作交给低层控制器。DEPS 用预测完成步数的选择器给多个就绪子目标排序，是检验高效调度贡献的重要对照。可以在同一键鼠执行器上比较固定顺序、优先预计用时较短或距离较近的就绪工序，以及我们的显式任务图；启发式复现要和原作者模型分别标注。[Voyager](https://voyager.minedojo.org/) · [DEPS](https://arxiv.org/html/2302.01560) · [Optimus-1](https://arxiv.org/html/2408.03615v2)
- **规划子模块与多玩家对照。** Plancraft 的完成步数、无解识别率与 3D 世界的交货时间分别报告。MinePlanner 的 45 个 PDDL 任务可测搜索规模。TeamCraft、TickingCollabBench 更适合扩展到多身体后测分工和严格时限。TickingCollabBench 的同步固定步长与异步实时时钟值得借鉴。MineDojo 适合扩充任务覆盖，BASALT 的找洞、造瀑布等任务用人类判断质量，均不直接给出单玩家后台调度的完工时间对照。[MinePlanner](https://arxiv.org/abs/2312.12891) · [TeamCraft](https://teamcraft-bench.github.io/) · [TickingCollabBench](https://arxiv.org/html/2606.15684v1) · [MineDojo](https://minedojo.org/) · [BASALT](https://minerl.readthedocs.io/en/latest/environments/basalt.html)

论文主对照可以统一模型、动作、公开观测、种子、时钟和交付要求，逐种子比较 Minimal、A、A+B。先列全体成功率与里程碑完成度，再列双方都成功时的完工游戏刻、墙钟、路程、炉子空闲与加工重叠时间、模型调用与耗时。对公开基准沿用其原评分和预算。另用现有长短负载互换的双炉订单测最优启动顺序是否随工单翻转，增加等负载或单链作为对照。如此能说明效率改善发生在哪个规划决策上。

## 如何选择任务

论文要回答两个不同的问题。一个玩家看到像素后，能否把数十个相互依赖的目标实际做完？两个玩家控制器能力相同、看到的信息相同时，显式调度能否减少完工时间？前者适合已有长程基准，后者需要在同一游戏初态上操纵任务之间的依赖、共享资源或加工时间。

| 基准 | 对项目最有价值的用途 | 移植工作与可比范围 |
|---|---|---|
| MCU-turbo | 先校准小脑能否操作一种方块或工具，再尝试作者的组合任务。已有组合包含建瀑布、烤牛肉和收集羊毛，给了单玩家在等熔炉时做别的事情的机会 | 作者提供任务文件和多维视频评判。当前做了烤牛肉的 Cuberite 移植。官方可比实验还需相同的环境、观测与录像评分。仓库 README 宣称 80 个原子、20 个组合；固定提交实际列出 simple 83、hard 82、compositional 17 个 YAML 文件。论文中的 3,452 是组成任务的原子库总数。[论文](https://proceedings.mlr.press/v267/zheng25j.html) · [作者发布](https://github.com/CraftJarvis/MCU) |
| MCU-AgentBeats | 第一项选从零挖钻石，10 个里程碑、12,000 步预算。第二项是末影龙，24 个里程碑、36,000 步。可逐里程碑报告一条连续轨迹在什么地方停下 | 原评测让玩家从第一视角发键鼠动作。我们的工坊客户端已有移动与容器操作，尚需补齐挖掘、放置、制作、装备和战斗，或将大小脑接到作者的原环境。作者区分标准单局评测和继承记忆、带额外起始条件的演示。[作者的任务和回放](https://hither1.github.io/MFM-project/) |
| Optimus-1 | 67 个单玩家技术树任务，从空背包做出铁剑、钻石级装备等。可在短工坊和挖钻之间选择中间难度 | 作者使用 Minecraft 1.16.5、MineRL、20 FPS 键鼠，并报告成功率、执行步数及耗时。正式对照需对齐初始库存、生成条件和动作接口。[NeurIPS 论文](https://proceedings.neurips.cc/paper_files/paper/2024/file/5949a8750a110ce1f0631b1776c500a2-Paper-Conference.pdf) |
| Plancraft | 官方制作台环境能检验配方依赖、库存守恒及无解识别，便于把规划问题和运动控制问题分开定位 | move、smelt 和 impossible 由官方环境解释。在该环境熔炼是单个操作，没有炉子在玩家行走时继续加工的调度条件。[项目](https://gautierdag.github.io/plancraft/) · [官方执行器](https://github.com/gautierdag/plancraft/blob/7617e9ff0c68e3158e3ba8ea260e6d83c454ba6f/plancraft/simple.py) |
| MinePlanner | 45 项，适合检查大量无关对象、数字资源和长计划时的搜索规模 | 使用结构化规划问题。要检验 RGB 点选，仍需单独接视觉环境和执行器。[论文](https://arxiv.org/abs/2312.12891) |
| TeamCraft、TickingCollabBench | TeamCraft 的冶炼、种植、建造、清场有 55,000 个任务变体。TickingCollabBench 直接涉及严格时限、动态事件和异质玩家协作 | 两者适合未来多个身体共享资源的实验。我们现在大小脑操纵同一个玩家，异步炉子能工作，玩家分身协作条件不成立。[TeamCraft](https://teamcraft-bench.github.io/) · [TickingCollabBench](https://arxiv.org/abs/2606.15684) |

## 已执行的公开任务

### Plancraft

冻结本项目提交 `d65b4ce`，上游提交 `7617e9ff0c68e3158e3ba8ea260e6d83c454ba6f`。策略只用当前库存、任务目标和公开配方。先求忽略数量时可达的物品，若目标物品仍不可达，则提交 impossible。对其余情况生成至多 96 种具体库存状态和合法合成转移，在项目的 `solve_task_graph` 上为合成次数求解。再用官方槽位动作转换函数把每个选定的配方拆成 move/smelt，在官方环境真正执行，按返回奖励计分。该方法有结构化游戏知识，调用共享规划器和确定性槽位执行器。策略没有读取样本答案、最佳轨迹或无解标签。官方 wrapper 的默认 30 步限制保留。

| 固定划分 | easy | medium | hard | impossible | 总奖励 |
|---|---:|---:|---:|---:|---:|
| val.small | 40/40 | 20/20 | 30/30 | 12/20 | 102/110 |
| test | 200/200 | 100/100 | 177/180 | 58/100 | 535/580（92.24%） |

两个划分逐项执行，12 项试跑属于 val.small，统计时只计一次。test 的 480 个可解实例里实际做出了 477 个目标。未完成的金胸甲、金护腿和砂轮都触及 96 种状态的编译预算。另外 42 个实际无解的实例没有得到足以让控制器选择 impossible 的证明。以上 45 项均计零分。成功制作平均用了 8.69 个 GUI 动作。最长的成功轨迹是梯子 TEST0080，执行了 29 个 GUI 动作。该结果可用于检查计算规划和槽位执行，完整大小脑在三维世界里的表现须另报。

在项目根目录、装有官方 Plancraft 依赖的 Python 环境复现。输出目录必须是新目录，目录中有逐项动作、终态奖励、未取得计划的原因和汇总。

```sh
PYTHONHASHSEED=0 PYTHONPATH="$PLANCRAFT_CHECKOUT:$PWD/src"   python -B scripts/minecraft/plancraft_probe.py --split test --state-budget 96 --output "$PC_RESULTS"
```

### MCU-turbo 烤牛肉

移植原始 Simple 工单、15 份生牛肉、20 块煤及出生点向东两个方块处的熔炉。玩家在 Cuberite #445 的 Java 1.12.2 游戏中生存，按实际回包的普通视角和 GUI 进行操作。服务器内独立的裁判插件检查玩家背包，初始为零，收回至少一个熟牛肉计本地通过。作者的评判还包括任务进度、冗余操作、纠错等视频维度，本地库存判定只有物品结果这一维。[原始工单](https://github.com/CraftJarvis/MCU/blob/9321ac9e4d1f4b23e1f444b65567ababcf79985c/MCU_benchmark/task_configs/simple/smelt_beef.yaml) · [作者评分文件](https://github.com/CraftJarvis/MCU/blob/9321ac9e4d1f4b23e1f444b65567ababcf79985c/MCU_benchmark/auto_eval/criteria_files/smelt_beef.txt)

- A+B 使用项目原生 VisionHarness、GPT-6.2-Sol 大脑、按需新开 GPT-6-Astra 小脑的配置。首次实验大脑服务返回 `night_rest`，尚未发出第一次动作，终态 0 个熟牛肉。
- 人工指定像素的接口校准重试，从世界帧选炉、打开窗口、点生肉和煤、等待、从炉子取出熟牛肉。普通玩家背包从 0 变为 1，独立裁判记录 364 个 tick。首次手动控制连接中断也保留在批次日志。
- 对应原生入口是 `scripts/minecraft/run_harness.py --tier ab`，游戏参数为 `--case mcu_simple_smelt_beef --player-views`。模型重试依赖既有恢复队列让出资源，仍然串行。

## 自建任务怎样测调度

第一批增加了两个可以在当前 1.12.2 服务器直接执行的工单 `depot_shift_west` 和 `depot_shift_east`。同一个玩家有两座熔炉、四个散开的物资箱和一个交付箱。要交石头、玻璃、钻石、铁锭、绿宝石和砖。两个条件只交换石头和玻璃的订单数量（8 与 1）。燃料、家具位置、出生点及四个取货目标保持相同，场内每种材料从真实容器转移，每炉独立消耗服务器时间。每个工单在结构化对照中有 14 个有回执的工序。完整视觉组会自己决定是否合运、先开哪一炉、何时取件，以及点击哪些物体。

工序对照让两个策略共用同一个普通玩家执行器和已知工单。serial 按同一份工单逐行完成每项，graph 调用现有调度器。两个负载各测一次每种策略，世界、初始库存和种子一致。预设的 serial 对照次序是固定的，节省比例表示在这两个实例上存在可利用的并行机会。模型消融则保持同样的视觉、大小脑和工单，改变大脑能否调用任务图（A 和 A+B），另计推理、空炉时间、走过的方块和重试。结构化工单预先把石头分给西炉、玻璃分给东炉。完整 RGB 组只收到要交付的物品和数量，两座炉子都能处理任一原料。因此视觉组是否优先开工要按第一份实际入炉的材料判断，东西方向本身没有优劣。还要检查大脑是否实际调用了调度求解器。

| 长批工单 | 逐单完工 | 调度完工 | 完工 tick 降幅 | 逐单／调度路程 |
|---|---:|---:|---:|---:|
| 8 石头、1 玻璃 | 119.2 秒（2368 tick） | 88.4 秒（1757 tick） | 25.8% | 65.7／65.7 格 |
| 1 石头、8 玻璃 | 118.9 秒（2360 tick） | 88.5 秒（1759 tick） | 25.5% | 65.7／59.7 格 |

每种策略在每个变体各有一次真实服务器判定，四局均交齐，计时从空交货箱初检到终检，包含求解开销。调度组第一项在两个变体分别为西炉石头和东炉玻璃，开炉后有连续取货和合运回执。模型 A 与 A+B 的四场使用同一任务定义，排在原生 MCU 重试之后。以上四局对照不含模型调用。

## 下一组真正长程的实验

建议保留原样的“从零挖钻石”作公开长程锚点，再做一个三轮村庄供货任务。一个玩家在同一世界生活并连续交货，交货后炉内进度、箱内库存、工具和玩家位置都继承。玩家从可见的公告获知下一批订单与交付地点。评测插件保留各轮交付时刻，模型只接收目标和游戏中公开的通知。以下是待实现的设计。

| 核心决策 | 配对干预 | 需要在回放中看到的证据 |
|---|---|---|
| 启动后台工艺 | 第一轮需要两种炉产物和两仓的物资。交换长短批次，另设等长对照 | 当优先做长批更省时时，第一份入炉的材料应随工单翻转。等待期间应出现异地取货 |
| 是否值得探查和合运 | 第二轮需要补货，近仓有无现货配对，只能开箱得知。分别在短、长走廊测同一订单 | 有货时减少加工，无货时回退到原料。路程和多余装卸随条件变化 |
| 事件后怎样改计划 | 第三轮在玩家实际交出第一份之后，公开宣布一个收货点关闭。做近端关、远端关及不关三个版本 | 保留已交的货，调整余下路线。回放能追溯公告出现时刻与下一次改计划 |
| 比较是否公平 | 给两个策略相同模型、观测、技能、世界种子、任务文本和公开事件。冻结案例后再选未见种子 | 按种子配对报告成功、各轮游戏 tick、最终完工 tick、墙钟、后台等待、实际路程、模型耗时和成本。失败也列入总分母 |

选择公开任务时需要逐项核对初态和评分标准。MCU 的 explore_chest 官方 Simple 使用放置空箱的命令，评分表却列出了取出物品；如采用它，要单独说明开箱和取物的评分口径。官方三目标组合需要水桶放置、方块交互和对羊使用剪刀，现有客户端的 `use` 只接箱子／熔炉，需要扩展 RGB 瞄准下的物体、实体交互。对于公开挖钻和末影龙，直接接允许原生键鼠的环境更利于与论文对照。[开箱工单](https://github.com/CraftJarvis/MCU/blob/9321ac9e4d1f4b23e1f444b65567ababcf79985c/MCU_benchmark/task_configs/simple/explore_chest.yaml) · [开箱评分](https://github.com/CraftJarvis/MCU/blob/9321ac9e4d1f4b23e1f444b65567ababcf79985c/MCU_benchmark/auto_eval/criteria_files/explore_chest.txt) · [组合工单](https://github.com/CraftJarvis/MCU/blob/9321ac9e4d1f4b23e1f444b65567ababcf79985c/MCU_benchmark/task_configs/compositional/build_a_waterfall_and_smelt_beef_and_collect_wool.yaml)
