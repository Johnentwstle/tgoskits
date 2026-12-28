# TGOSKits 持续集成与实体板测试方案

保留两台宿主机上的 Jenkins Agent 和 Rootless Docker。Jenkins 分配工作区和执行槽位，Docker 提供工具链，OSTool 分配开发板。**每次检出使用临时工作区，容器直接挂载源码。宿主机保留 Git 参考仓库和 Cargo 下载缓存。** 各任务的分组、配置和验证方式见[接入指南](README.md)。

## 1. 部署与职责

把任务分配、构建环境和设备租约分开管理，可以独立调整服务器并发和板卡数量。现有部署无需为每个执行槽位预先启动一个容器。具体配置步骤见[首次接入指南](README.md)。

### 1.1 执行路径

图中虚线表示 GitHub 入口。用户也可以直接从 Jenkins 发起板测。内网运行器通过 Jenkins API 提交请求，Jenkins 主动回传结果，控制器和板测服务保持内网访问。

```mermaid
flowchart TD
    GH[GitHub Actions] -.-> R[内网自托管运行器]
    R -.-> J[Jenkins 控制器]
    AG[AtomGit 分支] --> Poll[Jenkins 轮询与派发]
    Poll --> J
    M[手动构建] --> J
    J --> A[qcls1 上的 4 个 Agent]
    J --> B[qcls2 上的 4 个 Agent]
    A --> W[所选 Agent 的独立工作区]
    B --> W
    W --> D[挂载工作区的临时容器]
    D --> C[Cargo 与 QEMU]
    D --> T[cargo xtask 板测]
    T --> O[OSTool Server]
    O --> H[开发板与串口]
    T --> P[日志与测试结果]
    C -.-> P
    P --> J
    J -.-> Checks[GitHub Checks API]
    Checks --> Gate[GitHub Actions 官方 Runner]
```

[维护任务](pipelines/system/maintenance.groovy)从[节点清单](planning/layout.py)读取主机分组。[健康报告](runtime/health.py)中的 `docker_daemon` 是 Docker 守护进程 ID 的短摘要，可对照同一主机上各节点的报告。标准镜像、LVZ 镜像和 NixOS 镜像分别记录在 `standard`、`lvz` 和 `nix`。维护任务比对三种镜像的 ID，只对标准镜像和 LVZ 镜像探测 LoongArch QEMU 版本。节点名用于调度，不能直接当作容器名。需要查看容器时，在对应 Agent 的 Docker 上下文中执行第一条命令。将目标容器 ID 设为 `CONTAINER_ID` 后，用第二条命令检查是否自动回收。

```bash
docker ps -a --format '{{.ID}} {{.Names}} {{.State}} {{.Image}}'
docker inspect --format '{{.HostConfig.AutoRemove}}' "$CONTAINER_ID"
```

### 1.2 并发与容量

内网 Runner 只负责触发和核对交接。Jenkins Executor 执行实际测试。不同 PR 可同时使用主任务和五个常规子任务。Jenkins 依据节点标签和空闲执行器调度。同一台板卡的访问由 OSTool 租约协调。定时专项任务和维护任务分别限制为单个并发构建。

[流水线](pipelines/pipeline.groovy) 用 `parallel` 提交分支，用 `node(label)` 申请符合要求的执行槽位。一个 Executor 同时承接一个这样的任务段。任务总数、同时运行的容器数和可用开发板数是三个独立指标。

| 宿主机 | Jenkins 节点 | 每节点执行槽位 | 理论槽位合计 |
| --- | --- | ---: | ---: |
| qcls1 | qcls1-01 至 qcls1-04 | 4 | 16 |
| qcls2 | qcls2-01 至 qcls2-04 | 4 | 16 |
| 两台合计 | 8 个 Agent | | 32 |

32 是当前配置的槽位总数。计划阶段也占用一个槽位。标签、排队、板卡租约和资源负载都会影响实际吞吐量。只有三个专项任务和维护任务设置 `disableConcurrentBuilds()`，它们仍允许一次构建内部并行执行多个分支。

建议先在每台宿主机上并行运行 4 个重型编译任务，用相同提交、相同镜像和独立工作区对比首次构建与缓存预热后的结果。[性能统计](reports/metrics.py)按节点和检查 ID 记录排队、检出、命令耗时，以及容器可提供的 CPU 时间、内存峰值和 I/O 停顿时间。对比时要同时看同机任务的完成时间和最慢检查，不能把各容器的内存峰值直接相加当作宿主机峰值。

同机多个任务争用资源时，可在 Jenkins 节点属性中设置 `CARGO_BUILD_JOBS`，让[容器入口](runtime/docker_run.py)将它传给各自的 Cargo 进程。每次只调整一个因素，对比后再决定是否增加执行槽位。Clippy 默认取节点并发值与 4 中较小的值，节点未设置时取 4。显式设置的 `TGOSKITS_CLIPPY_JOBS` 优先级最高。其他检查默认沿用 Cargo 的并行设置。此变量不限制 Docker 的 CPU 或内存，也不改变 Jenkins 的调度方式。

## 2. 源码与构建环境

源码检出发生在 Jenkins 工作区。镜像包含工具链，运行时通过绑定挂载读取工作区。这样同一提交可以跨节点验证，每个并行分支也能独立写入构建产物。

### 2.1 源码复用

[主流水线](pipelines/pipeline.groovy)在计划阶段通过 Jenkins SCM 选择提交。GitHub 和 AtomGit 各自从本平台的受信任分支读取控制脚本和测试源码。日常和夜间测试任务共用 [沙箱入口](pipelines/bootstrap.groovy)。入口先按 `CI_SOURCE` 选仓库，再从同一次 fetch 的 `FETCH_HEAD` 读取脚本并固定控制提交。生成控制快照时只使用该 SHA，缺失时停止。仅当手动指定的提交等于控制提交时才能复用巡检快照。两端共用主任务构建编号，子任务和单项重跑通过 `PARENT_BUILD` 读取对应的脚本和来源。两端共享 Git 对象，分支引用分别存入 `refs/remotes/origin` 和 `refs/remotes/atomgit`。GitHub 触发时核对事件指定的待测提交。手动运行时解析 `CI_REF` 分支，留空时使用远端默认分支。主任务与子任务共享主构建号，独立运行的任务使用自己的名称与构建号。后续所有检出都固定到这次选出的完整 SHA，保留增量分析和 Clippy 所需的历史。

