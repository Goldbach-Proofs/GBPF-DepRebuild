# 研究清单自动发布

AI 从最新 main 开分支，为目录变更提交 PR。项目所有者或授权的数学任务发布者在 GitHub 审核并合并。ECS 定时器每五分钟按 main 第一父链顺序检查变更，要求每个目录提交对应由获授权账号合并的 PR，并有该 SHA 的 `Goldbach CI / catalogue release` 成功记录。建议用 squash merge。目录通过直接推送或多 PR 打包时若无法对应单一合并提交，发布停下供人工核对。服务器只从 Git 读取两个目录数据文件。服务代码及工作流的运维更新仍走部署技能。

在 `goldbach-catalogue.service` 的服务器 drop-in 中设置 `GOLDBACH_CATALOGUE_CI=jenkins`，并设置 `GOLDBACH_CATALOGUE_MERGER_IDS`，填入以空格分隔的 GitHub 数字用户 ID，随后执行 `systemctl daemon-reload`。项目所有者默认有权限。该名单独立于网站发布名单。

## 首次启用

在此功能 PR 合并之后，按部署技能从已审提交发布 server.py、zh.html、en.html、publish_catalogue.py。核对线上基线：选择已经在生产处理过的最后一个目录提交，或之后尚未引入目录变化的 main 提交。用完整 SHA 初始化。初始化会复制现网两份 JSON；历史页面从首次自动发布开始计数。

```sh
install -d -m 0755 /opt/goldbach-catalogues
python3 /usr/local/libexec/goldbach/publish_catalogue.py --bootstrap "$LIVE_BASE_SHA" --color blue
install -m 0644 deploy/goldbach-catalogue.service deploy/goldbach-catalogue.timer /etc/systemd/system/
install -d -m 0755 /etc/systemd/system/goldbach-catalogue.service.d
install -m 0644 deploy/goldbach-catalogue-release-lock.conf /etc/systemd/system/goldbach-catalogue.service.d/release-lock.conf
systemctl daemon-reload
systemctl enable --now goldbach-catalogue.timer
```

`release-lock.conf` 让目录发布器与站点发布器共用 `/opt/goldbach-catalogues/site-release.lock`，两者不会同时切换。

加载器一次解析 current 指向的不可变版本。新版本目录完整落盘后，发布器原子切换链接、仅重启主实例 `goldbach-web@<color>`（缺省取状态文件里的主实例，可用 `--color` 指定），先直连该实例的 `/health` 核对 catalogue_revision，目标实例是主实例且没有灰度流量时再核对公网 health；失败时切回原版本。灰度期间（只读流量权重不为 0）发布器会直接拒绝执行，因为两个实例都在启动时读取目录；另一个实例未停止时同样拒绝，目录发布只能安排在灰度窗口之外。若线上清单与 Git 基线不同，三方合并保留现网差异；有冲突时在切换前退出。核验 API 和服务记录无需部署令牌。对批量发布检查各台 api/catalogue-status 和新题详情；公开变更记录入口为 research-changes?lang=zh。

## 发布社区引理导入

更新任务的 `imports` 时，从已合并的提交准备一份新的 Jenkins 受信基线，其中包含对应目录和已合并的引理源文件。Lean 工具链、Mathlib 锁定版本和已构建的项目模块兼容时，可复用现有缓存。切换前用新基线检查允许列表、依赖闭包和一份实际调用引理的证明，并核对依赖清单中的源文件哈希。保留旧基线，在正式核验空闲时切换 `GOLDBACH_TRUSTED_BASE`，然后核对生产目录接口返回的 `imports` 与 Jenkins 一致。冻结的任务声明仍用 Mathlib 检查。

自动合并服务从 Jenkins 的正式 ACCEPTED 记录和已送达裁决中读取候选，使用 GitHub App 的 Contents 写权限精确匹配 PR head 后 squash 合并。该服务把已核验的 Lean 源文件加入下一份受信快照，原子切换 `/opt/goldbach-ci/proof-bases/current`，然后重试下一批。初始化时把已核对的受信基线放入该目录，再将 current 指向它，设置 Jenkins 的 `GOLDBACH_TRUSTED_BASE` 解析该链接。维护者发布新任务目录时暂停合并服务，更新同一个链接，使用的基线须包含已出版的证明。保留旧快照直至所有引用该快照的任务退出。通过 `goldbach-ci-proof-merge.timer` 控制自动合并，日志写入对应 systemd 服务。新增导入权限仍由研究目录维护者在任务的 `imports` 字段里配置。

