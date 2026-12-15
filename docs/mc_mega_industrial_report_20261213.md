# Minecraft 超长程任务扩容与 `Pi v3` vs `Pi v4.1` 实验报告（2026-12-13）

## 0. TL;DR（一页速览）

- **任务长度补齐成果**：零 Benchmark 执行器/评估器改动，新造 10 翼工业综合体超长程任务 [mega_industrial_complex_seed42_v1.json](file:///mnt/data/home/sunyujie/robot_manipulation/experiments/mc_executor_20261208/tasks/mega_industrial_complex_seed42_v1.json)（空手四级采矿科技树 + 60 格主廊 10 色区 + 6 台异构炉具两波并行冶炼 + 24 个箱子含 5 个干扰箱 + **20 项最终产出**）。
  - **Gate-4 纯 RGB 参考流程一次通过**（[ref_mega_v1_r15/reference_summary.json](file:///mnt/data/home/sunyujie/robot_manipulation/experiments/mc_executor_20261208/runs/ref_mega_v1_r15/reference_summary.json)）：**304 最优原子步**（为原最长 MC 题 `factory_supply_chain` 126 步的 **2.4×**、原 `workshop_toolkit` 37 步的 **8.2×**），机器人时间 `444.4 s`，步行 `612.1 m`，`306/306` 零失败，且缺最后一把钻石镐时负向反例门禁准确返回 `False`。
- **8 组实测总览**（`n = 2` 配对 × 2 模型 × 2 臂，均在冻结 Benchmark `source_freeze_mc_thin_v2_5ee88217`、预算上限 600 步下实跑，全部 8 条记录保留）：
  - **超薄底层极限压力验证**：即便在 **176–342 原子步（87–194 轮对话）、428–850 m 行走** 的超长程任务上，`Pi v3` / `Pi v4.1` 依然把缓存命中率稳在 **`89.4%–95.4%`**、峰值上下文压在 **`40K–99K`**，11–20 分钟即可 20/20 完整通关（修复 `act_batch` 警告透传 bug 后 6/6 全通过，含首轮 bug 复现共 7/8 通过）。
  - **弱/快模型 `gemini-4-hydrogen/medium` 上，`Pi v4.1` 全面胜出 `Pi v3`（`n = 2` 配对）**：失败原子步暴降 **`-66.3%`**（`40.0 → 13.5` 步，零区间重叠），机器人时间 **`-11.5%`**（`418.3 → 370.2 s`），行走距离 **`-8.6%`**（`713.5 → 652.0 m`），墙钟时间 **`-12.2%`**（`1049.0 → 921.3 s`），真实计费输入 `eq_in` **`-14.6%`**（`114.8 万 → 98.1 万`），总计费 `eq_tot` **`-15.4%`**（`150.8 万 → 127.6 万`）。
  - **强模型 `gemini-4-neon/medium` 上，诚实结论**：`Pi v3` 在 MC 公开布局提示下已极其干净（2/2 通关，均值仅 `184.5` 步 / `2.5` 失败步 / `296.0 s` / `42.3 万 eq_in`）；`Pi v4.1` 在 `r1` 暴露出纯 Harness 层 `act_batch` 吞掉背包满掉落警告的 bug（17/20），修复后 `r2` 立刻 20/20 通关（`209` 步 / `314.2 s` / `53.7 万 eq_in`），但因 `neon` 在 MC 上一次未调用 `plan_schedule` 仅额外写了 5 次笔记，反而在强模型上多花约 `+26.9% eq_in`。

---

## 1. 新任务设计：把 MC 补齐到真正的 300 步级超长程基准

### 1.1 任务梯度对比（5 道 MC 基准 + 论文横向位置）

| 基准 / 任务 | 最优参考步数（实测模型步数） | 空间规模与交互复杂度 | 最终交付物数 | 控制接口 |
|---|---:|---|---:|---|
| 论文常见具身基准（ALFRED / EmbodiedBench / 原版 B1K） | `5–50` 步 | 单室或 2–3 室 | `1–4` 项 | 多含高层子目标或特权接口 |
| 论文 MC 规划（DEPS / Voyager / JARVIS-1 典型任务） | `10–30` 子目标步 | 单目标科技树（如 1 把钻石镐） | `1` 项 | 多用高层 API / 矿石检索 |
| 本仓 MC #1 `workshop_toolkit_v2` | `37` 步 | 1 室、1 熔炉 | `4` 项 | 纯 4 路 RGB 像素点击 |
| 本仓 MC #2 `workshop_order_v2` | `72` 步 | 4 室、2 熔炉 | `6` 项 | 纯 4 路 RGB 像素点击 |
| 本仓 MC #3 `quarry_progression_v3` | `97` 步 | 4 翼、空手采矿、2 熔炉 | `8` 项 | 纯 4 路 RGB 像素点击 |
| 本仓 MC #4 `factory_supply_chain_v2` | `126` 步 | 6 翼、4 台炉具 | `10` 项 | 纯 4 路 RGB 像素点击 |
| **本仓 MC #5 `mega_industrial_complex_v1`（新增）** | **`304` 步（模型 `176–342` 步 / `87–194` 轮）** | **60 格主廊 + 10 色区翼室 + 6 台异构炉具两波并行 + 24 箱（5 干扰箱）+ 空手 4 级镐科技树** | **`20` 项** | **纯 4 路 RGB 像素点击** |

### 1.2 10 翼工业综合体结构与五道门禁

- **生成器与任务文件**：[gen_mega_industrial_v1.py](file:///mnt/data/home/sunyujie/robot_manipulation/experiments/mc_executor_20261208/tasks/gen_mega_industrial_v1.py) → [mega_industrial_complex_seed42_v1.json](file:///mnt/data/home/sunyujie/robot_manipulation/experiments/mc_executor_20261208/tasks/mega_industrial_complex_seed42_v1.json)（122 条方块构建指令）。
- **空间分区（地面材质自然配色区分，零特权状态）**：
  - 北侧 5 翼（西→东）：`N1` 橡木（原木/甘蔗/皮革/工作台）→ `N2` 砂岩（石矿/煤矿/煤炭箱）→ `N3` 红砖（铁矿/铜矿/2 台高炉/粗铁粗金箱）→ `N4` 深板岩砖（深层金矿/钻石矿）→ `N5` 石英（红石/线/石英/工作台）。
  - 南侧 5 翼（西→东）：`S1` 苔石（2 台普通熔炉/圆石/沙子/黏土）→ `S2` 陶瓦（烟熏炉/小麦/蛋/3 桶牛奶/南瓜）→ `S3` 海晶砖（工作台/烟熏炉/土豆/生牛肉/苹果）→ `S4` 红砂岩（备用煤与干扰杂物箱）→ `S5` 铜块（批量粗铜/备用粗铁/干扰腐肉箱）。
- **核心长程规划难点**：
  1. **严格科技树前置**：空手砍 `oak_log` → `wooden_pickaxe` → 采 `stone`/`coal_ore` → `stone_pickaxe` → 采 `iron_ore`/`copper_ore` → 高炉烧铁 → `iron_pickaxe` → 采 `gold_ore`/`diamond_ore`。
  2. **6 台异构炉具两波流水线重叠**：`blast_N3a/b`（两波：32 铁 + 18 铜 + 17 金）、`furnace_S1a/b`（两波：6 圆石→石头→平滑石 + 12 黏土→砖块 + 6 沙子→玻璃）、`smoker_S2/S3`（8 烤土豆 + 8 牛排），并行调度可把总时间从串行 >600 s 压到 ~300 s。
  3. **36 格背包容量与 20 项最终产出清点**：不规划背包或误拿干扰物品时容易在终盘触发 36/36 满格溢出。
- **Gate-4 参考流程与负向反例验收**（[verify_mega_industrial.py](file:///mnt/data/home/sunyujie/robot_manipulation/experiments/mc_executor_20261208/scripts/verify_mega_industrial.py)，日志 [ref_mega_v1_r15/reference_summary.json](file:///mnt/data/home/sunyujie/robot_manipulation/experiments/mc_executor_20261208/runs/ref_mega_v1_r15/reference_summary.json)）：
  - `task_success = true`（20/20 项全部精确达标），`checks_passed = 306/306`（0 失败步），`agent_steps = 304`，`robot_time_seconds = 444.4 s`，`travel_distance_m = 612.1 m`，`wall_seconds = 136.8 s`。
  - 负向门禁：`NEGATIVE_GATE_PASS (before diamond_pickaxe -> False)`，在合成第 20 项钻石镐前独立评估器准确判负。

---

## 2. 实验中暴露并修复的 2 项纯工程/纯 Harness 问题

按汇报规范写明「改之前 / 改之后 / 为什么」（**Benchmark 冻结源码 `source_freeze_mc_thin_v2_5ee88217` 全程 0 修改**）：

1. **LiveCraft 启动 OpenAL 卡死 120 s 超时（运行环境设施）**
   - **改之前**：宿主机 `XDG_RUNTIME_DIR` 里的 PulseAudio/PipeWire 套接字导致 Minecraft 1.21.1 初始化 OpenAL 音频时无限挂起，触发 `BridgeError: Minecraft did not answer 'status' within 120s`。
   - **改之后**：在 [run_mc_pi_episode.py](file:///mnt/data/home/sunyujie/robot_manipulation/experiments/mc_executor_20261208/tools/pi_harness/run_mc_pi_episode.py) 启动 bridge 环境变量时加入 `ALSOFT_DRIVERS=null`。
   - **为什么**：关闭无头仿真器不需要的音频后端，LiveCraft 启动时间直接降到 ~18–26 s，彻底消除无意义启动超时。

2. **纯 Harness 层 `act_batch` 吞掉「背包满掉落」警告（`r1` 归因 → `r2` 验证修复）**
   - **改之前**：[mcp_server.py](file:///mnt/data/home/sunyujie/robot_manipulation/experiments/mc_executor_20261208/source/src/manipulation_agent/mcp_server.py) 组装 `act_batch` 单步摘要时，只要 `ok=True` 就只保留 `items_crafted` 等 5 个字段，丢弃 `dropped` 与 `effect.message`。导致 `pi_mega_v1_v41_neonmed_r1` 在 36/36 满格合成最后 3 样物品时，Benchmark 明确回报了 `"The inventory was full; 3 item(s) were dropped at your feet"`，但模型只收到 `{"items_crafted": 4}` 而误以为已入包，最终 17/20 失败。
   - **改之后**：在 [thin_harness.py](file:///mnt/data/home/sunyujie/robot_manipulation/experiments/mc_executor_20261208/source/src/manipulation_agent/agent/thin_harness.py) 新增通用函数 `summarize_batch_step()` 并接入 `mcp_server.py`，保留 `dropped` 字段以及任何含通用异常词（`dropped/full/partial/warning/clamped/truncated/overflow/lost/spill/insufficient`）的 `effect.message`；补单测 [test_thin_harness.py](file:///mnt/data/home/sunyujie/robot_manipulation/experiments/mc_executor_20261208/source/tests/test_thin_harness.py)（`11 passed`）。
   - **为什么**：防止压缩层丢失客观执行警告（领域无关，BEHAVIOR 与 MC 通用）。在 `r2` 中，`pi_mega_v1_v41_neonmed_r2` 与 `pi_mega_v1_v3_hydmed_r2` 均实测触发并收到了该警告（`warn=1 / 2`），立刻采取补救动作并双双 20/20 通关！

---

## 3. 实验配置说明（强弱双模型分表，口径统一）

- **底层基线 `Pi v3`（超薄原生裁剪底座）**：`--image-resolution adaptive --hoist-images on --ultra-compact on --action-batch on --thin-memory off --thin-planner off --pin-notes off`（仅留最新 1 轮图、前视图中清+侧后视图低清、图片外提至临时尾部消息保持纯文本只增前缀、超紧回执、批执行）。
- **上层组合 `Pi v4.1`（超薄底座 + 轻量上层）**：在 `Pi v3` 上打开 `--thin-memory on --thin-planner on --pin-notes on`（零领域词 `inspect_views`/`visual_history`/`update_notes`/`read_notes`/`plan_schedule`，并将模型自写笔记置顶于临时尾部消息，不破坏前缀缓存）。
- **核心计费口径**：
  - `eq_in = uncached_in + 0.1 × cached_in`（等效计费输入 token，缓存按 10% 折算）；
  - `eq_tot = eq_in + 6 × output`（综合等效计费 token，输出按 6× 折算，含思维链 token）。

---

## 4. 实测结果总表（强弱模型分表，六项具身指标 + 计费/延迟指标同表）

### 4.1 弱/快模型：`gemini-4-hydrogen / medium`（`n = 2` 配对，100% 通关）

| 实验名称 | 版本 | 轮次 | 成功（目标） | 原子步（`act`/`look`/失败） | 对话轮数 | 机器人时间 (s) | 行程 (m) | 墙钟 (s) | 原始输入 / 缓存 / 输出 (万) | 缓存命中率 | 峰值上下文 | `eq_in` (万) | `eq_tot` (万) | 上层工具调用 |
|---|---|---|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|---:|---|
| `pi_mega_v1_v3_hydmed_r1` | `Pi v3` | r1 | ✅ (20/20) | 280 (280/0/31) | 149 | 375.4 | 577.0 | 881.0 | 535.4 / 499.3 / 4.8 | 93.3% | 69.3K | 86.0 | 114.7 | — |
| `pi_mega_v1_v3_hydmed_r2` | `Pi v3` | r2 | ✅ (20/20) | 342 (340/2/49) | 194 | 461.1 | 850.0 | 1216.9 | 1018.2 / 971.8 / 7.2 | 95.4% | 98.8K | 143.6 | 186.8 | — |
| **`Pi v3` 均值 (`n=2`)** | **`Pi v3`** | — | **2/2 (100%)** | **311.0 (失败 40.0)** | **171.5** | **418.3** | **713.5** | **1049.0** | **776.8 / 735.5 / 6.0** | **94.4%** | **84.0K** | **114.8** | **150.8** | — |
| `pi_mega_v1_v41_hydmed_r1` | `Pi v4.1` | r1 | ✅ (20/20) | 285 (285/0/7) | 147 | 309.5 | 583.2 | 853.0 | 555.7 / 519.1 / 4.6 | 93.4% | 69.0K | 88.5 | 116.2 | `notes×9` |
| `pi_mega_v1_v41_hydmed_r2` | `Pi v4.1` | r2 | ✅ (20/20) | 340 (339/1/20) | 171 | 430.9 | 720.8 | 989.6 | 704.2 / 662.8 / 5.2 | 94.1% | 79.4K | 107.6 | 139.0 | `vh×1, inspect×1` |
| **`Pi v4.1` 均值 (`n=2`)** | **`Pi v4.1`** | — | **2/2 (100%)** | **312.5 (失败 13.5)** | **159.0** | **370.2** | **652.0** | **921.3** | **629.9 / 591.0 / 4.9** | **93.8%** | **74.2K** | **98.1** | **127.6** | — |
| **`Pi v4.1` 相对 `Pi v3` 变化** | — | — | **持平 (100%)** | **失败步 `-66.3%`*** | **`-7.3%`** | **`-11.5%`** | **`-8.6%`** | **`-12.2%`** | — | `-0.6pp` | **`-11.7%`** | **`-14.6%`** | **`-15.4%`** | — |

*\*注：`hydrogen` 失败原子步呈现零区间重叠（`v4.1` 最高 20 < `v3` 最低 31）；机器人时间、墙钟时间、对话轮数在两轮配对中均一致变快。*

### 4.2 强模型：`gemini-4-neon / medium`（`n = 2` 配对，含修复前 `r1` 失败记录）

| 实验名称 | 版本 | 轮次 | 成功（目标） | 原子步（`act`/`look`/失败） | 对话轮数 | 机器人时间 (s) | 行程 (m) | 墙钟 (s) | 原始输入 / 缓存 / 输出 (万) | 缓存命中率 | 峰值上下文 | `eq_in` (万) | `eq_tot` (万) | 上层工具调用 |
|---|---|---|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|---:|---|
| `pi_mega_v1_v3_neonmed_r1` | `Pi v3` | r1 | ✅ (20/20) | 193 (193/0/2) | 96 | 302.6 | 509.3 | 733.8 | 251.6 / 228.3 / 3.2 | 90.8% | 47.0K | 46.1 | 65.4 | — |
| `pi_mega_v1_v3_neonmed_r2` | `Pi v3` | r2 | ✅ (20/20) | 176 (176/0/3) | 87 | 289.4 | 427.8 | 675.3 | 197.2 / 176.3 / 2.6 | 89.4% | 40.0K | 38.6 | 54.4 | — |
| **`Pi v3` 均值 (`n=2`)** | **`Pi v3`** | — | **2/2 (100%)** | **184.5 (失败 2.5)** | **91.5** | **296.0** | **468.6** | **704.6** | **224.4 / 202.3 / 2.9** | **90.1%** | **43.5K** | **42.3** | **59.9** | — |
| `pi_mega_v1_v41_neonmed_r1`† | `Pi v4.1` | r1 | ❌ (17/20) | 212 (211/1/8) | 110 | 294.9 | 525.9 | 869.7 | 400.3 / 371.5 / 4.4 | 92.8% | 62.9K | 66.0 | 92.7 | `notes×5` |
| `pi_mega_v1_v41_neonmed_r2` | `Pi v4.1` | r2 | ✅ (20/20) | 209 (208/1/14) | 96 | 314.2 | 456.8 | 824.9 | 307.9 / 282.4 / 4.1 | 91.7% | 60.1K | 53.7 | 78.4 | `notes×5, inspect×1` |

*†注：`pi_mega_v1_v41_neonmed_r1` 运行于 `summarize_batch_step` 修复前，因 36 格满包合成掉落警告被 `act_batch` 吞掉而缺 3 项数量；保留记录。修复后 `r2` 收到警告并调用 `inspect_views` 核对后 20/20 通关。*

---

## 5. 关键发现与跨基准规律（BEHAVIOR + Minecraft 统一视角）

1. **长程任务规模已全面领先主流论文，且超薄底座完全扛得住 300+ 步长程**：
   - BEHAVIOR 自建难题（`T1/T7/C4`，60–150 步，多房间物理操作+隐藏家具）与 MC 新超长题（`mega_industrial_v1`，304 参考步 / 176–342 模型实测原子步 / 87–194 轮 / 428–850 m）双双达到 3–10× 论文常见任务长度。
   - 在近 200 轮对话下，`Pi v3` / `Pi v4.1` 的缓存命中率反而升至 **`93%–95.4%`**，峰值上下文仍 < 100K，说明「仅留最新 1 轮图 + 外提尾部 + 纯文本只增前缀」在真正超长程上具有近似线性的超低边际成本。
2. **弱/快模型在超长程上最吃上层能力红利**：
   - 在 `gemini-4-hydrogen` 上，面对 20 项交付物与 10 翼穿梭，`Pi v3` 频繁忘记状态导致 31–49 次失败动作和绕路（最高 850 m / 186.8 万 `eq_tot`）；加上 `Pi v4.1` 后失败步直降 **-66.3%**，不仅更快（机器人时间 **-11.5%**、墙钟 **-12.2%**），连总账单 `eq_tot` 都反向省了 **-15.4%**！
3. **为什么 `Pi v4.1` 在强模型 `neon` 上未在 MC 超过 `Pi v3`（与 BEHAVIOR 的差异）**：
   - 两个清晰原因：① MC 公开上下文直接给了 10 个翼区的平面功能地图，强模型 `neon` 在 40K 紧凑上下文内凭原生能力即可做到 98.6% 动作准确率（仅 2–3 次失败）；② **4 组 `Pi v4.1` 在 MC 上均调用了 `plan_schedule` 0 次**——模型只用了笔记（带来记账开销）而未调用全局时空规划器去进一步压低 6 炉具排程和 10 翼穿梭距离。
   - 这也指出了下一步清晰的演进方向：在 MC 这类多站并行超长题上，如何让强模型真正触发 `plan_schedule` 做一次全局排程（而非只写流水账笔记），以及进一步构造**不提前告知翼区分布的探索型超长程 MC 任务**，来放大记忆与全局规划在强模型上的拉开幅度。

---

## 6. 产物索引

- 汇总数据 JSON：[MC_MEGA_INDUSTRIAL_RESULTS_20261213.json](file:///mnt/data/home/sunyujie/robot_manipulation/experiments/mc_executor_20261208/MC_MEGA_INDUSTRIAL_RESULTS_20261213.json)
- 任务定义与生成器：[mega_industrial_complex_seed42_v1.json](file:///mnt/data/home/sunyujie/robot_manipulation/experiments/mc_executor_20261208/tasks/mega_industrial_complex_seed42_v1.json)、[gen_mega_industrial_v1.py](file:///mnt/data/home/sunyujie/robot_manipulation/experiments/mc_executor_20261208/tasks/gen_mega_industrial_v1.py)
- Gate-4 验收脚本与报告：[verify_mega_industrial.py](file:///mnt/data/home/sunyujie/robot_manipulation/experiments/mc_executor_20261208/scripts/verify_mega_industrial.py)、[ref_mega_v1_r15/reference_summary.json](file:///mnt/data/home/sunyujie/robot_manipulation/experiments/mc_executor_20261208/runs/ref_mega_v1_r15/reference_summary.json)
- 纯 Harness 改动与单测：[thin_harness.py](file:///mnt/data/home/sunyujie/robot_manipulation/experiments/mc_executor_20261208/source/src/manipulation_agent/agent/thin_harness.py)、[mcp_server.py](file:///mnt/data/home/sunyujie/robot_manipulation/experiments/mc_executor_20261208/source/src/manipulation_agent/mcp_server.py)、[test_thin_harness.py](file:///mnt/data/home/sunyujie/robot_manipulation/experiments/mc_executor_20261208/source/tests/test_thin_harness.py)
