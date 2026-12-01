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

## 使用机器人项目的原生 Harness

`run_harness.py` 是三组对照的统一入口。它启动项目已有的 `VisionHarness`、桥接服务、FastMCP 和原生模型控制器。Minecraft 适配器负责观测、局部动作和独立计分。默认 `--control direct` 让 GPT-6.2-Sol 自己发玩家输入。每次按键、相对鼠标转向、准星操作或容器槽位点击都会生成一个 Agent Step 并返回新画面。模型看到四向 RGB，前向画面准星与玩家实际俯仰一致；开箱后看到整张容器界面。WASD 相对于玩家当前朝向，按键以游戏刻为时长，GUI 点击使用当前帧上的归一化像素。输入通过 Mineflayer 发给 Cuberite，无桌面客户端或操作系统键鼠注入。原有委派实验用 `--control motor` 重现，以下表格和点选回执描述对应历史委派模式。两个控制条件分别统计。

| `--tier` | 大脑可用的机制 |
|---|---|
| `minimal` | 四个实时玩家视角、像素委派、局部操作回执、转向、结束 |
| `a` | 增加选点处的图像回显、公开状态记忆、目标树技能与笔记、历史帧回看、滚动会话交接、结束前复核 |
| `ab` | 再增加原任务图技能和求解器。由大脑根据观测给出依赖、代价与假设，把求解结果落实为下一次选点 |

大脑收到四张独立的 440×300 图。以其中一张的左上角为原点，提交当前 `revision`、`target.image_ref`、归一化 `target.point` 和 `instruction`。适配器用当前图的同一条射线选中视线遇到的第一个表面。小脑的场景图以红边标记这次选中的方块，开箱后小脑看到容器图，按槽位图上的像素点击。回执包括实际发送的控制、行走距离、玩家背包和最后一张证据图。大脑可以从下一步工具回执中复核。六次有效动作或转向后，A 和 A+B 使用原控制器的上下文交接。大脑和小脑都只能读公开观测。

单机复现时，控制器在外层运行以访问模型服务，游戏子进程独占只有回环接口的网络空间。以下变量分别指向控制器 Python（已装项目依赖、FastMCP、Pillow、NumPy）、游戏 Python（Pillow、NumPy）、已解压的服务端、1.12 材质目录（包含 `blocks/` 和 `entity/`）、上文安装的 Node 依赖和本地工作盘。启动前加载已有模型配置。每次给两个尚不存在的输出目录，实验逐局串行。

```sh
MC_SOURCE=$(git rev-parse HEAD)
MC_CASE=corridor
MC_TIER=ab
MC_ID="${MC_CASE}-${MC_TIER}-01"
MC_RELEASE="$MC_SOURCE" PYTHONPATH="$PWD/src" "$MC_CONTROLLER_PYTHON" -B \
  scripts/minecraft/run_harness.py --output "$MC_WORK/$MC_ID-controller" --tier "$MC_TIER" --control motor -- \
  bwrap --die-with-parent --unshare-net --bind / / --dev /dev --proc /proc -- \
  env NODE_PATH="$MC_WORK/runtime/node_modules" OPENBLAS_NUM_THREADS=1 \
  "$MC_GAME_PYTHON" -B scripts/minecraft/rgb_game.py --player-views \
  --install "$MC_INSTALL" --assets "$MC_ASSETS" --case "$MC_CASE" \
  --source "$MC_SOURCE" --output "$MC_WORK/$MC_ID-world"
```

分机运行时，把第二行程序参数中 `--` 后的游戏命令通过 SSH 在仿真主机上原样启动，游戏和控制器通过标准输入输出交换数据，各自写本机磁盘。`harness/events.jsonl` 保存大脑工具调用和回执，`game/decisions.jsonl` 保存小脑会话与控制，`brain/model_events.jsonl` 及后续会话保存实际传入模型的 MCP 图像。游戏目录的 `server.log` 中两条 `MC_CHEST` 是独立裁判在开局和终局读到的物品数；控制器的 `game/validation.json` 保留裁判结果及真实游戏 tick。服务限流的等待会计入世界时间、炉子会继续工作，因此解读效率时应同时查看 `motor-*/provider_waits.jsonl`、真实路程和控制次数。

## 公开基准和配对调度任务

可用的公开任务、原生大小脑与规划器的验证层级，以及自建两炉四仓的运行结果见[实验记录](../../docs/minecraft_public_benchmarks.md)。

### 录制完整玩家回合

在游戏命令 `rgb_game.py` 后加 `--record-replay`，可在游戏侧保存约每 50 毫秒一次的玩家状态。记录从初态布置后的玩家就绪开始，持续到终局评分后的退出指令，涵盖思考等待、逐步行走、转向、窗口和手上物品。录制文件独立于送给模型的决策图像。编码器按实际采样时刻生成 20 FPS 的第一视角，模型用的四向观测仍可同时保留。

```sh
python scripts/minecraft/render_player_replay.py "$MC_GAME_RUN/player-samples.jsonl" "$MC_ASSETS" "$MC_GAME_RUN/first-person.mp4"
```

程序也接受 gzip 压缩的采样文件，运行环境需含 NumPy、Pillow 和 ffmpeg。输出 JSON 记录首尾时间、样本数、最大采样间隔和编码时长，可按墙钟与大脑工具调用、小脑动作和独立裁判对齐。历史决策图像只能用于按时间查看关键帧。

### 按任务查看整局回放

[任务总览](http://10.76.5.241:18872/tasks/?page=overview) 按工单和 Minimal、A、A+B 分组。点击任一回合进入 BEHAVIOR 同款 `agent_steps.html`。默认「完整过程」连续展示大脑公开输出、工具、调用参数、实际返回附件和可放大的选点。顶部「跳至 Agent Step」对应服务端登记的 `act` 和 `look`；每步可以展开小脑指令和点击图。有调度记录时，DAG 的箭头使用求解器实际返回的 `causal_predecessors`。点击「回放此步」进入 BEHAVIOR 的双栏播放器，四向模型观测、动作前后时点、阶段进度与右侧模型记录同步。「整局录像」另开原来的墙钟播放器。

归档包含 `index.json` 和各回合 `runs/<id>/episode.json`、观测 JPEG。以下命令在独立目录构建播放器所需文件。连续记录回合保留原先的第一人称 MP4 和字幕，使用同一份原始采样导出四向视频。

```sh
python scripts/minecraft/gallery_keyframes.py "$MC_ARCHIVE" "$MC_STAGE/media"
python scripts/minecraft/gallery_trace.py "$MC_ARCHIVE" "$MC_STAGE" "$MC_CAPTURE_BATCH" "$MC_HARNESS_BATCH" "$MC_PUBLIC_BATCH"
python scripts/minecraft/render_player_replay.py "$MC_SAMPLES" "$MC_ASSETS" "$MC_STAGE/media/$MC_ID-around.mp4" --camera around
python scripts/minecraft/gallery_publish.py "$MC_ARCHIVE" "$MC_STAGE" "$MC_WEB/tasks"
```

`?run=<id>&step=<编号>` 可分享指定 Agent Step，`step=final` 打开独立裁判。`?run=<id>&t=<秒>` 可分享指定视频时刻，`view=around` 选连续四向，`view=observations` 选关键帧，`panel=trace` 打开该时刻的工具记录。采集于不同操作接口的工具图像与整局视频分别保留。
