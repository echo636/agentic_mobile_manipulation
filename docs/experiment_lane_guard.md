# 配对实验调度与健康检查

适用于使用 `design.json`、`physical_protocol.json`、`workers.json` 和 `checks/dispatch.py` 的固定 GPU 配对实验。调度器运行在 Linux 控制器上，使用当前用户的 systemd 和已登记的 SSH 配置。实验输入、模型、求解器、评估器和 GPU 配对保持原登记值。

## 查看状态

每批的 `lane_health.json` 记录观察时间、调度进程、各队列最近一次资源检查和再次检查时间。`checked_at` 表示资源采样时间，顶层 `at` 表示调度器刷新时间。真正的任务进展仍看 `validation.json`、对应运行记录及独立评估器的终局结果。

以下命令使用现有批次的路径和 systemd 单元前缀。默认执行只读检查，不会启动回合。

```bash
python3 -B scripts/experiment_lane_guard.py "$BATCH_DIR" "$UNIT_PREFIX"
```

| 状态 | 含义 |
| --- | --- |
| `waiting` | 查看 `reasons`。等现有实例释放、显存或磁盘恢复、预检冷却结束后再检查。 |
| `dispatched` | systemd 已受理单次派发。 |
| `running` | 看 `stage` 区分资源准备、初始化、模型执行和收尾。 |
| `progress_unconfirmed` | 模型事件、回执和网关记录超过 15 分钟没有更新。该提示不限制任务执行时间。 |
| `confirmed_render_stall` | 两次采样指向同一仿真进程、动作和渲染调用，且相机输出未变化。保留原现场和诊断文件。 |
| `owner_review`、`archive_review` | 检查已有运行归属或评分归档，避免重复执行已完成回合。 |
| `complete` | 队列已处理完毕。任务是否成功以独立评估器为准。 |

## 接入条件

- `--apply` 仅用于已接入单次派发的队列。每个批次保留一个调度服务，原调度定时器不可与新服务同时派发。调度器锁位于 `checks/lane_guard.lock`。
- 批次派发器需要支持 `WORKER --one LABEL ATTEMPT` 和 `# lane_guard: single-attempt-v1`。持有队列锁后复核标签、尝试编号、YYF 路由和指定 GPU，每次只执行一个已准入回合。实验仍需获取共享租约并完成实际资源、依赖和资产检查。
- `experiment_worker_probe.py` 与调度器一起冻结。预检同时查看两处租约及远端服务、GPU UUID 和可用显存、桥接端口、账号和物理内存、写入卷、相应配额以及缓存占用。失败检查按 45 秒起步退避，最长间隔 10 分钟。控制器可用空间低于 1 GiB 时暂停新派发。
- 启动器用 `experiment_ports.select_port` 分别选择网关和本地 SSH 转发端口。在读取健康响应之前、之后及启动模型之前，用 `owns_listener` 核实端口属于本回合的进程。动态端口写入运行记录。
- 原生相机诊断按需启用。`checks/lane_guard_sampler.sha256` 固定该批次 `sample_camera.py` 的摘要。仅对已注册诊断处理器且仍有待返回物理结果的自有进程采样。调度器不会向机器人重发未完成的动作，也不会根据停顿时长结束任务。
- 未安装单次派发适配器的批次会显示 `incompatible_dispatcher`。接入时保留各批次的派发、归档和重试规则，记录适配补丁及源码摘要，先做离线模拟和只读检查。
