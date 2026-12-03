# 蓝绿与按百分比分流的灰度发布

线上网站由两个实例提供：`blue`（`127.0.0.1:8443`，`/opt/goldbach-web-blue`）和 `green`（`127.0.0.1:8444`，`/opt/goldbach-web-green`）。平时只运行主实例并承接全部流量；发版时把新版本发布到另一个实例、启动它、按百分比把只读流量切过去，确认后再把旧实例停掉。

## 设计

| 项目 | 约定 |
| --- | --- |
| 应用目录 | `/opt/goldbach-web-blue`、`/opt/goldbach-web-green` |
| 端口 | blue `8443`、green `8444`，由 `GOLDBACH_PORT` 指定，`GOLDBACH_BIND` 默认 `127.0.0.1` |
| systemd | 模板 `deploy/goldbach-web@.service`，实例 `goldbach-web@blue`、`goldbach-web@green` |
| 状态 | 两个实例共用 `StateDirectory=goldbach-web` 与同一批 `LoadCredential` |
| 路由 | `deploy/nginx/goldbach-canary.conf`（固定规则）+ `goldbach-canary-routes.conf`（由 `canary.sh` 生成） |
| 状态文件 | `/etc/goldbach-canary/state`，记录 `PRIMARY`、`CANARY`、`WEIGHT` |
| 运维脚本 | `deploy/canary/canary.sh`，安装到 `/usr/local/libexec/goldbach/canary.sh` |
| 开机启动 | 只有主实例被 `systemctl enable`，由 `canary.sh` 随状态文件同步 |

分流只作用于只读流量，并且按 `$remote_addr` 稳定分流：同一来源地址始终命中同一实例，页面和它引用的静态资源通常来自同一实例。静态资源不再由 nginx 直接读某个目录，而是回源到对应实例，由实例自己的 ETag 与缓存头决定缓存。

固定走主实例、不参与分流的请求：

- 全部 `POST`、`PUT`、`PATCH`、`DELETE`（`/api/presence` 除外）；
- `GET` 与 `HEAD` 的 `/api/desk/*`（含 `/problems/<slug>/api/desk/*`）；
- `GET` 与 `HEAD` 的 `/auth/zhihu` 及其子路径。

在线访客是实例内存态：登记（`POST /api/presence`）与读取（`GET /api/presence`）都参与分流，因此同一访客的登记和读数落在同一实例，页面显示自洽；灰度实例只统计命中它的访客。

`proxy_cache` 的键包含上游标识，切换百分比后不会命中另一个实例留下的缓存。

## 两个实例共用状态的前提

- 必须使用同一个静态用户 `goldbach-web`。`DynamicUser=yes` 会按 unit 名分配用户，两个实例会各自得到不同用户并争抢状态目录的归属，因此模板 unit 不保留 `DynamicUser`。
- `server.py` 启动时把 `github-device.sqlite3` 与 `contributor-links.sqlite3` 切到 WAL（失败只告警，不阻止启动），避免一个实例的读阻塞另一个实例的写；`ip-count.key` 的创建改为幂等，两个实例同时冷启动不会互相崩。
- `server.py` 收到 `SIGTERM`/`SIGINT` 后停止接收新连接，并等待在途请求结束再退出；第二次信号立即退出。模板 unit 设置 `TimeoutStartSec=180`、`TimeoutStopSec=300` 与 `RestartSec=5s`；`canary.sh stop` 先阻塞在 `systemctl stop`（最长 300 秒）再最多等 180 秒。
- 两个实例必须串行启动：`canary.sh` 用 `/opt/goldbach-catalogues/canary.lock` 串行化改路由、改状态与启停实例；发布器另用 `/opt/goldbach-catalogues/site-release.lock` 串行化发布工作，并在重启实例时获取 canary 锁。`pause` 与等待发布服务结束在取 canary 锁之前完成，避免锁序反转。`canary.sh start` 最多尝试三次。
- 启动期的建表与迁移仍使用各模块自己的 SQLite 连接超时（`desk.py`、`zhihu_oauth.py`、`github_identity.py` 默认 5 秒）。灰度期只在主实例已稳定运行后启动备用实例；若启动时遇到 `database is locked`，先重试，仍失败再按建议调大这些连接的 busy timeout。
- 两个实例各有自己的 `MemoryMax=512M` 与 `CPUQuota=200%`，灰度期主机占用翻倍。
- `ip-count.key` 不再自动轮换：文件存在但不是 32 字节时实例会拒绝启动并提示删除该文件，避免两个实例拿到不同 key 而让独立 IP 统计分叉。

## 首次安装与迁移