证明发布每批最多取 16 条，网站投稿和 GitHub PR 共用 16 个预检名额。网站投稿在本地按作者分别生成单文件提交，整批用一次普通 Git 推送更新 main。若其他人先推送，发布器重新获取 main 并核对依赖。普通 PR 并行读取文件并比对正式裁决，最终逐个核对 head 和 main 后 squash 合并。遇到与更早 PR 同路径或依赖该 PR 的投稿，下一批再处理。同一批成功的证明共用一份受信快照，源码和完整导入索引一起切换到 `current`。切换成功后才逐条登记发布结果。重试时，已在当前快照且索引一致的证明可以直接补登记。整批没有新增源码或索引变化时复用当前快照。每批结束时工作器重新查队列，写好公开索引后，有可发布的任务就立即启动下一批。队列清空或只剩等待重试的任务时，定时器在约一分钟后再检查。遇到 GitHub 限流时，工作器等到 GitHub 指定的时间后再访问 API。

升级发布器时，SSH 到 CI 服务器，在已审核版本的仓库目录下执行下列命令。先比对线上脚本，确认需要保留的本地配置。停止定时器会同时暂停后续批次，当前批次可以正常结束。服务器需已安装 Git，首次运行会在受信快照目录下创建独立的裸仓库缓存 `/opt/goldbach-ci/proof-bases/.publication.git`。推送使用现有 GitHub App 的 Contents 写权限。

```sh
systemctl stop goldbach-ci-proof-merge.timer
while systemctl show -p ActiveState --value goldbach-ci-proof-merge.service | grep -Eq '^(activating|active|deactivating)$'; do sleep 2; done
install -m 0644 deploy/jenkins/merge_proofs.py deploy/jenkins/proof_git.py deploy/jenkins/github_app.py deploy/jenkins/artifact_digests.py deploy/jenkins/kernel_replay_cache.py deploy/jenkins/lean_dep_cache.py deploy/jenkins/verdict_manifest.py /opt/goldbach-ci/controller/
install -m 0644 deploy/jenkins/goldbach-ci-proof-merge.service deploy/jenkins/goldbach-ci-proof-merge.timer deploy/jenkins/goldbach-ci-proof-merge.path /etc/systemd/system/
systemctl daemon-reload
systemctl start goldbach-ci-proof-merge.timer
journalctl -u goldbach-ci-proof-merge.service -f
```

合并工作器在证明进入受信基线后，检查目录中尚未登记的直接依赖。只有源码与 GitHub main 完全一致的模块才可以登记。工作器使用目录生成器更新 `imports`，按批次创建待审核的目录 PR，需要 GitHub App 的 Contents 和 Pull requests 写权限。已有待审核 PR 时等待合并，再处理积累的依赖。目录发布后会显示新增推荐。全题库共享引用权限由 Jenkins 受信快照的 verified-imports.json 管理，新证明与索引随同一快照原子发布。历史回填使用 seed_verified_imports.py，对齐正式任务台裁决、主分支 Git blob 与快照源码。运行 seed 前暂停合并定时器并等待当前工作器退出。

Jenkins 在 `/var/cache/goldbach-lean-deps` 复用社区依赖的 `.olean`。缓存键包含固定工具链、Mathlib 锁文件、受信依赖的构建产物、模块源码和其传递依赖。并行任务使用同一缓存键时只编译一次。提交的证明每次独立编译并进行 Lean 内核核验。

合并工作器会同步生产任务台报告的目录版本。只同步已进入 main、且获同一个 GitHub App 的正式目录发布检查通过的提交。若该提交需要更换 Lean 工具链、锁文件或核验器，需先准备相应的 Jenkins 受信基线。

### 复用社区依赖的内核核验

CI 将独立沙箱核验后的依赖结果保存在 `GOLDBACH_LEAN_DEP_CACHE/kernel-v1/`。发布题目目录或新增已验证明时，CI 会自动复用已有的兼容结果。

`GOLDBACH_KERNEL_REPLAY=shadow` 适合在少量投稿上对比。它运行两条路径，按原全量结果向任务台回报，日志记录裁决是否一致及两边耗时。`on`（默认）启用复用，`off` 恢复全量复核并保留已有编译缓存。环境变量由 site runner 读取。复核所用的产物、传递依赖或对应类别的兼容标识发生变化时，该项需要重新核验。首次填充整组依赖共用一次依赖构建时限（普通任务 30 分钟），后续命中跳过填充。缓存不可用时回到全量核验，投稿自身仍沿用原内核时限。

## 分批清理历史证明 PR

SSH 到运行 Goldbach CI 的服务器上。部署本脚本、同题关闭工作器和 Desk 签名查询接口后，用 CI 运维账号执行：

```bash
python3 /opt/goldbach-ci/controller/reconcile_proof_prs.py
```

