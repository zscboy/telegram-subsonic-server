# Telegram Subsonic 服务器（个人版）

它把你自己创建、没有公开用户名的 Telegram 私有广播频道，模拟成一个 Navidrome/Subsonic 音乐服务器。Windows foobar2000 装 foo_navidrome 后，可以直接浏览全部艺人、专辑和曲目；同一进程、同一端口还有网页界面，浏览器也能登录浏览和播放。两者共用同一份 SQLite、Telegram session 和原字节流，不用再开旧网页音乐站。点歌时服务器才从 Telegram 分块拉原始文件并转发。**不长期保存音频、不转码，也没有多用户、邀请或分享。**一个频道按一张专辑处理。

默认端口 **4533**（Navidrome 常用端口），和旧网页音乐站的 8765 不冲突；systemd 服务名是 `telegram-subsonic-server`，也和旧站不同。

## 最短安装（复用旧站，推荐）

旧站已经登录并扫描过时，不必重扫。先停旧站或至少确认两个程序不会同时用同一份 session，然后：

```bash
unzip telegram-subsonic-server.zip
cp -a telegram-music-site/config.json telegram-subsonic-server/config.json
cp -a telegram-music-site/data telegram-subsonic-server/data
cd telegram-subsonic-server
nano config.json
```

在 config.json 里改/加上这几项：`"port": 4533`、`"subsonic_username": "chen"`、`"subsonic_password": "至少12个字符的长密码"`。旧字段 `password` 也能认，但新版建议用 `subsonic_password`。SQLite、封面和 Telegram session 格式与旧站相同，复制过来即可免重扫、免重新登录；新版只会多加收藏/评分/播放次数表，并在曲目表后加可空的采样率/位深/声道列，不删旧资料。**不要让新旧两个程序同时共用同一份 session 文件运行。**

然后：

```bash
chmod +x start.sh
./start.sh
```

## 全新安装

```bash
unzip telegram-subsonic-server.zip
cd telegram-subsonic-server
chmod +x start.sh
./start.sh
```

第一次会建 `.venv`、装依赖、生成 `config.json` 后停下来。填好自己的 `api_id`、`api_hash` 和 `subsonic_password`，再运行 `./start.sh`；终端会让你输手机号、验证码和二步验证（如有）。数据库为空时自动做第一次完整扫描，只读消息资料和封面，不下载全部音频。已有 config/data/session 不会被覆盖。

## config.json

| 字段 | 说明 |
|---|---|
| `api_id` / `api_hash` | 你自己的 Telegram API 资料，只留在本机 |
| `host` | 默认 `127.0.0.1`。远程 Linux 要让家里连，改成 Tailscale IP 或在清楚防火墙时用 `0.0.0.0` |
| `port` | 默认 `4533` |
| `subsonic_username` | 网页和 foo_navidrome 共用的用户名，默认 `chen` |
| `subsonic_password` | 网页和 foo_navidrome 共用的密码；网页必须设置，非本机监听至少 12 个字符，否则拒绝启动 |
| `data_dir` | 默认 `data`，放 SQLite、封面、session |
| `max_streams` | 同时音频流上限，默认 4 |
| `auto_sync_on_empty` | 数据库为空时自动首扫 |
| `proxy` | 服务器连 Telegram 用的代理，如 `socks5://127.0.0.1:7890`；不需要就留空 |

## 网页怎么用

服务器启动后，浏览器打开：

```text
http://你的服务器地址:4533/
```

用 config.json 里的 `subsonic_username` / `subsonic_password` 登录，和 foo_navidrome 用同一组账号。网页和 foo_navidrome 是**同一进程、同一端口**：网页在 `/`，Subsonic 接口在 `/rest/`，不要为了网页再启动旧音乐站，也不要让两个程序共用同一份 Telegram session。

网页首页的全部专辑封面墙每页 24 张，用“上一页 / 下一页”翻页（网址如 `/?page=2`），不会一次把整个曲库发给浏览器；还可以按艺人浏览、搜索专辑/艺人/曲目、打开专辑看曲目顺序和文件信息（歌曲列表每页 20 首，用“上一页 / 下一页”翻页，自动下一首会按整张专辑跨页继续）、看同步状态、手动点“同步 Telegram”。播放器固定在页面底部、全局常驻：点歌后显示歌名和“回到专辑”入口（直接回到这首歌所在的分页并定位到该行），可暂停、拖进度、上一首/下一首，播完自动下一首；站内返回、翻页、搜索、浏览器后退/前进、手动同步都不会停音乐，手动刷新、关闭标签或退出登录会停。关掉 JavaScript 时链接和分页仍能正常打开，只是没有网页播放。同步完成后首页内容会在原地刷新，不打断播放；服务器仍只转发 Telegram 原始字节，不转码、不长期存音频。

