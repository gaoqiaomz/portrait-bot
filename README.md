# Portrait Bot

Telegram 图包自动流水线：**接收 → 下载 → 密码本解密解压 → 按作者归档 → WebUI 可查**。
在你原来的思路上验证了一遍，其中有一处必须改动，否则在大陆网络下跑不起来（见下）。

---

## 0. 逐条验证结论

| 你的需求 | 结论 | 关键点 |
|---|---|---|
| ① 走局域网代理 `192.168.1.10:7890` | ✅ 可行，但**方案要换** | Bot API 的 HTTP 库能走代理；官方的“本地 Bot API 服务器”**不能**，只能网络层透明代理 |
| ② 自动下载我选定的 tg 文件 | ✅ 可行，但有硬限制 | 官方 Bot API `getFile` 上限 **20MB**，图包基本都超；改走 MTProto 后 bots 可下 2GB |
| ③ 按作者建/找文件夹归档 | ✅ 可行，需人工兜底 | 作者名没有统一标准，靠文件名规则 + 相似目录匹配 + WebUI 一键改 |
| ④ 加密 zip/rar + 密码本 | ✅ 可行 | 7z/unar 轮询密码；RAR 每个密码要读完整个包，已加“指纹缓存”避免重复试 |
| ⑤ WebUI 查看执行情况 | ✅ 可行 | 任务看板 + 日志 + 解压清单 + 规则试算 + 人工改作者 |

### ① 里那个必须改的地方（实测证据）

官方 `tdlib/telegram-bot-api` 的代理参数**只作用于 webhook 出站**，不是连 Telegram 服务器：

```cpp
// telegram-bot-api/telegram-bot-api.cpp:294
options.add_checked_option('\0', "proxy",
    "HTTP proxy server for outgoing webhook requests in the format http://host:port",
```

`aiogram/telegram-bot-api` 镜像的 `TELEGRAM_PROXY` 映射的正是这个参数。也就是说：
**本地 Bot API 服务器连 Telegram 数据中心是直连的，没有代理开关。**
如果 NAS 不能直连 Telegram（大陆网络常态），「bot + 本地 API 服务器」这条路直接死在启动握手阶段。

### 所以采用的方案

**Telethon，用同一个 bot token 走 MTProto。**

- 还是你在 @BotFather 建的那个机器人，使用方式完全没变（给它发文件）
- MTProto 客户端库自带 `proxy=` 参数，支持 `http://` / `socks5://`
- 不受 Bot API 的 20MB 下载上限约束
- 代价：需要 `my.telegram.org` 的 `api_id` / `api_hash`（免费，2 分钟）

---

## 1. 现成项目：没有能直接用的

