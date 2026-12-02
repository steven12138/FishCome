# 部署 Twin（容器，全部在一个里面）

一个容器里包含：微信 4.1.13.29（画在虚拟屏幕 Xvfb 上，需要时才从控制台开启 noVNC）、wxkit、Twin 桥（同时提供控制台，`console/web`）、无头 Chromium（Playwright）、SearXNG。数据都在 `/data` 一个卷里，端口只绑定宿主机的 127.0.0.1。

## 构建

仓库通过 Git LFS 保存微信 4.1.13.29 官方 `.deb`，普通 Git 保存 AUR 兼容库源码。克隆机需安装 `git-lfs` 并运行 `git lfs pull`；构建脚本会校验 SHA-256，不需要本机安装微信，也不会重新下载微信。镜像另从固定提交编译 SQLCipher 4.18.0（Debian Bookworm 自带的 3.x 无法读取微信数据库）：

来源：[腾讯官方 Linux 安装包](https://dldir1v6.qq.com/weixin/Universal/Linux/WeChatLinux_x86_64.deb)、[AUR wechat-universal-bwrap](https://aur.archlinux.org/packages/wechat-universal-bwrap)（固定提交 `a3596bd`）。

```sh
git lfs pull                  # 确认 .deb 已从 LFS 下载
deploy/build.sh docker        # 使用 dist/ 构建 localhost/twin:latest（控制台在镜像里编译）；Podman 用 deploy/build.sh podman
```

增量更新：`deploy/update.sh`（或 `deploy/update.sh docker`）。无新提交且镜像存在时直接退出；有更新时只调用一次构建，复用未变化的镜像层。若镜像和 Compose 配置均未变化，则不重启容器。需要手动重新检查构建缓存时用 `deploy/update.sh --rebuild`。只对干净的工作区执行，不会覆盖本地改动。`build.sh` 不下载微信，但首次构建镜像的 Debian/Python/Node 等依赖仍需网络或预先缓存的镜像与包。

要搬到别的服务器：`docker save localhost/twin:latest | zstd > twin.tar.zst`，拷过去后执行 `zstd -d < twin.tar.zst | docker load`（Podman 同理）。

## 运行

```sh
cd deploy
docker compose up -d
# Podman：systemctl --user enable --now podman.socket（podman compose 用 Docker Compose provider 时需要），然后 podman compose up -d
```

- 第一次打开控制台会出现设置向导（新部署从 `profiles/starter` 开始；`TWIN_PROFILE_TEMPLATE=sandbox-agent` 则用大肥鱼）。
- 密钥：DeepSeek 密钥、Telegram 应用密钥都能在控制台里填（存在 `twin-data` 卷里）。也可以写进 `../.env`，它会以只读方式挂成 profile 的 `.env`，优先于控制台里填的；用别的文件就设 `TWIN_ENV_FILE`。`.env` 必须存在（可以是空文件），否则 compose 会建一个同名目录。
- 服务器上用 SSH 隧道：`ssh -L 8768:127.0.0.1:8768 -L 6080:127.0.0.1:6080 服务器`
- 控制台：http://localhost:8768/。
  - 「微信」页：登录二维码、启动/停止/重启、虚拟屏幕截图，以及按需开启的 noVNC 远程操作。关闭面板或页面后会停止 VNC；断线最多 30 秒自动停止。开启远程操作不必重启微信。
  - 「设置 › 模型与 API」：内置服务的状态和模型，添加 OpenAI 兼容服务。
  - 「Telegram」页：应用密钥、登录、自动回复和新闻频道。
- VNC 和 noVNC 默认不运行。在「微信」页点「开启远程操作」才启动；需要密码就设 `WXKIT_VNC_PASSWORD`。端口仍只映射到宿主机回环地址。
- 微信通道首次接入时会读取最近 30 个范围内会话各最多 20 条已加载消息作历史记录；旧消息只入库，不自动回复。连接失败会在控制台弹出错误提示。

## 命令行

```sh
docker exec -it twin twin-entrypoint status
docker exec -it twin twin-entrypoint wxkit login --instance sandbox:agent --watch   # 终端里显示二维码
docker exec -it twin twin-entrypoint wxkit sandbox restart agent
docker exec -it twin twin-entrypoint wxkit sandbox screenshot agent --out /data/screen.png
docker exec -it twin twin-entrypoint wxkit send --instance sandbox:agent --to 名字 --text 你好
docker exec -it twin tail -f /data/logs/bridge.log
```

## 设备标识

微信会把下面这些当作"这台设备"：

- machine-id：每个部署第一次启动时随机生成，存在 `/data/device/machine-id`，之后一直不变。不会复制别人的。
- 主机名：`TWIN_HOSTNAME`，默认 `archlinux`。
- 系统名：`/data/device/os-release`，默认是 Arch Linux 那份（和原来桌面上的沙盒一样）。设 `TWIN_OS_RELEASE=debian` 则显示真实的 Debian。
- 网卡：compose 用一个空卷盖住 `/sys/class/net`，微信看不到网卡和 MAC（桌面上的 bubblewrap 沙盒也看不到）。

别删 `twin-data` 卷：里面有登录状态、数据库密钥和这个 machine-id，删了就要重新扫码，而且会被当成一台新设备。

## 不用容器（Debian / Ubuntu 主机）

`scripts/install-debian.sh --vnc`：安装依赖、微信包和 Python 环境；没有桌面时，微信自动画在虚拟屏幕上。