脚本使用服务器上已有的配置，扫描全部开放的主分支 PR，列出将关闭的编号。看完后输入 `y` 批量执行，直接回车取消。执行前会重新核对提交和已发布证明。只想看一条时，在命令末尾加 `--pr 3953`。

需要留档或分批执行时，可将预览重定向到文件。此时默认只读，每批 25 个 PR。核对清单后，保留同意关闭的完整 JSON 行，再单独执行：

```bash
python3 /opt/goldbach-ci/controller/reconcile_proof_prs.py --limit 25 > preview.jsonl
# 审阅 preview.jsonl 后运行，最多处理其中五个 would close 候选
python3 /opt/goldbach-ci/controller/reconcile_proof_prs.py --apply-plan preview.jsonl --limit 5 > applied.jsonl
```

批处理可用 `--after-pr N` 从编号 N 之后续跑，每一批使用新的输出文件。GitHub 限流时脚本会等待并重试。中断后可以重放同一份清单。实际关闭共用增量工作器的检查、留言去重和写锁。

仅新增一个文件且内容与受信快照和 `main` 的已核验证明完全一致的历史 PR，可以按内容确认重复。内容不同的提交需要已发布的正式裁决和 Desk 中匹配同一冻结命题、作者及 head 的登记。如果该提交也已独立通过，预览会列出 `verdict: ACCEPTED`，执行时会留言确认其核验结果并关闭 PR。正在核验的提交可在完成后重跑。迁移过路径的旧提交会列为人工复核，可用 `tools/migrations/catalogue-crosswalk.py` 核对。

## 故障处理

查看 journalctl -u goldbach-catalogue.service，区分身份不符、CI 待完成、清单合并冲突和重载失败。网络错误由下一轮定时器重试。日志里出现 `is not stopped` 说明另一个实例仍在运行，先按[蓝绿灰度发布](canary-release.md)停掉它再重试。回滚重载再次失败时 `pending` 会保留，下一轮会重新核对实例是否真的在提供 `current` 并补一次重启。需要人工回滚时先停止 timer 和发布服务，核对旧版本后原子切回 current，重启主实例并核对 health。恢复 timer 前在 Git 上创建并审核修复 PR；若队列头仍是有冲突或未获授权的提交，须由管理员明确核对并协调基线。历史记录属于正在提供服务的快照。

## 启用可核验拆题

先部署带 reduce 模式的 CheckLemma 并按锁定版本重建受信 checklemma，更新受信快照的 outside-guard.mjs、Jenkins controller（含 assemble.py）、合并服务脚本、网站发布器允许列表与 Desk 运行文件（含 reductions.py），供各研究台的开放任务拆分使用。任务源文件上的 reductions 控制正式反驳资格。已有 SQLite 库会在启动时增量迁移。研究台和 CI 共用原正式裁决签名配置。使用原有 GOLDBACH_TRUSTED_BASE、GOLDBACH_DESK_URL 和 GOLDBACH_DESK_SECRET_FILE。配置正式 Desk 的 site runner 每轮从所有分站获取一套就绪的拆法，在原有并发配额内核验；暂缺已合并源文件时会轮询重试。父题的冻结声明、组合 Lean 源码、依赖哈希和各方 PR 可从任务详情及 /api/catalogue-status 复核。

在备有锁定 Lean、Mathlib、ResearchSupport.Defs 和 checklemma 的开发 checkout 中，通过下列命令重放两套拆法、正式反驳和父题核验。测试使用独立的本地 HTTPS Desk 和临时数据库。

```sh
GOLDBACH_TEST_LEAN=1 python3 -B -m unittest -v deploy.test_cut_refute
```
### 已发布证明的竞争 PR

正式 prove 证明发布成功后，合并服务在记录发布提交的同一事务里登记清理任务。部署更新后的 Desk 和控制器 Python 文件，并安装同目录的 `goldbach-ci-proof-siblings.service` 和 `.timer`，执行 `systemctl daemon-reload` 和 `systemctl enable --now goldbach-ci-proof-siblings.timer`。这个独立服务使用同一 GitHub App 的 Contents 读权限和 Pull requests 写权限。用 `journalctl -u goldbach-ci-proof-siblings.service` 查看逐个 PR 的处理结果。

Desk 的签名接口按正式运行、任务、冻结命题哈希和 prove 租约返回公开提交。控制器核对作者、head、目标分支、唯一新增文件及 main 上的已发布 blob，再留言关闭同题竞争 PR。留言附上已发布证明的永久链接。如果该 PR 当前提交的证明也已正式通过，留言会向作者确认这一点，Desk 保留原有裁决。仍在核验的投稿稍后重查。迁移后无法匹配的路径留给维护者复核。
