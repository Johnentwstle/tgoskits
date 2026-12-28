---
sidebar_position: 1
sidebar_label: "事件与调度"
---

# CI 事件与调度

Jenkins 统一执行日常和夜间测试。GitHub 与 AtomGit 分别提供触发入口。

## 1. 日常触发

主任务接收提交 SHA、事件类型和对比基线。子任务复用主任务归档的测试计划。

### 1.1 GitHub

`.github/workflows/jenkins-ci.yml` 自动执行 `main`、`dev`、`jenkins-test` 的推送和目标为这些分支的 PR。外部 PR 和 Dependabot PR 使用 GitHub 托管环境。门禁要求已选检查全部通过。

### 1.2 AtomGit

`tgoskits-atomgit-poll` 检查分支变化，`tgoskits-atomgit-dispatch` 等待共享主任务完成。设置 `TGOSKITS_ATOMGIT_POLL=true` 启用轮询。它独立于 GitHub，不跨平台复用提交状态。

## 2. 重跑与取消

重跑前记录主任务编号、提交和检查 ID，避免混入另一次构建的结果。

### 2.1 手动触发

在目标子任务填写 `PARENT_BUILD` 和 `CHECK_ID` 可按原计划重跑。独立运行时按当前任务参数重新生成计划。GitHub 手动运行时选择部署分支和测试范围。未启动 Jenkins 或未选中任何阶段时，Gate 判定失败。

### 2.2 取消

GitHub 按 PR 或分支、事件和范围控制并发。桥接进程按请求标识匹配 Jenkins 排队项和构建。取消后应确认对应任务已结束，不能把取消计为测试通过。
