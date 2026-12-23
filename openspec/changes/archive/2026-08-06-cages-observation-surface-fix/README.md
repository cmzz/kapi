# cages-observation-surface-fix

修复 kapi telemetry cages 的观测面偏差：9 根笼子定义为 kind=auto_decide.decision，只统计 --auto 决策路径（跨 409 run 仅约 59 条事件，同期 phase.exit 有 1517 条），导致真实触发过的笼子被报成零触发并进入 deletion_candidates。实测：summary-missing 真实触发 18 次报 0、commit-not-found 真实 4 次报 0、codex-failed 真实 25 次报 2、archive-failed 真实 43 次报 2；而已正确挂在 phase.exit 上的 verify-tests-rerun 计数 158 与真实完全吻合，证明改法可行。