**FLAC 能不能在网页播，取决于浏览器本身。**有些浏览器原生支持，有些不支持或支持不完整；iPhone Safari 尚未真机验证。网页播不了不代表文件坏了，也不会偷偷转成 MP3，换浏览器或用 foobar2000 即可。网页播放还会经过浏览器和系统声音系统，不保证 bit-perfect；要原码链路仍用 foobar2000 的 ASIO/WASAPI Exclusive。

登录态是签名的 HttpOnly SameSite cookie，密钥第一次启动时自动生成在 `data/.web-cookie-secret`；密码和 Subsonic token 不会放进网址或网页。走 HTTPS 时 cookie 会带 Secure；普通 HTTP 为了能登录不会带 Secure，但**普通 HTTP 本身不加密**，公网请走 Tailscale、SSH 隧道或 HTTPS 反向代理。

## 已经装过上一版 ZIP 怎么覆盖更新

新版 ZIP 里没有 `config.json`、`data/` 或 session，覆盖解压不会冲掉它们。假设 ZIP 和项目都在 `~/test`：

```bash
cd ~/test
# 如果已经装成 systemd 服务，先停；前台运行时则先在那个终端按 Ctrl+C
systemctl stop telegram-subsonic-server
unzip -o telegram-subsonic-server.zip
cd telegram-subsonic-server
./start.sh
```

前台确认网页和 foo_navidrome 都正常后，如原来用 systemd，再 Ctrl+C 停前台并运行 `systemctl start telegram-subsonic-server`。不要删除或覆盖 `config.json` 与 `data/`。

## foo_navidrome 怎么填

1. foobar2000 安装 foo_navidrome 后重启。
2. 打开 **Preferences › Tools › Navidrome**。
3. 服务器地址填 `http://你的服务器地址:4533`（不要加 `/rest`），用户名和密码填 config.json 里的 `subsonic_username` / `subsonic_password`。
4. 流媒体质量选 **Original（原始）**。本服务器永远不转码；就算插件请求 MP3/限码率，也只会收到原始文件。
5. 打开 Navidrome 浏览器，应能看到艺人 → 专辑 → 曲目。

插件里的 Rescan 按钮会触发增量同步；终端也可运行 `.venv/bin/python app.py --sync`（增量）或 `--reconcile`（完整核对删除）。

### FLAC 采样率 / 位深 / 声道

Telegram 消息本身没有这些规格。新版会从 FLAC 文件头的 STREAMINFO 读真实 `samplingRate`（Hz 整数，如 96000）、`bitDepth`、`channelCount`，分别存进每首歌曲自己的 SQLite 字段 `tracks.sampling_rate`、`tracks.bit_depth`、`tracks.channel_count`（另有完成状态）；每首通常只读开头 4 KiB，非标准大 ID3 标签最多再读一个 4 KiB 块，绝不下载整首、不转码，也不按码率猜。网页专辑页会显示如 `24-bit/96 kHz`、`16-bit/44.1 kHz`。

旧曲库不用删除或重扫。浏览永远不等 Telegram：`getAlbum`、`getSong` 和网页专辑页都先从 SQLite 立即返回，未缓存的 FLAC 只放进一个去重的后台队列，由单个 worker 串行读取；网页只排当前页最多 20 首。这样 foobar2000 一次加载全部专辑时，不会先卡在几千个文件头上。代价是第一次加载时未缓存歌曲暂时没有采样率；后台写好对应字段后，重新加载专辑/曲库才会显示。已经完成的歌曲以后只读 SQLite，重启也不会再向 Telegram 读文件头。手动“同步 Telegram”/Rescan 会在消息同步后加入同一个队列续补整个曲库，不会重复读已排队歌曲；每首立即存盘，单首失败不挡后面的歌，Telegram FloodWait 会暂停规格补全到等待时间结束。播放使用独立的流名额，worker 每首之间也会让出事件循环，但补全期间仍会占用一点 Telegram 线路。搜索和 All Songs 只发送已经缓存的规格。

foobar2000 里已经存在的旧播放列表条目可能仍保留加入时的旧资料。服务器补好后，请从 Navidrome 浏览器或专辑界面重新 Play Now/加入这张专辑，再看 Properties。注意：foobar2000 Default UI 播放时本来就能从实际音频流显示采样率；如果 Panels UI 状态栏仍只有 `FLAC 2590 kbps`，那是当前 Panels 皮肤状态栏脚本没有写采样率，或 Panels 没把动态信息喂给 `%samplerate%`，只更新服务器不能保证状态栏自动出现 kHz。服务器更新修的是 Properties、播放前列表和网页规格；Panels 状态栏还要看当前皮肤主脚本原文后单独改。

目前只解析 FLAC。MP3、M4A/ALAC、OGG、WAV 等不会编造规格，接口会省略未知字段；文件头损坏的 FLAC 也省略。

### 封面缩略图（Panels UI 封面墙）

