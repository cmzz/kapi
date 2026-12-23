## 1. 离线候选与交付计量基线
```bash
rg -n "compose|project_goal_outcome|compare_cohorts" src/kapi/v3 tests
```

- [x] 1.1 从 4.2 有效候选生成项目私有 SKILL.md 与可执行的声明式检查器。
- [x] 1.2 绑定摘要，验证证据变更、反例、缺失字段、无额外权限及无状态写入。
- [x] 1.3 给出 Luna 合成案例与复验命令。
- [x] 1.4 从 Luna 重复回复反例补齐恢复类候选的请求与执行关联校验。
- [x] 1.5 实现 `src/kapi/v3/outcomes.py` 目标级交付结果与学习摊销账本及 `kapi learn outcomes` 入口。

## 2. 结构化项目经验与双门禁独立验证
```bash
rg -n "extract_experiences|retrieve_experience|evaluate_paired_effectiveness|Gate" src/kapi/v3 tests
```

- [x] 2.0 四组离线统计、题目漂移、漏样、超时、费用与逐题回退回归。
- [x] 2.1 在评测端封存外部题库，绑定四组逐题请求，核算成本、质量、误报、漏报。
- [x] 2.1a 分离场次、执行端回执与采集记录，拒绝跨场次复用和同场重复计量。
- [x] 2.1b 在评测端的同一库内实现跨进程诊断去重与冲突原子回滚。
- [x] 2.1c 按计划请求分别读取执行与最终费用，逐条核对并在同一评测库内原子去重。
- [x] 2.1c.1 逐请求核验配置及产物内容，隔离仅有版本标签的旧记录。
- [x] 2.1d 实现 `src/kapi/v3/experience.py`、`src/kapi/v3/experience_extract.py` 与 `src/kapi/v3/experience_retrieval.py` 证据绑定经验提取及分阶段路径检索。
- [x] 2.2 升级 `src/kapi/v3/skill_trial.py`、`src/kapi/v3/evolution_metrics.py` 与 `src/kapi/v3/evaluation.py`，支持冷启动对照、聚合配对净收益、Gate 1 零模型费反例重放与 Gate 2 内置隔离 Worktree 评测结算。
- [x] 2.3 构建 Luna 中断恢复风格留出基准测试，端到端验证自然路由、修复轮次/总成本净收益与晋级门禁。

## 3. 沙箱检查工具、渐进灰度与复利作战台
```bash
rg -n "run_sandboxed_checker|shadow|canary|render_dashboard_html" src/kapi/v3 tests
```

- [x] 3.1 实现 `src/kapi/v3/capabilities/`（`recovery.py`、`sequence.py`、`integrity.py`、`sandbox.py`）参数化检查能力与 OS 级禁网只读沙箱（无隔离时拒绝执行）。
- [x] 3.2 实现 `shadow → canary → active` 渐进采用、反例/连续失败毫秒级自动回退、在途快照隔离及 `src/kapi/v3/learn_cli.py`、`src/kapi/v3/digest.py` 可诊断 CLI 与亮暗自适应复利作战台。
- [x] 3.3 完成全量回归测试、OpenSpec 严格校验，并通过 `strategic-bureau` 与 `codex exec` 双审闭环（`0 P0/P1`）。