| 执行阶段 | Git 来源 | 保护与校验 |
| --- | --- | --- |
| 手动指定完整 SHA 且命中最近成功巡检的主任务 | 维护任务归档的控制脚本和各主机预热的对象 | 核对仓库、分支、SHA、巡检编号和时效，重新检查历史连通性 |
| 主任务或独立任务生成计划 | Jenkins Git 插件访问 SCM，可借用已有对象 | 核对实际提交，从本地检出结果更新本机裸仓库 |
| 子任务生成计划 | 按父构建号取回可信控制脚本和计划 | 先检出指定 SHA，再校验父计划身份 |
| 另一台主机首次收到任务 | 在主机锁内从 SCM 同步分支与标签 | 同步成功并验证提交后发布本次构建引用 |
| 已同步的主机再收到测例 | 本地裸仓库 | 建立独立工作树和索引，核对 HEAD |
| 缓存不可用 | 清空本次工作区，由 Jenkins SCM 独立检出 | 禁用引用并核对原 SHA，仍失败则终止 |

[Git 参考仓库](cache/git_reference.py)以远端为数据源。每个实际参与的宿主机在一次 CI 内通常只同步一次源码。Jenkins 读取流水线定义、Cargo 下载依赖以及故障降级另计。各工作区通过 Git alternates 借用对象，普通容器和 NixOS 容器按原路径只读挂载对象目录。每个 Executor 固定完整仓库会重复保存历史，每个测例单独访问远端会增加网络请求。共享裸仓库的代价是需要协调写入和回收。

主机锁保护首次初始化、检查构建引用、同步、登记借用和维护。冷启动先在同一文件系统的临时目录准备仓库，再原子发布。写入者在锁内重新判断是否已同步。工作树检出和测试在锁外执行。工作区持有的 `refs/jenkins/active/` 引用保护正在使用的对象。清理工作区后释放对应引用。构建间隔由 `refs/jenkins/runs/` 下的短期引用覆盖，避免前置检查和后续并行任务之间重复同步。分支更新不改变已经选出的提交。

[沙箱入口](pipelines/bootstrap.groovy) 按构建确定控制提交，在加载主流水线时通过 `TG_CONTROL_SHA` 传递同一次检出的控制脚本提交号。`snapshotControl()` 通过 `git archive` 将该提交的 Groovy、Python、变更分析工具和[固件清单](../../drivers/net/aic8800/firmware.sha256)提取到 `CONTROL_DIR`。主任务只向子任务传递 `PARENT_BUILD`。子任务在检出前从同一父构建的 `matrix.json` 校验构建号和阶段，恢复待测提交、事件类型、请求编号、测试范围和比较基准。执行节点使用 `stash` 和 `unstash` 传递。控制快照中的 `cache-generation-ms` 记录生成该快照的 Jenkins 构建启动时间。主任务、子任务和执行节点传递同一份记录，复用 Maintenance 快照时也保留其原始时间。固件、Zephyr 和 ARM GCC 的入口只接受更新的时间戳，镜像仍使用索引时间。配置分支必须受信任且可解析。更新流水线后，先让旧构建排空，避免新旧版本混用父任务制品。

子任务使用父构建归档的[报告脚本](pipelines/common/report.groovy)，调用 `runTest(command, minutes, stashTool, group)`。只有 StarryOS 性能测试的工具构建阶段传入 `true`，在发布 JUnit 前保存 `prepared-xtask`。