由服务器维护者执行。先暂停两个发布定时器，并等待任何正在运行的发布服务自然完成，再停掉旧的单实例服务，然后迁移目录与检查点。

```sh
/usr/local/libexec/goldbach/canary.sh pause
install -d -m 0755 /usr/local/libexec/goldbach
install -m 0644 deploy/publish_site.py deploy/publish_catalogue.py /usr/local/libexec/goldbach/
install -m 0755 deploy/canary/canary.sh /usr/local/libexec/goldbach/canary.sh
getent group goldbach-web >/dev/null || groupadd --system goldbach-web
id -u goldbach-web >/dev/null 2>&1 || useradd --system --gid goldbach-web --no-create-home --shell /usr/sbin/nologin goldbach-web
systemctl disable --now goldbach-web.service
systemctl mask goldbach-web.service
mv /opt/goldbach-web /opt/goldbach-web-blue
cp -a /opt/goldbach-web-blue /opt/goldbach-web-green
chown -R goldbach-web:goldbach-web /var/lib/goldbach-web /opt/goldbach-web-blue /opt/goldbach-web-green
mv /opt/goldbach-site-releases/checkpoint /opt/goldbach-site-releases/checkpoint-blue
cp /opt/goldbach-site-releases/checkpoint-blue /opt/goldbach-site-releases/checkpoint-green
[ -f /opt/goldbach-site-releases/pending.json ] && mv /opt/goldbach-site-releases/pending.json /opt/goldbach-site-releases/pending-blue.json
install -m 0644 deploy/goldbach-web@.service /etc/systemd/system/
install -d -m 0755 /etc/systemd/system/goldbach-web@.service.d \
    /etc/systemd/system/goldbach-web@blue.service.d /etc/systemd/system/goldbach-web@green.service.d \
    /etc/systemd/system/goldbach-catalogue.service.d
install -m 0644 deploy/zhihu-oauth.conf deploy/sponsor-admin.conf /etc/systemd/system/goldbach-web@.service.d/
install -m 0644 deploy/goldbach-web-blue.conf /etc/systemd/system/goldbach-web@blue.service.d/port.conf
install -m 0644 deploy/goldbach-web-green.conf /etc/systemd/system/goldbach-web@green.service.d/port.conf
install -m 0644 deploy/goldbach-site-release.service deploy/goldbach-catalogue.service /etc/systemd/system/
install -m 0644 deploy/goldbach-catalogue-release-lock.conf /etc/systemd/system/goldbach-catalogue.service.d/release-lock.conf
systemctl daemon-reload
systemctl enable --now goldbach-web@blue
```

`chown -R` 同时覆盖状态目录里的 SQLite `-wal`/`-shm` 文件与 `ip-count.key`；两个实例同属 `goldbach-web`，因此都能读写。`cp -a` 会一并复制 `__pycache__`，`ProtectSystem=strict` 下服务不会写回，无需清理。`canary.sh` 依赖 `curl`、`python3`、`flock`。

把服务器上已有的 `goldbach-web.service.d/*.conf`（`GOLDBACH_GITHUB_CLIENT_ID`、`GOLDBACH_CUTS_ENABLED`、`GOLDBACH_INITIAL_ADMIN_UID` 等）复制到 `/etc/systemd/system/goldbach-web@.service.d/` 后再 `daemon-reload`。两个实例必须拿到同一批环境变量和凭据，否则签名裁决与任务台授权会返回 401。仓库里的 `deploy/goldbach-web.service` 只用于迁移前的旧机，迁移后保持 mask。

nginx 分两步安装，先让生成文件通过语法检查，再让虚拟主机引用它。两个文件必须同时存在，缺一个 `nginx -t` 会报未知变量。

```sh
install -m 0644 deploy/nginx/goldbach-canary.conf /etc/nginx/conf.d/goldbach-canary.conf
/usr/local/libexec/goldbach/canary.sh render blue green 0 > /etc/nginx/conf.d/goldbach-canary-routes.conf
nginx -t && systemctl reload nginx
install -m 0644 deploy/nginx/goldbach.tech.conf /etc/nginx/sites-enabled/goldbach.tech
install -m 0644 deploy/nginx/goldbach-location.conf /etc/nginx/snippets/goldbach-location.conf
nginx -t && systemctl reload nginx
/usr/local/libexec/goldbach/canary.sh init blue
systemctl enable goldbach-site-release.timer goldbach-catalogue.timer
/usr/local/libexec/goldbach/canary.sh resume
```

`canary.sh init blue` 会校验 blue 自身健康、写状态文件、把全部流量指向 blue，并让 blue 成为开机启动实例。`init` 之后 `canary.sh status` 应显示 blue 健康、green 未运行。

