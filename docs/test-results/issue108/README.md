# Issue #108 部署与验收记录

## 代码与授权

- 实现提交：`c583b268d854d34f7970cf6115886a744e5ca981`。
- PR：<https://github.com/TIANXT97/baize-cortex/pull/109>，已按用户确认 squash 合并。
- `main` 合并提交：`3ba1e2cd43624552399a3ce58e8a68055fe1ac6d`，与实现提交代码树一致。
- 用户先要求等待 Hermes 会话结束，后于 2026-12-17 23:04（Asia/Shanghai）确认会话已结束，本次才继续部署和重启。
- 仅更新了现用 `/data/home/.hermes/plugins/cortex/__init__.py` 的 DM 前置闸门。未更改系统配置、未写入合成生产数据、未开启范围外的群聊草稿、自动整理或召回调参。
- 原有 `baize/intelligence/phase_detector.py` 未提交改动保留原样，没有纳入本次提交；数据库、WAL、备份和归档未清理或覆盖。

## 重启结果

`systemctl restart` 和 `systemctl stop --no-block` 控制请求均超时，旧进程未退出、无排队任务，服务本身仍健康。随后向明确核对过的旧主进程发送 `SIGTERM`，由既有 `Restart=always` 策略自动拉起；没有更改 systemd 单元或强制杀进程。

| 服务 | 旧 PID | 新 PID | 新进程启动时间（Asia/Shanghai） |
| --- | --- | --- | --- |
| Cortex | 10177 | 634656 | 2026-12-17 23:10:12 |
| Hermes | 618993 | 634822 | 2026-12-17 23:11:05 |

两个服务均恢复 `active/running`。Cortex `/health` 返回 `recall_policy=explicit-dm-only-v1`；Hermes 网关已重新连接飞书。未将含凭据或真实会话内容的运行日志保存到仓库。

## 运行态证据

### 1. 服务端和现用源码

原始输出：`deployed-service-readonly.txt`，2026-12-17 23:30:37（Asia/Shanghai）。

命令：

```sh
.venv/bin/python3 deploy/probe_issue108_runtime.py \
  --service-pid 634656 --db /data/baize-cortex/baize.db \
  --adapter-source /data/home/.hermes/plugins/cortex/__init__.py
```

策略标记、group、缺 scope、null scope、未知 scope、缺 scope 的 PPR 和现用插件源码闸门均为 `PASS`。此探针不执行 Hermes 进程内代码，因此它自己的 `running_hermes_process_loaded_policy` 保持 `UNVERIFIED`；这不是最终进程内验收结果。

### 2. 现用 Hermes 进程内的最终渲染

原始输出：`deployed-hermes-inprocess.json`，PID **634822**，2026-12-17 23:30:09（Asia/Shanghai）。

通过相同 CPython 3.14.9 的 `sys.remote_exec` 执行 `deploy/probe_issue108_hermes_inprocess.py`，直接定位该进程 `sys.modules` 中已加载的现用插件和仓库客户端；没有在另一个解释器重新导入插件来代替当前进程验证，也没有替换运行对象或方法。

- 群聊、forum、channel、缺失、空值、未知及非字符串 chat type 的最终 `prefetch` 文本为空，旧的合成召回缓存被清空，恶意客户端未被调用；未登记 session 也为空。
- 即使合成卡带 `group_ok`、私网地址、虚构账号、路径、别名和 facts，仍不能绕过 Hermes 前置闸门；DM 仍能渲染合成定案与事实。
- 已加载的仓库客户端独立阻断非 DM 召回，DM 请求仍发送 `scope=dm`。
- 最终 `system_prompt_block` 保留安全通用 `group_ok` 规则，过滤不安全规则及私有规则；不信任自由文本标题或正文，同一隔离 session 从 DM 转 group 不沿用私有缓存，缺 scope 回显返回空串。
- 所有检查均通过，`running_hermes_process_loaded_policy=PASS`。所有实例均为隔离测试对象；网络及模型调用为 0，生产数据库或 Outbox 写入为 0，未向外部平台发送测试消息。

验证边界：这里验证的是已加载的实际适配器与客户端方法在隔离合成输入下的最终注入文本；没有向真实飞书群或模型发送包含合成资产的测试轮次，也不对 Hermes 内置记忆等本次范围外的通道作结论。

## 测试原始结果

| 结果文件 | 范围 | 结果 |
| --- | --- | --- |
| `focused-py313.txt` | 实现阶段重点回归 | 94 passed，1 warning |
| `full-final-py312.txt` | 实现阶段完整测试 | 459 passed，1 failed，1 warning |
| `baseline-hermes-drift.txt` | 基线复现唯一失败 | 同样缺少 Hermes `MemoryStore._detect_external_drift`，不是 #108 引入 |
| `full-excluding-baseline-failure-py312.txt` | 排除已复现的基线失败 | 459 passed，1 deselected，1 warning |
| `deployed-focused-py313.txt` | 部署后复跑 #108、#72 与常驻层 | 37 passed，1 warning |

部署后回归命令：

```sh
TMPDIR=/data/baize-cortex/.test-tmp/issue108-deployment-tmp \
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python3 -m pytest -q -p no:cacheprovider \
  tests/test_issue108_group_project_boundary.py \
  tests/test_issue72_group_memory_gate.py tests/test_issue105_resident_layer.py
```

`running-service-readonly.txt` 是部署前旧进程的失败记录，原样保留，不能与部署后的结果混淆。部署阶段未再次执行完整测试套件；生产实现没有新增修改，完整测试结果仍以上述实现阶段原始文件为准。

## 回退边界

此次补丁仅增加 Hermes `prefetch` 的前置检查，无数据库格式迁移。若需回退，应先等待当前会话结束并获得重启授权，再反向应用对应补丁并重启。回退 #108 会重新引入群聊项目记忆泄露风险，不应作为普通故障恢复手段。
