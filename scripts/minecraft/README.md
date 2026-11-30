# Minecraft 工单实验

一个普通生存玩家在 Cuberite 的 Minecraft Java 1.12.2 协议世界中走路、开箱、点击熔炉和交货。每回合新开一个世界、一个服务端和一个玩家。服务器裁判在开始前布景、给原料并设出生点；回合中只有玩家协议操作和游戏内熔炼。开始与结束都由裁判遍历交货箱的全部槽位，核对目标物品数与额外物品数。完整研究背景见[分析报告](../../docs/minecraft_scheduling.md)。

## 运行条件

本批使用 Linux x86_64、Cuberite build 445、Node 18.20.5、Mineflayer 4.20.1、pathfinder 2.4.5，Python 3.10.12 运行游戏驱动，控制器用 Python 3.13.9 和 codex-cli 0.172.0。发布包 SHA-256 为 `929293822b419c631493d7502b31f3fa04ba82deef82c79c83dea3316d1e2aae`，可执行文件 SHA-256 为 `94b8730805225a4228a5b2a79d0a6df9672812588b2a6eb4bde77dc6293c1388`。将该发行包直接解压到一个目录，`Cuberite`、`furnace.txt`、`Protocol/` 应在同一层。[Cuberite 发行站](https://download.cuberite.org/) · [服务器源码版本](https://github.com/cuberite/cuberite/tree/ffa3279d66d82b2583363b3a6f2937196f9ca04b)

在源码仓库根目录运行；工作盘应为本地盘。下例中 `MC_INSTALL` 指向已经解压的实际安装目录。

```sh
MC_WORK=$(mktemp -d /var/tmp/mc-workshop.XXXXXX)
mkdir "$MC_WORK/runtime"
cp scripts/minecraft/package.json scripts/minecraft/package-lock.json "$MC_WORK/runtime/"
npm ci --prefix "$MC_WORK/runtime" --no-audit --no-fund
MC_SOURCE=$(git rev-parse HEAD)
bwrap --die-with-parent --unshare-net --bind / / --dev /dev --proc /proc -- \
  env PYTHONPATH="$PWD/src" NODE_PATH="$MC_WORK/runtime/node_modules" \
  python3 -B scripts/minecraft/run_trial.py --install "$MC_INSTALL" \
  --output "$MC_WORK/corridor-graph" --source "$MC_SOURCE" --case corridor --policy graph
```

`cases.json` 中的 ID 是 `stone_long`、`glass_long`、`corridor`、`workshop_delivery`。每次用新的输出目录。四种策略如下。

| 策略参数 | 输入如何变成动作 |
|---|---|
| `serial` | 按订单行顺序逐单开工、取货、交货 |
| `graph` | 从公开订单和配方机械构造工序，项目原有求解器安排执行顺序 |
| `model-direct` | 模型读玩家初始观测和公开工单，按模型给出的顺序执行 |
| `model-graph` | 相同模型、提示、输出格式。把模型给的工序及依赖交原有求解器，再按求出的顺序执行 |

## 运行模型组

用上面的启动命令选择 `--policy model-graph` 或 `--policy model-direct`。世界创建后等待 `model_response.json`。在同机第二终端、游戏的网络隔离空间之外调用下面的控制器。`MC_TRIAL` 是这一回合的绝对输出路径，`MC_CONTROLLER` 是控制器本地盘中准备留存记录的父目录。控制器需要本项目既有 YYF profile、其环境凭据、可用的项目 Codex CLI 和 Python 3.11+。

```sh
mkdir -p "$MC_CONTROLLER"
MAS_CLIENT_STATE_ROOT="$MC_CONTROLLER/state" PYTHONPATH="$PWD/src" \
  python3 -B scripts/minecraft/model_policy.py "$MC_TRIAL" "$MC_CONTROLLER/one-call"
```

执行该命令时须已出现 `model_request.json`。两机部署时只把这个公开请求送到控制器，在控制器本地执行同一命令，再把响应原子改名为游戏目录的 `model_response.json`；请求号必须一致。正式批次用 SSH 做这个传输，游戏运行在只有回环接口的网络空间中。模型收不到裁判槽位、终态计分、服务器文件或世界 seed。它获得明确公开的工作站位置、数量、初始背包、可用操作和每个配方的耗时；这是已知工单条件。模型没有截图，导航通过客户端已载入的方块与步行控制实现。

## 结果与故障定位

- `validation.json` 记录状态、实际服务端/客户端进程、源码、初始和终态计数。成功的依据是服务端终态。初始化和通信阻塞另行记录。
- `plan.json` 保留实派顺序；求解器组还包含建出的图和预测完工秒数。预测采用步行速度和交互时长先验，不能代替实际测量。
- `server.log` 中的 `MC_CHEST` 是世界 tick、额外物品数和逐目标数量。`client.log` 保留玩家的开始、各步背包回执和水平移动累计。每次转移都重开窗口核对服务端回传的背包变化，未收到回执不盲重试。
- `execution_ticks` 从发动作计划前到裁判终检，`elapsed_s` 从初始阴性检查后到终检，包含规划、模型等待及两机传输，不含服务器启动。两者在真实世界同时推进。目标是相同交货量下缩短完工时间，可能需要多走一段路。
- 游戏侧等候模型和完整计划执行无动作/总时长上限；启动、握手、协议和收尾仍有独立的故障检测。模型组每回合一次建图或排序，技能中途发现的变化没有触发高层重新规划。

## 第一人称 RGB 大小脑回合

`rgb_policy.py` 在整个回合保留一个 GPT-6.2-Sol 大脑。每次大脑对当前图像发出 `act([u,v], instruction)`，游戏驱动只接受本帧编号和当前可见表面的像素。被遮挡的物体不能穿过前景选中。驱动给选中的表面画红边，开启一个新的 GPT-6-Astra 小脑会话。小脑在同一会话内看新图并操作，直到返回完成或受阻的回执。大脑据此重新选点和发令。两层通过项目已有 YYF 模型适配器运行。

场景图由普通客户端收到的方块数据在玩家眼高渲染，四个方向拼成 880×600 的图。背包文字来自玩家自己的槽位。窗口图按服务端同步的实际容器槽位绘制，通过图上点击转成普通左键、右键或 shift 点击。坐标、方块命中缓冲、工单配置、裁判读出的交货状态保留在游戏进程内。小脑可以步行、接近父级点选的表面、打开容器、点槽位、等待及关窗。`use` 带普通客户端寻路并检查够得着且无遮挡，未逐 tick 让模型发键鼠。视图使用简化方块几何和自绘容器界面，当前动作覆盖工坊工单。

`--planning optional` 允许大脑按需调用原有的 `TaskGraphSession` 和版本化 `TaskNotes`。`--planning task-graph` 在相同观测和动作下要求大脑先按公开信息建图、遇到新证据或失败时修订。求解器给出预计顺序；接下来点哪个像素由大脑决定。仅当 `schedules.jsonl` 或当次工具回执显示实际调用时，才能把该回合记作使用了显式调度。

准备上文的 Cuberite 和 Node 依赖。游戏 Python 另需 NumPy、Pillow 以及 DejaVu Sans 字体。以下命令下载实验所用材质，解压到本地盘。控制器与游戏同机时，在仓库根目录启动。模型控制器在网络隔离区外，游戏只使用回环网络。

```sh
mkdir -p "$MC_WORK/assets" "$MC_WORK/evidence"
curl -fsSL https://registry.npmjs.org/minecraft-assets/-/minecraft-assets-1.17.0.tgz -o "$MC_WORK/textures.tgz"
echo "f648859ca882e1e08e36bc6574122863d702f26ab26685079c016991dfb00680  $MC_WORK/textures.tgz" | sha256sum -c -
tar xzf "$MC_WORK/textures.tgz" -C "$MC_WORK/assets" --strip-components=4 --wildcards \
  'package/minecraft-assets/data/1.12/blocks/*' 'package/minecraft-assets/data/1.12/items/*' \
  'package/minecraft-assets/data/1.12/entity/chest/*'
PYTHONPATH="$PWD/src" python3 -B scripts/minecraft/rgb_policy.py --planning task-graph \
  --output "$MC_WORK/evidence/controller" -- \
  flock -n "$MC_WORK/single-game.lock" bwrap --die-with-parent --unshare-net --bind / / --dev /dev --proc /proc -- \
  env PYTHONPATH="$PWD/src" NODE_PATH="$MC_WORK/runtime/node_modules" OPENBLAS_NUM_THREADS=1 \
  /usr/bin/python3 -B scripts/minecraft/rgb_game.py --case glass_long --source "$(git rev-parse HEAD)" \
  --assets "$MC_WORK/assets" --install "$MC_INSTALL" --output "$MC_WORK/evidence/game"
```

跨机部署只需在 `--` 后用 SSH 启动同一游戏命令，两端使用同一份冻结源码。每次创建全新的输出目录，后台服务另记录 unit、运行进程和主机。控制器的 `frames/` 存每次实际送模型的 JPEG，`decisions.jsonl` 存点位、原帧编号与会话，游戏端的 `server.log` 和 `validation.json` 存交货箱始末计数。回合时长包含模型推理。照片序列按模型决策采集，不能用作连续视频帧率测量。
