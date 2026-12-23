# coder-test-tampering-gate

把「禁止删测/弱化测试」从 prompt 层约束升级为 kapi 侧的确定性申报门。数据依据：test-coverage 是跨 378 run 的第二高 blocking 类别（162 次）；仅 2026-08-05 的 change-wall-clock-budget 一条就出现 3 次（r0 两次、r3 一次），且编排者每一轮 fix 指令都明写了禁止。既有 coder-no-stub-guardrails 全部落在 prompt 层（coder 契约 + src/kapi/focus.py 的 reviewer 判据文案），零确定性执行。kapi 只校验申报完整性，不做语义裁决——是否可接受交给 review。
