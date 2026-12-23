# Kapi 4.2 · 让协作和经验都接受独立检验

## Why

单次通过验收无法证明同一方法对新任务有效。宿主能生成子任务，却未必能证明总成本、子任务已停或讨论有收益。

## What Changes

- 用 4.0 daemon 和 SQLite 增加项目私有的终态记忆、候选和效果验证，复用 [Remember 与 Improve 专项](../kapi-remember-improve/design.md) 的门槛。
- 试验外层只读协作和受限内层协作，保留唯一写者、调度和签收方。旧项目不自动启动付费试验。

## Non-Goals

不自动修改旧交付，不授予协作者写权限，不把未核实的宿主能力和费用作为发布承诺。

## Capabilities

### New Capabilities

- `kapi-collaboration` 外循环给具体执行端授权，按证据和预算判定。
- `kapi-learning-runtime` 将终验和复测接入项目内的事实、候选、验证和后续提示。

## Impact

涉及 kapi、守护进程、SQLite 扩展表、协作适配器、测试与私有提示，保留原交付凭据语义。
