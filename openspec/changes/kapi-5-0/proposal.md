# Kapi 5.0 · 从交付证据到可复利的项目记忆、技能与检查工具

## Why

4.2.2 已经支持持久目标、跨版本复测（`goal challenge`）、终态记账与三组对照框架，但学习载荷仍受限于 4 类预定义通用模板与纯手工外部试验目录，两次真实盲测均未产生净收益，也无法将可机械核验的不变量转化为沙箱化检查工具。要回答「使用 Kapi 六个月的团队能否比第一天更快、更便宜、更可靠地完成同类任务」，必须先建立可比交付成本与耗时基线，再沉淀项目特有的失败模式、路径级经验卡片与类型化只读检查器，并通过内置双门禁对照与影子灰度实现零业务摩擦的自动晋级与毫秒级回退。

## What Changes

* 新增目标级交付结果与学习摊销账本（`outcomes.py`），统一核算首次通过耗时、含重试的已结算总成本、返工轮次、人工介入、`challenge` 回归数与学习开销摊销，将未知费用显式排除在节约声明之外。
* 在不可变终态账本之上新增证据绑定的结构化项目经验层（`experience.py`、`experience_extract.py`、`experience_retrieval.py`），仅从已验证的先败后成修复与 `goal challenge` 差异中提取路径级经验卡片（≤ 400 tokens），采用分阶段作用域检索与低置信度显式弃权。
* 将单一整数计数扩展为受审计的参数化类型检查工具库（`capabilities/`：恢复请求-副作用绑定、序号连续性、引用与范围完整性），并在 OS 级禁网只读沙箱（macOS `sandbox-exec` / Linux `bwrap`）内运行，无隔离能力时拒绝执行外部工具。
* 升级多臂评测与托管试用服务（`evaluation.py`、`evolution_metrics.py`、`skill_trial.py`）：支持硬安全零回退与跨题配对聚合净收益判据、冷启动三臂对照、Gate 1 零模型费历史反例重放、Gate 2 内置 Worktree 多臂评测，以及 `Candidate → Qualified → Shadow → Canary → Active` 渐进采用与反例自动回退。
* 升级 `learn` CLI 可诊断错误提示与 Mission Control（`digest.py`）亮暗双主题、窄屏自适应栅格及项目复利账本视图。

## Non-Goals

* 首期不开放模型任意生成并自动执行自由 Python 脚本，不授予学习产物写文件、联网、读取凭据或修改验收裁判的权限。
* 不跨项目自动共享私有经验，不把单宿主的试验结论免检推广到未经验证的其他宿主。
* 不改变 4.2.2 现有目标交付签收权威、默认关闭学习的初始安全边界及已有 CLI JSON 隐私不回显约束。

## Impact

涉及 `src/kapi/v3/`（`outcomes.py`、`experience*.py`、`capabilities/`、`evaluation.py`、`learn_cli.py`、`digest.py`、`evolution_metrics.py`、`skill_trial.py`）、`openspec/changes/kapi-5-0/` 与 `tests/test_v5_*.py`。关闭学习时原交付路径完全不变。
