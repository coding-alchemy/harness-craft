# online-media-reader 架构与实现

**v0.1.0 · 从一条公开链接到一份可以回查原文的 Markdown**

把一条抖音、B 站或小红书链接交给 Agent，读者可以先看一句话概括，再读完整文章，最后按时间戳回到视频原话。遇到图文，读者可以按原图顺序逐张核对文字。脚本清理中间文件后，读者仍可在运行目录回查已保存的字幕片段、原图或画面复核材料。

整个项目围绕两个问题展开。**文字从哪里来？** 脚本先确认是哪条内容，再检查平台字幕是否足够完整，必要时转写原音或逐图识别。**这份文字经过了什么处理？** 脚本保留来源和证据，Agent 根据复核状态校对、整理，最终交付同一个文件。

| 想了解什么 | 阅读路线 |
| --- | --- |
| 30 秒了解能力 | [支持范围与架构图](#overview) → [三种真实输出形态](#examples) |
| 5 分钟跟完一次读取 | [离线跑通一条样例](#start) → [文字来源决策](#decision) → [找到正文和证据](#delivery) |
| 判断能否交付 | [画面复核](#review) → [阅读整理](#reading) → [失败与耗时](#operations) |
| 维护实现 | [模块与数据边界](#modules) → [三平台适配](#sites) → [视频处理](#video) / [图文处理](#gallery) → [验证入口](#tests) |

<a id="overview"></a>

## 1. 支持范围与架构

| 公开单条内容 | 可用入口 | 脚本取得的文字 | 可以回查什么 |
| --- | --- | --- | --- |
| 抖音 | 视频、图文详情、指向单条作品的 `modal_id`、官方短链 | 视频的人工或自动字幕、语音转写，图文的逐图文字 | 时间段、转写证据帧或对应原图 |
| B 站 | BV 视频、指定分 P、`b23.tv` 短链 | 所选分 P 的平台字幕或语音转写 | 当前分 P 对应的时间段或转写证据帧 |
| 小红书 | 图文笔记、视频笔记、官方分享短链 | 图文逐图识别，视频走语音转写 | 原图、识别快照或转写证据帧 |

项目处理一次调用中的一条内容。它不遍历账号和合集，不接管登录态，不处理私密作品，也不提供翻译、事实核查或通用下载服务。页面补取或抖音媒体访问需要时，脚本才会启动匿名浏览器。页面明确要求登录、验证码或表明内容受限时，读取应停止。**仅字幕需要登录**与**整条视频受限**会走不同分支，见[平台适配](#sites)。

![架构总图。三平台数据汇入 ContentManifest，脚本选择文字来源并发布报告，Agent 根据状态复核和整理。](./assets/architecture.svg)

图中的三条取字路径共用同一份内存对象。普通运行由一个 Python 入口依次推进，按需启动外部进程。图中的汇合表示数据流，三条路径不会对同一条内容并行竞速。可靠字幕在要求核验时也能和转写同时出现在报告里。

- **平台适配器**回答“这是哪条作品，有什么可读的材料”。它们消化各站不同的页面结构，交给下游相同的数据类型。
- **处理器**回答“哪些文字能当正文”。视频把首选文字放到第一条轨道，图文把识别结果写回对应图片。ASR 指自动语音识别，OCR 指图片文字识别。
- **运行目录**回答“结果存在哪里，失败后还能查什么”。正文、运行状态、证据和可删除的中间材料分开管理。
- **Agent**回答“哪些字有画面依据，读者应该先读什么”。脚本不会自行看图决定用哪个专名，也不会自动写出文章。

<a id="examples"></a>

### 同一个入口，三种结果

以下摘自固定样本的离线运行。平台响应使用样本，下载、转写与图片识别使用替代命令。它们能复现程序如何选择路径、生成文件与报告状态，不能代表在线可访问性、模型准确率或真实速度。

| 样本 | 探测与处理 | 在结果里能看到什么 |
| --- | --- | --- |
| [6 秒的 B 站视频](../tests/fixtures/bilibili_subtitle.json) | 人工字幕覆盖 0–2.5 秒、3–6 秒，合计 5.5 秒，约 91.7% | `use_subtitle`，直接生成连续原文与两条时间行。未调用下载器、FFmpeg 或转写模型 |
| [60 秒但只有 6 秒字幕的视频](../tests/test_video_pipeline.py#L71) | 覆盖率 10%，尾部空缺 54 秒。探测给出 `invalid`，开始转写 | `use_asr`，转写排第一轨，原自动字幕标为“可能不完整”。有证据帧时还要复核 |
| [两张图的小红书笔记](../tests/test_evidence.py#L107) | `use_ocr`，调用两次识别。第二次成功返回空文字 | 保留“第 2 张”和“未识别到文字”，索引仍保留两个原始位置。本例用两份文本文件模拟原图 |

第二个样本的基础报告已经在磁盘上，入口同时返回以下字段。**`complete` 表示本次脚本执行结束，`pending` 表示画面复核还没完成。** 交付方需要读两个字段。

```json
{
  "status": "success",
  "stage": "complete",
  "processing_path": "语音转写（ASR）",
  "review_required": true,
  "review_status": "pending"
}
```

<a id="start"></a>

## 2. 安装与第一次运行

### 先用仓库样本看结果

在仓库根目录的终端执行下面的命令。它把测试样本只注入这一次命令，使用同一份读取、字幕检查、渲染与文件发布代码。链接仅用于路由，执行不联网、不安装依赖。示例在用户主目录新建持久目录，避开仓库和系统临时目录。

```bash
(
  module="$PWD/online-media-reader"
  demo=$(mktemp -d "$HOME/omr-demo.XXXXXXXX") || exit 1
  cd "$demo" || exit 1
  OMR_FIXTURE="$module/tests/fixtures/bilibili_subtitle.json" \
    python3 "$module/skills/online-media-reader/scripts/read.py" \
    'https://www.bilibili.com/video/BV1sample00'
)
```

打开标准输出 JSON 的 `result_path`。下面是样本的正文节选。第一行结束时间按整秒显示，精确的 2.5 秒仍可在 `evidence/subtitle-cues.json` 找到。

```markdown
## 原始字幕

第一句固定样本字幕。第二句固定样本字幕。

## 人工字幕（zh-CN）

- [00:00:00 → 00:00:02] 第一句固定样本字幕。
- [00:00:03 → 00:00:06] 第二句固定样本字幕。
```

`OMR_FIXTURE` 会跳过平台取数。读真实链接时不要把该变量长期导出到终端环境。

### 安装 Skill，读取公开链接

从仓库根目录运行安装器。之后在希望保存结果的**持久目录**执行读取命令，保留当前工作目录。提示输入时可直接粘贴包含查询参数的完整链接。

```bash
python3 online-media-reader/install_skill.py
S="${CODEX_HOME:-$HOME/.codex}/skills/online-media-reader"
```

在同一个终端切换到保存结果的目录后，执行读取。

```bash
printf '请输入公开单条链接\n'
IFS= read -r URL
python3 "$S/scripts/read.py" "$URL"
```

[安装器](../install_skill.py#L163)只依赖 Python 标准库。`install` 从 [Skill 源目录](../skills/online-media-reader/) 读取文件，经 `preflight` 检查受管文件，再用 `atomic_write` 逐个替换，最后由 `verify` 核对字节与权限。普通文件以 0644 或 0755 安装。内容和权限都相同时跳过写入，未知文件保留。默认遇到受管文件冲突时先停止。确认要替换有差异的受管普通文件时才用 `--force`。写入过程按单文件保证原子性，中途失败时可能已有文件更新。

**安装边界**只包括 Skill 源目录中的发布文件。模块文档、安装器、测试与样本留在仓库。无需编译，也没有常驻服务。安装器不会给 Python 安装包、下载模型或安装浏览器。其他兼容 Agent Skills 的宿主可复制完整 Skill 目录。

也可以直接对已加载此 Skill 的 Agent 说“请读取这条视频，给我完整文章和带时间戳的字幕”，并附上公开链接。单独运行 `read.py` 会生成基础报告。适用的画面复核和三层阅读整理由 Agent 接续完成，详见[复核与交付](#review)。

### 可选参数怎样改变结果

| 传给 [read.py](../skills/online-media-reader/scripts/read.py#L35) 的参数 | 实际变化 |
| --- | --- |
| `--probe-only` | 只返回取字决策，跳过正式运行目录和报告。普通读取已经包含探测，通常无需先跑一次 |
| `--output 路径` 或 `-o 路径` | 指定唯一正文，可替换同名旧文件。证据和状态仍在本次运行目录，不再额外生成默认正文 |
| `--keep-media` | 视频另存 `artifacts/source.mp4`。仅保留副本不要求转写，图文原图默认保留 |
| `--verify-audio` | 已有可靠字幕时额外转写原音供对照，平台字幕仍为主轨。没有可靠字幕时按正常转写处理 |
| `--whisper-model 名称` | 选择转写模型，默认 `small`。仅到达转写分支时才会用到 |

### 分支依赖

以 [requirements.txt](../skills/online-media-reader/requirements.txt) 和外部命令调用为准。依赖应装在执行脚本的 Python 环境或该进程能找到的 `PATH` 中。安装整份清单可用 `python3 -m pip install -r "$S/requirements.txt"`，请按实际分支和环境决定是否安装。

| 环节 | 所需能力 | 何时会用到 |
| --- | --- | --- |
| 直读与判轨 | Python 标准库，部分 HTTP 请求可使用系统 `curl` | 公开响应足以取得字幕时，无需本地识别模型 |
| 匿名页面 | Playwright 和 Chromium | 抖音匿名会话或小红书页面补取。安装 Python 包后还需浏览器，可运行 `python3 -m playwright install chromium` |
| 下载与解码 | `yt-dlp`、系统 `ffmpeg` | 无合适直连时调用下载器。分流合并、提取单声道和取帧分别使用 FFmpeg |
| 语音转写 | `faster-whisper` 和所选模型 | 单独进程加载模型，首次使用可能下载权重 |
| 逐图识别 | `paddleocr==3.2.0`、`paddlepaddle==3.0.0`、Pillow | 版本组合按清单固定。图片读取与转换用到 `PIL`，清单未单独锁定 Pillow |

<a id="modules"></a>

## 3. 模块之间传递什么

```text
online-media-reader/
├── install_skill.py               安装入口
├── README.md · CHANGELOG.md       使用速查与版本能力
├── docs/                          本文与架构图
├── skills/online-media-reader/
│   ├── SKILL.md                   Agent 调用、复核与交付规则
│   ├── requirements.txt           条件依赖
│   └── scripts/
│       ├── read.py · review.py    两个命令行入口
│       └── omr/                    平台适配器、处理器、工作区与子进程
└── tests/                         固定样本、入口和分支测试
```

### 从入口追到消费者

下面按真实调用关系排列。不同功能共享 `omr` 下的模块，控制流程由入口推进，内容数据由处理器就地更新。表中的源码链接指向负责相应行为的定义。

| 调用方式与入口 | 输入 → 关键动作 → 输出或消费者 | 详解 |
| --- | --- | --- |
| 安装 · [install](../install_skill.py#L163) | 源目录与目标位置 → 预检、逐文件写入与核验 → 宿主可加载的 Skill | [安装](#start) |
| 主入口 · [read.main](../skills/online-media-reader/scripts/read.py#L121) | 命令行 → [detect_platform](../skills/online-media-reader/scripts/omr/router.py#L15) → 仅探测或创建 [RunWorkspace.create](../skills/online-media-reader/scripts/omr/workspace.py#L95) | [决策](#decision) |
| 固定分派 · [fetch_manifest](../skills/online-media-reader/scripts/omr/adapters/__init__.py#L11) | 平台、链接、工作区、模式 → 对应 `fetch` → [ContentManifest](../skills/online-media-reader/scripts/omr/model.py#L138) | [平台](#sites) |
| 可选探测 · [_run_probe](../skills/online-media-reader/scripts/read.py#L58) | 清单 → [finalize_probe](../skills/online-media-reader/scripts/omr/subtitles.py#L190) → JSON，调用方据此选动作 | [判轨](#decision) |
| 视频 · [process](../skills/online-media-reader/scripts/omr/pipeline.py#L19) | 轨道与媒体地址 → 选择主轨，按需调用 [media](../skills/online-media-reader/scripts/omr/media.py) 与 [转写进程](../skills/online-media-reader/scripts/omr/whisper_runner.py#L11) → 文字轨和复核态 | [视频](#video) |
| 图文 · 同一 `process` 的首个分支 | 原序 `ImageItem` → [ocr_image](../skills/online-media-reader/scripts/omr/ocr.py#L32) → 逐项写回 `ocr_text` | [图文](#gallery) |
| 普通发布 · [publish_evidence](../skills/online-media-reader/scripts/omr/workspace.py#L227) | 清单与原件 → 持久材料、索引 → [render_markdown](../skills/online-media-reader/scripts/omr/render.py#L62) → [deliver](../skills/online-media-reader/scripts/omr/workspace.py#L319) | [交付](#delivery) |
| 条件复核 · [review.main](../skills/online-media-reader/scripts/review.py#L62) | 运行目录与纠正文件 → [apply](../skills/online-media-reader/scripts/omr/review.py#L232) → 同一份报告和状态 | [复核](#review) |
| 宿主执行 · [SKILL.md](../skills/online-media-reader/SKILL.md#L24) | 证据帧、最新全文和终态 → 逐段核对、整理、替换正文 → 读者 | [整理](#reading) |

`OMR_FIXTURE`、`OMR_WHISPER_BIN` 和 `OMR_OCR_BIN` 是已接入的测试替换点。真实平台与模型路径不依赖这些变量。平台分派为三个明确分支，项目没有动态插件注册、任务队列或常驻模型池。两个 CLI 都是同步入口，子进程的结果由父进程等待并校验。

### 四种容易混淆的数据

| 数据 | 生命周期 | 关键字段与用途 |
| --- | --- | --- |
| `ContentManifest` | 本次读取的内存对象 | `platform`、原始与规范 URL、`content_type`、标题、作者、时长、`subtitle_tracks`、`subtitle_probe`、`media_sources`、`image_items`、`processing_path`、`review` 等。连接平台与处理器 |
| `manifest.json` | 普通运行的持久状态 | [state_payload](../skills/online-media-reader/scripts/omr/workspace.py#L410) 记录阶段、状态、内容 ID、结果位置、保留文件、证据入口、复核状态和出错原因。复核命令据此恢复运行 |
| `review/input.json` | 转写主轨可复核时生成 | `version`、`content` 和 `cues`。`content` 来自 [to_dict](../skills/online-media-reader/scripts/omr/model.py#L201) 的重渲染快照，不含运行时 Cookie 路径与媒体直连对象 |
| stdout JSON | 每次命令返回给调用方 | 普通成功从 [success_payload](../skills/online-media-reader/scripts/omr/workspace.py#L429) 取 `result_path`、`run_dir`、`review_required` 等。证据位置另查运行清单。仅探测有独立字段集 |

`SubtitleTrack` 包含语言、种类和一组 `SubtitleCue`。下文的 **cue** 指带有 `start`、`end` 和 `text` 的一段字幕。一个轨道可以有很多段，一个报告也可以有多轨。第一轨决定连续原文，其余轨道供对照。图文用带原图序号的 `ImageItem`，没有字幕时间轴。

<a id="sites"></a>

## 4. 三个平台如何确认作品身份

[router.py](../skills/online-media-reader/scripts/omr/router.py) 先在本地按官方主域和子域识别平台。相似域名后缀不能通过同一检查。短链展开、提取作品 ID 和判定内容类型各自由平台适配器完成。`read.py` 只拿统一清单，不依赖特定页面的字段名。

### 抖音 · 详情页形态和内容类型分开判断

[normalize_url](../skills/online-media-reader/scripts/omr/adapters/douyin.py#L45) 识别 `/video/<数字>`、`/note/<数字>`、数字 `modal_id`，以及 `v.douyin.com` 展开后的官方目的地址。[fetch](../skills/online-media-reader/scripts/omr/adapters/douyin.py#L92) 先读公开页面，从 `_ROUTER_DATA` 的条目里找匹配的 `aweme_id`。页面是空壳，或图文详情缺乏判型信息时，适配器才尝试匿名会话补取。

- `images` 非空或 `aweme_type == 2` 即进入图文分支。因此即便路径写着 `/video/`、入口是弹窗，或条目带视频字段和配乐，图集仍按图取字。同图优先在 `url_list`、再在 `download_url_list` 中选首个非空地址。
- 明确的 `/note/` 在补取后仍无法判型时停止，避免把配乐写成正文。其他视频入口在符合回退条件时可带着字幕不可访问原因继续尝试媒体路径。
- 对视频，[字幕选择](../skills/online-media-reader/scripts/omr/adapters/douyin.py#L265) 从 `cla_info.caption_infos` 挑一个可处理的候选。[媒体线索](../skills/online-media-reader/scripts/omr/adapters/douyin.py#L252)可将 `play_addr` 中的同一个播放地址同时用于转写和合成流。

**核对点**见 [抖音测试](../tests/test_douyin.py)，重点看官网短链、目标条目、图文判型和匿名补取。视频入口成功不代表可以跳过条目 ID 核对。

### B 站 · 同一 BV 号可能有多个时间轴

假设链接带 `?p=2`。[fetch](../skills/online-media-reader/scripts/omr/adapters/bilibili.py#L82) 从 `/x/web-interface/view` 取得页面列表，定位第二个分 P 的 `cid` 和时长，再用它们请求 `/x/player/wbi/v2`。分 P 超界、元数据明确指向另一视频或页码时停止。播放器字幕数据与所选 BV 号、`cid`、页码明确冲突时，该字幕无效。两类错误的影响范围不同。

| [字幕接口](../skills/online-media-reader/scripts/omr/adapters/bilibili.py#L214)返回的情况 | 后续行为 |
| --- | --- |
| 有可尝试的候选，即使带仅字幕需登录标记 | 依优先级取一条，下载正文并判轨 |
| 没有候选且 `need_login_subtitle == 1` | `inaccessible`，仅字幕受限，公开视频可走转写 |
| 字幕列表确实是空数组且无上述限制 | `absent`，平台没有返回独立轨 |
| 列表结构损坏、身份冲突、正文或时间不合法 | `invalid`，不借用其他分 P 的字幕 |
| 内容本身明确受限 | 中止读取并报告原因 |

普通模式还会查 [playurl 媒体查询](../skills/online-media-reader/scripts/omr/adapters/bilibili.py#L130) 获取 DASH 流地址，探测模式跳过这步。分离音视频各取优选带宽，复核优先取高度不超过 480 的候选中带宽最高者，无合适候选时取最低带宽视频。**可靠字幕直读仍可能发出媒体地址查询请求**，实际媒体文件的下载由后续处理器决定。分 P 与可用性边界见 [探测测试](../tests/test_subtitle_probe.py)。

### 小红书 · 两种页面结构归到同一个笔记

[normalize_url](../skills/online-media-reader/scripts/omr/adapters/xiaohongshu.py#L90) 处理 `/explore/<id>`、`/discovery/item/<id>` 和 `xhslink.com`，将访问所需的查询参数保留到规范地址。[fetch](../skills/online-media-reader/scripts/omr/adapters/xiaohongshu.py#L232) 优先解析公开页面 `window.__INITIAL_STATE__`，必要时改由匿名 Chromium 读取页面状态中的必要字段。

1. 先按 ID 查 `note.noteDetailMap[id].note`。补充结构 `noteData.data.noteData` 另查错误标志、笔记 ID 与 `normal` / `video` 类型，避免误取推荐内容。
2. 图文逐位置解析 `imageList`，优先取每张图 `infoList` 最后一项的地址，再看图片自身地址。浏览器投影也保留位置，地址缺失会报原图序号。
3. 视频封面不建立图片项。此适配器不读取独立平台字幕，视频进入转写。针对补充结构，[媒体选择](../skills/online-media-reader/scripts/omr/adapters/xiaohongshu.py#L159) 从当前笔记的 `video.media.stream` 中检查 MP4、音视频编码字段和正音频声道数，按主备顺序选择符合限制的 `rednotecdn.com` 地址，统一为 HTTPS。没有合适直连时交给通用下载器。

[小红书测试](../tests/test_xiaohongshu.py)覆盖直读和本地 Chromium 两类入口。测试能证明给定页面结构下的选择结果，平台未来变更仍可能导致提取失败。

### 三个平台共用的访问边界

[匿名浏览器父进程](../skills/online-media-reader/scripts/omr/browser_session.py#L122)启动 [browser_runner.py](../skills/online-media-reader/scripts/omr/browser_runner.py#L15)，按任务取匿名 Cookie 或页面状态。它不读取用户现有的浏览器登录资料。临时 Cookie 供同次访问使用，最终由工作区清理。

[HTTP 层](../skills/online-media-reader/scripts/omr/platform_http.py#L89)在限定时间内读取正文，对配置了检查器的错误响应也查看内容限制。经 `fetch_text` 的请求遇到 HTTP 412 时可在剩余时间内尝试系统 `curl`。这条路径与字幕请求的瞬时错误重试分开。明确的限制不能当成普通网络失败继续下载。

[完整性检查](../skills/online-media-reader/scripts/omr/platform_http.py#L49)还会检查剩余长度和 `Content-Range`。例如资源共 1000 字节，即使收齐 `bytes 0-499/1000` 这 500 字节，仍不能把它当成完整原件。覆盖全资源的 206 响应可以通过。若响应没有可用长度或范围信息，这一检查无法独立证明远端内容完整。

<a id="decision"></a>

## 5. 为什么有时直接读字幕，有时要下载视频

```mermaid
flowchart TD
    A["read.py 接收一条 URL"] --> B["识别平台，取得内容清单"]
    B -->|内容受限等错误| X["停止并报告失败阶段"]
    B -->|可继续| C["确定内容类型和字幕状态"]
    C -->|仅探测| P["返回 decision 和原因"]
    C -->|普通图文| G["原序逐图 OCR"]
    C -->|普通视频| D{"首选字幕可靠？"}
    D -->|可靠| E["平台字幕为主轨"]
    D -->|缺失、不可用或质量不足| F["下载原音并转写"]
    E -->|要求核验| H["转写核验原音"]
    E -->|默认| I["发布证据和基础报告"]
    H --> I
    F -->|有文字| J["转写为主轨，尝试取帧"]
    F -->|无文字| K["注明转写无结果"]
    G --> I
    J --> I
    K --> I
```

上图显示正常读取的主分支，下载、依赖或协议错误走[失败出口](#operations)。`--keep-media` 单独控制保留副本，不参与主轨优先级选择。

### 仅探测时先读 decision

```bash
python3 "$S/scripts/read.py" "$URL" --probe-only
```

[探测入口](../skills/online-media-reader/scripts/read.py#L58) 在启动目录的 `.media/.probe-*` 临时目录中调用 `fetch_manifest(..., probe_only=True)`。它可以访问页面、启动匿名浏览器、读取字幕正文。返回前尝试清理临时目录与 Cookie。它不下载音视频和图集，不做转写、OCR 或阅读整理，不留下正式报告。下面是前述 60 秒样本的返回值。

```json
{
  "decision": "use_asr",
  "status": "invalid",
  "reason": "覆盖率 10% 低于 80%；存在 54 秒尾部覆盖缺口",
  "elapsed_ms": 0
}
```

- `decision` 表示下一步做什么。`use_subtitle` 表示可以直读，`use_asr` 表示视频需要转写，`use_ocr` 表示图文应按图识别。探测成功无法保证后续下载或模型一定成功。
- `status` 描述独立字幕轨。`usable` 可用，`absent` 没有独立字幕，`inaccessible` 访问失败或预算耗尽，`invalid` 数据或质量不合格。视频和图文都可能返回 `absent`，不能只用它决定是否转写。
- `reason` 给出原因，`elapsed_ms` 记录探测计时。上例从固定清单补齐判定，值为 0。普通读取会重新获取清单，没有跨命令复用该次探测结果的缓存。

### 只判断最有希望的一轨

[优先级](../skills/online-media-reader/scripts/omr/subtitles.py#L62)依次是中文人工、中文自动、其他语言人工、其他语言自动。选择时规范化语言标识，处理 `ai-` 前缀等差异。在线阶段只对首选候选取正文，失败后不会逐条试完其余候选。普通视频处理仍会对手上的轨道执行质量检查，最终以 `processing_path` 反映实际选择。

[WebVTT / SRT 解析器](../skills/online-media-reader/scripts/omr/subtitles.py#L209)处理逗号或点号小数秒、标识行、时间行设置和注释。识别到错误时钟或损坏时间分隔符时，整轨判为无效，不能只交付坏段之前的前缀。B 站使用 JSON 的 `from`、`to`、`content`，转换后也由同一套质量规则评估。

### 怎样判断“够完整”

设视频时长为正数 `D` 秒。[assess_track](../skills/online-media-reader/scripts/omr/subtitles.py#L77) 同时检查文字量、时间顺序、覆盖率和间隙。只要出现一项问题，当前轨就不能直接充当可靠全文。

| 检查 | 已知时长 | 时长未知或非正 |
| --- | --- | --- |
| 内容 | 非空文本去掉空白后，至少 `max(4, ceil(D / 30))` 个字符 | 至少 4 个字符 |
| 顺序 | 每段结束不能早于开始，后一段开始不能早于前一段开始 | 同左 |
| 边界 | 有文字片段开头和结尾各容许 2 秒越界。计算时裁到 `[0, D]` | 下界裁到 0，无法核对片尾 |
| 覆盖 | 只统计有文字且长度为正的区间，合并重叠后至少覆盖 80% | 不推算覆盖百分比 |
| 缺口 | 开头、片中、结尾的单个空缺均不得超过 `max(30, 0.1 × D)` 秒 | 仅查片中缺口，最多 30 秒 |

例如 4 秒视频只有一段 1–4 秒的四字字幕，字符数够，覆盖率只有 75%，仍需转写。再如 600 秒视频的两段字幕覆盖 0–250 秒和 320–600 秒，合计覆盖约 88.3%，但中间 70 秒超过允许的 60 秒，仍不通过。阈值衡量材料是否适合直接使用，无法证明专名、数字和语义准确。

[SubtitleProbeBudget](../skills/online-media-reader/scripts/omr/subtitles.py#L23) 以单调时钟计算共享的 30 秒截止时间。抖音和 B 站取相关页面及字幕时使用剩余时间。[run_probe_request](../skills/online-media-reader/scripts/omr/subtitles.py#L46) 包装的操作遇到瞬时网络故障或 HTTP 5xx，可在剩余预算内再试一次。小红书在仅探测时也使用这一预算，普通读取的直连和浏览器路径则分别设置超时。**30 秒只约束相应的探测路径**，下载、转写、取帧和整理另计。

<a id="video"></a>

## 6. 视频如何取得主轨和原音对照

### 先决定是否值得下载

真正决定是否需要取得媒体字节的是 [pipeline.process](../skills/online-media-reader/scripts/omr/pipeline.py#L19)。它先分出图文，再通过 `choose_track` 和 `assess_track` 决定视频主轨。

| 字幕与选项 | 主轨 | 额外开销 | 画面复核 |
| --- | --- | --- | --- |
| 可靠，默认 | 平台字幕 | 无媒体下载、无模型转写 | 不需要 |
| 可靠，只保留媒体 | 平台字幕 | 取得保留副本，分离流需要合并 | 不需要 |
| 可靠，要求原音核验 | 平台字幕 | 下载、解码、ASR。有文字时增加核验轨，无文字时注明核验无结果 | 不为附轨取帧 |
| 未取得可靠字幕 | 非空的 ASR 转写 | 下载、解码、ASR，按需另取复核视频 | 尝试为主轨取帧 |
| 原字幕不可靠，ASR 也无文字 | 无可用全文 | 已执行转写，说明中标为“未获得文字（转写无结果）” | 无可复核的转写段 |

最后一种情况需要特别留意。[空转写分支](../skills/online-media-reader/scripts/omr/pipeline.py#L105)可能留下一条质量未通过的在线轨道，[渲染器](../skills/online-media-reader/scripts/omr/render.py#L89)仍可能从第一轨生成“原始字幕”。仅凭这个标题或一份字幕快照无法认定全文可用。此时应保留限制说明，跳过阅读整理。

### 下载、解码和转写

```mermaid
sequenceDiagram
    participant P as pipeline.process
    participant M as media
    participant W as 转写进程
    participant R as 复核材料
    P->>M: 取得转写用媒体
    M-->>P: work/source.m4a
    opt 同时保留媒体
        P->>M: 获取或合并完整副本
        M-->>P: artifacts/source.mp4
    end
    P->>M: FFmpeg 提取单声道 WAV
    P->>M: 音频、模型、语言与提示
    M->>W: 启动 whisper_runner.py
    W-->>M: JSON 时间段列表
    M-->>P: 校验前的原始段
    P->>P: 检查非空段时间和顺序
    alt 转写作为主轨
        P->>R: 按段取帧并保留输入
        R-->>P: pending 或 unavailable
    else 仅核验或空转写
        P->>P: 保留平台主轨或注明无结果
    end
```

1. **取得输入。** 下载抖音媒体时，若既无可用直连也无可复用的 Cookie，[_ensure_media_access](../skills/online-media-reader/scripts/omr/pipeline.py#L124) 会尝试建立匿名会话。 [_acquire_audio](../skills/online-media-reader/scripts/omr/pipeline.py#L137) 优先使用适配器给出的音频地址，小红书也可使用合成流。没有适用地址时，[下载器](../skills/online-media-reader/scripts/omr/media.py#L81)按 `bestaudio/best` 取音频或带视频的合成流。`work/source.m4a` 是内部文件名，不能据扩展名断定里面只有声音。
2. **保留副本。** [_download_keep_copy](../skills/online-media-reader/scripts/omr/pipeline.py#L151) 对分离音视频分别下载并用 FFmpeg 合并，对合成流直接保存，否则走下载器的保留模式。完整副本从 `work/source.mp4` 替换到 `artifacts/source.mp4`。与转写用输入分开取得，组合选项可能多下载一次。
3. **准备转写。** [extract_audio](../skills/online-media-reader/scripts/omr/media.py#L109) 把媒体转成单声道 `audio.wav`。[_transcription_context](../skills/online-media-reader/scripts/omr/pipeline.py#L185) 查看真实标题及作者，包含 U+3400–U+9FFF 汉字则指定 `zh`，将可用字段合成最多 240 个字符的提示。用作标题的首行描述有效，自动补出的标题不参与判断。其余情况由模型识别语言。中文作者发布外语内容时，这一启发式可能误判。
4. **接收片段。** [transcribe_audio](../skills/online-media-reader/scripts/omr/media.py#L136) 通过独立 Python 进程运行 faster-whisper。子进程给出含 `start`、`end`、`text` 的列表。父进程解析 JSON，[track_from_asr_segments](../skills/online-media-reader/scripts/omr/subtitles.py#L285)按原顺序校验有文字的段，随后构造 `kind=asr` 的轨道。
5. **安排主次。** 可靠字幕始终在核验轨之前。转写为主时，如果仍有可显示的原字幕，则置于其后并提示可能不完整。两轨之间存在差异时，由读者对照，脚本不把冲突内容自动拼成一个版本。

时间校验同时适用于主轨和核验轨。空白段跳过。非空段时间须能转换为有限数字，布尔值无效，且满足 `0 ≤ start < end`，开始时间不能倒退。允许同起点、合法交叠与静音间隙。比如第 1 段正常、第 2 段空白、第 3 段时间倒置，报错仍指向**原第 3 段**。坏时间会阻止本次正文发布，不能作为“核验无结果”略过。相关行为见[视频处理测试](../tests/test_video_pipeline.py)。

<a id="gallery"></a>

## 7. 图文如何保证第几张图就对应第几段文字

图集进入 `process` 后先于视频逻辑返回。适配器创建 `ImageItem(index, url)`，序号从 1 开始。同一图片的多个地址只选一个。已明确是图集却没有可用图片，或者中间一张不存在地址，应在适配阶段报告缺口。图集的配乐不触发语音转写，视频封面也不会额外执行 OCR。

```mermaid
flowchart TD
    A["平台按原序创建图片项"] --> B{"各位置都有地址？"}
    B -->|缺图| X["指出缺失位置或图集错误"]
    B -->|有| C["下载并检查下一张原图"]
    C -->|失败| E["按原图号报告环节与原因"]
    C -->|成功| D["保留原件，按需转换再识别"]
    D -->|超时、异常或无效输出| E
    D -->|返回有效文字字段| F{"去空白后有文字？"}
    F -->|有| G["写回该图的文字"]
    F -->|空| H["原位标注未识别到文字"]
    G --> I{"还有图片？"}
    H --> I
    I -->|有| C
    I -->|没有| J["发布原图、快照和正文"]
```

| 阶段与实现 | 输入、判断与副作用 | 输出与失败语义 |
| --- | --- | --- |
| [逐图下载](../skills/online-media-reader/scripts/omr/media.py#L52) | 按原序写入 `work/images/001.ext` 等文件，后缀不符合约束时用 `.img` | 响应提前结束、资源不完整、空文件等均属下载失败 |
| [图像准备](../skills/online-media-reader/scripts/omr/ocr_runner.py#L25) | 用 Pillow 打开图片。格式不适用时转为 JPEG，面积超过 1,600,000 像素时按比例缩小。转换件位于 `work/ocr/` | 模型输入可以是缩小的副本，证据保留下载原件。细小文字可能受缩放影响 |
| [模型进程](../skills/online-media-reader/scripts/omr/ocr_runner.py#L56) | 使用中文 PaddleOCR，检查结果存在且每个 `rec_texts` 都是字符串列表，再按行拼接 | 输出一个含字符串 `text` 的 JSON 对象。没有模型结果或字段结构错误均算失败 |
| [父进程接收](../skills/online-media-reader/scripts/omr/ocr.py#L32) | 每张图片单独启动、限时 600 秒，检查退出状态、完整 JSON 和文字编码 | 只有有效文字字段去除首尾空白后为空，才进入无字分支。超时、日志污染、不可解码结果均报告失败 |
| [证据发布](../skills/online-media-reader/scripts/omr/workspace.py#L227) | 所有图片处理完成后，按原编号保存原件和 `ocr-snapshot.json` | 每张图片有独立小节。全部无字时处理路径也说明 OCR 无结果 |

模型首次加载时可能向标准输出写进度或日志。[_isolate_result_channel](../skills/online-media-reader/scripts/omr/ocr_runner.py#L47) 在导入模型前保留一条专用结果通道，把普通标准输出和原生库日志转到标准错误。父进程解析整个结果，避免从日志的最后一行猜测 JSON。

**看一个三图例子。** 若第二张是无字照片且识别成功，报告仍有第 1、2、3 张，第 2 张标为“未识别到文字”。若第二张下载失败，程序报告第 2 张下载失败，已有正文不被新结果替换。第 3 张不会顶替第 2 张。对应测试见 [OCR 进程](../tests/test_ocr_runner.py)和[图文证据](../tests/test_evidence.py#L107)。

<a id="delivery"></a>

## 8. 报告、运行清单和证据如何落盘

### 普通读取的发布顺序

```mermaid
sequenceDiagram
    participant C as read.py
    participant W as RunWorkspace
    participant F as 运行目录
    participant D as 正文目标
    C->>W: create，随后 bind_manifest
    W->>F: 初始化，绑定内容 ID 并记录阶段
    C->>C: process 处理视频或图文
    C->>W: publish_evidence
    W->>F: 保存原件或快照，引用已备好的复核材料
    W->>F: 最后写 evidence/index.json
    C->>C: render_markdown 带上索引位置
    C->>W: deliver
    W->>D: 暂写后替换唯一正文
    C->>W: complete
    W->>F: 清 Cookie，记终态，删除 work
    C->>W: success_payload
    W-->>C: 返回状态与路径
    C->>C: 向 stdout 输出 JSON
```

[create](../skills/online-media-reader/scripts/omr/workspace.py#L95) 依据启动目录定位 `.media`，先用 `unknown` 创建运行目录。取得规范地址后，[bind_manifest](../skills/online-media-reader/scripts/omr/workspace.py#L296) 改为平台、内容 ID 和含时区的时间，必要时追加 `-2` 等后缀，并修正目录内 Cookie 的位置。标题变化不会改变内容 ID。无法从规范地址提取 ID 时使用稳定的替代标识。

普通运行拒绝把持久结果放在系统临时目录，包括解析符号链接后落入临时目录的路径。`--output` 只改变正文位置，无法替代持久运行目录。以下是多种运行可能产生的文件合集，单次运行只包含适用项。

```text
启动目录/.media/
├── tools/                          跨运行保留的模型缓存
│   ├── faster-whisper/
│   └── paddleocr/
└── <平台>-<内容ID>-<时间>/
    ├── content.md                  默认正文，指定输出时改写指定位置
    ├── manifest.json               运行状态和证据入口
    ├── evidence/
    │   ├── index.json              材料清单与正文位置
    │   ├── subtitle-cues.json      无需画面复核时的首轨快照
    │   ├── ocr-snapshot.json       每张图的序号、地址和 OCR 原文
    │   ├── images/                 逐图原件
    │   └── verification.md         Agent 整理核对记录
    ├── review/
    │   ├── input.json              复核前的内容和 cue 映射
    │   ├── frames/                 已登记证据帧
    │   └── corrections.json        通过校验的复核结果
    ├── artifacts/source.mp4        要求保留且成功发布的媒体
    └── work/                       成功后清除，失败时可能保留诊断材料
```

### 从一份正文查回证据

1. 读取 stdout 的 `run_dir` 和 `result_path`。如果使用 `--output`，正文可以在运行目录之外。正文来源区显示的证据索引路径以**正文所在目录**为基准。
2. 打开 `run_dir/manifest.json`，按其中 `evidence_path` 从**运行目录**找到 `evidence/index.json`。旧清单可能没有该字段。
3. 索引的 `entries[].path` 同样相对**运行目录**，无需再拼一次 `evidence/`。默认 `result_path` 为 `content.md`，显式指定输出时记录解析后的绝对路径。
4. `kind=subtitle` 指向主轨快照，包含轨道语言、种类以及每段的精确起止秒和原文。`kind=ocr` 逐图指向原件，另在 `evidence/ocr-snapshot.json` 按序号查文字。`kind=review` 指向已有的 `review/input.json`，避免再复制一套转写和图片。

下面是 6 秒样本的实际索引。索引列的是脚本登记的关键材料，未必枚举目录中的每个辅助文件。无可用轨道、取帧失败且无复核目录等情况下，`entries` 可以为空。

```json
{
  "version": 1,
  "result_path": "content.md",
  "entries": [
    {
      "kind": "subtitle",
      "path": "evidence/subtitle-cues.json",
      "note": "主轨原文（人工字幕）"
    }
  ]
}
```

### 失败发生在哪一步很重要

证据、运行清单、正文和媒体各自暂写后替换。**单个文件的原子替换无法把整次运行变成一次事务。** 发布证据失败时可能已存在部分新原件，正文还没替换。正文替换后，清单写入或 `work/` 清理仍可能出错。此时要查看失败阶段、实际正文和持久记录，不能假设旧稿仍在或所有结果都已回滚。[complete](../skills/online-media-reader/scripts/omr/workspace.py#L334) 对清理失败单独标记 `cleanup`。

Cookie 在媒体访问结束后尽早删除，正常结束、错误和中断路径也会尝试清理。失败时其他中间材料可用于诊断。原 URL 的分享参数、图片地址、原图和证据帧可能仍在报告或记录中，向他人分享前应检查内容和参数。只复制外部正文也会破坏其与本地相对证据路径的对应关系。

<a id="review"></a>

## 9. 画面复核怎样修改同一份报告

当转写是主轨且存在非空片段时，[prepare](../skills/online-media-reader/scripts/omr/review.py#L83)按段提取画面。复核的价值在于给容易误听的专名、数字或逐字字幕找可见依据。画面不能证明的内容保留原话。看过画面也不能声称已回听音频。

### 从时间段定位证据帧

[_acquire_video_source](../skills/online-media-reader/scripts/omr/review.py#L55) 先找已保留的 `artifacts/source.mp4`，再试着从转写用媒体提一帧。能取到画面就直接复用，否则按 `review_video → muxed → video` 查媒体线索，缺少地址才用下载器的复核模式。专为取帧下载的视频在取帧后删除。普通取帧异常会使画面复核降级为 `unavailable`，可用的转写仍然保留。

[frame_positions](../skills/online-media-reader/scripts/omr/review.py#L22)决定每段的采样时点。复核用的非空段从 1 开始连续编号。下例来自[无字幕视频样本](../tests/test_video_pipeline.py#L56)配合固定转写结果。

| cue 编号 | 区间 | 取帧依据 | 登记文件 |
| --- | --- | --- | --- |
| 1 | 0–3 秒 | 长度不超过 4 秒，只取中点 1.5 秒 | `cue-0001-p50.jpg` |
| 2 | 4–9 秒 | 长度超过 4 秒，取 5.25、6.5、7.75 秒 | `cue-0002-p25.jpg`、`cue-0002-p50.jpg`、`cue-0002-p75.jpg` |

`review/input.json` 中的每项有 `id`、`start`、`end`、`original_text`、`frames`。实际检查以这里登记的相对路径为准，无需重算时间或重新抓图。快照反映取帧时的内容，当前状态以最近一次入口输出和运行清单为准。

### 复核状态与下一步

```mermaid
flowchart TD
    A{"转写是非空主轨？"} -->|否| N["not_required · 无需画面复核"]
    A -->|是| B{"证据准备成功？"}
    B -->|否| U["unavailable · 保留原转写"]
    B -->|是| P["pending · 等待检查"]
    P -->|能看图| C["逐段看帧并提交检查记录"]
    P -->|不能看图| D["提交不可用原因"]
    C --> V{"review.py 校验提交"}
    D --> V
    V -->|拒绝| P
    V -->|确认不可用| U
    V -->|通过全部检查| R["reviewed · 按结果重渲染"]
    N --> T{"有可用的视频全文？"}
    R --> T
    U --> T
    T -->|有| L["按最新全文整理，说明限制"]
    T -->|无| S["交付逐图结果或说明缺口"]
```

| `review_status` | 如何理解 | Agent 下一步 |
| --- | --- | --- |
| `not_required` | 不需要画面检查，如可靠字幕、核验附轨、图文或空转写 | 有可用视频全文才开始整理 |
| `pending` | 已准备材料，`review_required: true` | 看完所有登记帧并提交结果，或明确说明无法看图 |
| `reviewed` | 完整检查记录已被接受，可能没有任何纠正 | 重新读取已交付的最新正文 |
| `unavailable` | 缺少完整证据或当前环境无法看图 | 保留转写，明确说明画面未复核。有可用全文仍可整理 |

### 什么样的纠正可以提交

假设画面中的逐字字幕清晰写着“TOOM舆情”，而识别成了“痛与情”，此时可以依据该段画面纠正。仅凭行业知识联想到另一个产品名，或者只看见无关的广告文字，都不能改写语音。下面示范一份**假设只有两个 cue** 的提交格式，文字与路径必须换成本次实际材料。没有修改的第 2 段也在已检查列表里。

```json
{
  "reviewed_cue_ids": [1, 2],
  "corrections": [
    {
      "cue_id": 1,
      "text": "我们用 TOOM舆情观察这个话题。",
      "evidence_frames": ["review/frames/cue-0001-p50.jpg"]
    }
  ]
}
```

看完且没有可证实的改动时，保留所有编号并提交 `"corrections": []`。根本无法查看图片时，单独提交 `{"result":"unavailable","reason":"当前环境无法查看本地图片"}`。正常提交**省略** `result` 字段，`reviewed` 是脚本校验后写出的状态。

将提交内容保存为独立文件 `check.json`，`RUN_DIR` 取主入口实际返回的 `run_dir`，不要把提交文件直接写到脚本管理的 `review/corrections.json`。

```bash
printf '请粘贴本次 run_dir 路径（不带引号）\n'
IFS= read -r RUN_DIR
python3 "$S/scripts/review.py" "$RUN_DIR" --corrections ./check.json
```

[复核入口](../skills/online-media-reader/scripts/review.py#L62)通过 [RunWorkspace.load](../skills/online-media-reader/scripts/omr/workspace.py#L122) 恢复已有目录。[校验函数](../skills/online-media-reader/scripts/omr/review.py#L174) 要求编号无重复、集合与全部登记项相同，每段至多纠正一次，替换文本非空。每项至少引用一个属于该段、实际存在的帧文件。绝对路径、越界路径和借用别段帧都会被拒绝。脚本能检查提交结构、编号和文件归属，是否逐帧看过、文字是否确实可见仍取决于复核者。

[apply](../skills/online-media-reader/scripts/omr/review.py#L232) 从快照恢复内容，对第一轨按编号整段替换，不改时间和未纠正段。通过校验后先保存规范化的 `review/corrections.json`，再交付重渲染的同一文件。这样连续原文与时间行同步变化，原始识别值仍在 `input.json`。显式不可用只更新记录和状态，保留已有正文。

**恢复时区分两个时点。** 若校验失败，正文和正式纠正记录未变，可修正输入重试。若纠正记录已写入但交付或收尾中断，待复核状态下须用相同的规范化内容重试。已完成的复核不接受重复提交。涉及的重试和状态保护见[复核测试](../tests/test_review.py)。

<a id="reading"></a>

## 10. 从原话到可读文章

### 报告里为什么有两份看似相同的字幕

[渲染器](../skills/online-media-reader/scripts/omr/render.py#L39)从主轨生成一个连续段落，去掉时间标签，遇到两侧都是 ASCII 字母或数字的拼接边界时补空格，再从相同轨道逐行渲染时间段。基础报告的“原始字幕”指**当前主轨连续全文**。已按画面纠正时，它也会更新。要找转写模型最初输出的文字，查 `review/input.json` 的 `original_text`。

[Agent 的阅读整理规则](../skills/online-media-reader/SKILL.md#L40)另外生成三层内容。普通脚本调用到基础报告为止。Agent 从最新全文生成三层，涉及画面复核时先等复核结束。图文、仅探测以及没有可用主轨全文的情况跳过这一步。

| 生成顺序 | 给读者的用途 | 必须保留的内容 |
| --- | --- | --- |
| 1. 完整字幕 | 连贯阅读原话 | 只补必要标点、断句和分段，保留字词、顺序、重复和口语。数字正负号、小数点、缩写及 URL 内符号保持原样 |
| 2. 完整版内容 | 不看视频也能读懂论述 | 逐段读完，保留观点、因果、例证、步骤顺序、名称与单位、条件、例外及不确定性。允许合并无新增信息的重复表达，不能引入外部结论 |
| 3. 一句话概括 | 快速判断是否值得细读 | 用一个完整句子表达核心主题和结论，不照抄标题，不把有条件的判断说成确定事实 |

为了让读者先看到重点，**展示顺序与生成顺序相反**。

```text
标题
  来源信息、证据位置与处理说明
  一句话概括
  完整版内容
  完整字幕
  原始字幕
  分时间字幕及可选对照轨
  平台摘要（如有，仅供补充）
```

Agent 逐句核对完整字幕、逐段核对文章的条件与结论，保留基础报告已有章节。复核状态说明缺失时，依据最新状态补充。先在 `result_path` 同目录暂写，复读检查后再替换原报告。中断时保留原稿、清理临时文件并说明缺失部分。字幕更新后，三项派生章节整体重做，避免把两个版本累加在一起。

核对结论写入 `evidence/verification.md`，引用实际的 `evidence/` 与 `review/` 材料，区分通过、失败、未验和经批准暂缓。重新整理时同步更新记录。它由 Agent 维护，单独运行 `read.py` 或 `review.py` 不会自动写出这份核对记录。

<a id="operations"></a>

## 11. 排障与端到端耗时

### 先查哪一层

正常输出走 stdout。读取或复核失败时先看退出码和 stderr 的 JSON，再查 `run_dir` 中最近一次成功写入的运行清单。位置尚未建立或不可用时，`run_dir` 可以为 `null`。例如不支持的域名会在 `routing` 阶段被拒绝。

| 阶段或现象 | 优先检查 | 能确认什么 |
| --- | --- | --- |
| `routing`、`probing` | 链接、参数、工作目录和探测错误 | 是否进入正式运行，是否只是探测命令 |
| `fetching` | 短链展开、分 P、条目身份、访问限制、图集地址 | 是否已经获得正确的公开内容 |
| `processing` | `error` 中的依赖、原图号、原始段号，及 `work/` | 哪一步下载、解码、转写或 OCR 失败 |
| `evidence`、`rendering`、`delivering` | 材料、索引、正文父目录及写权限 | 已经发布哪些文件，旧正文是否仍在 |
| `complete` 且 `pending` | `review_path/input.json` 和 `frames/` | 基础结果可读，画面检查仍待处理 |
| `loading`、`reviewing` | 复核运行目录、版本、登记帧和已保存的纠正 | 是否可改输入重试，还是必须复用上次内容 |
| `cleanup` | 正文、持久状态、遗留 `work/` | 清理前的写入可能已经成功 |

[读取入口](../skills/online-media-reader/scripts/read.py#L95)和[复核入口](../skills/online-media-reader/scripts/review.py#L38)将错误组织成 `status`、`stage`、`error`、`run_dir`。常见退出码为 0 成功、1 一般处理失败、2 参数错误或不支持的地址、3 缺少依赖、4 部分平台访问或下载错误、130 用户中断。具体原因以错误文本和阶段为准。转写失败与仅仅不能准备画面证据，处理方式不同。

### 一条抖音视频究竟花了多久

可以用三个时点描述同一次读取。**起点**是 Agent 收到链接，**中间点**是 `read.py` 交付基础报告，**终点**是复核和阅读整理完成、最终报告可供用户阅读。只统计模型转写耗时，或者只看探测 JSON 的 `elapsed_ms`，都会漏掉其他工作。

| 时间花在哪里 | 何时会发生 | 如何判断 |
| --- | --- | --- |
| 路由、短链与页面访问 | 每次在线读取。空壳页面可能需要额外启动浏览器 | 对照平台入口、是否发生匿名补取及网络响应 |
| 字幕探测 | 查询候选、下载并评估首选轨。已有结论即可返回 | `elapsed_ms` 只描述探测。先单独探测再读会重复部分请求 |
| 媒体与模型 | ASR 主轨、原音核验或保留媒体。首次准备模型还可能下载权重 | 对照参数、`processing_path` 与 `.media/tools/` 是否已缓存 |
| 取帧 | 有效转写成为主轨时。必要时另取视频，每段生成一张或三张帧 | 按 `review/input.json` 统计登记帧，另有可能发生的试取帧 |
| 看图、纠正与整理 | 脚本返回后，Agent 逐段复核，重新读全文并生成阅读层 | 对照复核记录、最新正文和 `verification.md` |
| 图文替代路径 | 每张图片串行下载并启动识别进程 | 结合图片数、分辨率和模型缓存判断，单图超时不代表整组耗时上限 |

只衡量脚本时，可以用 `time python3 "$S/scripts/read.py" "$URL"` 观察这次命令耗时。衡量用户实际等待时间，要从同一次对话的起点追到最终交付。现有 `manifest.json` 保存当前阶段，没有完整的逐阶段开始与结束时间。**仅凭一次转写用时无法倒推出端到端耗时。**

在不减少交付内容的前提下，普通读取直接运行一次即可，固定使用合适的持久工作目录有利于复用模型缓存。只有需要保留完整媒体或做独立原音对照时才开启相应选项。不能用跳过必需的取帧、复核或全文核对来缩短统计时间。

<a id="tests"></a>

## 12. 维护者如何验证行为

从仓库根目录运行模块测试。全套离线测试还需要本地 Playwright 与 Chromium，安装器测试使用仓库的[共享安装合同](../../tests/installer_contract.py)。

```bash
python3 -m pytest -q online-media-reader/tests
```

| 要核对的行为 | 最接近的证据 |
| --- | --- |
| 安装后可脱离源码启动，仓库资料不随包复制 | [安装器测试](../tests/test_online_media_reader_installer.py) |
| 路由、参数、探测短路、标准输出和错误结构 | [读取入口测试](../tests/test_read_entry.py)、[字幕探测测试](../tests/test_subtitle_probe.py) |
| 官方地址、页面结构、图文与视频的身份和原序 | [抖音](../tests/test_douyin.py)、[小红书](../tests/test_xiaohongshu.py)、[B 站分 P 与字幕](../tests/test_subtitle_probe.py) |
| 字幕优先、媒体保留、核验附轨、空转写及时间校验 | [视频处理](../tests/test_video_pipeline.py)、[渲染](../tests/test_render.py) |
| OCR 通道隔离、空文字与失败区别、证据目录及指定输出 | [识别进程](../tests/test_ocr_runner.py)、[证据发布](../tests/test_evidence.py) |
| 取帧、纠正、重试、清理和恢复 | [画面复核](../tests/test_review.py)、[运行交付](../tests/test_runtime_delivery.py) |

定位问题时先复现用户看到的差异，再沿[入口表](#modules)向上查原始输入。例如第二张图不见了，先比对索引的 `image_index` 与识别快照，再看适配器是否保留了第二个位置。若专名在连续原文与时间行里不同，先查 `review/input.json` 和正式纠正记录，再对照主轨渲染与 Agent 的写回步骤。

**验证边界。** 固定数据和替代命令覆盖分支与产物合同，本地浏览器可以验证页面取数逻辑。真实站点当前是否可访问、模型对某条视频或图片的识别质量、画面纠正是否忠实、整理是否覆盖全部实质信息，都需要对照当次实际材料。可从[版本记录](../CHANGELOG.md)、[使用速查](../README.md)和 [Agent 交付规则](../skills/online-media-reader/SKILL.md)继续核对。
