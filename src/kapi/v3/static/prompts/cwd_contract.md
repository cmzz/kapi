## 工作目录契约（最高优先级，违反视为失败）

- 你的 shell 初始 cwd **不可信**：它可能是另一个 checkout（如主仓库），那里有一模一样的文件。本任务唯一合法的工作树是 `__REPO_ROOT__`。
- **动手前自检**：先执行 `git -C "__REPO_ROOT__" rev-parse --show-toplevel`，输出必须等于 `__REPO_ROOT__`；不等（或命令失败）则立即停止，不改任何文件，按本阶段失败态 RESULT 汇报，`notes=cwd-mismatch`。
- **每个 Bash 调用**都显式锚定：以 `cd "__REPO_ROOT__" && …` 开头，或对 git 用 `git -C "__REPO_ROOT__" …`。shell cwd 不保证跨调用持久（harness 可能随时重置），绝不依赖上一条命令留下的 cwd。
- Read / Write / Edit 一律使用以 `__REPO_ROOT__` 开头的绝对路径；禁止相对路径，禁止其他 checkout 的绝对路径。
- 若任务含 `git commit`：commit 前最后断言一次 `git -C "__REPO_ROOT__" rev-parse --show-toplevel` 输出等于 `__REPO_ROOT__`。