## 灰度发版

```sh
/usr/local/libexec/goldbach/canary.sh pause
/usr/local/libexec/goldbach/canary.sh start green
python3 /usr/local/libexec/goldbach/publish_site.py --color green
/usr/local/libexec/goldbach/canary.sh status
/usr/local/libexec/goldbach/canary.sh set 5
/usr/local/libexec/goldbach/canary.sh set 25
/usr/local/libexec/goldbach/canary.sh promote
```

- `pause` 必须先执行：它停掉两个发布定时器并等待正在运行的发布服务结束（最多等 1 小时）。灰度期间站点发布器会改写主实例目录并重启主实例，目录发布器会重启实例并让两个实例读到不同目录。`set`（权重大于 0）、`swap`、`promote`、`rollback` 也会先做同样的暂停再取锁。
- `start green` 先核对 `goldbach-web@green` 的 `GOLDBACH_PORT=8444` 是否生效，再启动并等它自己的 `/health`（最多等 120 秒）；不健康就停掉，不会留下半启动的实例。若该实例正在承接流量，失败时不会停它。
- `python3 /usr/local/libexec/goldbach/publish_site.py --color green`（发布器以 0644 安装，没有 shebang，必须用 `python3` 调用）只写 green 的应用目录，只重启 `goldbach-web@green`，并连到 `127.0.0.1:8444`、用 `www.movan.tech` 校验证书后核对 `site_revision`；它不会碰 blue。两个发布器在只读流量权重不为 0 时会直接拒绝执行，并且要求状态文件可读（`--bootstrap` 除外）。
- `set <percent>` 把该比例的只读流量交给 canary。权重大于 0 时会分别直连两个实例的 `/health`，任一不健康就拒绝执行；从有权重切回 0 时会提示定时器仍处于暂停。
- `promote` 把 canary 变成主实例、等待 `GOLDBACH_SETTLE_SECONDS`（默认 3 秒）后停掉旧实例、同步开机启动实例，并恢复两个发布定时器。
- 灰度中放弃时用 `rollback`：全部流量回主实例，再停掉 canary 并恢复定时器。

站点发布器按颜色维护检查点（`checkpoint-<color>`、`pending-<color>.json`），所以回滚到较旧的实例后，它会按该实例自己的检查点把它补到 `main`；需要长期停在旧版本时先 `canary.sh pause`。发布到某个颜色时不会清理另一个颜色遗留的 pending 文件。

目录发布器不同：`/opt/goldbach-catalogues/current` 与 `pending` 是两个实例共用的，而实例只在启动时读取目录。因此目录发布器要求另一个实例处于停止状态，并且拒绝在只读流量权重不为 0 时运行；目录发布只能安排在灰度窗口之外。

`promote` 之后若要退回旧实例：

```sh
/usr/local/libexec/goldbach/canary.sh pause
/usr/local/libexec/goldbach/canary.sh start blue
/usr/local/libexec/goldbach/canary.sh swap
/usr/local/libexec/goldbach/canary.sh stop green
/usr/local/libexec/goldbach/canary.sh resume
```

`swap` 要求两个实例都健康，交换主备并让全部流量（含写请求）指向新的主实例。

## 回滚与故障处理

