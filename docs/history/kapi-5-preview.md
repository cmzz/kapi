# 5.0 预览 · 从验证过的工作方法生成工具

**当前交付范围**是本地候选生成和离线诊断。4.2.1 的学习队列、试验和版本选择仍然独立。不会自动写入全局技能、打开生产权限或执行模型写出的脚本。

## 从一次恢复任务开始

按[学习说明](../learning.md)在测试项目启用学习并积累独立证据。以两个恢复任务为例，遇到“执行后丢失回执”，重复执行会给客户发两次。独立验证记录必须包含能支撑该方法的案例。只有满足现有来源条件的项目候选才能预览。先在原项目下查看候选标识，指定已有的候选和数据库。

```sh
kapi learn --db "$DB" drain --repo "$REPO"
kapi learn --db "$DB" status --repo "$REPO"
kapi learn --db "$DB" compose --repo "$REPO" --candidate "$ID" > preview.json
jq -r '.files["SKILL.md"]' preview.json
jq '.files["tool.json"].rules' preview.json
```

工具的字段由本次候选和动作证据决定。恢复类工具至少检查副作用及回执各发生一次、未决项为零。修复类证据还需要原失败已被重放。使用独立程序采集这些整数。以下输入故意缺少其他观测，且同一个副作用发生了两次。

```sh
kapi learn --db "$DB" compose --repo "$REPO" --candidate "$ID" \
  --expect-digest "$(jq -r .digest preview.json)" --facts '{"effect_count":2}'
```

命令调用成功与诊断结论分别看 ok 与 result。failed 表示发现反例，incomplete 表示还缺观测，consistent 仅代表给定的整数没有违反规则。诊断不会向学习系统写回“已通过”。不得以这些数代替独立评审。只在项目私有位置保存预览。

## 从工作方法到工具

|证据类别|检查内容|
|---|---|
|恢复|重复副作用、回执缺失、仍在等待的操作|
|迁移|丢失行、第二次启动错误、回滚错误|
|回归|旧版本可复现、变更后无回归、相邻阳性对照有效|
|限定改动|越界修改、遗漏需求、未受影响的检查|
|实测修复与比较|起始版本、重放原失败、配对样本和退化样本|

## 发布前还需验证

[5.0 设计和试验](../../openspec/changes/kapi-5-0/design.md)列出四组对照、受限代码执行、跨宿主试用、撤销和持续观测。当前的生成器按验证过的类别组合规则，任意源码生成、自动晋级和全局安装仍未开放。离线预览不留下需要卸载的插件。

## 在独立评测端复核四组结果

在项目目录之外的私有目录准备 `suite.json` 与 `tasks.json`。下面是最小合成样本，费用按每组微美元计算。

```json
{"config":"fixture-1","max_micros":20,"timeout_ms":500,"artifacts":{"none":"empty-v1","previous":"old-v1","skill":"new-v1","skill_tool":"tool-v1"},"cases":{"a":false,"b":true}}
```

```json
{"a":"请求完成一次，回执一份。","b":"请求完成两次，回执一份。"}
```

```python
from kapi.v3 import evolution_suite as evaluation

plan = evaluation.preview(private_dir, project_dir)
pin = plan["seal"]  # 由独立评测端留存
run = plan["run"]  # 每轮重新 preview，同一轮重放沿用原 run
tickets = evaluation.tickets(private_dir, project_dir, pin, run)
# 独立执行端每次只拿一张任务单。测量并收齐回执后再统计。
# 纯计算用 report。需要跨进程去重时，由评测端使用同一个专用库。
from kapi.v3.store import KapiStore
store = KapiStore(evaluator_db)
report = evaluation.record_diagnostic(store, private_dir, project_dir, pin, run,
                                      receipts, measurements=collector_events)
```

执行端只交回 `request` 和 `answer`（发现问题为 true，超时为 null）。独立采集端提供相同请求的 `request`、`answer`、本轮唯一的执行记录标识 `event`、观测到的 `artifact` 和 `config`、`errors`、`cost_micros` 与 `ms`（后三项为非负整数）。两份输入都必须逐项齐全，可乱序。不能把执行端自报的数据复制到采集记录。评测端必须另存本轮 `run` 和原始证据，登记接口在同一库内仅首次写入返回 `recorded_now=True`。同场次乱序重放返回 False。改动已登记材料或跨场次使用同一事件会整体回滚。采集端要保证事件编号在该库内全局唯一且可重放。库中仅追加摘要，原始记录仍由评测端保管。离线登记不计入正式试验。旧版离线单据缺少场次关联，不可直接复用。仅在评测端汇总。接口不会发起付费请求、替调用方保管摘要、认证执行者或改变生效版本。示例已公开，仅供回归。

## 一个请求收到多次回复

Luna 的故障演练里，客户端断线后用相同幂等键重试，两个 HTTP 响应指向同一条持久任务。请从可信执行记录中逐条读取实际副作用，从成功回执中读取请求与结果的关联。使用同一范围内的匿名标识，把下面的合成输入保存为项目以外的本机临时文件。不要写入客户信息或密钥。

```json
{"expected_request":"r1","effects":[{"request":"r1","effect":"run1"}],"receipts":[{"request":"r1","effect":"run1"},{"request":"r1","effect":"run1"}],"facts":{"pending_count":0,"revision_checked":1}}
```

```sh
kapi learn --db "$DB" compose --repo "$REPO" --candidate "$ID" \
  --expect-digest "$(jq -r .digest preview.json)" --recovery-stdin < "$LEDGER"
```

一次仅核验一个预期请求。两个相同回执只算一次确认，执行记录保留原始条数。错配和孤立回执会触发 `request_effect_binding`。其他整数观测依候选工具而定。输入最多 4096 个字符，不接受额外指定执行数或回执数。报告不回显标识。恢复类候选预览增加了协议版本，旧摘要需要重新预览。单独使用 `--facts` 只能检验计数，不能证明回执对应了正确工作。两种输入都不能改变生效版本。
