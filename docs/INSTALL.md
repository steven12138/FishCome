# 安装

[← 返回 README](../README.md) · [安装](INSTALL.md) · [使用指南](GUIDE.md) · [微信通道](WECHAT.md) · [开发](DEVELOPMENT.md) · [架构](ARCHITECTURE.md)


**推荐用 Docker**：一个容器里装好微信（虚拟屏幕）、桥和控制台、浏览器和搜索，不用在本机装微信，也碰不到你自己的微信。要直接跑在桌面上，见后面的「本机安装」。

微信必须是 **4.1.13.29**：wxkit 读数据库、点按钮用的原生偏移只在这个版本上验证过。仓库用 Git LFS 带着官方 `.deb`，构建时校验 SHA-256。

## Docker（推荐）

需要：Docker（带 compose 插件）、git、git-lfs。

```sh
git clone --recurse-submodules https://github.com/steven12138/FishCome.git twin && cd twin
git lfs pull                            # 拉下微信 .deb（不是 LFS 指针才对）
cp .env.example .env                    # 可以空着：密钥都能在控制台里填
deploy/build.sh docker                  # 构建 localhost/twin:latest（约 3.3 GB，第一次要几分钟）
cd deploy && docker compose up -d
```

打开 http://localhost:8768/ ，第一次会出现**设置向导**：起名字和人设 → 选模型（填 DeepSeek 密钥就能用）→ 用小号扫码登录微信 → 选回复方式。

- 数据都在 `twin-data` 卷里（登录状态、数据库密钥、聊天记录）；每个部署有自己随机生成的 machine-id。
- 端口只开在本机回环：8768 控制台和接口，6080 网页 VNC，5900 VNC。服务器上用隧道：`ssh -L 8768:127.0.0.1:8768 -L 6080:127.0.0.1:6080 服务器`。
- 用 Podman 也行：`deploy/build.sh podman`，然后 `podman compose up -d`。
- 更新：`deploy/update.sh docker`（没新提交就什么都不做；镜像没变就不重启容器）。
- 想直接用仓库自带的「大肥鱼」人格而不是空白 starter：第一次启动前设 `TWIN_PROFILE_TEMPLATE=sandbox-agent`。

更多（命令行、设备标识、搬到别的机器）见 [deploy/README.md](../deploy/README.md)。

## 第一次启动

向导走完就能用。之后常用的：

1. **模型**：「设置 › 模型与 API」里内置了 DeepSeek、ChatGPT 订阅（HTTP）、Codex CLI、Claude Code CLI，绿点表示能用；别的 OpenAI 兼容服务也加在这里。ChatGPT 订阅要先在本机 `codex login`，容器里把 `~/.codex` 挂进去（compose 里有注释）。
2. **微信**：「微信」页有二维码、启动/停止和虚拟屏幕；默认每 4 秒截图，可以关掉省资源。第一次登录后会把最近 30 个会话的消息读进来当历史，只记录不回复。
3. **主人身份**：「设置 › 基本」里填你自己的 wxid 和群昵称。
4. **预览模式**：默认只出草稿，你批准才发。顶栏可以切成自动发送，也可以在会话里单独给某个对话开自动。
5. **可选**：
   - 「Telegram」页：照着页面填 my.telegram.org 的应用密钥、手机号登录，再开自动回复和新闻频道。
   - 「主动」页决定它能在哪些聊天主动开话题。

## 本机安装（进阶）

| 方式 | 适合 | 微信画在哪 |
|---|---|---|
| Arch 桌面 | 你自己的电脑，有 Wayland/X11 桌面 | 桌面窗口（也可以改成虚拟屏幕） |
| Debian / Ubuntu 主机 | 服务器或没有 AUR 的机器 | 没有桌面时自动用虚拟屏幕，网页 VNC 可看 |

本机安装默认用 `profiles/sandbox-agent`（大肥鱼）。想从空白开始：`cp profiles/starter/config.default.toml profiles/sandbox-agent/config.toml`，打开控制台就会出现设置向导。

### Arch 桌面

```sh
sudo pacman -S --needed git podman gdb bubblewrap nodejs npm qrencode zbar
paru -S wechat-universal-bwrap          # 微信 4.1.13.29（AUR）
git clone --recurse-submodules https://github.com/steven12138/FishCome.git twin && cd twin
uv sync --locked
(cd console/web && npm install && npm run build)
cp .env.example .env
TWIN_CONTAINER_ENGINE=podman scripts/twin-browser.sh build   # 浏览器容器（可选，读网页用）
scripts/agent.sh start
```

打开 http://127.0.0.1:8768/ 。

AUR 上的 `wechat-universal-bwrap` 可能已经升级到更新的版本。装完用 `readelf -n /opt/wechat-universal/wechat | grep 'Build ID'` 核对，应当是 `893653acb7746a5fc008abacf6aa380b7c26398d`；不对的话，用别处打包的 4.1.13.29 包解压到 `/`（`sudo tar --zstd -C / -xf dist/wechat-universal-*.tar.zst`，包用 `scripts/pack-wechat.sh` 从装好的机器打）。

### Debian 12+ / Ubuntu 22.04+

```sh
git clone --recurse-submodules https://github.com/steven12138/FishCome.git twin && cd twin
# 把 pack-wechat.sh 打出来的包放进 dist/
scripts/install-debian.sh --vnc
```

脚本会做这些事：
- 装依赖：bubblewrap、Xvfb、x11vnc/noVNC、gdb、微信要的库、中文字体、podman，以及沙盒 Python 联网用的 passt。
- 把微信装到 `/opt/wechat-universal`。
- 装 uv 和 Python 依赖。
- 设置小号沙盒（加了 `--vnc` 就同时开 VNC 5900 和网页 VNC 6080）。
- 检查 user namespace 和 ptrace 能不能用：Ubuntu 24.04 默认限制 user namespace，脚本会告诉你要改哪个 sysctl。

然后按 Arch 的最后几步走：构建控制台、`scripts/agent.sh start`。没有桌面时，微信自动画在虚拟屏幕上。

### 更新

```sh
git pull && git submodule update --init && uv sync --locked && (cd console/web && npm install && npm run build)
scripts/agent.sh reload                 # 只重启桥；微信不动
```


## 在容器里用 ChatGPT 订阅

主循环和画图可以走 ChatGPT 订阅（codex_http），它读 Codex 登录留下的 `~/.codex/auth.json`。容器默认挂一个空卷，所以用不上订阅，全程走 DeepSeek 等按量服务。共享本机的登录：

```sh
cd deploy
TWIN_CODEX_HOME=$HOME/.codex docker compose up -d   # 或者把 TWIN_CODEX_HOME=… 写进 deploy/.env
```

- 挂的是整个目录、可写：令牌刷新时会原子替换 `auth.json`，旁边的锁文件让本机的 codex 和容器不会同时刷新。只挂单个文件的话，替换后本机看不到新令牌。
- 容器以 root 刷新时会保持文件属于本机用户，本机的 codex 照常能读。
- 镜像里没有 `codex` / `claude` 命令，所以「Codex CLI」「Claude Code CLI」两个服务只在本机安装时可用。
