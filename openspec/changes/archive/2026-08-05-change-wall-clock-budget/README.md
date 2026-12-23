# change-wall-clock-budget

per-change 累计墙钟预算 + 拆除 category_recurrence 自报机制。数据依据（kapi telemetry，近 14 天 3114 事件 / 269 change / 1013 小时 phase 时间）：中位数 change 仅 0.6 小时、4 轮，但前 3 个 change 吃掉 312 小时（占 31%），最长 109.7 小时且只跑了 4 轮——长尾不是轮数造成的，是单 phase 墙钟失控（implement p95=14303s，叠加 timeout-budget base 1800s×1.2^n 最多 5 次重试）。按 8 小时封顶回算可省约 474/1013 = 47% 计算时间，而中位数 change 完全不受影响。