- 路由改动失败：`canary.sh` 先备份 `goldbach-canary-routes.conf`，改写后执行 `nginx -t`，通过才 reload；`nginx -t` 或 reload 失败时优先装回备份，没有备份时按当前状态文件重新生成，都不行则保留原文件、删掉可能已被污染的备份并提示人工修复，然后以非零状态退出。
- 实例起不来：`canary.sh start` 最多三次、每次等 120 秒健康，仍不健康就把该实例停掉并退出；正在承接流量的实例不会被停。
- `canary.sh stop` 拒绝停掉仍在承接流量的实例：主实例永远拒绝（写请求固定走它），canary 在权重不为 0 时拒绝。确需强停时用 `--force`。
- `set`、`swap`、`promote`、`rollback` 在取锁前已暂停两个发布定时器；这些命令中途失败时定时器保持暂停，确认现场后手工执行 `canary.sh resume`。`set 0` 不会自动恢复定时器。
- 实例报 `ip-count.key is not a 32-byte key`：删除 `/var/lib/goldbach-web/ip-count.key` 后重启两个实例。脚本不会自动轮换这把 key，以免两个实例的独立 IP 统计分叉。
- 主机在灰度期间重启：只有主实例会被 systemd 拉起，canary 的流量会 502，登录后执行 `canary.sh start <canary>` 或 `canary.sh rollback`。
- nginx 或 unit 改动出问题：把 `goldbach.tech.conf`、`goldbach-location.conf` 换回上一版，并同时移除 `goldbach-canary.conf` 与 `goldbach-canary-routes.conf`，`nginx -t` 通过后再 reload；旧单实例 unit 需要先 `systemctl unmask goldbach-web.service`。
- 站点发布器的 `--bootstrap` 要求该颜色的检查点不存在。迁移时已由 `mv`/`cp` 建好 `checkpoint-blue` 与 `checkpoint-green`，因此迁移后不要再跑 bootstrap；需要重设某个颜色的基线时先删除对应的 `checkpoint-<color>`。
- 发布器被 systemd 中止或重启子进程超时时，`pending-<color>.json`（站点）或 `pending`（目录）会保留，由下一轮自愈；Python 的 `subprocess` 超时会终止 `flock`，在途的 `systemctl restart` 会由 systemd 收尾。
- 上线后第一次灰度请实测：`https://www.movan.tech/goldbach/`、`/goldbach/site.css`、`/goldbach/api/overview` 是否返回 200（验证 `rewrite` + 变量 `proxy_pass` 的前缀剥离）；movan 入口的 `POST /goldbach/api/presence` 与 `GET /goldbach/api/presence` 是否落在同一实例；静态资源是否只有一份 `X-Content-Type-Options: nosniff`；movan 虚拟主机是否依赖 server 级 `add_header`（嵌套 location 不会继承）。

## 环境变量

| 变量 | 默认值 | 作用 |
| --- | --- | --- |
| `GOLDBACH_CANARY_STATE` | `/etc/goldbach-canary/state` | 状态文件，`canary.sh` 与两个发布器共用 |
| `GOLDBACH_CANARY_ROUTES` | `/etc/nginx/conf.d/goldbach-canary-routes.conf` | 生成的路由文件 |
| `GOLDBACH_CANARY_LOCK` | `/opt/goldbach-catalogues/canary.lock` | 串行锁，必须位于两个发布器 unit 的 `ReadWritePaths` 内 |
| `GOLDBACH_HEALTH_HOST` | `www.movan.tech` | 直连健康检查使用的证书名 |
| `GOLDBACH_CA_BUNDLE` | `/etc/ssl/certs/ca-certificates.crt` | 直连健康检查的 CA |
| `GOLDBACH_SETTLE_SECONDS` | `3` | 切流后到停旧实例的等待秒数 |
| `GOLDBACH_BIND` / `GOLDBACH_PORT` | `127.0.0.1` / `8443` | 实例监听地址与端口 |

状态文件缺失或不可读时，两个发布器拒绝发布（`--bootstrap` 除外），并跳过公网健康检查。`GOLDBACH_HEALTH_HOST` 与 `GOLDBACH_CA_BUNDLE` 只作用于 `canary.sh`；两个发布器固定用 `www.movan.tech` 校验证书。站点发布器在稳态下核对两个公网域名，目录发布器只核对 `https://www.goldbach.tech/health`。

## 已知取舍

- 任务台快照缓存在进程内，写请求只会让主实例的缓存失效。灰度实例的读最多滞后 `SNAPSHOT_STALE_MAX`（60 秒），灰度窗口越短越好。
- 只读流量也会写共享库：每个 `200` 的 HTML 页面都会更新 `page-views.sqlite3`。该库已是 WAL 且写失败只记日志，不会返回错误；缓存键加入上游标识后同一 URL 会有两份缓存条目，回源与计数写入相应增加。
- 「在线访客」按实例内存统计，灰度实例只统计命中它的访客，数值低于主实例；累计浏览量、独立 IP 与在研 Agent 来自共享数据库，两个实例一致。
- 来源地址变化（例如移动网络切换）时，单次请求可能出现 HTML 与脚本来自不同版本的情况。
- 静态资源改为回源后没有 nginx 层缓存，每个请求都要一次到实例的 TLS 回源；实例侧提供 ETag、`Cache-Control` 与 gzip。
- 发布器只有在目标实例是主实例且权重为 0 时才做公网双域名健康检查；灰度期发布到备用实例时只校验该实例自身。
- 灰度期间两个实例同时持有状态目录的写权限：写请求固定走主实例，HTML 页面计数两个实例都会写。

## 检查

- `nginx -t`（脚本每次改路由都会执行）。
- `python -B -m unittest deploy.test_publish_catalogue deploy.test_github_identity deploy.test_zhihu deploy.test_share_card deploy.test_rankings`。
- `python -m py_compile deploy/server.py deploy/publish_site.py deploy/publish_catalogue.py`。
- `bash -n deploy/canary/canary.sh`。
