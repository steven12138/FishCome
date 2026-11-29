# wxkit：Linux 微信驱动库

`src/wxkit/` 把 Linux 微信 4.1.13（`wechat-universal-bwrap`）变成可编程的：沙盒客户端、收发消息、媒体解密、登录二维码、Bot API 和 HTTP 服务。它不依赖 Twin，其他 bot 也能直接用；Twin 的微信通道只是它的一个使用者。

> 原生偏移绑定 4.1.13.29 的 Build ID，版本不符会拒绝运行。需要 `gdb`、`sqlcipher`、`bubblewrap`；二维码渲染用 `qrencode`。

## 沙盒微信

用系统装的 `wechat-universal` 启动器（bwrap）再开一个微信，登录另一个账号。主号照常自己用，沙盒完全交给 bot。

```sh
uv run wxkit sandbox start agent                       # 常驻 supervisor，幂等；bot 重启不影响它
uv run wxkit --instance sandbox:agent login --watch    # 终端显示二维码
uv run wxkit --instance sandbox:agent login --click    # 记住的账号：替你点 "Log In"（--switch 换账号）
uv run wxkit sandbox status agent                      # 进程、登录账号、缺哪些密钥
uv run wxkit sandbox stop agent
```

- **目录映射**：`~/.local/share/wxkit/sandboxes/<名字>/data/home` → 沙盒内 `$HOME`；`data/xwechat_files` 和 `share/` 映射到同一路径；只有 `wxkit sandbox config <名字> --bind <路径>` 加的目录会额外映射。主机的 `~/.config/wechat-universal/binds.list` **不使用**（里面常有 `~/Documents`，沙盒能借此读到主号数据）。
- **私有 D-Bus**：默认给沙盒起独立的会话总线——不出现托盘图标，通知不混进主机。总线的 servicedir 里过滤掉了 `org.freedesktop.portal.*`：xdg-desktop-portal 被非 flatpak 的 bwrap 客户端拉起后会空转吃满一个核。要用输入法时 `wxkit sandbox config agent --dbus host --ime fcitx` 后重启沙盒。
- **实例区分**：沙盒进程带 `WXKIT_INSTANCE=<名字>`，主号进程没有；账号目录取自该进程实际打开的数据库，且必须在实例自己的数据目录下。每个实例有自己的密钥文件，两个微信同时开也不会连错账号。
- **数据库密钥**：只在登录打开数据库的瞬间存在（SQLCipher 存一份 XOR 遮蔽的副本，派生出页密钥后立刻清掉）。supervisor 从微信启动起就在 `sqlcipher_cipher_ctx_key_derive` 下断点，取出口令、去掉遮蔽，用该库第 1 页的 HMAC 验证后写入密钥文件；登录时所有库一次拿齐，然后自动脱开。断点挂着时其他 gdb 操作排队。`status` 里 `keys.missing` 不为空就重启沙盒、重新登录一次。
- 不用 supervisor 的客户端（比如主号）：停在登录界面，`uv run wxkit keys --instance host --trap 300 --click`。

## 原生收发（`native.py`）

- **读**：先读 `session.db` 的游标；只有会话出现新消息才打开它、读原生消息模型的尾部（只读进程内存）。每行带真实发言人（群里是成员 wxid）、群昵称、类型、时间、引用、媒体信息。显示顺序和 `local_id` 可能不一致（新好友的招呼语、重登后补拉的离线消息），读取会越过游标多看 40 行再按 id 排序。
- **发**：gdb 附着主线程 → 选中会话 → 写草稿 → 校验草稿和发送按钮 → 点击 → 用原生行和 session.db 双重确认回执。文字超过 150 字自动拆条；图片先复制到实例的 `xwechat_files/` 下再按粘贴方式发。
- **新鲜度**：发送时可带 `seen_id`，发送前后检查之后有没有别人的新行，有就抛 `StaleReply`，由上层决定怎么办。
- **不抢焦点**：只在微信处于后台时操作；选会话若短暂把窗口带到前台，立即还给原来的窗口。微信在前台（有人在用）时发送暂停。
- **串行**：同一客户端的原生操作经 `_client_queue` 排队。

## 媒体（`media.py`）

- **图片**：`msg/attach/<md5(chat)>/<YYYY-MM>/Img/<md5>{_h,,_t}.dat`，V2 容器（AES-128-ECB + 明文段 + XOR 尾）。密钥由 `kvcomm/key_<code>_*` 文件名推出，用真缩略图解出图片头验证后才采用，不猜。
- **表情**：按 `<emoji>` XML 里的 `cdnurl` / `encrypturl + aeskey` 下载（与客户端相同的地址），校验 md5 后缓存；动图可拼帧。
- **视频**：`msg/video/<YYYY-MM>/<md5>.mp4` 和缩略图。
- 解码结果按 md5 缓存，同一张表情只下载一次。

## 作为库（Wechaty / itchat 风格）

```python
from wxkit import Bot, MessageType

bot = Bot("sandbox:agent")                 # 或 "host"

@bot.on("scan")
def scan(qrcode, status, data): print(data.ascii())

@bot.on("message")
async def on_message(msg):
    if msg.self(): return
    if msg.type() == MessageType.Image:
        (await msg.to_image().hd()).to_file("/tmp/pics/")
    elif msg.text() == "ding":
        await msg.say("dong")

@bot.msg_register(MessageType.Text, is_group_chat=True)    # itchat 风格：返回值即回复
def group(msg): return "收到" if msg.mention_self() else None

bot.run()
```

- `Bot`：`on(scan|login|logout|ready|message|error|heartbeat)`、`start/stop/run`、`user_self()`、`Contact.find/find_all`、`Room.find(topic=)`、`find(名字或 id)`、`say(to, 文字或 FileBox)`、`chats()`、`messages(chat)`；itchat 别名 `search_friends`、`get_friends`、`get_chatrooms`、`get_mps`、`send`、`send_image`。
- `Message`：`talker() room() listener() text() type() self() mention_self() quote() date() age() say() to_image().hd()/thumbnail() to_file_box() download(path) to_dict()`。
- 名片和非图片文件暂不支持发送。

## HTTP + SSE 服务

```sh
uv run wxkit serve --instance sandbox:agent --port 8790 --token 你的密钥
```

| 接口 | 作用 |
|---|---|
| `GET /` | 登录页：二维码和状态，自动刷新 |
| `GET /status`、`GET /login/qr`、`GET /login/qr.png` | 登录状态和二维码 |
| `POST /login/confirm`、`POST /login/switch` | 记住的账号：点 Log In / 换账号 |
| `GET /events` | SSE：scan、login、logout、ready、message、error |
| `GET /contacts?q=`、`GET /rooms?q=`、`GET /chats` | 联系人、群、会话列表 |
| `GET /chats/{id}/messages?limit=&after=` | 客户端已加载的消息 |
| `GET /media/{chat}/{msg_id}?quality=hd\|thumb` | 图片、视频、表情或文件原件 |
| `POST /send` `{to, text}`、`POST /send/image` `{to, path}` 或 multipart | 发送 |

## 其他命令

```sh
uv run wxkit check --instance sandbox:agent     # 进程、账号、密钥、原生对象
uv run wxkit chats|contacts --instance ...      # 会话列表 / 联系人
uv run wxkit send --to 名字 --text 你好 [--image 路径]
uv run wxkit watch --instance ...               # 打印收到的消息
```

完整历史导入（需要 `message_N.db` 的密钥）：`uv run twin import-wechat-db [--chat 名字 --per-chat 5000]`，沿用原生 `local_id` 作为消息 id，与实时通道一致，重复导入不重复。
