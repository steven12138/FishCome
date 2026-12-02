# 部署 Twin（容器，全部在一个里面）

一个容器里包含：微信 4.1.13.29（画在虚拟屏幕 Xvfb 上，可以用 noVNC 在网页里看和操作）、wxkit、Twin 桥、控制台（Open WebUI + Twin 前端）、无头 Chromium（Playwright）、SearXNG。数据都在 `/data` 一个卷里，端口只绑定宿主机的 127.0.0.1。

## 构建

在一台装着已验证微信（`/opt/wechat-universal`，4.1.13.29）的机器上：

```sh
scripts/build-webui.sh        # 控制台前端（Twin fork），产物在 ~/Documents/ddd/open-webui/build
deploy/build.sh               # 打包微信 → dist/，复制前端 → dist/webui-build，构建 localhost/twin:latest
```

要搬到别的服务器：`podman save localhost/twin:latest | zstd > twin.tar.zst`，拷过去后执行 `zstd -d < twin.tar.zst | podman load`。

## 运行

```sh
cd deploy
podman compose up -d          # 或 docker compose up -d
```

- 密钥：`../.env` 会挂成容器里 profile 的 `.env`（`DEEPSEEK_API_KEY=…`，Telegram 的 `id=` / `hash=`）。用别的文件就设 `TWIN_ENV_FILE`。
- 服务器上用 SSH 隧道：`ssh -L 3001:127.0.0.1:3001 -L 8768:127.0.0.1:8768 -L 6080:127.0.0.1:6080 服务器`
- 控制台：http://localhost:3001/twin。
  - 「微信」页：登录二维码、启动/停止/重启、虚拟屏幕（noVNC）。
  - 「设置 › 模型与 API」：添加 OpenAI 兼容服务。
- noVNC 直接打开：http://localhost:6080/vnc.html。VNC 默认没有密码（只在本机回环上），需要密码就设 `WXKIT_VNC_PASSWORD`。

## 命令行

```sh
podman exec -it twin twin-entrypoint status
podman exec -it twin twin-entrypoint wxkit login --instance sandbox:agent --watch   # 终端里显示二维码
podman exec -it twin twin-entrypoint wxkit sandbox restart agent
podman exec -it twin twin-entrypoint wxkit sandbox screenshot agent --out /data/screen.png
podman exec -it twin twin-entrypoint wxkit send --instance sandbox:agent --to 名字 --text 你好
podman exec -it twin tail -f /data/logs/bridge.log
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