Panels UI 的专辑浏览器是滚动封面墙，没有上一页/下一页；服务器不会截断专辑列表来假装分页，否则后面的专辑会找不到。服务器改为优化封面本身：Subsonic `getCoverArt` 会遵守客户端请求的 `size`（限制在 16–1200 px），没带尺寸时默认最长边 512 px；网页封面墙请求 384 px，专辑详情请求 640 px。保持宽高比、不放大，透明 PNG 保留透明度，普通照片转成质量 82 的 JPEG。缩略图缓存在 `data/cover-thumbnails/`，原封面变化会自动换缓存；同时最多处理 2 张，重复请求共用同一任务，并支持 ETag/304。第一次打开封面墙仍要逐张生成一次，之后直接读磁盘缓存；音频字节完全不受影响。损坏或不支持的封面回退原文件。真正的 foobar2000 分页按钮需要 Panels UI/JS Panel 自定义面板或插件改版，服务器单独改不出来；专辑浏览器里直接打字可按艺人/专辑搜索，Esc 清除（以 Panels UI 当前版为准）。

更新依赖新增 Pillow。`./start.sh` 每次都会对已有 `.venv` 运行 `pip install -r requirements.txt`，所以覆盖更新后前台运行一次就会自动装上。如果只重启 systemd 而没先跑 `./start.sh`，旧 venv 可能还没有 Pillow——服务器不会因此起不来，会先按原图发送封面（封面墙可能较慢）并在日志里提示；在服务器运行 `.venv/bin/python -m pip install -r requirements.txt` 后重启，即可恢复缩略图。

### 关于 HTTP 代理 127.0.0.1:1081

查过 foo_navidrome 源码说明：Windows 版的 Subsonic 接口和封面请求走插件自己的 WinHTTP，不保证跟随 foobar2000 的 Networking 代理设置；真正播放音频时，它把 stream 地址交给 foobar2000 解码器打开。也就是说，**只在 foobar2000 Networking 里填 127.0.0.1:1081，浏览曲库可能仍然直连**。真机测试时先确认能浏览、再播一首，看服务器日志；如果浏览通、播放慢，或反过来，就说明两条路走的网络不同。不要凭猜测改一堆设置，先把日志现象发回来（日志里没有密码）。

## systemd 常驻

先前台跑通一次并确认 foo_navidrome 能连上，Ctrl+C 停掉前台，再：

```bash
chmod +x install-service.sh
./install-service.sh --dry-run
./install-service.sh
systemctl status telegram-subsonic-server
journalctl -u telegram-subsonic-server -f
```

## 安全

- 普通 HTTP 不要无密码裸露公网；Subsonic 的认证参数在网址里，网页登录和 cookie 在普通 HTTP 下也不加密，链路中能看到。优先 Tailscale、SSH 隧道或 HTTPS 反向代理。
- 网页封面、音频、状态和同步都要求登录；同步和退出还校验 CSRF。服务器日志只记方法和路径，不记网址参数、cookie、密码、token 或 salt。
- 不要把 `config.json`、`data/session/`、`data/.web-cookie-secret` 发给任何人；session 等同 Telegram 登录状态。

## 已实现 / 限制

已实现 foo_navidrome 主要链路：ping、OpenSubsonic 扩展、音乐文件夹、艺人/专辑/曲目、专辑列表、搜索（包括空搜索分页的 All Songs）、随机、收藏、评分、播放次数、扫描状态/触发同步、封面、原字节 stream/download（Range/206、HEAD、断开处理）。同端口网页已实现登录/退出、专辑墙分页、艺人、搜索、专辑详情歌曲分页、底部全局常驻播放器（站内导航不停、回到专辑入口）、同步状态和手动同步，无外部 CDN、无前端框架。歌单、书签、播客、电台、歌词、相似歌曲、播放队列没有真实存储，Subsonic 接口返回空结果或明确的不支持错误，不会 500。

Telegram 消息没有年份和流派，所以 Decades/Genres 会是空的；FLAC 位深、采样率、声道数按上节从文件头真实读取，其他格式不编造。艺人缺失的专辑归到“未知艺人”。封面取频道第一张图片。没有频道勾选页，无关的自建私有频道也可能扫进来。

**验证状态：旧版已在远程 Linux、网页和 Windows foo_navidrome 真机跑通；FLAC 规格后台队列、字段持久化和封面缩略图只用假 Telegram、合成图片和本地 HTTP 做过模拟测试（31 个测试），本次非阻塞修复尚未在真实 Telegram/Windows 上验证，iPhone Safari 也未验证。**

## 常见报错

- 拒绝启动、密码太短：非本机监听时 `subsonic_password` 至少 12 个字符。
- 网页或插件说用户名或密码错：核对 `subsonic_username`、`subsonic_password`；foo_navidrome 服务器地址不要带 `/rest`。
- 网页能看专辑但 FLAC 播不了：多半是浏览器不支持原始 FLAC，换浏览器或用 foobar2000；服务器不会转码。
- 能连上但曲库空：等首次扫描完成，或点 Rescan，看 `journalctl` 日志。
- 429：同时流太多或 Telegram 限流，等一下再播；频繁出现可小幅调高 `max_streams`。
- 播放卡：流量走 Telegram → Linux → 家里，慢的是线路带宽，不是转码问题。
