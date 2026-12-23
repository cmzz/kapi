# 只读协作对照协议（`solo / relay / swarm`）

`kapi collaboration` 让外层先确认一份限额和输入，再试一次协作。当前只有本机 `local-probe` 能执行。它用固定的 Python 算法和独立消息队列复现分块解析错误，无模型调用、无网络请求、无项目写权限。输出标为 `controlled_offline`。这是通信与记账机制的受控试验，尚未证明多模型协作节省时间或提高交付率。

常规 daemon 保持原有选择。发起端切换不会改变执行端权限。没有子调用证据的单 worker，内部协作情况仍为未知。正式交付沿用唯一写者、候选和独立验收。协作试验不能创建目标、续租、晋升提交、签收或修改历史。

## 运行同条件三组对照

先核对预览。默认样本把一个回车换行分在两个块中，按块独立计数会漏掉一个分隔符。

```sh
kapi collaboration compare --worker local-probe --request-id compare-1 \
  --level inner --task stream-1 --scope stream --preview
```

核对 `preview.eligible`、执行端版本、输入指纹、参与者、只读权限、轮次、费用和时限。确认后把输出中的 `digest` 原样填入下一条命令。

```sh
kapi collaboration compare --worker local-probe --request-id compare-1 \
  --level inner --task stream-1 --scope stream --expect-digest '<digest>'
kapi collaboration show --request-id compare-1
```

- `solo` 由负责人依次定位、缩减样本、复验。
- `relay` 让两名调查员通过负责人原样交换样本、轨迹、缩减后的输入和复验结果。转发前后的字节须一致。
- `swarm` 让相同的调查员通过各自的接收队列直接交换相同类型的证据。事件记录方向、内容哈希和上一条投递的序号。至少两轮连续往返、双方汇报、成员终态齐全，才可认定发生了直接讨论。

三组分别启动新会话，输入、模型、工具、技能、裁判、每组费用上限和时限一致。每组只有负责人能提交一个诊断。独立检查用原始输入的前后字符核对该断点。查看 `report.arms` 中的 `requested`、`observed`、`quality_passed`、`cost_usd` 和 `wall_sec`。通过时 `boundary: 1` 表示断点在第一块后。运行内置程序没有模型费用。该探针只验证流程。墙钟包含本机协调、停止和检查，单次运行的差值没有统计意义。

## 指定试验位置与样本

单独试一次外层只读调查可用下列命令。把 `--preview` 换成 `--expect-digest '<digest>'` 确认。

```sh
kapi collaboration run --worker local-probe --request-id route-1 \
  --level outer --task parser --scope records --mode subagents --preview
```

`subagents` 让两名调查员各自汇报一次。也可选 `solo`、`relay` 或 `swarm`。`outer` 用于冻结前的调查，`inner` 用于给定任务和范围内的排障。这里的任务和范围是试验标识，限于已确认的只读样本。两种位置均不接管正在运行的编码任务。比较位置要另开同条件试验，不能把时机与通信方式混为一个因素。

可给预览和确认都加上 `--input sample.json`。输入最多 8192 字节，包含 2 至 128 个非空块和由两个不同字符组成的分隔符。当边界未形成分隔符时会返回 `no_reproduction`。更改任一输入字节都会改变摘要，应使用新请求号重新预览。

`--rounds` 限制往返轮数，取 2 至 8，本机示例只需两轮。`--timeout-sec` 是每组总时限，默认 5 秒，范围 0.05 至 300 秒，预留五分之一且至多一秒用于退出和检查。`--budget-usd` 是整次试验的总上限，默认 0。三组费用上界之和不能超过它。提高上限不会启用未验证的执行端。

## 停止与重试

```sh
kapi collaboration cancel --request-id compare-1
kapi collaboration show --request-id compare-1
```

默认账本位于当前目录对应的 `~/.kapi/v3/<目录标识>/collaboration.db`。可在子命令前统一加 `--db /path/to/trials.db` 指定独立 SQLite 文件。确认绑定账本位置，预览不建库。派发前先原子登记请求，同号同摘要只回读，换摘要会拒绝。账本保存授权、投递指纹、费用和结果，不保存样本原文。

取消会撤销未结束的结果。已完成的报告保留。超时、越界、歧义、超支、模型变化或链路不完整会中止后续组。进程中断后 `running_or_unconfirmed` 和 `cancel_requested` 都不能证明已停止，不自动重派。若未确认全员停止或费用不齐，`needs_review` 保留已知费用与预留上界中的较大值，人工核实后再决定是否发起新试验。`ok` 仅表示命令执行成功，试验结果查看 `report.state` 和各组 `error`。

超时或取消后，外层立即关闭消息接收，同时取消调查并请求宿主停止所有成员。`stop()` 可能与 `investigate()` 的退出清理并行。两者共用本组剩余时限。即使停止回执已到，只要调查尚未退出，外层也会保留预留上界并标记待核对。适配器须让出事件循环并响应取消，外层无法强制终止阻塞事件循环的宿主代码。

## 真实执行端的证据边界

```sh
kapi collaboration capabilities --worker codex
kapi collaboration capabilities --worker agy --events ./events.jsonl
```

检查不会启动执行端。现有 Codex JSONL 可识别已完成的子线程委派，AGY 可识别部分共享板工具和嵌套终态回复与用量。启动两个线程、读取共享板或父级返回成功，均不足以证明直接多轮交流。导入日志只作离线观察，不能变成授权。已观察到委派但子费用覆盖不明时，常规 CLI 结算沿用预留，同时保留已知超支下界。尚未证实 Codex 或 AGY 在无人值守执行时可限制角色权限、完整计费和停止全部成员，故此入口不会派发这些执行端。

新增执行端需在应用侧实现 [Host 协议](../src/kapi/v3/collaboration.py)，参考[本机适配器](../src/kapi/v3/collab_local.py)。每组独立创建实例，`Profile` 绑定实际版本、模型、工具、硬上限和已验证能力。适配器须在调用前执行上限、限定成员、阻止再委派、隔离只读输入，并在可信投递处调用 `Audit.deliver`。遇到规格歧义抛出 `Halt("ambiguous")`。成功、失败或取消后 `stop()` 都要返回每位成员的终态、真实模型与互不重复的费用。调用方负责先持久化单次授权、预留费用并提供独立裁判。CLI 不接受任意插件路径或来自角色自身的能力声明。启用付费集成前还需验证远端停止、崩溃对账与费用上界。