部署后手动运行 `tgoskits-ci`，如果指定 `CI_REF`、控制提交与待测提交相同，且没有增量比较基准，`auditedControl()` 会通过 [Copy Artifact](https://www.jenkins.io/doc/planning/steps/copyartifact/) 读取最近一次成功巡检的控制脚本。归档须在 24 小时内生成，仓库地址、配置分支和提交必须完全匹配，否则仍走 SCM。每台主机在锁内核对本地 24 小时内的同一巡检引用及 SHA，命中后为本次 CI 建立单独的构建引用，缺失时照常同步。维护任务预热和按分支解析最新提交仍需访问远端。

GitHub 拉取失败时，[引导脚本](pipelines/bootstrap.groovy)只在已指定完整控制提交时读取受管裸仓库。计划节点的 [cachedPlan()](pipelines/pipeline.groovy) 保留借用引用，按控制提交提取脚本，再用 `checkout --offline` 校验并检出待测提交。其他宿主机首次同步失败时，[synchronize()](cache/git_reference.py) 也会核对指定提交和对象完整性。缺少提交、缓存待修复或校验失败时，计划节点会清理工作区，释放引用，再通过 HTTP/1.1 独立检出。AtomGit 仍要求在线确认分支。待测源码和控制脚本各自沿用已解析的提交。如果原提交无法获取，构建失败。收到中断信号时直接退出重试流程。

### 2.2 容器生命周期

[执行脚本](planning/run_check.py) 读取计划中的镜像配置。普通任务使用标准镜像，LVZ 任务可在同一 Linux 节点上使用预缓存的专用镜像。计划、检查和结果汇总统一限定在八个配置了 `linux` 标签的指定节点上。测试容器映射 `/dev/kvm`，QEMU 按测例参数选择加速方式。Jenkins 的 AxVisor x86 虚拟化检查仅启用 Intel VMX。

[矩阵脚本](planning/matrix.py) 将 NixOS 测例的 `image = "nix"` 映射到 `docker.io/nixos/nix:2.33.1`。宿主机通过 [launch_nix()](runtime/docker_run.py) 启动容器，容器内的登录 Shell 先执行 `set -e`，前置命令失败时停止执行，避免后续命令覆盖失败状态。[managed_run()](runtime/docker_run.py) 为标准、LVZ 和 NixOS 容器统一处理取消信号，保留各自的工具链和挂载方式。

[容器脚本](runtime/docker_run.py) 通过 `--pull=never` 使用本地镜像，通过 `--rm` 在任务退出后回收容器。每项检查单独挂载工作区，启动时试写构建、缓存和输出目录。Rootless Docker 将容器 UID 0 映射到宿主机上的普通用户。

## 3. 测试与结果

[流水线入口](pipelines/pipeline.groovy)中的 `groups` 将子任务相对路径映射到计划阶段。主任务用这份映射配置制品复制权限，[控制器](pipelines/common/controller.groovy)用相同路径触发子任务。发现无法映射的阶段时，控制器会在调度前报错。选中 Preflight 时必须先通过检查，其余选中的阶段才会并行启动。

[主任务](pipelines/common/controller.groovy) 固定提交后生成一次测试计划。子任务通过 [Copy Artifact](https://www.jenkins.io/doc/planning/steps/copyartifact/) 按父构建号读取归档，校验提交、请求编号、测试范围、事件和基准提交。任一标识不符或归档缺失时终止构建。校验通过后，Python 只为当前子任务生成执行记录，Python 会用当前节点池更新历史计划中的标签。Groovy 最终按执行入口配置的节点池调度，旧控制快照中的通用 `linux` 标签不会扩大调度范围。手动独立运行子任务时重新计算计划。需要 Preflight 时先等其通过，再并行执行工作区、ArceOS、StarryOS 和 AxVisor 中有匹配检查的任务。手动范围只适用于手动事件，空计划会报错。

[Sync lint](checks/common/lint.toml) 成功后，容器内的 [执行脚本](planning/run_check.py) 去掉 `tg-xtask` 的调试符号。主任务等整个 Preflight 成功，再按它返回的构建号复制并归档二进制。下游先从同一父构建复制矩阵并核对身份，只有计划包含 Sync lint 且当前子任务需要 `cargo xtask` 时才复制工具。跨任务用 Copy Artifact，同一子任务内用 stash 分发。工具随构建制品轮转，不写入宿主机共享缓存。

[单项重跑](README.md#按原计划重跑一项检查)在源码检出前将原主构建的 `matrix.json` 复制到独立控制目录。流水线验证构建编号、提交、阶段和检查 ID 后才允许 Git 缓存记录该提交。检出后复用同一份计划，恢复原触发类型和选测上下文。

只有容器会运行制品。执行脚本用 `--help` 验证工具能否启动，成功时只在本次检查的 Bash 命令中转发 `cargo xtask`，其他 Cargo 命令保持原样。日常 CI 的工具打包、归档、传输或启动探测失败时，受影响的检查使用原始 `cargo xtask` 命令。矩阵传递失败、构建取消和真实测试失败仍向上传播，检查不会重跑。Benchmark 中显式依赖工具的检查仍要求构建成功。若要暂停复用，可停用主任务的工具复制步骤。Starry Apps、AxVisor 夜间任务和 Benchmark 沿用各自的执行路径。

[StarryOS QEMU](checks/test-suit/starryos/qemu.toml) 按架构拆分系统套件和内核测试，每个检查有独立工作区和报告。修改 `tests/system/starry/common/` 下的公共代码时，每个架构只调度一次系统套件和一次内核测试，并保留板测。其中 `common/network/` 只影响板测。修改 `tests/system/starry/qemu/standard/build-*.toml` 时，对应架构的完整系统套件由一次 xtask 调用分组构建。同架构的单项变更已包含在内，其他架构仍可按用例选测。增量选择完成后，`also_run` 按检查 ID 补齐同阶段的关联检查，不支持链式引用。对比拆分前后的耗时时，应看两项检查各自的排队和结束时间，避免把重叠时间重复计入流水线耗时。

[测试计划](planning/matrix.py) 读取 `scripts/jenkins/checks/` 下的独立清单。GitHub Actions 通过桥接脚本传入提交和事件，Jenkins 负责筛选检查、分配节点、选择镜像和汇总结果。Jenkins 复用仓库的包依赖分析、用例发现和性能报告工具。板测通过 Jenkins 全局变量 `OSTOOL_SERVER` 指定服务。配置、单板选择及历史记录复查见[接入指南](README.md)。

[增量筛选](planning/changes.py) 用 `git merge-base --all` 计算触发基准与当前提交的合并基准。PR 按目标分支与当前提交的分叉点计算累计差异。父任务把分叉点的 SHA 写入每项增量命令的 `since` 字段，即使目标分支随后改写历史，其他宿主机也能从当前提交的完整历史中取得该基准。

主 CI 在套件解析前分离 `apps/` 和 `tests/benchmarks/` 下的夜间套件路径，记录在增量报告的 `nightly_paths` 中。显式路径和日常运行依赖独立匹配，混合提交中的系统测例仍按原规则选测。定时计划不使用这项筛选。如果排除夜间套件和忽略项后只剩 `Cargo.lock`，且没有已验证的 Guest 专属依赖变化，主 CI 仍执行全量检查。

日常 AxVisor QEMU 检查从已注册测例的 `guest-builds.toml` 或 `prepare.toml` 读取 `arceos_builds` 和 `arceos_build_configs`。构建配置或 Cargo 包目录发生变更时，选中使用它的检查。Guest 目录下的 Markdown 文件不触发 Guest 测试，显式声明的路径检查仍然有效。

如果提交只涉及这些 Guest 和可独立选测的套件，就不再额外选择整个架构的 QEMU 检查。混合提交包含其他包或无法精确归属的输入时，保留公共选测规则。解析失败或包目录无法确定时，主 CI 回退到全量检查。

单独修改 `Cargo.lock` 仍跑全量。与 Guest 一起修改时，Jenkins 比较增量基准和 HEAD 的锁文件。只有差异局限于已命中且没有其他包依赖的 Guest 的依赖列表时，才保留精确选测。新增依赖包、变更共享包版本或无法验证锁文件时，回退到全量检查。

只修改已知运行输入时，按输入选择对应的板卡或 QEMU 套件。若同一提交还修改了软件包，计划会同时纳入受影响架构的检查，避免遗漏独立的 axtest 软件包。这种混合变更可能多执行同一架构的其他检查。

独立的内核测试包可能位于常规测试套件目录之外。`match_reason()` 会将 `suite` 登记的 `ktest` 软件包与 `affected_packages` 对照，并用[共享套件规则](../../tools/ci/ci_suite.py)检查配置目录下的变更。命中时，`select()` 按检查 ID 保留一次完整命令和原有执行环境，同时保留其他规则选中的检查。

手动筛选、板测校验和增量选测共用 [Cargo 命令解析器](planning/cargo_command.py)。解析时识别环境变量、工具链和常见全局选项，执行时保留这些前缀及原始命令。

[`route_checks()`](planning/routing.py) 解析清单命令，记录哪些单条 QEMU 命令可以按用例执行。只有解析结果与唯一的套件声明完全一致时，`select()` 才使用用例发现器生成的命令。其余检查沿用清单中的脚本，多个用例命中同一个脚本时只运行一次，保留附加步骤和运行参数。

没有匹配 PR 的非主干分支推送，只有前一次提交是当前提交的祖先且同分支 Jenkins 推送工作流成功时，才按两次推送的差异筛选。旧构建被取消或结果无法确认时，下一次推送保留完整检查清单。`dev` 和 `main` 的普通推送始终选取完整检查清单。

[Workspace 清单](checks/workspace/cargo.toml)中的 `clippy` 默认执行 `cargo xtask clippy --since "$SINCE_REF" --fallback-full --jobs 4`。选中完整清单时，Clippy 仍按已验证的基准筛选软件包。手动和定时主任务默认取 `HEAD^`，手动指定基准时取该提交与当前提交的合并基准。PR 使用分叉点。普通推送和强推时，桥接脚本先通过 GitHub Actions 核对同分支旧提交的 Jenkins 工作流是否成功。推送前的提交未通过时，桥接脚本依次尝试更早的同分支成功推送、通过 CI 的 `dev` 分叉点，以及通过 CI 且属于分叉点历史的最近 `dev` 提交。搜索限于每个工作流首批 100 条成功推送记录。后备提交只通过 `CLIPPY_TREE_BASE` 传递，避免改变其他检查的选择。确认通过且合并基准唯一时，主任务接收 `CLIPPY_TREE_BASE`，仅 Clippy 用 `--since-tree` 直接比较两棵提交树，覆盖改写中删除的路径。缺少可信基准、历史不完整或无法确定唯一合并基准时，Clippy 回退到全工作区检查。[Starry Apps](checks/apps/starry/host.toml) 保留独立的 `--all` 检查。

普通检查按退出码生成一项 JUnit 结果。Workspace 的 Clippy 在容器内将 `TG_EXECUTION_DIR` 指向本次检查目录，直接使用 Jenkins 的合并日志，避免重复转发标准输出和错误输出时截断进度行。[容器启动器](runtime/docker_run.py)不从节点传入 `TG_EXECUTION_DIR` 和 `OSTOOL_SERVICE_DIR`。[xtask](../../tools/xtask/src/record.rs) 为每次 QEMU 命令创建独立运行目录，并在其中的 `service` 子目录启动[内置服务](../../tools/xtask/src/foreground.rs)。预设其他服务目录会让命令尝试启动镜像中可能没有的外部 `ostool`。

常规板测由 [execution()](planning/matrix.py) 标记 `board_events`。[board_selection()](planning/matrix.py) 从最终执行命令提取板型和 StarryOS 显式指定的测例，随矩阵归档。子任务和单项重跑通过 [`validate()`](planning/matrix.py) 重新解析归档命令。板测命令与 `runs_on`、`board_events` 或 `board_selection` 不一致时，计划阶段直接失败。[执行脚本](planning/run_check.py) 将 `TG_EXECUTION_DIR` 指向本次检查的独立输出目录，拒绝沿用已有的事件文件。[板测运行器](../../tools/axbuild/src/execution/board.rs)为每组写入一次 `running` 和一次 `passed`、`failed` 或 `skipped`。[board_groups()](reports/junit.py) 按组名配对，允许各组交错完成。事件名按最后一个斜杠拆成组名和板型。实际板型集合必须与计划一致。StarryOS 指定 `--test-case` 或 `-c` 时，组名集合也必须与选择一致。ArceOS 和 AxVisor 可能把多个成员合并成一组上报，Jenkins 只核对板型，成员选择由 axbuild 负责。组数与 `total` 不一致、事件缺失或重复时，报告记录失败。如果命令中断、超时或返回非零退出码，报告会同时保留执行失败原因和事件校验错误。

[子任务](pipelines/common/report.groovy)先发布 JUnit，再检查命令和报告脚本的退出码。命令失败、存在失败组或全部跳过都会阻止该项通过。部分跳过时保留各组状态。板测自行报告全部跳过时保留原始跳过记录，并补一条执行失败记录。命令本身失败时优先报告退出状态。性能测试沿用原有的命令和指标报告。

日常 CI 的 [runRows()](pipelines/pipeline.groovy) 在每个子任务内启用 `parallel` 的 `failFast`。首个失败分支退出时记录检查 ID，Jenkins 随后中断同组分支。执行命令期间被连带中断的检查只发布一条跳过记录，并重新抛出中断，避免把不完整的板测事件当作另一处失败。尚未开始的检查可能没有 JUnit。父任务不跨组取消，夜间专项和基准测试继续收集全部结果。

主任务的 JUnit 每项对应一个已执行的子任务，任一必需任务未成功时构建失败。主任务在各子任务返回时记录项目路径和构建号，先归档 `jenkins-children.json`，再发布 JUnit。调度异常或等待中断时，主任务最多用一分钟尝试归档已返回的子任务，并在 JUnit 增加一条汇总未完成的失败记录。仍在排队、尚未返回的子任务没有可归档的编号。如果此时没有可用节点，报告可能无法生成。补充归档超时或中断时记录告警，主任务继续抛出最初的调度错误或中断。[report_children()](github/github_bridge.py) 只在配置的 Jenkins 控制器上读取这些构建的 JUnit，逐项显示通过、失败和跳过数，在报告齐全时给出明细总计。已选流水线必须全部执行。即使 Jenkins 显示成功，主任务 JUnit 出现跳过、子任务报告存在失败或某项检查全部跳过时，桥接脚本仍返回失败。增量计划未选中的流水线不计入主任务 JUnit。明细缺失时保留任务名和构建号，GitHub 门禁失败。

`scripts/jenkins/` 下的执行脚本统一使用 Python 3。容器中由 Python 检查挂载目录、执行测试、过滤板测日志并保留退出码。清单里的命令由 Bash 解释，支持环境变量和管道。增量计划优先按用例筛选，无法定位用例时扩大到已知系统，无法确定系统时运行完整主任务。启用定时任务后每天北京时间 00:00 执行完整主任务。

## 4. 触发与取消

### 4.1 请求关联

内网 Runner 生成仓库内唯一的 `gh-运行号-尝试次数` 请求编号，写入 `CI_REF`。Jenkins 使用 GitHub App 在待测 SHA 上创建总检查，在 `external_id` 中保存请求编号。[桥接脚本](github/github_bridge.py)先核对队列号、主构建和参数，再通过 GitHub 只读接口确认指定 App 已接手本次检查。混合工作流还核对委托清单。确认后释放运行器。

[主流水线](pipelines/pipeline.groovy)按创建时返回的 Check Run ID 更新每个检查。凭据仅在控制器发起请求时绑定，测试命令不持有 GitHub App 令牌。每个启动的日常子任务只创建一个分组检查。测例准备好工作区后从等待转为运行，结束时记录通过、失败、超时或取消。`runGroup()` 在执行器之外串行发布变化，约每 30 秒检查一次，结束时再写入最终结果。

[分组报告](pipelines/common/checks.groovy)把表格和折叠明细写入 `output.summary`，优先展开失败和超时项。[公开诊断](reports/public_evidence.py)只提取受限字段，每项最多展示 50 行明细，每行最多 280 个字符。原始日志保留在 Jenkins。

[结果读取器](github/github_gate.py)只解析 `output.text` 中标记为 `tgoskits:v1` 的 JSON。分组记录包含测例 ID、状态和短摘要，主检查记录预检结论和心跳。门禁按原计划核对测例，修改表头、图标或展示语言不会影响判定。记录缺失、版本未知、状态非法或测例重复时拒绝通过。发布端和读取端随同一控制版本更新，跨版本排查请重新运行整个工作流。主检查覆盖计划、子任务及报告汇总，每约两分钟更新一次心跳。超过十分钟没有新心跳，结果检查失败并提示核对 Jenkins。分组按失败、超时、取消的顺序确定异常结论，无法确认最终状态时检查不能通过。GitHub 展示与合并门禁配置见[接入指南](README.md#连接配置)。

[Gate](github/github_gate.py) 在 GitHub 官方 Runner 上使用只读权限，每 30 秒查询一次本次提交的 Checks。它核对 App、提交、Trigger 输出的请求编号和计划。重跑 Gate 时保留 Trigger 的原构建号和完整检查清单。在同一运行、同一 SHA、同一 App 内，仅继承从该 Trigger 开始的成功项。若总检查失败或取消，内网 Runner 将剩余检查交给新主构建。首次补测注册后由官方 Gate 等待。连续补测复用旧交接时，Gate 在内网执行。新主构建从旧归档读取矩阵，校验事件、提交、比较基准、范围及请求归属后，只调度指定检查。新总检查必须成功，汇总仍核对完整清单。增量基线只采信同一运行中最近一次提交给 Jenkins 的成功结果。每批历史候选最多验证 5 条，优先匹配分叉点，无法确认时退回全量检查。只有总检查和全部计划项均成功时才放行。遇到重复、额外或缺失项时拒绝通过。Gate 在日志中输出进度，结束后把统计和分组详情写入 Actions 摘要。未委托 Jenkins 的事件直接校验原生检查。

### 4.2 取消与回收

固件和系统镜像服务共用关闭流程。固件请求串行处理，系统镜像可并发下载。服务关闭时中断本地套接字读写，通知工作线程退出，等待所有请求结束后再释放资源。缓存锁等待每 0.1 秒检查一次取消信号，下载每次读取前也会检查。主动取消不会写入下载失败标记。正在进行的网络读取仍须等待读取返回或超时。最后一个读取者即使被取消，也会尝试回收已被替换的旧镜像。若发布锁正忙，取消流程不再等待，未回收文件仍受缓存容量和过期策略约束。

交接前由桥接脚本接收取消信号。交接后由 Jenkins 主任务每约 30 秒查询对应 Actions 运行及尝试次数。运行号、尝试次数和提交均匹配且结论为 `cancelled` 时，中断该次调度和下游任务。查询失败只告警。[桥接脚本](github/github_bridge.py)通过 [Jenkins 远程接口](https://www.jenkins.io/doc/book/using/remote-access-api/)跟踪队列和构建。提交响应丢失时，`recover_submission()` 查询队列和该任务最近 30 个构建，按任务、完整 `CI_REF` 和其余提交参数定位唯一请求。已知队列项返回 HTTP 404 或临时故障重试耗尽时，优先查最近 30 个构建，并要求 `queueId` 与原队列 ID 一致。

两种恢复路径都最多查三轮，间隔 0.5 秒。每轮对所需的列表各查询一次，单个接口暂时失败时继续查询另一个接口。若在查找构建期间收到取消信号，且尚未发出撤销请求，`recover_submission()` 会在找不到构建时回查队列列表。原队列 ID、任务和提交参数唯一匹配时，`follow()` 撤销排队并回读状态。撤销请求只发一次。若任务已开始，脚本在读取构建详情时再次核对队列 ID 和提交参数。无法确定唯一匹配时报告失败，不重新提交或停止其他构建。

```mermaid
flowchart TD
    A[交接前取消] --> B{已获得构建号}
    B -->|否| C[撤销队列项并回读]
    C -->|已取消| D[结束]
    C -->|已开始构建| E[核对请求和提交]
    C -->|HTTP 404 或临时故障重试耗尽| J{按原队列 ID 查找构建}
    J -->|唯一匹配| E
    J -->|无法确认| F
    B -->|是| E
    E -->|不匹配| F[停止操作并报告]
    E -->|匹配且运行中| G[请求 Jenkins 停止]
    G --> H[回读构建状态]
    H --> I[核查容器退出和板卡释放]
```

收到终止信号后，[run_container()](runtime/docker_run.py) 只按本次调用的 `--cidfile` 中的完整 ID 停止容器。[stop_container()](runtime/docker_run.py) 最多尝试三轮，只有 Docker 查询成功且该 ID 已消失才能确认移除。若日志提示无法确认清理，请在对应宿主机核对该 ID。缺少完整 ID、运行器离线或进程被强制杀死时，按队列号和构建号人工核对。板测任务显示 `ABORTED` 后还需核实 OSTool 租约是否释放。

## 5. 缓存与清理

### 5.1 工作区生命周期

Jenkins 给每个并行任务分配独立工作区。[计划和测试任务](pipelines/pipeline.groovy)及[维护任务](pipelines/system/maintenance.groovy)在检出前清空当前工作区，退出节点前在 `finally` 中调用 `deleteDir()`，移除源码、本地 `.git` 和编译产物。工作区只用于 CI，禁止在其中放置手工配置、凭据或其他需要保留的数据。

| 阶段 | 处理方式 |
| --- | --- |
| 计划生成 | 主任务归档计划，子任务用 `stash` 保存执行项，随后清空工作区 |
| 测例执行 | 挂载工作区、Cargo 下载目录和已启用的编译缓存，容器退出时由 Docker 回收 |
| StarryOS 性能测试 Build xtask | 先保存 `prepared-xtask`，下游通过 `unstash` 还原 |
| 测例结束 | 在 `finally` 中归档日志和报告，随后由外层清理工作区 |
| 主任务汇总 | 发布按子任务计数的 JUnit，归档 `jenkins-children.json` 后清理工作区 |
| 检出、测试或归档失败，或构建被取消 | 仍尝试清理。失联时由下一次工作区分配或满足回收条件的定时巡检处理 |

清理只在当前节点的工作区租约内执行。脚本核对当前路径与 Jenkins 工作区，拒绝清理包含外部缓存的目录。计划与测试任务还会检查 Docker 挂载和 NixOS 容器标签，目录仍被占用或 Docker 查询失败时会停止清理。定时巡检回收残留容器时会检查全部绑定挂载。只有明确挂载该工作区且构建和路径标签匹配时才允许停止容器。仅挂载子目录或同时挂载上级目录时保留现场。源码检出和容器启动是两个独立步骤。清理编译产物会增加下一次编译耗时，不影响按 Git 差异选择测例。

### 5.2 Rust 缓存

[缓存管理](cache/cargo_cache.py)默认按工具链共享 Cargo 下载，`compiler_binary()` 检测到可执行的 `bin/sccache` 时自动启用编译缓存。两台宿主机各用本地磁盘，同一台主机上的 Agent 和维护任务使用同一用户、`TGOSKITS_CACHE_DIR` 和 Docker 守护进程。缓存根目录默认是 Agent 用户的 `~/.cache/tgoskits-jenkins`，必须在工作区外。

| 用途 | 根目录下的路径 | 复用边界 |
| --- | --- | --- |
| Zephyr 客户机源码 | `assets/sources/<提交>/source/` | 同版本只读共享，修复和回收需要独占锁 |
| 固件、镜像与 ARM GCC 压缩包 | `assets/blobs/<SHA-256>/data` | 共享摘要校验、下载锁和容量预算，详见[客户机缓存](README.md#axvm-的-zephyr-客户机缓存) |
| 默认共享下载 | `cargo-v1/shared-<工具链文件摘要>/` | 同一宿主机上使用相同 `rust-toolchain.toml` 的容器共用下载 |
| `TGOSKITS_CARGO_SHARED=false` | `cargo-v1/<工作区路径摘要>/` | 仅同一工作区路径复用下载 |
| 常规 StarryOS QEMU 编译缓存 | `sccache-v1/<StarryOS 检查标识摘要>/data/` | 同一宿主机上相同架构的完整套件和增量用例串行复用 |
| 高耗时检查的编译缓存 | `sccache-v1/<阶段和检查 ID 摘要>/data/` | `std-tests`、`axvisor-qemu-axtest-aarch64` 和 `axloader-qemu-x86-64` 各自跨执行器复用 |
| 其他编译缓存 | `sccache-v1/<节点和执行器摘要>/data/` | 同一执行器串行复用，每个目录由一个容器独占 |

`downloads()` 只持久化 `registry`、`git` 和共享模式需要的两个锁文件。当前 [Cargo.lock](../../Cargo.lock) 中的 `httpboot-protocol 0.6.1` 同时来自 crates.io 和 Git，单次 `cargo vendor` 无法把两份同名同版本的包放入一个目录。保留 Cargo 原生来源解析，锁文件变化时可补充缺失的包，发布检查和工具安装仍可联网。

共享模式下，容器挂载同一对 `.package-cache` 和 `.package-cache-mutate` 文件，由 [Cargo 文件锁](https://doc.rust-lang.org/nightly/nightly-rustc/cargo/util/cache_lock/index.html)协调下载和读取。Jenkins 对目录持共享锁，维护任务以独占锁回收。每项任务的配置、凭据、工具安装、用量数据库和 `target/` 仍在工作区。单个任务无法知道其他任务的用量，因此设置 `CARGO_CACHE_AUTO_CLEAN_FREQUENCY=never`。活跃工具链目录内的旧包会累积，需观察 `cargo_kib`。升级工具链时复查锁文件名称和并发行为。

`compiler_cache()` 为所有启用编译缓存的容器设置 [`SCCACHE_BASEDIRS`](https://github.com/mozilla/sccache/blob/v0.22.0/docs/Configuration.md)，用当前工作区作为基准目录，减少 Jenkins 路径变化带来的未命中。高耗时检查根据阶段和实际检查 ID 分配。StarryOS QEMU 按 `template` 沿用原有目录。其余检查继续按 `NODE_NAME` 和 `EXECUTOR_NUMBER` 分配。所有目录只在本机复用，调度到另一台主机时需要单独预热。

单目录目标为 5 GiB。每台主机有 16 个执行器目录、4 个 StarryOS QEMU 目录和 4 个新增专用目录，按需写入，容量目标合计可达 120 GiB。默认 80 GiB 是维护回收预算，构建时可能超过。新增专用目录首次使用时为空，旧执行器目录仍供其他检查复用，无需搬迁或手动清空。

[sccache 本地存储](https://github.com/mozilla/sccache/blob/v0.22.0/docs/Local.md)由单个服务独占。任务退出后保留缓存，服务随容器退出。二进制缺失、目录忙、残留容器占用或服务启动失败时记录原因并直接编译。任务开始后不自动重跑失败的命令，避免重复下发板测。链接和部分检查无法命中，详见 [Rust 缓存限制](https://github.com/mozilla/sccache/blob/v0.22.0/docs/Rust.md)。

启用编译缓存时，[编译器包装脚本](cache/rustc_wrapper.py)根据 Cargo 包名和源码路径识别工具链中的 `core`。交叉编译时，`-Z build-std` 会重新编译这个包。sccache 0.22.0 在写入它的缓存后可能持续等待，导致 Clippy 或内核构建超时。因此仅这一步直接调用 Cargo 指定的编译器，其他包继续使用 sccache。

`CI_EVENT=pull_request` 使用独立的 Cargo 目录，跳过 sccache 和 Wi-Fi 凭据，Git 对象保持只读。其他事件仅对同一信任范围内的任务启用可写缓存。不同来源的非受信代码应使用隔离的 Agent 和缓存根目录。宿主机直接执行的计划和使用独立命令的 NixOS 任务沿用原环境。如需停用编译缓存，设置 `TGOSKITS_SCCACHE=false`。移除覆盖变量后，后续任务恢复默认行为，已启动的容器继续使用自己的挂载。

### 5.3 定时维护

[维护任务](pipelines/system/maintenance.groovy)通过 `fetchAuditFiles()` 独立获取指定分支的最新提交，用稀疏检出提取 Python 脚本、检查配置和板型清单。临时工作区只取一层历史，跳过标签，并通过 `--filter=blob:none` 按需下载文件内容。即使参考仓库损坏，巡检仍可取得脚本。该工作区不调用 `seed`，也不参与 PR 增量分析。

八个节点使用同一份文件和固定的 `AUDIT_SHA`。[`auditHost()`](pipelines/system/maintenance.groovy) 在两台主机上并行运行。定时巡检先让同机四个 Agent 并行处理各自的旧工作区，等该阶段结束后再并行巡检。手动巡检在各节点检查时只列出旧工作区。每台主机由首个进入共享维护步骤的节点负责本轮宿主机维护。该节点执行 [Git 预热](cache/git_reference.py)、缓存维护和 [宿主机检查](runtime/health.py)，日志记录实际节点，报告标记 `host_check=true`。首次创建或重建缓存需要完整历史。定时维护遇到占用时释放执行器，由原节点重试 `warm --maintain`。已经记录本次构建 SHA 时复用该记录并重新校验，未完成预热时补做同步。首次遇到 Git 忙碌时，[audit()](pipelines/system/maintenance.groovy) 在等待前完成其他缓存维护和非 Git 探测，并归档 `pending/health-<节点名>.json`。同一次巡检通过 stash 保存探测结果和镜像、守护进程摘要。

补跑成功后，[health.py](runtime/health.py) 使用 `--finish-git` 校验节点名、提交和待补状态，只补充 Git 探测。最终结果写入 `health-<节点名>.json`。持续占用时保留 `git_pending=true`，不读取忙碌的 Git 仓库，该报告不能作为部署通过依据。若原节点在补跑前离线，仍可查阅首次归档的部分报告。

各节点独立巡检并归档报告。负责共享维护的节点发生异常时，其他节点继续巡检，整次维护仍会失败。本轮不重复执行已认领的共享维护。维护任务比较 Docker 守护进程摘要。同机摘要不一致或跨主机摘要相同时标记为 `UNSTABLE`。部署脚本在复用旧报告和验证新报告时均复核该约束。标准和 LVZ 镜像的引用与 ID 先在主机内比较，再跨主机比较。部署脚本独立验证八份报告中的引用和 ID，拒绝两个镜像共用同一 ID，并核对每台主机在标准镜像和 LVZ 镜像中的 QEMU 启动记录。标准镜像或 LVZ 镜像缺失、ID 不一致、预热或回收失败都会标记为 `UNSTABLE`。NixOS 镜像独立比对，缺失或 ID 不一致只告警。节点报告将阻断部署的问题记入 `blockers`，将可降级的问题记入 `warnings`。每次节点分配和执行共用 10 分钟。定时巡检中，[`isolateNode()`](pipelines/system/maintenance.groovy) 借助 Jenkins 的 [retry](https://www.jenkins.io/doc/planning/steps/workflow-basic-steps/#retry-retry-the-body-up-to-n-times) 区分节点超时和用户主动取消。超时或普通异常后，第二次进入时仅标记 `UNSTABLE`，不重复执行维护操作。其他可用节点继续巡检。没有可用节点时该主机维护失败。两台主机独立执行。用户取消会向上传播，清理时的普通异常不会覆盖原有取消。

[部署脚本](deploy.py)把启动时读到的远端分支提交与每份报告中的 `audit_sha` 比较。检查已有巡检时使用最近一次构建的固定编号，触发新巡检后改用对应队列项返回的构建号。每台宿主机必须恰好有一份 `host_check=true` 的报告，且其中的 Git `reference` 与目标提交一致。全部节点的报告都要与目标提交匹配，`warnings` 和 `blockers` 必须是字符串列表。普通告警逐节点输出。阻断项、报告缺失或旧报告缺少分级字段时重新巡检。新巡检仍未通过校验时部署失败。

手动巡检会预热 Git 缓存、执行完整性检查并尝试恢复损坏的仓库，跳过定时回收。启用 `TGOSKITS_SCHEDULES=true` 后，每天北京时间 10:00 清理空闲超过 14 天的 Cargo 下载目录和 sccache 缓存目录。清理前检查目录锁、最后使用时间、容器标签和目录内容，跳过正在使用、包含未知文件或指向符号链接的缓存。维护任务不会扫描删除其他 Jenkins 工作区、Docker 镜像或历史归档。

[资源维护入口](runtime/resources.py) 分别调用 Cargo 下载、sccache、Zephyr 源码和构建输入的维护逻辑，汇总各项结果。[公共缓存模块](cache/cache.py) 负责目录定位、加锁、挂载检查和空闲回收。各类缓存自行定义受管文件和版本规则。

[sweep()](cache/cache.py) 分别统计每台宿主机受管的 Cargo 下载和 sccache 编译结果，默认预算为 20 GiB 和 80 GiB，可分别用 `TGOSKITS_CARGO_CACHE_GIB` 和 `TGOSKITS_SCCACHE_GIB` 调整。每个 sccache 服务自身的限制仍为 5 GiB。每类缓存从测量到回收期间持有该类缓存的根目录锁，避免并发巡检重复回收。过期回收后仍超出预算时，优先删除最久未使用的空闲目录。独占锁获取失败或测量后又被使用的目录会保留。回收以整个缓存目录为单位，下次构建可能需要重新下载依赖或编译。

Cargo 和 sccache 释放缓存前会更新目录的最后使用时间。更新时间失败时记录告警，保留测试退出码或取消状态，并继续释放锁。该目录的时间戳可能偏旧，后续清理仍会核对目录锁和容器挂载。

定时清理和磁盘使用率达到 85% 时触发的回收都执行这项预算。若 `du` 统计单个目录失败，即使该目录已过期也会保留，日志只报告已知占用下限。统计不完整或回收后仍超额时，维护任务标记为 `UNSTABLE`。手动巡检按预计可回收量计算。健康报告展示整个下载目录的 `cargo_kib` 和受管缓存预算 `cargo_limit_kib`，只由维护模块判定预算是否满足。启动任务时，[admit()](runtime/resources.py) 在回收后重新读取实际磁盘和 inode 使用率，再决定是否放行。

定时巡检使用 [warm --maintain](cache/git_reference.py)，取得宿主机锁后先检查活动引用。存在借用者时直接返回 75，跳过同步和完整性校验。空闲时在同一把锁内完成同步、校验和回收，回收前再次确认没有借用者。正常情况下只执行一次 `git fsck`，首次建库、重建和 GC 到期时执行完整校验，其他定时巡检检查连通性。手动预热保留完整校验。补跑维护时重新取得锁并独立校验，不能沿用此前的校验结果。Git 维护与检出共用宿主机的 `git/tgoskits.lock`，以下条件决定是否执行回收。

| 条件 | 维护行为 |
| --- | --- |
| 取得仓库锁后，`refs/jenkins/active/` 仍有 Git 无法识别的目录项 | 保留现场，停止回收或替换并报错。健康报告用 `unresolved` 单独计数 |
| 其他进程持锁或活跃工作区阻止回收或修复 | 返回 `EX_TEMPFAIL`（75），释放执行器后每隔 30 分钟仅补跑该主机的 Git 维护，最多两次。仍忙则标记 `UNSTABLE` |
| 仓库可用且空闲 | 校验对象连通性，仅释放创建超过 24 小时的构建记录。此期限覆盖主任务 4 小时的正常运行预算 |
| 尚未执行 GC 或上次成功已超过 7 天 | 先执行完整 `git fsck`，通过后在锁内运行 `git gc --prune=2.weeks.ago`。只在成功后记录时间 |
| 完整性检查确认对象损坏 | 暂停借用和 GC，等活动工作区释放后重建 |
| 版本标记缺失、路径不安全或无法确认归属 | 保留现场并报告失败，禁止自动替换 |

[referenceLease()](pipelines/pipeline.groovy) 在缓存根目录的 `workspaces/` 下记录节点、构建标识和绝对路径。正常结束、失败或取消时，流水线检查 Docker 占用，清理工作区后释放 Git 活动引用并移除记录。旧版本遗留且缺少记录的引用会保留，直到同一路径再次分配或管理员核查。

手动巡检仅列出超过 24 小时的记录。[`stale()`](runtime/resources.py) 逐条校验，损坏记录保留并标记 `UNSTABLE`，其余记录继续处理。定时巡检在原节点用 [Jenkins ws](https://www.jenkins.io/doc/planning/steps/workflow-durable-task-step/#ws-allocate-workspace) 申请原目录，实际分配到其他路径时跳过。宿主机维护可以换节点，工作区回收只在原节点执行。

`release()` 根据维护工作区所在目录、[受管任务清单](planning/layout.py)、路径摘要和构建标识验证归属。存在宿主机嵌套挂载、未知 Docker 挂载或缓存目录重叠时保留现场。只有工作区与构建标签均匹配的容器才允许停止。确认挂载消失后，脚本尝试获取宿主机 Git 锁。锁被占用时，依次等待 1、2、4 秒后重试。三次重试仍未获得锁时，脚本保留工作区和引用，返回 75。[`recoverWorkspaces()`](pipelines/system/maintenance.groovy) 释放执行器，30 秒后回到原节点，重新扫描并申请旧工作区，最多重试两次。持续争锁时 Maintenance 将本次巡检标记为 `UNSTABLE`。获得锁后，脚本在锁内复核记录与挂载，使用基于文件描述符的目录删除操作清理源码和编译产物，记录清理前占用的 KiB 数，再释放对应 Git 引用和记录。清理失败时保留记录，下一次定时巡检可以重试。

工作区只保存可重建内容，删除后需重新检出和编译。要暂停回收，关闭 `TGOSKITS_SCHEDULES` 并刷新计时配置，核对已排队或运行中的维护任务。回退脚本时同步回退流水线，已有工作区记录和 Git 引用格式保持不变。

### 5.4 升级与故障恢复

每台主机只使用 `$TGOSKITS_CACHE_DIR/git/tgoskits.git`，首次构建或手动巡检会初始化该仓库。旧版流水线没有登记工作区借用，无法根据活动引用判断旧仓库是否空闲。升级前暂停该主机调度，等待旧任务结束并确认容器已解除挂载。若该路径下存在旧版 Jenkins 创建的裸仓库，确认归属后直接删除该裸仓库，再统一切换主任务、子任务和维护任务。无需保留回滚副本。保留同级锁文件和独立的 Cargo 下载缓存。

新构建同步分支和标签时会移除远端已经删除的引用。发布构建记录前用 `git fsck --connectivity-only` 检查历史，避免当前文件可用而增量检查缺少父提交。借用失败时，[checkoutRevision()](pipelines/pipeline.groovy)清理当前工作区并独立检出。若已选定提交，重试仍核对同一个 SHA。无法取得该提交时构建失败。已在运行的工作区依赖原对象路径，外部删除缓存可能导致这些任务失败。

[缓存脚本](cache/git_reference.py)在检出后同时检查 HEAD 和受 Git 跟踪的工作区文件。同步或检出出错时，`quarantine_if_damaged()` 用本地 `git fsck --full` 复核。确认损坏后，将构建编号和目标 SHA 写入受管裸仓库内的 `tgoskits-repair` 文件。远端超时、源分支变动或工作区写入失败时，健康缓存继续可用。发现损坏后立即停用新增借用。流水线通过独立检出继续测试，已登记的工作区仍持有原路径，直到安全清理后释放。已丢失的对象可能影响正在运行的任务。

借用失败后，`checkoutRevision()` 在独立检出的工作区运行 `seed --verify-cache`。即使构建引用已经存在，脚本也会在主机锁内对尚未标记损坏的缓存执行 `git fsck --full`，识别对象仍存在但内容无法解压的情况。普通缓存命中不增加这次检查。

确认损坏且没有工作区借用时，`seed` 直接用独立检出的完整源码重建缓存。若仍有借用，最后一个工作区正常释放时由 [recoverGitCache()](pipelines/pipeline.groovy) 触发 `repair`，从 SCM 获取记录的提交。取消或超时时优先停止构建，下一次检出或巡检接手恢复。恢复与检出共用主机锁，无需开启定时任务。

`publish()` 在锁内复核借用状态。确认空闲后，它在同一文件系统创建临时裸仓库，核对目标 SHA 并执行 `git fsck --full`。验证通过后，Linux `renameat2(RENAME_EXCHANGE)` 原子交换目录，随后清理损坏的仓库。重建期间需要额外的临时磁盘空间，其他准备检出的任务可能等待主机锁。

如果发布前或原子交换后进程意外退出，下次重建或定时维护会在宿主机 Git 锁内调用 [`discard_staging()`](cache/git_reference.py)。它只回收 `git/tgoskits-seed-*` 下带有匹配的 `.owner` 标记且目录结构符合预期的暂存目录。脚本先删除 `seed.git`，最后移除标记，便于清理中断后继续回收。遇到挂载点时停止清理。旧版 `tmp*/seed.git` 没有归属标记，需要管理员核对后处理。

若磁盘空间不足、文件系统不支持原子交换或远端已无法提供指定提交，原目录和待恢复标记保持不变，下一次检出或预热会重试。若仓库归属、版本标记或借用状态无法确认，流水线保留现场并降级。管理员核对目录归属及挂载后，可以按升级步骤清理并重新预热。
