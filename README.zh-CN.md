# docker-updater

[English](README.md) | **简体中文**

> **注意：** 本项目由英文母语者维护，[英文 README](README.md) 为权威版本。中文翻译由社区贡献，可能落后于最新版本 —— 如有出入，请以英文版为准，特别是「注意事项」中与安全和数据相关的说明。欢迎提交 PR 更新翻译。

一个用于管理 Docker 容器更新的轻量级自托管 Web UI，也是 Watchtower 的一种“人工确认后更新”替代方案。

与新镜像发布后立即自动拉取并重启容器不同，docker-updater 会按计划轮询镜像仓库，展示可用更新，并由你决定何时更新某个容器，或者是否更新。更新过程内置回滚保护：旧容器会被保留，如果新容器启动失败，可以自动恢复旧版本。为了进一步降低风险，你还可以选择在更新“成功”后继续保留旧容器备份，这样即使新版本启动正常、但之后才暴露问题，也能随时回滚。执行更新前，还可以直接查看 GitHub Release 更新说明。

## 目录

- [登录鉴权](#登录鉴权)
- [语言](#语言)
- [功能](#功能)
- [运行要求](#运行要求)
- [快速开始](#快速开始)
- [docker-compose.yml](#docker-composeyml)
- [配置](#配置)
- [主题](#主题)
- [Docker Hub 速率限制](#docker-hub-速率限制)
- [检查计划](#检查计划)
- [多主机支持](#多主机支持)
- [推送通知](#推送通知)
- [GitHub 通知（可选）](#github-通知可选)
- [工作原理](#工作原理)
- [未使用的镜像（可选）](#未使用的镜像可选)
- [系统更新（可选）](#系统更新可选)
  - [设置一台 Linux 机器（apt）](#设置一台-linux-机器apt)
  - [设置群晖 NAS（只读）](#设置群晖-nas只读)
  - [设置 Windows 电脑（只读）](#设置-windows-电脑只读)
  - [设置 OpenWrt 路由器](#设置-openwrt-路由器)
  - [从面板更新路由器（可选）](#从面板更新路由器可选)
  - [多台路由器：安排更新顺序](#多台路由器安排更新顺序)
- [镜像拉取进度 API](#镜像拉取进度-api)
- [备份与回滚](#备份与回滚)
- [更新说明查看器](#更新说明查看器)
- [从源码构建](#从源码构建)
- [替换 Watchtower](#替换-watchtower)
- [注意事项](#注意事项)
- [许可证](#许可证)
- [致谢](#致谢)

---

![更新页 — 待更新容器、批量选择和最近更新历史](screenshot-updates.jpeg)

![正在更新的容器 — 卡片上显示实时下载进度](screenshot-updating.jpeg)

![备份页 — 保留的回滚点，可一键回滚或删除](screenshot-backups.jpeg)

![设置页 — 检查计划、备份保留、通知、清理和未使用镜像选项](screenshot-settings.jpeg)

![主机页 — 本地与远程 Docker 主机管理](screenshot-hosts.jpeg)

![系统页 — 每台机器一张卡片，显示系统软件包更新、重启和路由器固件提示](screenshot-system.jpeg)

![手机布局 — 底部导航栏，舒适与紧凑两种容器列表并排展示](screenshot-mobile.jpeg)

## 登录鉴权

为了兼容现有部署，面板默认保持开放访问。在公网或不受信任的网络中，请**同时**设置用户名和密码；只设置其中一项时，程序会输出警告并保持鉴权关闭。

| 变量 | 说明 |
|----------|-------------|
| `AUTH_USERNAME` | 面板登录用户名 |
| `AUTH_PASSWORD` | 面板登录密码 |
| `FLASK_SECRET_KEY` | 可选的会话签名密钥；未设置时会在 `/app/data/.secret_key` 自动生成 |
| `API_KEY` | 可选的只读密钥，供仪表盘和小组件使用，详见[只读 API 密钥](#只读-api-密钥) |

使用 Docker Compose 时，在 `docker-compose.yml` 同目录创建 `.env`：

```dotenv
AUTH_USERNAME=admin
AUTH_PASSWORD='请替换为新的高强度密码'
# FLASK_SECRET_KEY='请替换为足够长的随机值'
```

Compose 的 `.env` 只为 `${VARIABLE}` 提供替换值，不会自动把所有变量传入容器。请直接使用下方完整的 [docker-compose.yml 示例](#docker-composeyml)，其中已经转发了三项变量；不要再添加第二个 `services:` 或 `environment:` 块。

环境变量变化后必须重新创建容器，单纯重启不会生效：

```bash
docker compose config --quiet
docker compose up -d --force-recreate
```

在不输出真实值的情况下检查变量，再查看启动日志：

```bash
docker compose exec docker-updater sh -c '
  test -n "$AUTH_USERNAME" && echo "AUTH_USERNAME: set" || echo "AUTH_USERNAME: missing"
  test -n "$AUTH_PASSWORD" && echo "AUTH_PASSWORD: set" || echo "AUTH_PASSWORD: missing"
'
docker compose logs --tail=100 docker-updater
```

配置成功时日志显示 `[auth] Login required (user='admin')`；`[auth] Open access` 表示变量为空或未进入容器。使用 Synology 单容器界面时，请在容器设置中填写两项变量并重新创建容器，因为旁边的 `.env` 不会被自动读取。Paramiko `CryptographyDeprecationWarning` / TripleDES 警告与面板鉴权无关。

文件名必须是 `.env` 而不是 `.env.txt`，等号两侧不要加空格；可执行 `chmod 600 .env` 限制权限，并且不要公开文件内容。会话有效期为 **7 天**。`/webhook/github` 无需登录即可访问，但仍依赖 `GITHUB_WEBHOOK_SECRET`。将 WebUI 暴露到公网时，请在前端配置 HTTPS。

> **修改密码不会使已有会话失效。** 会话由 `FLASK_SECRET_KEY` 签名，与密码无关，因此在修改密码之前签发的会话仍然有效，直到过期（最长 7 天）。如果你是因为怀疑密码泄露而修改密码，请同时轮换签名密钥以使所有现有会话失效：设置新的 `FLASK_SECRET_KEY`，或删除 `data/.secret_key` 让程序重新生成，然后重建容器。

[↑ 返回目录](#目录)

### 只读 API 密钥

Homepage、Homarr 等仪表盘只需要*查看*数量，但让它们登录就得交出管理员密码，而该密码同样可以触发更新和回滚。请改为设置可选的 `API_KEY`（至少 16 个字符，例如 `openssl rand -hex 24`）：

```bash
curl -H "Authorization: Bearer $API_KEY" http://your-host:9292/api/status
```

- 它**仅适用于 `GET /api/status`**。其他所有接口以及面板本身仍然需要登录。它无法发起更新、回滚或检查，也不会创建会话。
- 未设置 `AUTH_USERNAME` 和 `AUTH_PASSWORD` 时它不起作用（此时面板本来就是开放的）；短于 16 个字符的密钥会被忽略，并在日志中给出警告。
- 不设置则一切照旧。
- 持有该密钥的人可以在 `/api/status` 中读取所有容器名称、镜像和主机，因此请当作机密对待；更换时修改变量并重建容器即可。

Homepage 的社区小组件（[gethomepage/homepage#7305](https://github.com/gethomepage/homepage/discussions/7305)）支持此密钥——小组件的 `key:` 设置会作为 Bearer 密钥发送。它还不是 Homepage 本身的一部分，详情见该讨论。

[↑ 返回目录](#目录)

## 语言

WebUI 支持 **English**、**简体中文**和 **Deutsch**（德语翻译：[@m0nn3](https://github.com/m0nn3)）：

- **自动（默认）**根据浏览器语言选择界面语言：`zh*` 使用中文，`de*` 使用德语，其它语言使用英文。
- 在 **设置 → 外观 → 语言** 中可以立即切换“自动”、English、中文或 Deutsch。
- 手动选择会保存在浏览器中，并用于决定推送通知的文案；自动模式会把当前浏览器的有效语言同步到服务端。
- Docker 日志流、镜像名称和原始 Docker 错误保持原文。

[↑ 返回目录](#目录)

## 功能

- **镜像仓库轮询** — 通过 Docker Registry v2 Manifest API（`HEAD` + `Docker-Content-Digest`）比较本地与远程镜像摘要，无需先拉取镜像；用于比较的是容器**实际正在运行**的镜像摘要，因此即使标签被外部的 `docker pull` 更新过、容器却没有重建，仍能正确检测到更新
- **多镜像仓库支持** — 支持 Docker Hub、GHCR（`ghcr.io`）、LinuxServer（`lscr.io`）以及任何实现 Bearer Token 质询的镜像仓库
- **多主机支持** — 在一个面板中通过 SSH 或 TCP 管理多台 Docker 主机；首次测试 SSH 连接时自动接受并持久化主机密钥（TOFU），每台主机都有连接健康状态，容器卡片会显示所属主机
- **单容器控制** — 可以单独更新、暂缓 7/14/30/90 天、无限期暂缓，或随时取消暂缓。暂缓期间该容器不会再出现在更新通知中，直到暂缓到期（通知中会说明有多少个被暂缓，因此不会有内容被悄悄遗漏）
- **批量更新** — 选择多个容器并一次发起更新
- **更新说明查看器** — 获取并内嵌显示最近 5 个 GitHub Release；带有 `org.opencontainers.image.source` 标签或托管在 GHCR 的镜像可自动识别，其它镜像可通过“设置更新说明来源…”指定 GitHub 仓库，并根据镜像名预填建议地址
- **实时更新日志** — 日志弹窗实时显示拉取进度和容器重建状态；更新过程中刷新页面后会自动重新连接。更新卡片本身也会实时显示下载情况——下载时显示百分比和大小，随后是“正在解压镜像 · 已完成 3 / 8 层”（大型镜像最长的那段安静时间，现在带有计数），再到“正在替换容器……”
- **拉取过程中取消更新** — 镜像下载期间，容器卡片上会出现 **取消更新** 按钮。取消会中止下载，并且完全不会影响正在运行的容器；一旦拉取完成、开始重建容器，就没有安全的中断点了，因此该按钮仅在下载阶段生效
- **持久化更新日志** — 每次更新和回滚的完整日志都会保存到磁盘，即使容器重启，也可以通过历史记录中的“日志”按钮随时查看
- **容器日志查看器** — 每张容器卡片都有“容器日志”按钮，可在弹窗中查看最近 200 行 `docker logs`，同时显示运行/停止状态并支持刷新，便于排查更新后的容器问题
- **智能历史状态图标** — 最近更新使用 ✅（成功或仍在运行且已是最新）、⚠️（出现错误但容器仍在运行）或 ❌（出现错误且容器已停止），每行还会显示 `● 运行中 / ● 已停止`；悬停图标可直接查看错误信息
- **推送通知** — 首次运行自动生成私有 ntfy 主题，也可以使用自定义 Apprise URL（ntfy、Pushover、Discord、Slack 等）
- **未使用的镜像（可选）** — 一个默认关闭、开启前完全不可见的额外设置：同时检查没有运行中容器使用的带标签镜像，并在镜像仓库有新版本时通知你。仅作提示：它绝不会拉取任何内容，因为旧镜像可能属于某个数据库，而新版本未必能读取其数据
- **系统更新（可选）** — 一个默认关闭、开启前完全不可见的额外设置：新增“系统”页，列出你添加的机器（Debian/Ubuntu，通过受限的 SSH 密钥）上待安装的软件包更新：每个软件包带有安全标记和重启提示，可按需查看更新日志，支持更新 / 全部更新并实时显示输出，重启按钮会先询问确认，每组新的更新只发送一条通知。群晖 NAS、Windows 电脑和 OpenWrt 路由器也可以添加，但为只读：它们会列出待安装的更新，由你在 DSM、Windows 更新或路由器上安装（OpenWrt 路由器可选择开启从面板更新）
- **GitHub 通知** — 可选的 Webhook 接口可以接收任意仓库的 Issue、PR、Star、Push 和 Release 事件并转发为推送通知
- **计划检查** — 可在“设置”中选择每 6/12 小时、每天、每周、每月或自定义 cron；修改立即生效并显示下次运行时间。计划保存在数据卷中，可跨重启、重建和镜像更新保留。只有计划任务会发送更新通知，启动扫描和手动检查不会发送通知
- **卡片显示镜像大小** — 每张容器卡片都会显示该镜像在磁盘上占用的大小；当有可用更新时，**↓** 标记会显示本次拉取实际需要下载的数据量（只统计本机尚未拥有的层），**▤ 新增/总数** 标记则显示层数，悬停可查看完整明细
- **Compose 栈标识** — 由 Docker Compose 启动的容器会在卡片上显示栈名称，该名称来自 `com.docker.compose.project` 标签；独立容器不受影响
- **更新后重启 Compose 栈** — 可选设置，默认关闭。更新 Compose 管理的容器后，会重启而不是重建同一栈的其它成员，使其重新获取新容器的 IP/DNS，无需手动执行 `docker compose restart`。批量更新同一栈时只会触发一轮重启，并排除刚更新的容器、`_old` 备份、docker-updater 自身以及正在更新的成员
- **自更新** — docker-updater 可以更新自己的容器：拉取新镜像后，由基于新镜像创建的短生命周期辅助容器在旧进程退出后完成停止和重建，无需人工干预
- **安全重建** — 使用 Python Docker SDK 按 Watchtower 模式重建容器，沿用卷与命名挂载、端口、环境变量、网络、静态 IP 与别名、重启策略、Capabilities、设备、privileged/安全选项、DNS 与 extra hosts、PID/IPC 模式、tmpfs 以及其余所有主机设置，例如资源限制、GPU 请求、ulimits 和日志选项（不会沿用的内容见[注意事项](#注意事项)）
- **备份与回滚** — 更新成功后可选择在指定时间内保留旧容器；如果新版本之后出现问题，可一键回滚，也可以提前删除备份以释放空间。远程主机同样适用：其备份会显示在“备份”页，并按时过期
- **镜像清理** — 可选地在更新成功后删除被替代的镜像；若备份仍引用该镜像则不会删除。设置页还提供“显示可回收镜像”，可查看所有悬空镜像的仓库名、大小和创建时间，选择部分或全部删除。配置了多台主机时，可通过主机选择器切换查看哪一台的镜像（镜像是按主机独立存储的）。仍被容器占用的镜像（多为回滚备份）会显示原因，例如由哪个备份保留、保留到何时，且无法被选中，因此“全选”只会选中真正可以删除的镜像。删除在后台执行，离开页面后仍会继续：再次打开设置页即可看到进度，完成后会显示结果（直到你关闭它）。大镜像会获得充足的删除时间，仍在删除中的镜像会如实标注，而不是报为失败
- **带健康校验的更新** — 在丢弃被替换的旧容器之前，会对新容器进行多次轮询检查；`restarting` 会被视为崩溃重启循环而非成功，如果镜像自带 HEALTHCHECK 且尚未通过，旧容器会作为备份暂时保留，直到健康检查通过后再自动删除——即使关闭了备份保留也是如此
- **安全备份** — docker-updater 创建的备份容器（`{name}_old`）会自动把重启策略设为 `no`，避免主机重启后正式容器和备份同时启动；回滚时会恢复原始策略，若回滚需要撤销则会再次重置
- **启动恢复** — 本地更新或回滚会在停止容器前记录操作。已停止的服务不会仅因存在备份而被降级。
- **自动删除容器** — 使用 `docker run --rm` 启动的容器会照常检查更新，但不会被停止或更新，因为一旦停止，Docker 就会删除它。请自行重新创建以使用新镜像
- **Docker 升级后自动恢复** — 升级 Docker 本身会替换 docker-updater 使用的套接字。当连接中断约一分钟且没有任务在运行时，docker-updater 会退出，由 Docker 重新启动它以恢复连接。需要设置重启策略（`unless-stopped` 或 `always`），下面的示例已包含
- **隐藏辅助容器** — docker-updater 在操作过程中创建的容器（`{name}_old` 备份和 `{name}_rollingback`）不会出现在更新列表、镜像仓库检查和面板中
- **多架构镜像** — 发布 `linux/amd64` 和 `linux/arm64` 镜像，可运行在 x86 服务器和树莓派等 ARM 设备上
- **支持导入镜像（可选）** — 使用没有仓库摘要的带标签镜像的容器默认显示在**未检查**页并注明原因，不会查询仓库或提供“更新”按钮。开启**设置 → 同时检查没有仓库摘要的镜像（离线导入或本地构建）**后，会比较镜像 ID 与镜像仓库中相同平台的 Config 摘要。默认关闭；开启后也会检查本地构建的镜像
- **持久化状态** — 更新历史、暂缓决定和上次检查时间都会跨容器重启保留
- **可切换主题的 UI** — 菜单包含容器、系统、备份、镜像、主机和设置（“系统”和“镜像”在开启后显示）；容器列表可按“待更新 / 已暂缓 / 已最新 / 未检查 / 全部”筛选，支持搜索以及舒适或紧凑行距；概览卡片可隐藏；支持手机布局；并提供深色、Midnight、Nord、Dracula、Carbon 和 Light 六种主题；主题立即生效，并可跨重启和更新保留

[↑ 返回目录](#目录)

---

## 运行要求

- Docker，并允许访问 `/var/run/docker.sock`
- 可运行在 Synology DSM、Unraid、Proxmox 或任何运行 Docker 的 Linux 主机上
- 提供多架构镜像（`linux/amd64` + `linux/arm64`），支持 x86 主机和树莓派等 ARM 设备

[↑ 返回目录](#目录)

---

## 快速开始

```bash
mkdir docker-updater && cd docker-updater
mkdir -p data

docker run -d \
  --name docker-updater \
  --restart unless-stopped \
  -p 9292:9090 \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v $(pwd)/data:/app/data \
  -e CHECK_TIME=03:00 \
  -e TIMEZONE=Australia/Melbourne \
  ghcr.io/liquidguru/docker-updater:latest
```

然后打开 `http://<你的主机>:9292`。页面会显示一条绿色横幅，其中包含自动生成的 ntfy 主题；在 ntfy 应用中订阅该主题即可接收推送通知。

[↑ 返回目录](#目录)

---

## docker-compose.yml

```yaml
services:
  docker-updater:
    image: ghcr.io/liquidguru/docker-updater:latest
    container_name: docker-updater
    restart: unless-stopped
    ports:
      - "9292:9090"
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock
      - ./data:/app/data
    environment:
      CHECK_TIME: "03:00"
      TIMEZONE: Australia/Melbourne
      NOTIFY_URL: ${NOTIFY_URL:-}
      DOCKER_HOST: unix:///var/run/docker.sock
      # 从与本 Compose 文件同目录的 .env 读取以下值。
      AUTH_USERNAME: ${AUTH_USERNAME:-}
      AUTH_PASSWORD: ${AUTH_PASSWORD:-}
      FLASK_SECRET_KEY: ${FLASK_SECRET_KEY:-}
      API_KEY: ${API_KEY:-}
      DOCKERHUB_USERNAME: ${DOCKERHUB_USERNAME:-}
      DOCKERHUB_TOKEN: ${DOCKERHUB_TOKEN:-}
```

保存为 `docker-compose.yml`，在同一目录创建 `data/` 和可选的 `.env` 文件，然后运行 `docker compose up -d`。无需克隆仓库。

> **端口说明：** 容器内部监听 9090 端口。主机绑定 `9292:9090` 可以避免与通常使用 9090 的 Prometheus 冲突；你可以根据环境修改主机端口。

[↑ 返回目录](#目录)


---

## 配置

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `CHECK_TIME` | `03:00` | 检查计划的**初始默认值**。可以是每天执行的 `HH:MM`，也可以是完整的 5 段 cron 表达式，例如 `0 3 * * 0` 表示每周日执行，`0 */6 * * *` 表示每 6 小时执行。在“设置”标签页保存计划后，该计划会写入数据卷并优先于此变量，详见[检查计划](#检查计划)。 |
| `TIMEZONE` | `Australia/Melbourne` | 计划检查所使用的时区，可以是任意 [tz 数据库名称](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones) |
| `NOTIFY_URL` | *（自动）* | 用于推送通知的 [Apprise URL](https://github.com/caronc/apprise/wiki)。未设置时会自动生成唯一的私有 ntfy.sh 主题。 |
| `CHECK_UNRUNNING_IMAGES` | `false` | 是否同时检查没有运行中容器使用的镜像的**初始默认值**——详见[未使用的镜像](#未使用的镜像可选)。仅作提示；绝不会拉取任何内容。在**设置**中保存的选择优先。 |
| `CHECK_SYSTEM_UPDATES` | `false` | 是否同时检查你添加的机器（Linux、群晖 NAS、Windows 电脑、OpenWrt 路由器）的操作系统软件包更新的**初始默认值**——详见[系统更新](#系统更新可选)。在设置中保存的选择优先。 |
| `CHECK_IMAGES_WITHOUT_DIGEST` | `false` | 是否检查没有 `RepoDigests` 的带标签镜像（离线导入**及本地构建**）的**初始默认值**。在**设置**中保存的选择优先。会增加仓库查询；点击“更新”可能将本地构建替换为同名仓库镜像。 |
| `GITHUB_WEBHOOK_SECRET` | *（空）* | 验证 GitHub Webhook 签名的密钥。使用 GitHub 通知功能时必须配置。 |
| `AUTH_USERNAME` | *（空）* | 面板登录用户名；必须同时设置 `AUTH_PASSWORD` 才会启用鉴权。 |
| `AUTH_PASSWORD` | *（空）* | 面板登录密码；绝不会写入 `state.json`。 |
| `API_KEY` | *（空）* | 可选的只读密钥，仅可用于 `GET /api/status`，这样仪表盘小组件无需持有管理员密码。需要已启用登录且至少 16 个字符；详见[只读 API 密钥](#只读-api-密钥)。 |
| `FLASK_SECRET_KEY` | *（自动生成）* | 可选的会话签名密钥；省略时持久化到 `/app/data/.secret_key`。 |
| `DOCKERHUB_USERNAME` | *（空）* | Docker Hub 用户名，用于对检查更新的请求进行认证以提高速率限制。必须同时设置 `DOCKERHUB_TOKEN`。 |
| `DOCKERHUB_TOKEN` | *（空）* | Docker Hub **个人访问令牌**（不是密码）。仅发送给 Docker Hub；绝不会写入 `state.json`。 |
| `DOCKER_HOST` | `unix:///var/run/docker.sock` | Docker Socket 路径 |

[↑ 返回目录](#目录)

---

## 主题

在 **设置 → 外观** 中可以选择六种主题：**深色**（默认）、**Midnight**、**Nord**、**Dracula**、**Carbon** 和 **Light**。选择后立即生效，并保存到数据卷中的 `state.json`，因此容器重启和镜像更新后仍会保留。主题由服务端直接渲染，页面加载时不会先闪现旧主题。

所有主题中的状态色含义保持一致：绿色始终表示正常，红色始终表示问题。每个主题会单独调整这些颜色以保证对比度，例如 Light 主题使用更深的绿色和红色，使其在浅色背景上仍清晰可读。

添加自定义主题也很简单：每个主题都是 `templates/index.html` 中一个包含 14 个 CSS 属性的 `[data-theme="..."]` 块；界面中的半透明色调均通过 `color-mix()` 从这些变量生成。添加 CSS 块后，再把主题名称加入 `app.py` 的 `THEMES` 即可。

[↑ 返回目录](#目录)

---

## Docker Hub 速率限制

每次检查更新时，**每个被跟踪的容器都会消耗一次 manifest 请求**。Docker Hub 会按 IP 对匿名请求做速率限制（目前为每小时 100 次），因此容器数量较多、检查频率较高，或多台机器共用同一个出口 IP 时，都可能耗尽配额。配额耗尽后，检查会开始失败，而不是报告更新。

使用账号认证可以提高该限制。请在 [Docker Hub → Account settings → Personal access tokens](https://app.docker.com/settings/personal-access-tokens) 创建一个**个人访问令牌**（只读权限即可，docker-updater 只会读取 manifest），然后设置：

```dotenv
DOCKERHUB_USERNAME=your-username
DOCKERHUB_TOKEN=dckr_pat_...
```

在启动日志中确认是否生效：

```
[registry] Docker Hub: authenticating as 'your-username'
```

如果显示 `[registry] Docker Hub: anonymous ...`，说明变量没有传入容器 —— 请注意 Compose 的 `.env` 文件只提供 `${VAR}` 替换，变量还必须列在 `environment:` 下（上文的 [Compose 示例](#docker-composeyml)已经包含）。

每次检查后都会记录剩余配额，配额较低时会给出警告：

```
[checker] Complete — 2 total update(s). Registry rate limit — registry-1.docker.io: 87/100 left.
```

补充说明：

- 凭据只会发送给 Docker Hub。GHCR、LSCR 等其他仓库不受影响，它们通常也有宽松得多的限制。
- 如果凭据被拒绝，docker-updater 会记录日志并回退到匿名检查，而不是直接失败。
- 以上只涉及**检查更新**。实际的 `docker pull` 由 Docker 守护进程使用它自己的凭据执行，因此如果拉取镜像也遇到限流，请在宿主机上另外执行 `docker login`。

[↑ 返回目录](#目录)

---

## 检查计划

可以直接在**设置**标签页配置 docker-updater 轮询镜像仓库的频率，无需编辑 Compose 文件或重启容器。

预设覆盖了常见使用场景，不需要了解 cron：

- **每 6 小时** / **每 12 小时**
- **每天** — 选择具体时间
- **每周** — 选择星期和时间
- **每月** — 选择日期和时间
- **自定义（cron）** — 使用标准 5 段表达式（`分 时 日 月 星期`），例如 `0 3 * * 0` 表示每周日凌晨 3 点

修改会立即生效，同时显示下一次计划运行时间，方便确认配置已经应用。

**计划保存位置。** 在“设置”中选择的计划会保存到数据卷的 `state.json`，与更新历史和备份设置位于同一位置，因此可以跨容器重启、重建以及 docker-updater 自身镜像更新保留。`CHECK_TIME` 仅作为全新安装时的*初始默认值*；一旦从 UI 保存过计划，就会以保存的计划为准。启动日志会明确显示当前生效来源：

```
[scheduler] Check scheduled: '30 4 * * 0' (from settings) Australia/Melbourne (next run: 2026-07-20T04:30:00+10:00)
```

如果计划因某种原因无法解析，程序会回退到每天 03:00，而不会阻止容器启动。在设置中输入无效 cron 时，请求会被拒绝，当前有效计划不会受到影响。

[↑ 返回目录](#目录)

---

## 多主机支持

docker-updater 可以通过一个面板管理多台 Docker 主机上的容器。打开**主机**标签页即可添加远程主机。

[↑ 返回目录](#目录)

### 支持的连接类型

| URL 格式 | 说明 |
|---|---|
| `ssh://user@host` | SSH — 使用系统中的 SSH 配置和密钥 |
| `ssh://user@host:port` | 使用非标准端口的 SSH |
| `tcp://host:2376` | TCP — 需要在远程主机上启用 Docker Remote API |

[↑ 返回目录](#目录)

### 添加主机

1. 打开**主机**标签页
2. 输入名称和 Docker URL
3. 保存前点击**测试连接**
   - 对于 SSH 主机，首次测试会自动获取并保存远程主机密钥（Trust On First Use）。界面会显示 🔑 提示进行确认。之后的所有连接都会验证已保存的密钥，无需手动执行 `ssh-keyscan`。
4. 点击**添加主机**，程序会立即执行一次检查

之后，所有主机上的容器会统一显示在“待更新 / 已暂缓 / 已最新”等标签页中，每个容器都会带有主机标识。主机标签页会显示每台主机的连接健康状态和上次检查时间。

[↑ 返回目录](#目录)

### SSH 主机密钥

已接受的主机密钥保存在数据卷中的 `data/known_hosts`，因此容器重启和升级后仍会自动保留。

如果希望自行管理 SSH 密钥，例如固定特定主机密钥或共享宿主机上的 `known_hosts`，可以把现有的 `~/.ssh` 目录挂载到容器中：

```yaml
volumes:
  - /var/run/docker.sock:/var/run/docker.sock
  - ./data:/app/data
  - ~/.ssh:/root/.ssh:ro   # 可选：挂载宿主机的 SSH 配置和密钥
```

**挂载进来的配置文件不会被修改。** 如果 `~/.ssh/config` 已存在，docker-updater 会原样保留并直接使用；只有在该文件不存在时（即未挂载的默认情况）才会写入自己的配置。

由此带来的一个影响：SSH 将使用你自己配置中指定的 `UserKnownHostsFile`（若未指定则为 `~/.ssh/known_hosts`），而不是 `data/known_hosts`。如果该路径是只读的，通过 **测试连接** 接受的主机密钥将无法保存；此时请确保你现有的 `known_hosts` 中已包含该主机，或在配置中加入：

```
Host *
    UserKnownHostsFile /app/data/known_hosts
```

启动日志会说明当前生效的是哪一种：

```
[ssh] Persistent known_hosts: /app/data/known_hosts     # 默认情况，使用我们写入的配置
[ssh] Using the existing /root/.ssh/config as-is (not overwritten).
```

[↑ 返回目录](#目录)

---

## 推送通知

只有计划检查发现更新时才会发送推送通知。启动扫描和手动检查始终保持静默，因此重启容器不会向手机发送大量通知。

[↑ 返回目录](#目录)

### 自动配置（默认）

如果没有设置 `NOTIFY_URL`，docker-updater 会在首次运行时生成一个唯一的私有主题，例如 `ntfy.sh/du-a3f8c12b`，并保存到 `data/state.json`。面板会显示一条带有**复制**按钮的绿色横幅；把主题粘贴到 ntfy 应用中订阅即可。订阅后可以关闭该横幅。

> **为什么使用唯一主题？** ntfy.sh 主题默认公开，任何知道主题名称的人都可以读取消息。docker-updater 自动生成的是不会在其它位置发布的随机字符串，从而保护通知隐私。

[↑ 返回目录](#目录)

### 仅通知新的更新

默认情况下，每次计划检查都会列出**所有**仍待处理的更新，所以尚未应用的更新每天都会重复提醒。开启**设置 → 仅通知新的更新**后，每个更新只会通知一次：之后的检查保持静默，直到出现新的更新；发出的通知只列出新的更新，并注明还有多少个之前已通知过、仍待处理的更新。

“新”指的是与上次通知你的镜像不同，因此即使你一直没处理某个更新，它发布了更新的版本时仍会再次提醒。已应用的更新如果之后再次出现，也会重新通知。已暂缓的更新仍不会出现在通知中，暂缓到期后会通知一次。更新按容器和主机分别记录在 `data/state.json` 中；如果通知发送失败，会在下次检查时重试。开启该选项不会重复通知已知的更新。该选项默认**关闭**，不手动开启则行为不变。

[↑ 返回目录](#目录)

### 自定义通知

将 `NOTIFY_URL` 设置为任意 [Apprise 兼容 URL](https://github.com/caronc/apprise/wiki)：

```
ntfy://ntfy.sh/my-private-topic
discord://webhookid/webhooktoken
slack://tokenA/tokenB/tokenC
```

[↑ 返回目录](#目录)

---

## GitHub 通知（可选）

docker-updater 可以接收 GitHub Webhook 事件，并将其转发为推送通知，包括所有仓库中的新 Issue、PR、Star、Push 和 Release。

[↑ 返回目录](#目录)

### 配置方法

1. 为容器添加 `GITHUB_WEBHOOK_SECRET`，并使用随机密钥：
   ```bash
   openssl rand -hex 32
   ```

2. 让外网能够访问 docker-updater，例如使用 Cloudflare Tunnel 或反向代理。

3. 在每个 GitHub 仓库中注册 Webhook：
   - 打开 **Settings → Webhooks → Add webhook**
   - Payload URL：`https://your-host/webhook/github`
   - Content type：`application/json`
   - Secret：步骤 1 中的密钥
   - Events：选择需要的事件（Issue、PR、Push、Star、Release）

   也可以通过 GitHub API 一次性为所有仓库注册：
   ```bash
   TOKEN="your-github-token"
   SECRET="your-webhook-secret"
   URL="https://your-host/webhook/github"
   curl -s -X POST \
     -H "Authorization: token $TOKEN" \
     -H "Content-Type: application/json" \
     -d "{\"name\":\"web\",\"active\":true,\"events\":[\"issues\",\"pull_request\",\"watch\",\"push\",\"release\",\"issue_comment\"],\"config\":{\"url\":\"$URL\",\"content_type\":\"json\",\"secret\":\"$SECRET\"}}" \
     https://api.github.com/repos/YOUR_USERNAME/REPO_NAME/hooks
   ```

[↑ 返回目录](#目录)

### 支持的事件

| 事件 | 通知 |
|---|---|
| Issue 创建 | 🐛 新 Issue — 仓库名 |
| Issue 关闭 | ✅ Issue 已关闭 — 仓库名 |
| PR 创建 | 🔀 新 PR — 仓库名 |
| PR 合并 | ✅ PR 已合并 — 仓库名 |
| Star | ⭐ 新 Star — 仓库名 |
| 推送到 main/master | 📦 推送到 main — 仓库名 |
| Release 发布 | 🚀 新版本发布 — 仓库名 |
| Issue 评论 | 💬 新评论 — 仓库名 |

[↑ 返回目录](#目录)

---

## 工作原理

1. 启动时会静默扫描，并在配置的 `CHECK_TIME` 到达时遍历所有正在运行的容器
2. 对每个容器，从 `RepoDigests` 中提取对应的本地镜像摘要 —— 读取的是容器**实际正在运行**的那个镜像，而不是标签当前指向的镜像，因此外部拉取导致标签前移、容器却未重建时，比较结果依然正确
3. 向镜像仓库发送 `HEAD` 请求获取 Manifest，并读取响应头中的 `Docker-Content-Digest`，整个过程不会传输镜像数据
4. 对于多架构镜像，如果摘要不同，会继续检查当前平台的 Manifest/Config 摘要，避免只有镜像索引变化时产生错误更新提示
5. 使用没有 `RepoDigests` 的带标签镜像的容器会显示在**未检查**页，原因为“本地构建或导入的镜像，没有仓库摘要”，不会查询仓库或提供“更新”按钮。开启**同时检查没有仓库摘要的镜像**后会比较**镜像 ID**，通过解析当前平台的 Manifest Config 摘要来获取。既没有标签也没有摘要的遗留镜像始终会使用这种方式检查
6. 只有当前平台的本地镜像确实与镜像仓库中的最新镜像不同时，容器才会被标记为存在更新
7. 点击**更新**后，程序会：
   - 拉取新镜像，并把进度实时输出到日志弹窗，同时在容器卡片上显示实时状态
   - 停止旧容器并重命名为 `{name}_old`，作为回滚目标
   - 使用 Docker SDK 底层 API 按 Watchtower 模式，以完全相同的配置创建并启动新容器
   - 通过 `NetworkConnect` 重新连接所有网络，保留静态 IP、别名和 iptables 配置
   - 等待 2 秒，并检查新容器是否仍在运行
   - **成功时**：删除 `_old` 容器；如果启用了备份保留，则在配置的时间内继续保留，以便之后回滚。如果健康检查尚未确认，`_old` 容器会一直保留到新容器报告健康后再删除（每 15 分钟检查一次，远程主机同样适用）；若新容器报告 `unhealthy`，则保留备份，详见[备份与回滚](#备份与回滚)
   - **失败时**：删除启动失败的新容器，把 `_old` 改回原名称，并重新启动旧版本

容器状态，包括更新可用性、暂缓决定、历史记录和备份，都会保存到 `data/state.json`。

[↑ 返回目录](#目录)

---

## 未使用的镜像（可选）

默认情况下，docker-updater 只检查正在运行的容器。开启**设置 → 同时检查没有容器在使用的镜像**（或启动时设置 `CHECK_UNRUNNING_IMAGES=true` 作为初始默认值——在设置中保存的选择优先），它还会把每台主机上存放的、没有运行中容器使用的带标签镜像与镜像仓库进行比对。

![镜像页 — 有新版本的未使用镜像，每个都附带可自行运行的 docker pull 命令](screenshot-images.jpeg)

它**默认关闭，关闭时不留任何痕迹**：不会扫描、不会存储，面板上也不会出现“镜像”页或任何暗示该功能存在的内容（设置页里的开关本身除外）。再次关闭会删除它所存储的数据。

**它绝不会拉取任何内容。** **镜像**页列出每个镜像及其状态，有新版本时会显示 `docker pull` 命令，由你自己运行——这里特意不提供按钮。很久没运行的镜像可能属于带有数据的服务（例如数据库），新版本可能无法读取旧版本写入的数据。请先阅读发行说明并备份数据。

检查范围：

- 只检查带标签的镜像。无标签镜像（每次更新都会留下的旧镜像）会被跳过。没有 `RepoDigests` 的镜像默认跳过；开启**同时检查没有仓库摘要的镜像**后，离线导入和本地构建的镜像都会通过镜像 ID 进行比较。
- 正在运行的容器所使用的镜像由常规检查负责，因此不会重复出现。只被已停止容器保留的镜像算作未使用。
- 你添加的每台主机，而不只是本机。

有新版本的未使用镜像会被加入定时检查的推送通知，并标注“（未使用的镜像）”，同样遵循**仅通知新的更新**。每个镜像都需要一次仓库查询，因此镜像很多的主机检查会明显变慢——测试中 32 个镜像约用了 70 秒——这些查询也会计入 [Docker Hub 速率限制](#docker-hub-速率限制)。

[↑ 返回目录](#目录)

---

## 系统更新（可选）

我加入这个功能，是因为我在家里的网络上有四台运行不同操作系统的机器——其中一台是没有显示器的 Ubuntu 服务器——我想要一个简单的地方，一眼看到有哪些系统更新在等待。这是一个完全可选的功能：对你有用就用，不需要的话你永远不会看到它。

docker-updater 还可以监视容器所在机器的操作系统软件包——也就是服务器本身那条“有 2 个待更新”，而不只是容器里的更新。开启**设置 → 同时检查我的机器上的系统（操作系统软件包）更新**（或启动时设置 `CHECK_SYSTEM_UPDATES=true` 作为初始默认值——在设置中保存的选择优先），就会出现**系统**页。基于 apt 的 Linux 机器（Debian、Ubuntu）可以在这里更新；群晖 NAS、Windows 电脑和 OpenWrt 路由器也可以添加，但只做检查（见下文“设置群晖 NAS”、“设置 Windows 电脑”和“设置 OpenWrt 路由器”）。

它**默认关闭，关闭时不留任何痕迹**：不会检查、不会存储，面板上也不会出现“系统”页。再次关闭会删除它所存储的数据；机器列表属于配置，会保留。

你会看到：

- 每个待更新的软件包，包括已安装版本和可用版本；来自安全源的更新带有**安全**标记，内核和核心库带有**可能需要重启**提示，被 apt 保留的更新带有**已保留**标记（这些无法在这里安装）。
- **更新内容**会在你决定之前显示该软件包的更新日志。
- 可以对单个软件包点**更新**，也可以**全部更新**，apt 的输出会实时显示。不按按钮就不会安装任何东西——开启了自动升级的机器仍会自行安装安全修复，页面也会如实说明。
- **需要重启**横幅会给出原因，**重启……**按钮会先询问确认，并在更新运行期间禁用。更新后应重启的服务也会列出。
- 在你点“更新”之前，会有一行说明待安装的更新之后是否可能需要重启（内核和核心库是常见原因）。这是根据软件包名称做的推测；安装完成后，**需要重启**横幅才是机器自己的答复。
- 更新的输出会一直显示，直到你点**隐藏**；运行期间该按钮不可用。
- 当出现新的一组更新或需要重启时，每台机器只发送一条推送通知——而不是每次检查都发。
- 每台机器是一张可以折叠的卡片：点击它的名称，或在其上按 Enter。折叠后的卡片会保留一行摘要（“3 个更新”、“已是最新”、“离线”、“需要重启”），Linux 机器还会保留**全部更新**按钮。哪些卡片被折叠会记在你的浏览器里。
- **检查系统**会让 Linux 和 Windows 机器给出最新结果（分别运行 `apt-get update` 或电脑上的计划任务）；群晖则重新读取它自己的任务写入的文件；OpenWrt 路由器会刷新自己的软件包列表，并报告它将要升级的内容。
- 系统检查与容器检查是分开的：它在自己的线程中运行，所以缓慢或无法连接的机器永远不会拖慢你的 Docker 更新及其通知。“系统”页有自己的**检查系统**按钮和自己的“正在检查系统更新…”横幅；其他所有页面上的按钮和横幅都是针对容器的（**立即检查 Docker**）。定时检查和启动时检查会两者都做。

[↑ 返回目录](#目录)

### 设置一台 Linux 机器（apt）

这台机器需要使用 apt，并且 docker-updater 能通过 SSH 连到它。机器上的一切都通过一个小脚本完成，它只能做五件事，别无其他。

1. 在机器上安装该脚本（它位于本仓库的 `contrib/` 目录下）：

```
sudo install -m 755 dock-sysupdate /usr/local/sbin/dock-sysupdate
```

2. 创建一个只能运行该脚本的用户：

```
sudo useradd --system --create-home --shell /bin/sh sysupdate
printf 'Defaults:sysupdate env_keep += "SSH_ORIGINAL_COMMAND"\nsysupdate ALL=(root) NOPASSWD: /usr/local/sbin/dock-sysupdate\n' | sudo tee /etc/sudoers.d/dock-sysupdate
sudo chmod 440 /etc/sudoers.d/dock-sysupdate
```

3. 为 docker-updater 生成一个密钥，并把它限定为只能运行该脚本。在 compose 文件旁生成密钥，然后把公钥放进机器上的 `/home/sysupdate/.ssh/authorized_keys`，并在前面加上这些选项，使它只能运行该脚本：

```
ssh-keygen -t ed25519 -N '' -C docker-updater-sysupdate -f ssh/sysupdate_ed25519
restrict,command="sudo /usr/local/sbin/dock-sysupdate" ssh-ed25519 AAAA… docker-updater-sysupdate
```

4. 把密钥提供给容器；如果要添加的机器就是 Docker 主机本身，还要给它一个名字。如果机器有防火墙，请允许容器网络访问 22 端口：

```
      - ./ssh/sysupdate_ed25519:/root/.ssh/sysupdate_ed25519:ro
    extra_hosts:
      - "host.docker.internal:host-gateway"
```

5. 在设置中开启该选项，打开**系统**页，把机器添加为 `sysupdate@host.docker.internal`（或 `sysupdate@<地址>`）。第一次**测试**会接受该机器的 SSH 主机密钥，与 Docker 主机相同。

[↑ 返回目录](#目录)

### Linux 密钥能做什么

- 只有五条命令：`status`、`refresh`（即 `apt-get update`）、`changelog <软件包>`、`upgrade all|<软件包>` 和 `reboot`。脚本会拒绝其他一切。
- 软件包名称在交给 apt 之前，会先按严格的格式以及机器当前的可升级列表进行检查——没有选项、没有 shell、也不会碰无关的软件包。更新绝不会移除已安装的软件包（`--no-remove`）。
- 没有 shell、没有端口转发、没有终端：`restrict` 密钥选项会把它们全部关闭。
- 登录（`AUTH_USERNAME` / `AUTH_PASSWORD`）覆盖所有“系统”接口。只读 API 密钥一个都不覆盖，也看不到 `/api/status` 中的机器列表；该选项关闭时，所有“系统”接口都返回 404。没有登录时，任何能打开页面的人都可以更新和重启你添加的 Linux 机器，所以请先开启登录——没有登录时该页会显示警告。如果只有你自己能访问该面板（例如放在 Cloudflare Access 之类的登录代理后面，或在只有你使用的网络里），可以点警告上的**隐藏**；这个选择会记在你的浏览器里。

[↑ 返回目录](#目录)
### 设置群晖 NAS（只读）

群晖 NAS **只检查，从不修改**。DSM 没有 apt，而通过脚本安装 DSM 或套件也不是此功能要做的事：该页会列出待安装的 DSM 更新，以及套件中心会提示更新的套件，你仍然在 DSM 中照常安装（**控制面板 → 更新和还原**、**套件中心**）。

DSM 的更新信息只能由 NAS 上的 root 查询，而 docker-updater 在那里没有 root 权限。因此由 DSM 的计划任务以 root 运行一个小脚本，把结果写进一个文件；docker-updater 通过受限的 SSH 密钥读取该文件。已在 DSM 7.3.2 上测试。需要 DSM 7，且 `python3` 位于 `/usr/bin/python3`，已开启 SSH，并有一个允许通过 SSH 登录的普通（非 root）账户——示例中的 `<用户>` 请换成你自己的账户名。

1. 在 NAS 上安装脚本（位于本仓库的 `contrib/` 目录下）。请让它**归 root 所有，并放在只有 root 能写入的目录**，因为是 root 在运行它：

```
sudo install -m 755 -o root -g root dock-dsmstatus /usr/local/bin/dock-dsmstatus
```

如果用 `scp` 复制时提示 *subsystem request failed*，说明 NAS 关闭了 SFTP——请改用 `scp -O`，它不需要 SFTP。

2. 以 root 运行一次，确认可用。它会写入 `/var/services/homes/<用户>/.dock-dsmstatus.json`，该用户可读：

```
sudo /usr/bin/python3 /usr/local/bin/dock-dsmstatus --owner <user>
```

3. 把一把密钥限定为只能读取这一个文件。可以和你的 Linux 机器使用同一把密钥（`ssh/sysupdate_ed25519`）——把它的公钥加到 NAS 账户的 `~/.ssh/authorized_keys`，前面加上这些选项，并填入 docker-updater 所在主机的地址：

```
from="<docker-updater host IP>",restrict,command="/bin/cat /var/services/homes/<user>/.dock-dsmstatus.json" ssh-ed25519 AAAA… docker-updater-sysupdate
```

4. 让文件保持最新。在 DSM 中打开**控制面板 → 任务计划程序 → 新增 → 计划的任务 → 用户定义的脚本**。以 `root` 身份运行，每 6 小时重复一次，命令为：

```
/usr/bin/python3 /usr/local/bin/dock-dsmstatus --owner <user>
```

5. 在**系统**页的添加表单中选择**群晖 (DSM，只读)**，并把 NAS 添加为 `<user>@<NAS 地址>`，填写其 SSH 端口。密钥挂载到容器的方式与 Linux 步骤完全相同。

卡片显示的内容：

- 当 DSM 本身有更新时显示一行 **DSM**，每个过期的套件各一行。NAS 没有更新、重启或更新日志按钮——只有一条“请在 DSM 中更新”的提示。服务器也会拒绝这些请求。
- 套件按**套件中心的方式**比较。只计入稳定版：测试版会被忽略，就像套件中心在你未加入测试通道时忽略它一样。群晖官方套件库和你添加的任何**第三方套件来源**（例如 SynoCommunity）都会被查询，因此这些套件也会被检查。
- 如果某个套件不在 DSM 可见的**任何**来源中，就无法检查。卡片会显示这类套件的数量（展开提示即可查看名称），而不是把它们当作已是最新。
- **检查系统**会重新读取该文件；它不会让 NAS 再次向群晖查询——那在计划任务运行时进行。文件超过 12 小时未更新时，卡片会警告任务已停止。
- 每组新的更新只发送一条推送通知，与 Linux 机器相同。

[↑ 返回目录](#目录)

### 群晖密钥能做什么

- 它只能打印一个文件。密钥被限定为只能对该文件执行 `cat`，docker-updater 发送的任何内容都会被忽略，`restrict` 会关闭 shell、端口转发和终端。`from=` 把它限定在你的 docker-updater 主机上。
- 脚本只向 DSM 提出三个只读问题：是否有新的 DSM、已安装哪些套件，以及每个套件的最新可用版本（来自两个套件库）。它从不安装、启动、停止或更改任何东西，测试套件也会检查它做不到。
- 脚本以 root 运行，所以请保持归 root 所有，并且不要放在 SSH 用户可写的任何目录中。

[↑ 返回目录](#目录)

### 设置 Windows 电脑（只读）

Windows 电脑和群晖一样**只检查，从不修改**：该页会列出 Windows 更新中待安装的更新（包括驱动程序和可选更新，例如预览版累积更新；可选驱动程序和 Defender 定义不列出），以及是否有待处理的重启，你仍然在 Windows 更新中照常安装。这里没有更新或重启按钮，服务器也会拒绝这些请求。已在 Windows 11 上测试。电脑上需要有 OpenSSH 服务器，并由管理员来设置；脚本只使用 Windows 自带的 Windows PowerShell 5.1。

本仓库（`contrib/` 目录下）有两个小脚本。`dock-winstatus.ps1` 以 SYSTEM 身份按计划运行，向 Windows 更新询问有哪些更新在等待（只是搜索，别无其他），并写入一个文件。`dock-winstatus-ssh.ps1` 是 docker-updater 的 SSH 密钥唯一能运行的东西：它会打印该文件；在刷新时，它会先启动计划任务，让你得到最新的结果。

在电脑上用管理员 PowerShell 运行：

1. **OpenSSH 服务器。** 如果电脑上还没有：

```
Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
Set-Service sshd -StartupType Automatic
Start-Service sshd
```

Windows 会从 Windows 更新下载，可能需要一段时间。然后把它设为仅密钥登录、仅限家庭网络：在 `C:\ProgramData\ssh\sshd_config` 中设置 `PasswordAuthentication no` 和 `KbdInteractiveAuthentication no`，重启 `sshd`，并用 `Set-NetFirewallRule -Name OpenSSH-Server-In-TCP -RemoteAddress 192.168.1.0/24` 限制防火墙规则。

2. **安装这两个脚本**，放在只有管理员能修改的位置（因为一个由 SYSTEM 运行，另一个由 SSH 用户运行），并创建输出文件夹：

```
New-Item -ItemType Directory -Force 'C:\Program Files\dock-winstatus', 'C:\ProgramData\dock-winstatus'
Copy-Item dock-winstatus.ps1, dock-winstatus-ssh.ps1 'C:\Program Files\dock-winstatus\'
icacls 'C:\ProgramData\dock-winstatus' /inheritance:r /grant 'SYSTEM:(OI)(CI)F' 'Administrators:(OI)(CI)F' 'Users:(OI)(CI)RX'
```

3. **计划任务**——以 SYSTEM 身份，每 6 小时运行一次，运行超过 30 分钟即停止。名称必须与下面完全一致，因为强制命令是按名称启动它的：

```
$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument '-NoProfile -ExecutionPolicy Bypass -File "C:\Program Files\dock-winstatus\dock-winstatus.ps1"'
$trigger = New-ScheduledTaskTrigger -Once -At '00:00' -RepetitionInterval (New-TimeSpan -Hours 6) -RepetitionDuration (New-TimeSpan -Days 3650)
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -StartWhenAvailable -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
Register-ScheduledTask -TaskName 'Docker Updater - Windows status' -Action $action -Trigger $trigger -Settings $settings -Principal $principal
Start-ScheduledTask -TaskName 'Docker Updater - Windows status'
```

一分钟后应出现 `C:\ProgramData\dock-winstatus\status.json`。

4. **把密钥限定为只能运行强制命令。** 使用与 Linux 机器相同的公钥。对于管理员账户，在 `C:\ProgramData\ssh\administrators_authorized_keys` 中添加一行（标准账户则是 `%USERPROFILE%\.ssh\authorized_keys`），并填入 docker-updater 所在主机的地址：

```
from="<docker-updater host IP>",restrict,command="powershell.exe -NoProfile -ExecutionPolicy Bypass -File \"C:\Program Files\dock-winstatus\dock-winstatus-ssh.ps1\"" ssh-ed25519 AAAA… docker-updater-sysupdate
```

请让管理员文件只有 SYSTEM 和 Administrators 可读（`icacls <文件> /inheritance:r /grant 'SYSTEM:F' /grant 'Administrators:F'`），否则 OpenSSH 会忽略它。每把密钥只用一行：sshd 使用第一条匹配的行，所以请删除同一密钥的旧行。

5. 在**系统**页的添加表单中选择 **Windows（只读）**，并把电脑添加为 `<用户>@<地址>`，SSH 端口 22。密钥挂载到容器的方式与 Linux 步骤完全相同。

卡片显示的内容：

- 每个待安装的更新（软件或驱动程序），带有标题和 KB 编号（如有）、**安全**标记和**可能需要重启**提示。当 Windows 有待处理的重启时会出现**需要重启**横幅（没有按钮），每一行都会写明“请在 Windows 更新中安装”。等待重启的驱动程序会列出，但 Windows 没有为它设置脚本能读取的重启标志，因此横幅可能不会出现。
- **Microsoft Defender 病毒定义更新**（“Security Intelligence Update …”）不会列出。它们一天到达多次并会自行安装，列出来只会增加干扰；如需列出，请在任务参数中加上 `-IncludeDefinitions`。驱动程序也不会列出。
- **检查系统**会在电脑上运行计划任务并等待它完成，所以结果是最新的——每台电脑通常需要 20 到 60 秒。关机或睡眠中的电脑会显示为离线，文件超过 12 小时未更新时，卡片会给出警告。
- Windows 设置 → Windows 更新有它自己的“上次检查”时间。它只有在从设置中启动扫描时才会更新，而通过 Windows 更新接口进行搜索（本脚本就是这样做的）不会改变它，所以刚检查完它也可能显示几个小时前。请以卡片上的“已检查 …”时间来判断新鲜度。
- 已知有些精简工具会在开机时卸载 OpenSSH 服务器组件。如果某台电脑突然显示离线，而 `Get-Service sshd` 提示服务不存在，请先查找这类开机任务，不要先怪罪 Windows 更新。

[↑ 返回目录](#目录)

### 更新 Windows 脚本

脚本在电脑上，所以更新 docker-updater 并不会更新它们。当 [CHANGELOG](CHANGELOG.md) 说明脚本有改动时，下载新的 `contrib/dock-winstatus.ps1`（如果 `dock-winstatus-ssh.ps1` 也有改动，一并下载），然后在该文件夹中以管理员身份运行 PowerShell：

```powershell
Copy-Item dock-winstatus.ps1 'C:\Program Files\dock-winstatus\' -Force
```

再按**检查系统**。计划任务、密钥和文件夹权限保持不变。

### Windows 密钥能做什么

- 只有两个词：`status`（打印文件）和 `refresh`（启动那个固定的计划任务，等待它完成，然后打印文件）。其他任何内容都按 `status` 处理。连接发来的任何内容都不会被运行、传给命令或用作路径。
- 计划任务只搜索 Windows 更新。它从不下载、安装、隐藏或重启任何东西，测试也会检查它做不到。
- 没有 shell、没有端口转发、没有终端（`restrict`），`from=` 把密钥限定在你的 docker-updater 主机上。
- 两个脚本都以较高权限运行（其中一个是 SYSTEM），所以请把它们放在仅管理员可写的文件夹中。

[↑ 返回目录](#目录)


### 设置 OpenWrt 路由器

OpenWrt 路由器默认和群晖一样，**只检查、从不修改**（如需从面板安装更新，见[从面板更新路由器](#从面板更新路由器可选)）：该页列出 `apk upgrade` 将要更改的软件包，你需要在路由器上自己安装——在 LuCI（**系统 → 软件包**）中，或通过 SSH 运行 `apk upgrade`。固件也只提示、从不安装：路由器会报告它运行的 OpenWrt 版本，docker-updater 将其与 OpenWrt 公开的版本列表（`downloads.openwrt.org/.versions.json`，最多每 6 小时一次小请求，不会发送任何关于你路由器的信息）比较。同一系列有更新的版本，或有更新的稳定系列时，卡片和通知中会显示提示；请在路由器自己的页面或 OpenWrt 固件选择器中升级。不比较 Snapshot 版本。需要使用 apk 的 OpenWrt 25.12 或更高版本，已在 25.12.6 上测试。

**仅做检查时，路由器上不安装任何东西。** 唯一的改动是它的 SSH 密钥文件里多一行。这一行里的密钥只能运行一条固定的命令，该命令保存在本仓库的 `contrib/dock-owrtstatus.command` 中。docker-updater 每次询问时，这条命令会把软件包列表刷新到 `/tmp` 中的一个私有缓存（路由器自己的软件包列表和已安装的软件包不会被改动，缓存用完即删），向 apk 询问升级*会*做什么（`apk upgrade --simulate`），并把答案打印出来。一次检查只需几秒，并要求路由器能访问其软件包服务器。这一行位于 `/etc/dropbear/authorized_keys` 中，而固件升级会保留这个文件，所以之后无需再补回任何东西。

**路由器必须设置 root 密码。** 否则 OpenWrt 允许任何能通过 SSH 访问它的人无需密钥直接登录，下面的锁就形同虚设。

1. 把带锁的密钥添加到路由器。请在一台已能通过 ssh 访问路由器、并拥有 docker-updater 密钥公钥的机器上运行（与 Linux 机器使用同一个密钥，即 `ssh/sysupdate_ed25519`）。这条命令会根据命令文件生成该行，无需手工编辑，并把它追加到文件末尾：

```
printf 'restrict,command="%s" %s\n' "$(cat contrib/dock-owrtstatus.command)" "$(cat ssh/sysupdate_ed25519.pub)" | ssh root@<路由器> 'cat >> /etc/dropbear/authorized_keys'
```

2. 检查锁定是否生效。在 docker-updater 主机上，请求任何其他命令，结果仍应只是运行这次检查：

```
ssh -i ssh/sysupdate_ed25519 root@<路由器> id
```

它应打印以 `##v1` 和 `##release` 开头的内容，而不是用户 ID。其他任何命令、`scp` 或 shell 请求得到的都是同样的输出，不会得到命令提示符。

3. 在**系统**页的添加表单中选择 **OpenWrt 路由器**，把路由器添加为 `root@<路由器地址>`，SSH 端口 22。密钥挂载到容器中的方式与 Linux 步骤完全相同。

4. 可选：在路由器的防火墙中，只允许你的 docker-updater 主机访问路由器的 SSH。Dropbear 不支持其他 SSH 服务器所具有的 `from=` 选项，所以密钥这一行本身无法限制来源地址。

如果 docker-updater 的新版本修改了这条命令，卡片会提示（“incomplete reply … is the key's command line current?”）。请用重新生成的一行替换 `/etc/dropbear/authorized_keys` 中的旧行。

卡片显示的内容：

- `apk upgrade` 将要更改的软件包，附已安装版本和新版本，并提示更新请在路由器上安装。升级所需、但路由器尚未安装的软件包只显示其新版本。没有更新、重启或更新日志按钮，也没有“安全”标记：OpenWrt 不标注安全更新。
- 当 apk 自身有更新时会给出提示：它会先被安装，所以之后列表可能会变化。
- **检查系统**会让路由器刷新软件包列表，所以结果是最新的。无法访问软件包服务器、或其回答无法被完整读取的路由器会显示为离线，并说明原因。只有当 apk 的两个步骤都成功、且模拟中的每一步都被读懂时，docker-updater 才会显示“已是最新”。
- 每出现一组新的升级，就推送一次通知，与 Linux 机器相同。
- 逐个升级核心软件包可能让路由器处于只更新了一半的状态，而且路由器更新可能重启其网络。因此除非你添加下面的辅助脚本，否则它保持只读；而且任何更新都不会自动安装。

[↑ 返回目录](#目录)

### 从面板更新路由器（可选）

装有辅助脚本 `contrib/dock-owrt` 的路由器会多出**全部更新**和**重启**按钮，未装的路由器保持只读。更新从不自动进行，固件也从不安装。

1. 把脚本复制到路由器。`/etc/dropbear` 在固件升级后会保留：

```
ssh root@<路由器> 'cat > /etc/dropbear/dock-owrt' < contrib/dock-owrt
```

2. 让 docker-updater 的密钥指向它。下面的命令只替换该密钥所在的行，其他密钥不受影响：

```
k=$(cut -d' ' -f2 ssh/sysupdate_ed25519.pub)
printf 'restrict,command="/bin/sh /etc/dropbear/dock-owrt" %s\n' "$(cat ssh/sysupdate_ed25519.pub)" | ssh root@<路由器> "cd /etc/dropbear && { grep -vF '$k' authorized_keys; cat; } > keys.new && cat keys.new > authorized_keys && rm keys.new"
```

3. 验证锁是否生效。在 docker-updater 主机上运行 `ssh -i ssh/sysupdate_ed25519 root@<路由器> id`，应输出 `refused: unknown command`。

4. 点击**检查系统**，卡片上即会出现**全部更新**。

**全部更新**在路由器上依次执行：

1. 刷新软件包列表并重新计算升级内容。如果列表与你看到的不同、有软件包会被删除、降级或替换、内核会改变、apk 需要先升级自身，或某个软件包服务器无响应，则停止。
2. 检查剩余存储和内存，然后把路由器设置备份到 `/root/dock-owrt/`（保留最新三份）。备份失败就不安装。备份中包含密码和密钥，因此只保存在路由器上，仅 root 可读。它只能恢复设置（**系统 → 备份/升级**），不能恢复旧版本软件包。
3. 安装。更新在路由器上以独立会话运行，连接中断或网络重启都不会打断它。
4. 把原本关闭的服务重新关闭（升级可能打开无线接入点上的 DHCP 服务器），并删除新的 `.apk-new` 默认配置文件，不会应用它们。
5. 测试之前正常的功能是否仍然正常：出口路由、互联网、DNS、广告拦截、Mesh 链路、Wi-Fi 网络和主要服务。失败会显示在卡片上并发送通知。

卡片会说明本次更新是常规更新，还是涉及 Wi-Fi 或互联网连接。同一时间只有一台路由器在更新；设置**仅在以下路由器之后更新**后，一台路由器会等另一台更新并通过测试后才能更新，让次要的那台先行。

[↑ 返回目录](#目录)

### 多台路由器：安排更新顺序

有两台或更多路由器时，可以决定哪一台先更新，让有问题的更新先出现在影响最小的地方。在应当**等待**的那台路由器卡片上，把**仅在以下路由器之后更新**设为先更新的那台。在 Mesh 网络或带独立无线接入点的环境中，通常让子节点或接入点先更新，主路由器等待：即使先更新的那台出了问题，你的互联网连接仍然可用。

- 只要先更新的那台还有待安装的更新、无法访问，或上一次从面板进行的更新未通过，等待中的路由器的**全部更新**按钮就保持灰色。
- 更新失败后，修好路由器并点击**检查系统**：当没有待安装的更新、且更新前正常的功能全部恢复时，失败记录会清除，等待中的路由器随之解锁。如果某项是你有意移除的，请删除路由器上的 `/root/dock-owrt/unfinished`，或把**仅在以下路由器之后更新**改回 **—**。
- 可以把三台或更多串起来（第三台等第二台，第二台等第一台）。不允许形成循环。
- 无论是否设置顺序，同一时间只有一台路由器在更新。
- 顺序只适用于更新，不适用于**重启**。重启主路由器会使其后面的子节点断开，直到它恢复。
- 在 Mesh 子节点上，更新后的测试包括它的 Mesh 链路。更新在路由器本身运行，因此即使链路中断也会完成；但请准备好用网线访问该子节点的办法，以防链路没有恢复。

[↑ 返回目录](#目录)

### OpenWrt 密钥能做什么

- 使用状态命令时，无论客户端发送什么，它都只能运行这一条命令：命令从不读取客户端要求运行的内容。`restrict` 会关闭终端、端口转发、代理转发和 X11 转发；这已针对 Dropbear 测试过，上面的步骤会在你自己的路由器上再次检查。
- 这条命令只调用 apk 两次：一次把软件包列表刷新到 `/tmp` 中的私有缓存，一次带 `--simulate`。测试会检查它不能调用其他任何东西。它还固定了 `PATH`、使用私有的 `umask`，即使连接中断也会删除缓存。
- 它打印的所有内容都被视为不可信：名称和版本必须格式正确，错误信息中的 URL 只保留主机名，只有普通字符才会出现在页面上。
- 如果改用更新辅助脚本，同一密钥还可以安装待更新项和重启路由器，除此之外什么都不能做。请相应地保管好它。
- 它在路由器上以 root 运行；被盗的密钥可以反复请求检查（每次几秒钟、约 1.5 MB 内存）。如果在意这一点，请在路由器防火墙中把 SSH 限定为你的 docker-updater 主机。

[↑ 返回目录](#目录)


---

## 镜像拉取进度 API

`GET /api/pulls` 返回本应用发起且当前正在进行的所有镜像拉取，包括远程主机更新和自更新。它与其他 API 使用相同的会话鉴权（启用鉴权时请先登录）。更新期间可以轮询此接口：

```json
{
  "pulls": [
    {
      "id": "web",
      "image": "nginx:latest",
      "container": "web",
      "host_id": "local",
      "started_at": "2026-10-16T17:00:00Z",
      "progress_bytes": 5242880,
      "total_bytes": 10485760,
      "percent_complete": 50.0,
      "total_estimated": false,
      "phase": "downloading",
      "layers_done": 3,
      "layers_total": 8
    }
  ]
}
```

`progress_bytes` 汇总 Docker 为每个镜像层报告的最新下载字节数，不会重复累加进度事件或解压字节。已缓存的层需要下载零字节。Docker 只有在某一层开始下载时才会报告它的大小，而且一次只下载几层，所以事件流要等到最后一层开始才能给出总量——对大型镜像来说，这已经是传输过程的一半以上。为避免进度条长时间空白，`total_bytes` 起初使用更新检查已从镜像仓库算出的压缩下载大小（只包含本机没有的层），此时 `total_estimated` 为 `true`；一旦 Docker 报告了所有层，事件流自己的总量会取而代之，`total_estimated` 变为 `false`。在其为 `true` 期间，`percent_complete` 不会超过 99，因此估算值不会宣称下载已完成。如果没有估算值——该容器尚未检查过、无法读取镜像仓库，或镜像已因其他容器先拉取了同一标签而存在于本机——则在 Docker 报告所有层之前，`total_bytes` 和 `percent_complete` 为 `null`（已是最新的镜像不会报告任何层）。完全缓存的拉取可能显示总量零字节且进度为 100%，若 Docker 不报告层信息则仍为未知。100% 仅表示已报告的下载字节完成，不代表解压或容器重建已完成。`phase` 说明当前实际所处的阶段：`starting`（Docker 尚未报告任何层）、`downloading`（至少还有一层在排队或下载中）、`extracting`（已无内容需要下载，但仍在解压各层）、`finishing`（所有层均已完成，或镜像本来就是最新的）。解压大型镜像可能比下载耗时长得多，因此在较慢的磁盘上，条目可能在 `extracting` 阶段以 100% 停留数分钟。解压没有字节数可统计，所以 `layers_done` 和 `layers_total` 给出了唯一真实的进度：Docker 目前已报告的各层中，有多少已完全解压（本机已有的层视为已完成）。下载过程中 `layers_total` 仍可能增加，因此只有当 `phase` 为 `extracting` 时它才有意义；面板此时显示为“正在解压镜像 · 已完成 3 / 8 层”。某一个大层可能占去大部分时间，所以临近结束时该计数可能会停留一阵子。

拉取在 Docker 请求开始前出现，在流结束、失败或取消后立即移除，不会保留到容器重建阶段。没有进行中的拉取时返回 `{"pulls": []}`。本地主机的 ID 为容器名，远程主机为 `host_id:container`；同一镜像的不同更新会分别列出。跟踪数据仅保存在本应用进程的内存中，重启后清空，不包含其他工具或直接执行 Docker 命令发起的拉取。面板上的更新卡片使用同一个接口来显示实时下载状态。同时运行多个更新时，Docker 在所有更新之间一次只下载几个镜像层，因此部分更新可能停在 0%，直到有空位——这是在排队，不是卡住。

[↑ 返回目录](#目录)

---

## 备份与回滚

docker-updater 为每次更新提供两层安全保护。

[↑ 返回目录](#目录)

### 失败时自动回滚（始终启用）

docker-updater 会在停止容器前准备新容器的配置。如果停止、重命名、重建或验证失败，它会尝试恢复原容器及其重启策略。更新成功前会保留已验证的旧备份。如果 Docker 无法连接或名称被占用，请查看更新日志，确认是否需要手动恢复。

[↑ 返回目录](#目录)

### 为“启动正常但实际有问题”的更新保留备份（可选）

有些新镜像看似启动完全正常，但过一段时间后才会发现实际问题，例如功能回归、错误发布、默认值变化或端口被移除。上面的自动回滚无法发现这些问题，因为从 Docker 的角度看，容器已经成功启动。

为了进一步降低风险，可以在**设置**标签页启用**更新成功后保留备份**。启用后，更新“成功”时不会立即删除旧容器，而是将其保持停止状态并保留指定时间，默认 24 小时。如果之后发现问题，打开**备份**标签页并点击**回滚**，即可立刻恢复旧版本，即使此前的更新被判定为成功。如果提前确认不再需要备份，可以点击**删除备份**释放磁盘空间。

新备份会记录 Docker 容器 ID。回滚、删除或到期清理前，必须确认备份身份且容器已停止。旧版 Compose 副本可通过备份标签和记录验证。旧备份缺少 ID 时，请打开“备份 → 核实备份”，先在 Docker 中核对镜像和完整 ID。确认后会关联该容器，允许回滚和定时清理。已过期的备份会重新计算保留期。无法验证的 `{name}_old` 会阻止该服务继续更新。

备份容器创建后会立即把重启策略设为 `no`，避免主机重启时正式容器和备份同时启动，从而造成端口冲突或重复进程。原始重启策略会被保存，并在回滚时自动恢复。

[↑ 返回目录](#目录)

### ⚠️ 回滚只恢复容器，不恢复数据

回滚会把容器恢复为上一版本的镜像和配置，但**不会**还原容器卷或绑定挂载中的任何内容——这些位置会保留新版本写入的所有数据。

这对于首次启动时会迁移数据的应用尤为重要。Homarr、Sonarr/Radarr、Immich、Nextcloud 等许多应用会就地升级其数据库结构，因此在此之后回滚，旧版本可能无法启动：它读不了新版本已经转换过的数据。

- **更新这类应用之前，请先备份其数据**——停止应用后复制其数据目录，或使用应用自带的备份功能。docker-updater 无法安全地替你完成这一步，因为在应用运行时复制正在使用的数据库，可能得到损坏的副本。
- **如果回滚后应用无法启动**，请从该备份恢复数据，然后再次启动。

**回滚**对话框会列出不会被还原的可写挂载，让你在确认之前清楚了解风险。

[↑ 返回目录](#目录)

### 启动恢复

本地更新和回滚会在停止容器之前记录原容器 ID、运行状态、重启策略和临时名称。如果操作中断，且服务名称空闲或仍属于原容器，就可以恢复该容器。操作之前已停止的服务会保持停止。

如果 Docker 创建了替换容器但响应丢失，恢复程序会先核实原容器 ID，只移除操作标签匹配且从未启动的替换容器。遇到其他名称冲突时，请打开“备份 → 检查恢复操作”。先在 Docker 中核对 ID，再决定保留运行中的替换容器或重试恢复原容器。请在 Docker 中另行检查使用临时名称的早期备份。已停止服务的备份仍会显示，无需启动服务。远程主机上的操作中断后，请手动检查。

自身更新使用辅助容器和临时监控容器。监控容器禁用网络，使用 Docker 套接字，并在数据挂载可用时与辅助容器共享该挂载。辅助容器意外退出时，监控容器可尝试恢复原更新程序。如果 Docker 本身停止运行，请手动检查容器。自身升级时，辅助容器可保留已停止但未经核实的旧备份，另用新名称保存备份。移除旧备份前请先在 Docker 中核对。

[↑ 返回目录](#目录)

---

## 更新说明查看器

待更新和已暂缓的容器卡片会显示**更新说明**按钮，从 GitHub Releases API 获取最近 5 个 Release，并使用基础 Markdown 格式内嵌显示。识别分为三个层级：

1. **OCI 来源标签** — 使用 `org.opencontainers.image.source` 标签指向 GitHub 仓库的镜像可自动工作。大多数维护良好的镜像都包含此标签，例如 Home Assistant、Homarr、Vaultwarden、Calibre-Web 和所有 LinuxServer 镜像。
2. **GHCR 镜像** — 托管在 `ghcr.io` 的任何镜像，例如 `ghcr.io/owner/repo:tag`，都会自动识别，因为 GHCR 名称可以直接映射到 GitHub 仓库。
3. **手动覆盖** — 其它镜像会显示“设置更新说明来源…”链接。点击后会打开弹窗，并根据镜像名称预填推测的 GitHub URL，例如 `owner/image` → `github.com/owner/image`，官方镜像 `redis` → `github.com/redis/redis`。确认或修正后保存，“更新说明”按钮会立即替换原提示，URL 会持久化到 `data/state.json`。

[↑ 返回目录](#目录)

---

## 从源码构建

如果希望进行开发或运行尚未提交的最新改动：

```bash
git clone https://github.com/liquidguru/docker-updater.git
cd docker-updater
mkdir -p data
docker compose up -d   # 使用仓库中的 build: . Compose 配置
```

提交 PR 前请先运行测试：

```bash
python -m unittest discover -s tests -v
node --check static/i18n.js
```

[↑ 返回目录](#目录)

---

## 替换 Watchtower

如果正在使用 Watchtower，请先确认 docker-updater 工作正常，然后停止并删除 Watchtower：

```bash
docker stop watchtower
docker rm watchtower
```

[↑ 返回目录](#目录)

---

## 注意事项

- **Docker Compose 栈**：更新通过 Docker SDK 重建单个容器，不会修改容器对应的 `docker-compose.yml`。之后再次运行 `docker compose up` 仍可正常工作（它会发现容器已过期并重建），但 Compose 文件中的镜像标签不会被修改。为回滚保留的备份是一个**不带 Compose 标签**的已停止副本：Compose 依据这些标签查找服务的容器，带标签的备份会使 `docker compose up` 重建了运行中的容器却不启动它（issue #39，已在 v1.18.2 修复）。代价是：回滚后得到的容器就是这个副本，Compose 不再识别它。回滚日志会说明处理方法：在 compose 文件中固定为之前的镜像，删除该容器（`docker rm -f <名称>`），再运行 `docker compose up -d`。可以选择在更新后**重启**同一栈的其它成员，使它们重新获取新容器的 IP（设置 → *更新后重启同一 Compose 栈的其它容器*）。
- **命名卷**：自动保留。绑定挂载（`HostConfig.Binds`）和命名卷/`--mount` 卷（`HostConfig.Mounts`，Compose 在此保存挂载）都会在重建时重新连接。
- **重建时保留的设置**：自 v1.16.3 起，重建会复制 Docker 为该容器报告的完整主机配置（资源限制、GPU/设备请求、日志选项、ulimits、sysctls、只读根文件系统（`read-only`）、`--init`、`shm-size`、附加用户组、非默认 runtime 等），只有挂载、端口、网络和重启策略由 docker-updater 自行设置。终端和 stdin 标志，以及停止信号和超时也会沿用。**不会**沿用的：覆盖镜像自带检查的容器级 `healthcheck`。更早的版本只复制固定列表，其余设置在每次更新时都会丢失，例如需要 GPU 的容器更新后可能无法启动。
- **没有仓库摘要的镜像**：离线导入的镜像和本地构建的镜像都可能有标签但没有 `RepoDigests`，程序无法区分。其容器默认显示在**未检查**页，原因为“本地构建或导入的镜像，没有仓库摘要”，不会查询仓库，也不会提供“更新”按钮。远程主机在下次成功扫描后会通过缓存显示相同信息，刷新面板不会连接远程主机。开启**设置 → 同时检查没有仓库摘要的镜像（离线导入或本地构建）**（或设置 `CHECK_IMAGES_WITHOUT_DIGEST=true` 作为初始默认值）后，会将镜像 ID 与仓库中相同平台的镜像进行比较；在设置中保存的选择优先。这会增加仓库查询，且**也会检查本地构建的镜像**：本地构建若与公共镜像同名，可能被标记为可更新，点击**更新**会将其替换为仓库镜像。关闭此选项会将这些容器移回“未检查”，即使之前的检查发现了更新。传输镜像时请保留原始仓库标签；仅本地存在的标签或无法访问的仓库会保持未检查状态。检查本身不会拉取镜像。
- **被外部拉取遗留的镜像**：如果其它工具或手动执行的 `docker pull` 拉取了容器正在使用的标签，标签会指向新镜像，而容器仍在运行旧镜像。根据镜像存储方式的不同，这个遗留镜像可能既没有标签也没有摘要。此时 docker-updater 会改为比较镜像 ID，因此容器仍会被正常标记，而不会被悄悄忽略。
- **私有镜像仓库**：支持匿名和 Bearer Token 镜像仓库，以及已认证的 Docker Hub（参见 [Docker Hub 速率限制](#docker-hub-速率限制)）。暂不支持为其他镜像仓库配置凭据 —— 如有需要，请提交 issue 并说明是哪个仓库。
- **新版本破坏性变更**：docker-updater 会保留容器原有的环境变量，但无法判断新镜像版本是否增加了新的必需环境变量。如果容器因此*崩溃*，会被检测到并自动回滚；但如果镜像能够正常启动、只是在应用层出现问题，则仍会通过健康检查，因此请查看镜像 Release Notes，确认是否新增了必需环境变量。
- **回滚不会恢复数据**：回滚会恢复容器和镜像，但卷和绑定挂载会保留新版本写入的内容。如果新版本在首次启动时迁移了数据，旧版本可能根本无法启动。更新会迁移数据的应用之前，请先备份其数据，详见[备份与回滚](#备份与回滚)。
- **健康检查较为表层**：判断新容器是否正常，依据的是它的 Docker 状态（以及镜像自带的 HEALTHCHECK，如果有的话），而不是测试你的服务是否真正可用。一个进程正常运行、但持续返回错误的容器，与健康容器无法区分。如果镜像的健康检查需要较长时间才能通过（大多需要 10–60 秒，而更新过程只观察几秒钟），更新仍会生效，旧容器会暂时保留，直到健康检查通过后再删除；如果报告 `unhealthy`，则保留备份，方便你回滚。
- **Host 网络模式**：使用 `--network host` 的容器可以正确重建，此类容器会跳过网络重新连接步骤。
- **备份保留与磁盘空间**：启用备份保留后，每个备份都会保留一个已停止容器及旧镜像层，直到备份过期或在“备份”标签页中手动删除。磁盘空间有限时，请缩短保留时间，或在确认更新稳定后及时删除备份。另需注意：当新容器的健康状态无法确认时，**即使关闭了备份保留**，旧容器仍会被保留 —— 这是有意为之，以便始终有回退路径 —— 因此偶尔会出现你并未主动要求的 `_old` 容器。它会显示在“备份”标签页中，并按正常的过期时间清理。

[↑ 返回目录](#目录)

---

## 许可证

[MIT](LICENSE)。如需报告安全问题，请参阅 [SECURITY.md](SECURITY.md)。

[↑ 返回目录](#目录)

## 致谢

由 [liquidguru](https://github.com/liquidguru) 开发，并使用 AI 编程工具（Anthropic Claude 和 Codex）辅助。所有改动在发布前都会经过审核和测试；由 AI 辅助完成的提交会带有 `Co-Authored-By` 尾注。

[↑ 返回目录](#目录)