| 项目 | 做什么 | 差在哪 |
|---|---|---|
| [Unpackerr](https://github.com/Unpackerr/unpackerr) | 监视下载目录，自动解压，支持密码本 `UN_PASSWORD_0..N`、rar/7z 加密、递归 | 不做 Telegram，不按作者归类 |
| [telegram_media_downloader](https://github.com/Dineshkarthik/telegram_media_downloader) | 抓频道媒体 | 不做压缩包/密码/归档，且 20MB 限制 |
| [TeleGrabber](https://phillipring.com/lzy940421/TeleGrabber) | bot + FastAPI 后台 + 代理 + >20MB 走 MTProto | 只按“来源”存，不按作者整理、不解压 |
| [PICASo](https://github.com/Noty-chan/PICASo-AI) | 按作者/标签给**已解压图片**分类 | 不管下载和解压，且是数据库式管理不是目录式 |
| **本项目** | 下载+解密解压+作者归档+WebUI | 新写的，只解决你这一条链路 |

结论：拆开都有人做过，串起来没有。本项目的解压策略参考了 Unpackerr 的密码本思路，文件大小限制绕行参考了 Telegram 官方文档的 MTProto 建议。

---

## 2. 架构

```
Telegram 客户端（你）
   │  发送 zip/rar/7z 文件
   ▼
@your_bot ──MTProto（HTTP/SOCKS5 代理 192.168.1.10:7890）──► Telegram DC
   │  下载到 /data/incoming（WebUI 显示进度）
   ▼
worker（单并发，NAS 友好）
   ├─ 解压：先试无密码 → 密码本逐条（命中即缓存指纹）
   │        7z -mcp=936 处理 GBK 中文名 → 失败回退 unar / unzip
   │        递归展开包内嵌套压缩包
   ├─ 识别作者：config.yaml 里的正则（含社团(作者)、[作者]、@handle、作者-标题…）
   ├─ 找目录：精确名 → 忽略大小写 → 归一化（全半角/空格/下划线）→ 相似度
   │        找不到 → 新建 / 名字太像多个 → 挂起等你在 WebUI 确认
   └─ 落盘：移动到 /volume1/Portrait/<作者>/<包名>/，原包留档到 /data/archives/<作者>/
   ▼
WebUI（http://NAS:8099）：看板 / 任务日志 / 解压清单 / 规则试算 / 改作者重归档
```

---

## 3. 部署

```bash
# 1) 拿 bot token：Telegram 里找 @BotFather → /newbot（或 /token 取现有的）

# 2) 拿 api_id / api_hash：https://my.telegram.org → API development tools → 随便填个应用名

cd portrait-bot
cp .env.example .env
vi .env        # 填 TG_BOT_TOKEN / TG_API_ID / TG_API_HASH / TG_PROXY / WEB_PASSWORD

vi config/config.yaml    # 确认 paths.library_root 是容器内 /library（不用改）
vi config/passwords.txt  # 一行一个密码

# 3) 确认宿主机路径：docker-compose.yml 里 /volume1/Portrait:/library

bash preflight.sh          # 部署前自检：凭据格式/图库路径权限/剩余空间/端口
docker compose up -d --build
docker compose logs -f --tail=50
```

或者一条命令搞定（= chown + 自检 + 构建 + 启动 + 等就绪 + 打日志，可重复跑）：

```bash
sudo bash install.sh
```

**构建慢/拉不动怎么办**

镜像构建默认走国内源（清华 apt + 清华 pypi），不需要代理。三个可覆盖的构建参数：

| 变量（写进 `.env`） | 默认值 | 用途 |
|---|---|---|
| `BUILD_PROXY` | 空 | 构建时代理，只在 build 阶段生效 |
| `APT_MIRROR` | `mirrors.tuna.tsinghua.edu.cn` | debian 源 |
| `PIP_INDEX` | `https://pypi.tuna.tsinghua.edu.cn/simple` | pip 源 |

```bash
# 例子：源也慢，就让构建走你的代理
echo 'BUILD_PROXY=http://192.168.1.10:7890' >> .env
sudo docker compose build
```

`FROM python:3.11-slim-bookworm` 这一层仍然走 Docker Hub，拉不动要在
DSM 容器管理器 → 注册表 → 设置 里加镜像加速（这层 Dockerfile 管不到）。

`preflight.sh` 会把问题在启动前就点出来，省得反复看容器日志：

```
1. .env            token 格式 / api_id 纯数字 / api_hash 32 位十六进制 / 代理写法 / WebUI 密码
2. 图库路径与权限   宿主机目录存在？可写？剩余空间够 3GB 包的 2~3 倍？
3. 目录与规则文件   config/ 在不在、密码本有几条
4. 运行环境        docker / compose 版本、8099 端口是否被占
```

正常日志长这样：

```
[web] http://0.0.0.0:8080
[tg] 已登录 bot @your_bot (id=123456789)
[tg] 代理：http://192.168.1.10:7890
```

浏览器开 `http://NAS_IP:8099`（账号密码在 `.env` 的 `WEB_USER/WEB_PASSWORD`）。

> Synology 用户：`PUID/PGID` 用 `id 你的用户名` 查（一般是 `1026:100`）。
> 容器只 chown 自己的 `/data`、`/config`，**不动** `/library`；图库写权限有问题时先给 Portrait 共享文件夹加读写。

---

## 4. 怎么用

**发文件**：私聊 bot，把压缩包当“文件”发送即可。单文件上限取决于你的账号（普通 2GB / Premium 4GB）。

**命令**：

| 命令 | 作用 |
|---|---|
| `/help` | 用法 |
| `/id` | 查自己的 user id（填白名单用） |
| `/list` | 最近 10 个任务 |
| `/status <id>` | 某任务详情 |
| `/retry <id>` | 重跑 |
| `/author <id> <作者名>` | 人工指定作者并归档 |

**备用入口**：把压缩包直接丢进 `./data/incoming/`（SMB/File Station 都行），5 秒内会被自动处理，不需要 Telegram。

**WebUI 六个页面**：

| 页面 | 用途 |
|---|---|
| `/` | 任务看板：状态、进度、作者、落盘路径，4 秒自动刷新 |
| `/task/<id>` | 单任务日志 + 解压清单 + 改作者重归档 |
| `/rules` | 粘一个文件名，看会认出哪个作者、落到哪个目录（调规则用这个） |
| `/passwords` | **在线编辑密码本**，保存即生效，自动留 `.bak` 备份 |
| `/llm` | **大模型配置**：接口地址 / 模型 / 密钥 / 每日上限，保存即生效；带「测试连接」按钮 |
| `/update` | **更新说明**：给出宿主重建命令 + 显示容器里实际运行的代码与模板清单 |

---

## 4.1 分卷包 / 3GB+ 大包

3GB 以上的包基本都是分卷。分卷不需要你手动合并，程序会自己等：

```
你把 part1 part2 part3 依次发给 bot
   ↓ 每到一个卷，回一句“已并入分卷组 #12，当前 3 卷”
最后一卷静置 90 秒（settle_seconds）没再来新的
   ↓ 自动开始处理
解压若报缺卷（比如漏了 part2）
   ↓ 退回“等待分卷”，不会失败
30 分钟内补上就继续；超时（timeout_minutes）才报错
```

支持的命名：`.part1.rar / .part2.rar`、`.rar + .r00 + .r01`、`.zip + .z01`、`.7z.001`。
卷号必须是 1..N 连续，缺首卷或中间有洞都会等，不会拿半套去解压。

**`zip` 分卷的顺序容易搞反**：`.z01` 是第 1 卷、`.zip` 是**最后一卷**（解压入口也是 `.zip`）。
代码里 `layout()` 单独处理这个差异：要求 `.z01..zN` 连续 **且** 恰好有一个 `.zip`。
以前把 `.zip` 当第 1 卷，结果 `.z01` 一到就判定"齐了"，拿半截包去解压。

**同名但大小不同的文件不会并进同一组**。比如两个 `X.zip`（一个是分卷末卷，另一个是另一个完整包），
第二个会按独立任务处理。以前会把它重命名后塞进组里，卷号重复、整组永远凑不齐（只会等到超时）。

**2026-11-16 修的三处真问题**（都是「卡住不动」的根源）：

1. **跨消息发分卷**：`.z01` 和 `.zip` 分两条消息发来，下载时各自带 `tg24_` / `tg25_` 前缀，
   落盘后两卷前缀不同，解压器按同名找 `.z01` 永远找不到 → 解压报缺卷 → 退回等待 → 超时 → 卡死。
   现在落盘一律用**原始文件名**（`canonical_name()`），巡检时还会把老组里的前缀改名回来。
2. **暂存目录里的遗留组没人管**：任务一旦失败，`_groups/` 里的文件就永远躺着。
   现在启动时会 `adopt_orphans()` 收编：复活原任务、修名字、重新判齐（密码错/包损坏这种齐了也没用的不复活）。
3. **分卷组任务重新处理时并到自己身上**：`_maybe_attach_volume` 会把它当新卷并进同 key 的组（就是它自己），
   于是永远停在「已并入」。现在带 `group_key` 的任务直接进流水线。

另外 zip 分卷增加了「合并成单文件再解」的兜底：有些 7z/unar 版本不认 `.z01` 分卷，
现在会按字节顺序拼成完整 zip 再解（原包总大小等于合并件，空间不足会跳过并说明）。

三个可调参数（`config/config.yaml`）：

```yaml
volumes:
  enabled: true
  staging_dir: /data/incoming/_groups   # 分卷先收在这
  settle_seconds: 90                    # 卷多/网慢就调大，比如 180
  timeout_minutes: 30                   # 最后一卷之后多久还不齐就放弃
```

**关于体积的硬事实**（官方数据）：

| 项 | 限制 |
|---|---|
| 免费账号上传 | 2GB / 文件 |
| Premium 上传 | **4GB / 文件** |
| 下载（任何人） | 跟随上传者，4GB 的包非会员也能下 |
| 我们 bot 侧下载 | MTProto 不看 20MB 那套限制 |

所以 >4GB 只能分卷，>2GB 的包发送端必须是 Premium。
磁盘峰值约为包体积的 2～3 倍（原包 + 解压产物），`/data` 要留够。

> 局域网里本来就有的大包，走 `data/incoming/` 比过一遍 Telegram 快得多：
> 上传和下载各走一遍，实际是两倍时间。

---

## 4.2 链接抓取（标题 + 图片的贴子）

发一个贴子链接给 bot，它会自己把图存下来并归档。两种触发方式：

```
① 直接发链接（消息里基本只有这一个链接）
② /grab https://example.com/post/123
```

流程：

```
取页面标题（og:title → <title> → <h1> → URL 末段 → 域名+时间）
   ↓ 标题当文件夹名
把页面里所有图片下载到 work/task_N/extracted/<标题>/
   ↓ 图片用原文件名（a.jpg 就存 a.jpg）
进作者识别 → 落到 /library/<作者>/<标题>/
```

**边界情况都处理了：**

| 情况 | 处理 |
|---|---|
| 标题为空 | 依次退回 URL 末段、`域名_时间戳`，日志里会写用了哪个来源 |
| 页面没有图片 | 任务直接失败并说明原因，**不留空目录** |
| 多张图片 | 按页面顺序全下（默认上限 80 张），去重同一 URL |
| 同名图片（同一次抓取） | 第二个起叫 `a__2.jpg`、`a__3.jpg` |
| 库里已有同名文件夹 | 合并进已有目录，**不覆盖**；同名图片按 `a__1.jpg` 另存 |
| 单张图 404 / 太小 / 是图标 | 跳过并记日志，不影响其它图 |
| 链接不是网页（PDF、纯文本、接口） | 明确报「这个链接不是网页」，不瞎下载 |
| 图片靠 JS 动态加载 / 需要登录 / 防盗链 | 大概率抓不到，会报「一个都没下下来」，此时仍可用压缩包方式 |

**可调参数**（`config/config.yaml`，整块不写也能用，代码里有同样的默认值）：

```yaml
linkgrab:
  enabled: true
  proxy: ""              # 留空跟随 tg.proxy；国内站点想直连就写 direct
  timeout: 20
  max_page_mb: 5
  max_images: 80
  max_image_mb: 30
  min_image_bytes: 2048  # 小于这个当图标跳过
  user_agent: ""
```

抓下来的图同样会走作者识别：标题里有「作者 - 标题」这种格式会命中规则；
命中不了库内目录时照旧交给大模型仲裁，或者进「待确认」等你在 WebUI 里填作者。

### 4.3 任意阶段指定作者

任务卡片详情页的「人工指定作者」在任何状态都能用，TG 上是 `/author <任务ID> <作者名>`。
不是「只有待确认才能填」——每种状态各有各的做法：

| 任务状态 | 点「指定作者」后发生什么 |
|---|---|
| 排队 / 收集分卷 / 等待分卷 | 记下作者并锁定，轮到它处理时直接归档，不再自动识别 |
| 下载 / 解压 / 归档中 | 记下作者，**归档那一步直接用它**，不用等跑完再改 |
| 待确认 / 失败 / 跳过 / 已取消 | 解压内容还在 → 当场重新归档，几秒完成；已被清理 → 重新排队 |
| 已完成 | 把已归档的目录搬到新作者下，**不重新下载、不重新解压**；目标已有同名包就合并不覆盖 |
| 已并入（分卷组） | 拒绝，提示去主任务上操作 |

几个刻意的设计：

- **不猜**。人工写的名字只做「精确同名 / 大小写差异 / 全半角差异」匹配；相似但不相同的目录
  不会被自动采用，只在返回信息里提示「库内有相近目录 X，要并进去请改成它」。
  自动采用正是错归档的来源。
- **不覆盖**。目标目录已有同名包时走合并，重名文件自动加 `__1` 后缀。
- **不重复**。已经是这个作者且位置没变，直接返回「不用改」，不会搬第二遍。
- **不留半搬状态**。done 改作者时先置 `organizing` 并用条件更新抢锁，移动失败就回滚到原位置、
  状态退回 `done`，原路径记在 `reorg_from` 里。
- **并发只放一个**。同一任务两个请求同时改，后到的拿到「上一次操作还没结束」，不会两边一起搬文件。

数据库加了三个列（自动迁移，老任务不受影响）：`author_locked`（人工指定标记）、
`reorg_from`（重新归档前的路径）、`reorg_at`（时间）。`author_locked=1` 的任务在
重新处理时也不会被自动识别覆盖。

---

## 5. 归档规则怎么调（重要）

作者识别本质是“猜”，先用 `/rules` 页面试算：

输入 `[社团 (ABC)] 夏の思い出.zip` → 显示 `作者=ABC，规则=方括号里的社团(作者)，将落到 /library/ABC`

不满意就改 `config/config.yaml` 里的 `organize.author_patterns`，`docker compose restart` 生效。默认 5 条规则：

1. `[社团 (作者)]` 形式
2. 开头 `[作者]`
3. `@handle`
4. `作者 - 标题`
5. `作者_标题_序号`

同一作者的多种写法可以写进 `author_aliases` 做映射。

**相似目录兜底**：库里已有 `ABC`，新包识别成 `ABC_`，归一化后能命中；相似度 ≥ `fuzzy_threshold`(0.90) 但不够确定时，任务进入 **待确认**，不会乱放——WebUI 里填正确作者名一键归档。

### 以库为准的匹配（推荐先靠这个）

规则只认“格式”，遇到 `某作者 NO.236 明日方舟 陈 旗袍 [19P].rar` 这种就直接失效。
所以还有一层：**先扫图库里已有的目录名，再拿它们去匹配文件名**，按证据打分。

| 分数 | 情况 | 例子 |
|---|---|---|
| 100 | 库里有和规则结果同名的目录 | 规则猜 `ABC`，库里也有 `ABC/` |
| 90 | 目录名是文件名开头 | `某作者 NO.236 ...` → `某作者/` |
| 80 | 目录名出现在文件名中间，前后是分隔符 | `新作 by 某作者 打包` → `某作者/` |
| 70 | 目录名与规则结果高度相似（错字/简繁） | 规则猜 `某作者`，库里是 `某作者X` |

决策规则：

- 最高分 ≥ `library_min_score`（默认 80）→ 自动采用
- 规则结果与库里的**强证据（90 分）冲突** → 不硬选，转「待确认」，两个候选都列出来
- 分数不够 → 宁可报「未识别」，也不瞎放（`ABCDE.zip` 不会被吃成 `ABC`）

```yaml
organize:
  library_match: true      # 关掉就只按正则规则
  library_min_score: 80    # 调高更保守（更多待确认），调低更激进
```

库越大，这层越准。`/rules` 页面可以直接看到某个文件名在各目录上的得分。

### 大模型仲裁（可选，默认关闭）

**只在本地匹配不上、需要新建目录时才问模型；本地已经匹配到库里某个目录，一次都不调。**

判定流程：

```
本地规则 + 库内目录打分
   ├─ 匹配到库内目录（>= library_min_score）→ 直接归档，不调模型
   ├─ 规则与库里证据冲突                  → 调模型仲裁
   └─ 需要新建目录（含完全认不出）          → 调模型（call_on_new: true 时）
                                            模型给的新名字还会先和已有目录比对，
                                            相似就复用，避免同一作者裂成两个目录
```

**怎么配：WebUI 顶部「大模型」页**，填接口地址 / 模型 / API Key / 每日上限，点「保存并生效」立即起作用，不用重启：

- 密钥存 `<项目>/config/llm.key`（权限 600），跟着 `./config` 卷走
- 优先级：网页保存的密钥 > `.env` 的 `LLM_API_KEY` > `config.yaml` 的 `llm.api_key`
- 页面上勾「清除」就退回 `.env` 里的值
- 「测试连接」按钮只验证**端点 + 密钥 + 回复格式**，能回一行 JSON 就算通，不代表判断准不准

也可以照下面的 yaml 手改（保存后 `docker compose restart`）：

```yaml
llm:
  enabled: true
  base_url: https://api.deepseek.com/v1   # 任何 OpenAI 兼容端点
  model: deepseek-flash                  # deepseek-flash / deepseek-v4-pro
  api_key_env: LLM_API_KEY                # 密钥也可以放 .env
  key_file: /config/llm.key               # WebUI 保存的密钥落在这里
  max_candidates: 30                      # 每次最多发多少个候选目录
  call_on_new: true                       # 需要新建目录时是否也问一次（关掉后只仲裁冲突）
  daily_limit: 200                        # 每日调用上限，防止异常重试烧钱；0=不限
```

网页改的是 `config.yaml` 的 `llm:` 段，**只动这一段、保留其他内容和注释**，保存前自动留 `.bak`。

模型收到：文件名 + 最多 30 个候选目录名，要求回一行 JSON
`{"folder": "已有目录", "new_author": "或新建的名字", "confidence": 88}`。
任何异常（超时、无 key、乱回答、超额）都当作“没答案”，退回原来的待确认流程——不会把包放错。

任务日志里能直接看到决策，不用猜：

```
[task 7] 不调用大模型：本地已匹配库内目录「某作者」（90分）
[task 8] 调用大模型：本地没匹配上，需要仲裁（今日剩余 196 次）
[task 8] 作者确定：Example Artist（大模型选择（置信度 91），100分）
[task 9] 作者确定：某作者（大模型给「痴猫SS」，与库内「某作者」相似度 1.00，复用已有目录，100分）
```

**为什么不是「每次把整个库发给模型」**：

| 做法 | 单次 token | 调用频率 | 每天 20 包 / 1000 个目录 |
|---|---|---|---|
| 每次发全库 | 8000～12000 | 每个包 | ≈ 200k token/天，约 6M/月 |
| **只发候选 30 个 + 只问该问的包** | 400～600 | 只有需新建/冲突的包 | ≈ 1～2k token/天，约 40k/月 |

差约 100 倍。按国内 API 每百万输入 token 几元的量级，前者每月几十块，后者不到一块钱。
库越大差距越明显，因为候选数被钉死在 30 个。

> 海外 API（OpenAI/Anthropic）在容器里直连不通，需要在 compose 里给 `HTTP_PROXY`；
> DeepSeek 等国内服务可直连。

---

## 5.1 更新方式（宿主重建镜像）

**2026-11 起关闭了「网页上传热更新」**。原因很具体：容器内没有 docker 权限，只能把
`app/` 覆盖到 `/app/app` 上生效；一旦覆盖的内容和镜像版本不同步，就会出现
「有的文件新、有的旧」，表现为整站 500，而日志里只有一行 `TemplateNotFound`，
排查成本远高于省下的那几条命令。

现在只有一个入口：

```bash
cd /volume1/docker/portrait-bot && sudo bash update.sh
```

传了新包就多三步（**关键是 `app/` 整个目录要同步完，含 `templates/`**）：

```bash
cd /volume1/docker
rm -rf /tmp/pb && mkdir -p /tmp/pb
tar xzf portrait-bot-deploy.tar.gz -C /tmp/pb
\cp -rf /tmp/pb/portrait-bot/app/. /volume1/docker/portrait-bot/app/
find /volume1/docker/portrait-bot/app -name '._*' -delete
cd /volume1/docker/portrait-bot && sudo bash update.sh
rm -rf /tmp/pb
```

`/update` 页面现在只做两件事：告诉你这条命令，以及显示**容器里实际在跑的代码状态**
（代码目录、`web.py` 时间、模板清单）。模板列表里缺哪个，一眼就能看出来。
另有 `/api/update/diag` 返回同样的信息（JSON，页面挂了也能看）。

> 以前留下的 `data/updates/` 已经不被读取，可以删：`rm -rf data/updates`。
> 页面顶部会提示它是否还存在。

## 5.2 登录与鉴权（为什么有 Cookie）

WebUI 用 HTTP Basic Auth，但**不只靠 Basic**：

```
第一次访问   浏览器弹框 → 你输入账号密码 → 服务端返回 200 并种下 pb_auth Cookie
之后所有请求 带上 Cookie（fetch/XHR 默认会带），不再依赖浏览器缓存的 Basic 凭据
```

原因是一个真实的坑：Basic 凭据由浏览器缓存，**`fetch()` 不保证带上**。
表现就是点「按此作者归档」这类按钮时，请求变成匿名 → 401 → 弹出原生登录框，
而页面看起来一切正常（列表、轮询都可能已经在静默失败）。

配套的两点：

- `/api/*` 的 401 **不返回 `WWW-Authenticate`**，所以不会再弹原生框，前端会显示「登录已过期，请刷新页面」
- Cookie 是 `HMAC(密码, 用户名)` 签名、HttpOnly、SameSite=Lax、30 天；**改密码后旧 Cookie 立即失效**

密码为空时不启鉴权（仅建议内网）。curl 依然可以用 `-u admin:密码`，行为不变。

## 5.3 下载速度与并行（怎么判断有没有生效）

下载实现是「N 个 worker 各取一段」，但要看到收益，得让 Telethon 走**直连迭代器**。
这里有个坑，已修：

```python
# 错：传了 file_size，Telethon 会算出 limit，导致 offset % limit != 0
#     → 退化成 _GenericDownloadIter：每块先对齐、再多请求一次、再裁掉多余字节
client.iter_download(msg, offset=..., stride=..., file_size=total)

# 对：不传 file_size / limit，chunk_size == request_size，offset/stride 按 4096 对齐
#     → 走 _DirectDownloadIter：每块一次请求，零裁剪
client.iter_download(msg, offset=..., stride=..., chunk_size=512*1024, request_size=512*1024)
```

另外每个 worker **自己数块**，取够就 break，所以不会向文件末尾之外发请求。

**怎么确认它真的生效**：任务日志里会有一行

```
[task 5] 下载方式：4 连接并行 / 块 512KB / 共 4783 块 / 文件 2.29GB
```

下载中的阶段文字是 `下载中 3.2MB/s ×4`，`×N` 就是实际 worker 数。

**想知道到底快多少**，直接测（用的是机器人自己那条消息，不改任何数据）：

```bash
docker exec -it portrait-bot python -m app.speedtest 5          # 默认测 60MB，1/4/8 连接
docker exec -it portrait-bot python -m app.speedtest 5 120      # 测 120MB
```

输出形如：

```
 1 连接： 1.42 MB/s   用时  41.2s   60.00 MB
 4 连接： 3.85 MB/s   用时  15.2s   60.00 MB
 8 连接： 4.10 MB/s   用时  14.3s   60.00 MB
结论：最快是 8 连接（4.10 MB/s），约为单连接的 2.89 倍
```

如果 4/8 连接和 1 连接差不多，说明瓶颈不在并发：
要么代理/线路只有那么宽（`curl -x <代理> ...` 测得到），
要么是 Telegram 对机器人账号的整体限速（bot 账号不是 Premium，官方只承诺 Premium 最快速度）。

> 连接数不是越多越好：超过 10 容易吃 `FLOOD_WAIT`，那之后所有请求都要等。
> 4~8 是实测比较稳的区间。

## 6. 落盘结果示例

```
/volume1/Portrait/
├── ABC/                        ← 已存在，直接用
│   └── 夏の思い出/             ← 一个图包一个子目录
│       ├── 001.jpg
│       └── 002.jpg
└── 新作者XYZ/                  ← 原来没有，自动新建
    └── 某图包/
        └── ...

/data/archives/ABC/[ABC] 夏の思い出.zip   ← 原包留档（不想留就改 keep_archive: false）
```

重复发同一个包 → 自动合并，重名文件加 `__1` 后缀，不覆盖。
作者识别不出来 → 任务挂“待确认”，**不会**在图库里建“未识别作者”垃圾目录。

---

## 7. 我做过的自测（真实输出）

沙箱里跑了四组测试（`_selftest/`），可复现：

```
== 作者识别 == 8/8 通过
  [ABC] 夏の思い出.zip            -> ABC        (开头方括号)
  [社团 (ABC)] 夏の思い出.rar      -> ABC        (社团(作者))
  ABC - 夏の思い出.7z             -> ABC        (作者 - 标题)
  ABC_夏の思い出_001.zip          -> ABC        (作者_标题)
  @abc_art 图包.zip               -> abc_art    (@handle)
  [ＡＢＣ] テスト.zip              -> ABC        (全角+别名映射)
  夏の思い出.zip                   -> None       (正确地不瞎猜)

== 目录匹配 == 精确 / 忽略大小写 / 归一化 / 相似度待确认 / 新建 全部符合预期

== 解压 ==
  无密码 zip                    -> ok=True
  加密 zip（密码本第2条命中）      -> ok=True pwd='SecondPwd' files=3
  7z 命令行拼装                  -> 含 -bsp1 -mcp=936 -o<dir> -p<pwd>

== 端到端 ==
  加密包 -> 解密 -> 作者ABC -> /library/ABC/测试图包 -> 原包进 archives/ABC
  重复发送 -> 合并，jpg 6 个（3+3，重名加后缀）
  未知作者 -> waiting，不建垃圾目录

== 分卷 ==
  命名解析      part1/part2/.r00/.z01/.7z.001/.zip/普通文件 全部正确
  首卷排序      .rar 在 .r00 前、part1 在 part2 前、.001 在前
  收卷          part2 先到 -> 建组不收尾；part1 到 -> 同组 2 卷 -> 自动入队并指向 part1
  静置窗口      刚到的卷不处理；静置到期才处理
  缺卷接管      单发 X.rar 解压报缺卷 -> 转 waiting_volumes，补 .r00/.r01 后自动下发
  超时          30 分钟不齐 -> failed，错误写明“分卷不齐（3 卷）”
  分流          普通 zip 不进分卷；part2/part1 都并入同一组任务

== WebUI == / /rules /task/1 /api/tasks /api/preview /api/config 全部 200 且内容正确
```

**未在本机验证的三项**（这台 Mac 上没有真 7z 二进制、也没有你的 Telegram/代理）：

1. 真实 7z 解 RAR5 加密包 —— 容器里装的是 `p7zip-full` + `unar` 双保险，需你首次部署时用一个真包确认
2. MTProto 经代理的实际下载 —— 需要你的 bot token 和代理
3. 真实多卷 RAR 的完整解压 —— 分卷的“收/等/超时”逻辑已用假卷测过，但真包解压还得容器里跑一次

---

## 8. 已知限制（先知道，别踩）

1. **作者识别靠文件名**。命名混乱的包会进“待确认”，这是设计如此，比乱放安全。
2. **RAR 试密码很慢**：每个错误密码都要把包读完才知道错。密码本别塞几千条；已做“包指纹→密码”缓存，同批包只试一次。
3. **单并发**：同时只处理一个包，避免 NAS 磁盘打满。想并行把 `tg.max_parallel`（未启用）改代码里的队列消费数。
4. **拍频道历史拿不到**：bot 无法主动遍历频道消息。要做“订阅某频道自动抓”得再加 userbot（二期）。
5. **GBK 乱码**：zip 由 `7z -mcp=936` 处理；rar 一般没问题；仍有乱码的包会在 WebUI 显示乱码目录名，手动改名即可。
6. **Bot 首次登录**：如果这个 bot 之前配过 webhook，与 MTProto 无关，不用管；但同一个 bot 别同时跑两套轮询，会抢更新。

---

## 9. 排障

```bash
docker compose logs -f --tail=100          # 看卡在哪一步
curl http://127.0.0.1:8099/healthz         # WebUI 活着没
docker exec -it portrait-bot sh -c 'curl -x http://192.168.1.10:7890 -s -o /dev/null -w "%{http_code}\n" https://core.telegram.org'
docker exec -it portrait-bot 7z i | head   # 7z 是否正常
docker exec -it portrait-bot ls -ld /library
```

| 现象 | 原因 |
|---|---|
| `[tg] 启动失败` | token/api_id/api_hash 没填，或代理不通（先跑上面那条 curl） |
| 发文件没反应 | 白名单开了且你的 id 不在里面（发 `/id` 看），或容器日志无更新=没连上 |
| 状态“密码错误” | 已试完密码本所有密码。到 WebUI → 密码本补上，点「重新处理」，**不用重发文件** |
| 状态“密码错误”但密码本是空的 | 包有密码但一条都没配 |
| 状态“压缩包损坏” | 文件不完整或根本不是压缩包（7z/unzip 都报 central directory / not archive） |
| 状态“缺少分卷” | 分卷没齐，30 分钟内补齐会自动继续 |
| 下载慢 | 调 `config/config.yaml` 的 `tg.download_workers`（默认 4 连接），或换代理节点 |
| 归档到“待确认”不落盘 | 库里已有相似目录，WebUI 里填作者名点“按此作者归档” |
| 图库没写权限 | `/library` 宿主机目录属主不是 PUID，`chown -R 1026:100 /volume1/Portrait` |
| 状态「图库不可写」但目录明明是你的 | NAS 改共享权限/回收站设置会把整棵树刷成 `000`（2026-11-26 就发生过）。属主是自己的话程序现在会自动改回 775；不是属主就按提示 chown |
| 提示「下载目录不可写 / 任务库只读」 | NAS 把 `data/`、`config/` 的属主改成了登录账号（uid 1000），容器进程（PUID）写不了。**重启容器就好**——启动时 entrypoint 会把属主改回来；现在空闲时会自动重启修复，有任务在跑时只提示不重启 |
| 提示「下载目录不可写 / 任务库只读」 | NAS 把 `data/`、`config/` 的属主改成了登录账号（uid 1000），容器进程（PUID）写不了。**重启容器就好**——启动时 entrypoint 会把属主改回来；现在空闲时会自动重启修复，有任务在跑时只提示不重启 |
| 下载报 `[Errno 13] Permission denied: /data/incoming/...` | `data/` 被 root 或别的用户占住了（SMB 拷文件、root 手动操作都会）。`chown -R 1026:100 /volume1/docker/portrait-bot/data` 后点「重新处理」 |

### 9.1 权限报错怎么读（2026-11-16 改）

以前失败提示会给出 `chown -R 1026:100 '/volume1/Portrait/<作者>'`，而那个作者目录是**要新建**的，
在 NAS 上执行只会得到 `chown: cannot access '...': No such file or directory`。
现在提示会自己判断：

```
归档失败（权限）：PermissionError: Permission denied
目标目录：/volume1/Portrait/阿半天很开心（还不存在，需要新建）
最近的存在上级：/volume1/Portrait（uid=0 gid=0 权限=755）
容器内进程：uid=1026 gid=100
在 NAS 的 root 终端执行：
  ls -ld '/volume1/Portrait'
  chown 1026:100 '/volume1/Portrait'       # 只改这一层，不动里面的文件
```

要点：**新建作者目录需要父目录可写**，所以要对 `最近的存在上级` 下手，而不是对不存在的目标目录下手。
不想改属主就用 ACL：`setfacl -m u:1026:rwx '/volume1/Portrait'`（绿联/群晖的共享目录更常见）。

同一份信息也能直接查：

```bash
docker exec -it portrait-bot ls -ld /library
curl -su admin http://127.0.0.1:8099/api/env    # uid/gid/属主/能否新建目录
```

要看 NAS 上的真实路径而不是容器里的 `/library`，在 `.env` 里加一行（可选）：

```
HOST_LIBRARY_ROOT=/volume1/Portrait
```


---

## 10. 文件清单

```
portrait-bot/
├── docker-compose.yml       # 端口 8099->8080，挂 /volume1/Portrait
├── Dockerfile               # python3.11-slim + p7zip-full + unar + libarchive
├── entrypoint.sh            # PUID/PGID 处理
├── preflight.sh             # 部署前自检（凭据/权限/空间/端口）
├── install.sh               # 一键部署（自检→构建→启动→等就绪）
├── update.sh                # 增量更新（重建重启 / 合并白名单，备份 .env）
├── recover.sh               # 救火：清掉热更新残留、用宿主 app/ 或 tar 包复位代码
├── requirements.txt
├── .env.example
├── config/
│   ├── config.yaml          # 规则都在这里
│   └── passwords.txt        # 密码本
├── app/
│   ├── main.py              # WebUI + TG 同进程
│   ├── config.py            # YAML + env 合并
│   ├── db.py                # sqlite：任务/日志/密码缓存/去重
│   ├── extract.py           # 7z/unar/unzip + 密码本 + GBK + 嵌套
│   ├── organize.py          # 作者识别 + 目录匹配 + 落盘
│   ├── volumes.py           # 分卷识别 / 暂存 / 等齐 / 超时
│   ├── linkgrab.py          # 链接抓取：标题 + 图片 -> 图包目录
│   ├── worker.py            # 流水线
│   ├── tg.py                # Telethon（bot token + 代理）
│   ├── web.py               # FastAPI + Basic Auth
│   ├── llm.py               # 大模型仲裁（OpenAI 兼容）
│   ├── updater.py           # 更新自检（只读：路径 / 权限 / 模板清单）
│   ├── settings.py          # 按段改 YAML（保留注释）
│   └── templates/           # 看板 / 任务详情 / 规则试算 / 密码本 / 大模型（更新页是内联的）
└── _selftest/               # 10 组自测脚本，可本地复跑
```

本地复跑自测（不碰 Docker、不连 Telegram）：

```bash
python3 -m pip install pyyaml fastapi uvicorn jinja2 python-multipart telethon
python3 _selftest/test_core.py
python3 _selftest/test_pipeline.py
python3 _selftest/test_volumes.py
python3 _selftest/test_web.py
python3 _selftest/test_linkgrab.py
python3 _selftest/test_auth.py     # 鉴权（Cookie / API 401 不弹框）
```

---

## 11. 如果你坚持要用“本地 Bot API 服务器”

只有当 NAS 能直连 Telegram DC 时才成立。不能直连又要用，就必须在网络层解决（让容器所有流量走代理），比如：

- 宿主机上跑 Clash TUN，把容器网关指向 TUN
- 或给容器加 `--network container:<透明代理容器>`，由代理容器做 redirect

这条路维护成本比换 MTProto 高得多，所以默认没有采用。
