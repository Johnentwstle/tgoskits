# 主线 CI 的 Jenkins 检查

[主线 CI](../workflows/ci.yml) 使用 GitHub Actions 和 Jenkins，在提交的 Checks 页面展示结果。Jenkins 执行 Preflight、Workspace 和受支持的 QEMU 检查。GitHub 继续执行 CI 配置校验、真板测试、Web UI 资源检查和依赖 AMD KVM 的 SVM 测试。

## 1. 任务选择

[主线规划器](../../tools/ci/ci_plan.py) 先按变更范围选择检查，只将 `JENKINS_TEMPLATES` 中的模板移出 GitHub 矩阵。例如，`test-someboot-artifacts` 由 Jenkins Workspace 的 `someboot-artifacts` 执行。新增模板默认留在 GitHub。只命中板测等未迁移项目时，规划器不会提交 Jenkins 构建。

### 1.1 执行范围

[桥接脚本](../../scripts/jenkins/github/github_bridge.py) 向已有的 `TGOSKits/Common/tgoskits-ci` 提交一次构建。PR 使用目标分支提交的流水线脚本，其他构建使用待测提交的脚本。[委托清单](jenkins.toml)限定 Jenkins 在[共用检查目录](../../scripts/jenkins/checks)中执行的项目。推送到 `dev`、`main` 和手动运行时保留完整检查矩阵。Clippy 单独使用 `Plan CI` 解析的比较基准。手动运行可填完整提交 SHA，留空时默认取第一父提交。基准缺失或无法验证时，Clippy 回退到整个工作区。

同仓库分支推送匹配到一个 PR 时，`Plan CI` 取目标提交和推送提交的合并基点。本地存在多个合并基点时执行全量检查。浅检出缺少目标提交时，先查询 GitHub Compare，再确认该基点在本地推送历史中。无法确认时使用全量检查。仅修改夜间套件时保留日常 Preflight 和命中的主机检查，性能测量仍按夜间计划运行。

主机端基准检查分为 Workspace 的任务切换、块设备包装器，以及 ArceOS 的组件加载器和模块检查。混合模式按委托清单执行，标准库测试保留一个检查。

### 1.2 运行条件

上游仓库的分支推送、手动分支运行和同仓库 PR 默认启用 Jenkins。PR 从基准提交检出桥接脚本，用头提交运行测试。外部 PR、Dependabot 和基准提交缺少桥接脚本的 PR 沿用 GitHub 矩阵。接入沿用 `JENKINS_JOB_URL`、`JENKINS_USER`、`JENKINS_API_TOKEN` 三个仓库密钥。触发任务使用 `self-hosted`、`qcs` 标签。GitHub App 和仓库变量见[连接配置](../../scripts/jenkins/README.md#连接配置)。

## 2. 执行与结果

`Jenkins / Trigger` 确认总检查已注册，读取本次构建的计划。全量运行逐阶段核对所有 ID，增量运行按 GitHub 的变更范围预先计算委托项，逐阶段核对 Jenkins 实际选中的检查。完整套件可覆盖对应的单项，缺失用例或伴随检查会阻止通过。全量 PR 同样使用隔离缓存。GitHub Actions 展示原生矩阵。Jenkins 在提交的 Checks 页面按大类回写结果，打开分组可查看各项状态，不需要逐项跟踪日志的 Runner。

以 `dev` 或 `main` 为来源分支的 PR 直接独立运行，这两条分支的推送不生成 PR 基准标记。其他同仓库 PR 只复用当前头提交对应的最新分支推送，且该次推送必须在规划时确认相同的 PR 目标提交。推送在确认目标提交后就上传标记，归档名包含运行次数和目标提交，保留一天。推送仍在执行且标记尚未出现时，PR 先等待 12 轮，轮询间隔从 2 秒逐步增加到 15 秒。推送仍在排队或其计划任务仍在执行或等待时，最多等待 80 轮。连续三次无法查询计划任务时，PR 独立运行。超过等待上限仍缺少标记，或确认目标提交不同，PR 就独立运行。若该推送仍在执行，`Plan CI` 等待其最终结果。查询失败、推送已失败或已取消时，PR 独立运行。已完成的推送还须包含成功的实际检查。

推送只重跑失败项时，GitHub 可能沿用之前成功的 `Plan CI`。只有确认当前轮已执行下游任务、最近一次计划成功且基准标记与 PR 目标提交一致时，PR 才能沿用该计划。最终结果仍跟踪当前重跑轮次。

同时选中原生测试和 Jenkins 任务时，`Verify Preflight` 首次在 GitHub 托管 Runner 上等待本次委托的预检项全部通过，并由 Jenkins 总控在总检查中确认预检子任务整体成功。若下游失败，总控仍保留预检成功标记。首次核验只读取 GitHub Checks，只有重跑复用旧 Trigger 时才使用自托管 `qcs` Runner 并传入 Jenkins 凭据。原生下游测试需要两边预检均通过。未委托 Jenkins 时沿用原生依赖。

`CI gate` 对照 GitHub 与 Jenkins 的计划，逐项核对镜像准备、配置校验、Jenkins 交接及各原生阶段结果。首轮由 `Jenkins / Results` 在官方 Runner 上跟踪本轮 Jenkins 总检查和各项结果，结束后生成分组摘要。首次补测在内网确认注册后由 Gate 跟踪，连续补测复用交接记录时 Gate 使用内网 Runner。选中的任务必须成功，未选中的任务应跳过。复用推送时，门禁核对推送结果和重复任务的跳过状态。

### 2.1 静态检查与制品

Jenkins 总控在 CI 配置校验通过后启动。Jenkins 按自身预检结果调度子任务，并复用同步检查生成的工具。GitHub 板测在各自的 Runner 上直接执行 `cargo xtask`。华硕 NUC15CRH 与其他板测一样，按需编译工具，无需等待单独的准备任务。

同步检查交给 Jenkins 后，只有留在 GitHub 的任务仍需下载工具时，规划器才会安排 `prepare-xtask`。它在[原有容器](./checks/static.toml)里编译工具并打包固件，跳过已委托的同步检查。

### 2.2 回退

Jenkins 失败会保留失败记录。要恢复原有 GitHub 执行方式，将仓库变量 `JENKINS_CI_ENABLED` 设为 `false` 并发起新的 CI 运行。恢复时移除该覆盖值即可。

部署方式见[共用日常任务](../../scripts/jenkins/README.md#共用日常任务)。
