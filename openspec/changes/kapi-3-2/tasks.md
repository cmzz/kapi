## 1. 锁定 3.1 基线和清理边界

```bash
git status --short --branch
rg -n 'evidence_review_json|_row_to_attempt|_is_fast_forward|_profile_supports_hard_budget_replan|_truncate_utf8_bytes' src tests
rg -n 'bump_goal_plan|release_verification_claim|record_auxiliary_spend|allow_stdout_tag|require_receipt' src tests docs plugins
```

- [x] 1.1 记录实际接入的 3.1 提交和工作区差异，核对未归档规格、双审状态及测试基线。拆分 round2 组合用例，核对公开字段、按实际估值构造复审前余额、Git 模拟调用签名与命令位置、验收回执的命名参数与令牌、恢复返回结构。保留全部原行为断言。
- [x] 1.2 用临时 Git 仓库、真实 SQLite 和独立验收程序固化设计 Context 七组对照。区分控制响应与真实执行端结果。
- [x] 1.3 按 D7 建立删除清单，逐项登记直接与动态调用、公开承诺、替代入口、负向测试及回退方法。删除确认未使用的三个私有符号。

## 2. 固定验收范围与升级旧库

```bash
rg -n 'create_goal|cmd_goal_create|base_branch|protected_hashes|holdout|schema_version' src/kapi/v3 tests/test_v3*
```

- [x] 2.1 实现 D1 预览、场景展开、验收程序能力发现与摘要确认。测试重名、移除和改名、无映射场景及预览后变化。
- [x] 2.2 固定起始 SHA 与独立判据，持久保存授权规格。冻结目标级写入上限，覆盖空计划只读。测试未提交变更在新树可读、无关脏文件不进入、工作副本篡改和快照损坏。
- [x] 2.3 迁移目标版本、快照、场景证据、等待和执行身份。验证反复升级、旧运行中及已结束目标、旧暂停不自启、停旧写入者和回退对账。用 3.1 旧程序实测全部业务表拒写，保证零误派、零误结案。
- [x] 2.4 增加创建幂等键、初始计划封闭、任务绑定和范围参数。验证登记一半后跨宿主重试、重复启动、并发添加、空计划现状验收与用户改变承诺时关联新目标。

## 3. 让同一提交对全部承诺负责

```bash
rg -n 'run_oracle|fingerprint|_would_improve|_target_reached|finalize_attempt_verification|update_goal_phase|promote_intent' src/kapi/v3 tests
```

- [x] 3.1 实现 D2 分用途输入、v2 逐项结果与证据摘要。覆盖缺项、重复、非法布尔、旧判据、工件丢失和汇总矛盾。清退免回执旁路。
- [x] 3.2 首次派工前实测所有新量化目标，覆盖两种指标方向、测量失败、起点业务未通过、第一步平分和首个候选退步。
- [x] 3.3 分离阶段晋升、历史最佳和交付版本。复现必做 B、可选 B、只能全量出证、最后一轮和历史证据拼接五种结果。
- [x] 3.4 将正常、重启、补偿和状态更新统一到带版本复核的终验提交，删旧捷径。测试并发加任务、切换 SHA、失权、迟到超支和撤销后继。
- [x] 3.5 改造审查材料和补证，删除按固定字节静默丢失关键信息的路径。覆盖长中文、短真实值、乱序引文、部分支持、一条引文冒充多项、反证、三次故障及复审分组恢复。

## 4. 在原授权内改道

```bash
rg -n 'apply_replan|obsolete_pending|target_metric|_try_autonomous_replan|write_scopes|kind.*code|no_progress_streak' src/kapi/v3 tests
```

- [x] 4.1 校验独立规划端无工具能力与费用授权，覆盖纯编码端。按 D3 给 worker 和 planner 补场景、指标和依赖。去掉固定条数、强制编码和无条件数值门槛，测试五项计划完整传递。
- [x] 4.2 实现计划变更事务和花费预留，删整批废弃与旁路。覆盖无指标修复、重开原 ID、范围扩大、环、悬空、在途冲突、次数耗尽。
- [x] 4.3 实现独立原地验证，接入封存、恢复与范围复核。证明零改动可核验、无对应证据不放行、有改动不能伪装验证。
- [x] 4.4 按首次必验成果计算停滞。验证五次有证据平分允许第七步、无新证据仍停止、反复红绿和重启不刷进度。

## 5. 让等待和恢复不需要人盯

```bash
rg -n 'pause_budget_if_no_inflight|_pause_if_budget_exhausted|reserve_auxiliary_budget|settle_auxiliary_budget|renew_lease|run_daemon' src/kapi/v3 tests
```

- [x] 5.1 D4 共用主调用与辅助调用的预算分类，替换两处通用预算暂停。测试恰好到限、总额不足、整日不够、真实超支、零费用单飞。
- [x] 5.2 持久化等待与续接键。验证单目标、全局、有限轮和重启路径，注入时钟回拨、跳日、人工暂停和两个进程同时唤醒。
- [x] 5.3 验证昨日预留和今天结算、迟到补差只一次。复审待费时保留提交和回执，统计生成、验收、复审实际次数。覆盖分组只预留下一个、手工交接未发释放和已发未知费用结转。
- [x] 5.4 对可观察进展实施有界续租及调用超时联动。验证重复心跳、失权、取消、外部结果不明、慢验收及独立复审租约。

## 6. 打通外层宿主与 worker 共用契约

```bash
rg -n 'kapi-goal|host adapter|runtime.host|cli_args|_extract_cli_billing|vendor|openai_compat|budget_policy' src/kapi/v3 plugins tests README.md INSTALL.md
```

- [x] 6.1 按 D5 收归唯一流程，补齐 AGY 原生发现与分发，删除各宿主重复策略。核对各宿主的能力与配置，回归 Kimi 和旧入口。
- [x] 6.2 完成同目标跨端交接、审批幂等与简报，验证所有者变化和旧目标只按原权限操作。同步更新安装与使用说明、版本相容检查。
- [x] 6.3 实现 D6 统一配置与能力判定，覆盖模型实传、同源别名、配置漂移、硬上限、无工具限制、不可用和显式换端。删重复判断和静默替换。
- [x] 6.4 实现按协议计费与结果归一。测试调试事件、增量与重复终态、缓存计费、未知实付保守留额、超支与取消。删重复解码。
- [x] 6.5 使用独立工作树核对带必验迁移的完整变更。核对实际命令、封存、终验、重启和费用。
- [x] 6.6 分别接入 AGY、OpenCode 并实测指定上游与非交互写入。恢复时拒绝错配结果。
- [x] 6.7 分别接入 Qoder、Qwen Code、Kimi Code，验证独立配置、权限与输出解码，保持直连模型可用。
- [x] 6.8 接入 T3 Code 线程，实测受理后崩溃、线程重连、结果未知及取消。验证服务未就绪不产生伪成功。
- [x] 6.9 完成 ZCode 桌面任务导出、原生命令与一次性导入，实测越界、过期、重复回传和核账。自动能力另列。
- [x] 6.10 接通 GPT 兼容工具调用与无工具两类配置。验证上限参数、缓存、越界工具与不支持的协议。回归 dsh、aider 及原 HTTP 路由。

## 7. 清理、验收与移交

```bash
git diff --name-only
rg -n 'target_metric|obsolete_pending|budget_cap_reached|evidence_review|_is_fast_forward|_truncate_utf8_bytes|_profile_supports_hard_budget_replan' src tests plugins docs
openspec validate kapi-3-2 --strict
uv run scripts/check_spec.py --change kapi-3-2
uv run kapi plan check --change kapi-3-2
uv run pytest -q
```

- [x] 7.1 关闭 D7 每一项，核对源码、配置、帮助、提示、安装产物和测试。旧捷径可达、残留未用私有分支、无解释的兼容层或删掉有效守卫均退回。
- [ ] 7.2 跑全量测试与旧库回归。对每个必验 ID 提供正例和应失败对照。核对证据导出、权限、主分支和归档均符合预期。
- [x] 7.3 提供执行端组合、恢复、跨宿主接力和换端的契约检查。按交接类型和实际版本分别标记，任何缺行都不能通过全矩阵验收。
- [ ] 7.4 按路线图做历史变更对照和持续故障演练，报告介入、费用、耗时和质量，记录每条限制的保留或移除依据。
- [x] 7.5 对照交付要求检查文档、回退路径和命令入口。

[版本接续与迁移](../../../docs/series.md)
