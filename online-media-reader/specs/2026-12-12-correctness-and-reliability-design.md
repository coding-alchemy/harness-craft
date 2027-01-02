# 在线媒体读取正确性与可靠性优化设计

| 元数据 | 内容 |
| --- | --- |
| 文档版本 | V0.2 |
| 文档状态 | 待评审 |
| 创建日期 | 2026-12-12 |
| 修订日期 | 2026-12-13 |
| 适用范围 | `online-media-reader` 的 B1、B2、B5、B6、B7、B8、B4 七组缺陷 |
| 批准状态 | 七组缺陷的专项范围及三阶段划分已确认，本文与配套需求待评审 |
| Agent triage 状态 | `ready-for-human` |
| 对应需求 | [正确性与可靠性优化需求](./2026-12-12-correctness-and-reliability-requirements.md) V0.2 |
| 实现基线 | 原报告 `c24290e`，初稿 `18c57bc`，本轮复核至 `18d478b`。三者的 [Skill 读取脚本](../skills/online-media-reader/scripts/)一致 |

## 1. 设计依据与边界

在原始信息仍可取得时判断。解析字幕时核对完整时间，生成标题时记录来源，构造图集前保留原位置，返回字幕决策前区分平台错误。之后复用现有选轨、复核、渲染和证据发布流程。

### 1.1 现有契约

| 依据与实现 | 本次保留的行为 |
| --- | --- |
| [基础设计第 4、7 节](https://github.com/coding-alchemy/harness-craft/blob/c24290ed78172688adb4b5f48668761703755884/online-media-reader/specs/2026-09-01-online-media-reader-design.md)、[读取入口](../skills/online-media-reader/scripts/read.py#L58) | 单 URL，普通与只探测共用适配器。成功探测只在 stdout 返回 `decision`、`status`、`reason`、`elapsed_ms`。普通运行先处理，再发布证据、写唯一正文和清理 |
| [字幕选择与评估](../skills/online-media-reader/scripts/omr/subtitles.py#L62)、[处理决策](../skills/online-media-reader/scripts/omr/pipeline.py#L43) | 中文人工、中文自动、默认人工、默认自动的优先级不变。普通路径还会重评实际轨道。格式损坏时若只改探测状态而留下貌似合格的轨，两种模式会分叉 |
| [图文需求](https://github.com/coding-alchemy/harness-craft/blob/c24290ed78172688adb4b5f48668761703755884/online-media-reader/specs/2026-09-06-gallery-and-durable-evidence-requirements.md)、[图文设计第 3.4 节](https://github.com/coding-alchemy/harness-craft/blob/c24290ed78172688adb4b5f48668761703755884/online-media-reader/specs/2026-09-06-gallery-and-durable-evidence-design.md#L78)、[证据发布](../skills/online-media-reader/scripts/omr/workspace.py#L227) | `ImageItem.index` 贯穿下载文件名、正文、原图、索引和 `ocr-snapshot.json`。无字图片、缺失图片与识别失败有不同结果 |
| [现行 Skill](../skills/online-media-reader/SKILL.md)、[报告需求](https://github.com/coding-alchemy/harness-craft/blob/c24290ed78172688adb4b5f48668761703755884/online-media-reader/specs/2026-09-05-online-media-reader-requirements.md)与[报告设计](https://github.com/coding-alchemy/harness-craft/blob/c24290ed78172688adb4b5f48668761703755884/online-media-reader/specs/2026-09-05-online-media-reader-design.md) | 以现行 Skill 的同源正文、逐帧复核、整理顺序和唯一正文为准。两份历史报告规格保留原评审状态 |
| [端到端提速设计](./2026-12-12-end-to-end-performance-design.md) | 共享 `pipeline`、适配器及测试。沿用同一套主轨判定、复核包缺失时的证据保留、依赖和媒体复用规则 |

### 1.2 缺陷复核与改动范围

`cc0cd7c` 建立读取流程，`b556d00` 增加图文与证据交付，`0415368` 将运行时收拢到 Skill 目录。本轮已核对提速专项的依赖版本及登记帧查看方式调整，两者不改变下述解析与选轨逻辑。

[需求第 1 节](./2026-12-12-correctness-and-reliability-requirements.md#L15)的七组反例均已离线复现。B5 使用受控转写结果，B6 使用空壳页和会话超时。B7 的直连缺项和视频封面已复现，浏览器表达式也在受控对象上因中间图片为 `null` 而抛出 `TypeError`。未启动真实浏览器，不能将基线复现当成修复后验收。

拟修改 `omr/subtitles.py`、`omr/pipeline.py`、三个现有适配器、`ContentManifest` 的运行时标题来源和 `omr/ocr.py` 的结果读取。复用 [read.py](../skills/online-media-reader/scripts/read.py#L121)、[媒体处理](../skills/online-media-reader/scripts/omr/media.py#L133)、[复核](../skills/online-media-reader/scripts/omr/review.py#L83)、[渲染](../skills/online-media-reader/scripts/omr/render.py#L81)与工作区接口。不新增命令、依赖、阶段名、重试器或持久字段。产品说明仅随最终获批的可见行为同步。

## 2. 第一阶段 · 字幕与语音转写

### 2.1 B1　完整读取时间字段

[parse_webvtt](../skills/online-media-reader/scripts/omr/subtitles.py#L209)先在整块中搜索数字子串，再替换逗号。外层匹配不接受逗号，使 `00:00:01,000` 只剩末尾的 `000`。调整内层小数转换无法取回已丢失的秒数。

- 沿用空行分块。排除 WebVTT 文件头、`NOTE` 等非字幕块，允许时间行前有一行序号或标识。只识别时间行位置上的 `-->`，不在注释或正文中搜索时间。时间行之后的多行正文沿用原拼接方式。
- 从行首到行尾读取两个完整时间字段。保留时分秒和分秒写法，秒可为整数或带点号、逗号的小数。小数分隔符两侧必须有数字，分、秒在 0 至 60 之间且不含 60。结束时间后可有空白分隔的 VTT 设置，例如 `00:04.875 align:start`。先验证字段，再统一小数分隔符并转换为有限秒数。计时行缺端点、时间混入非法后缀或转换失败，整轨解析失败。
- [抖音字幕加载](../skills/online-media-reader/scripts/omr/adapters/douyin.py#L240)复用现有 `ValueError` 出口，返回 `invalid` 和空轨列表。语法正确但覆盖不足的轨仍由 `probe_for_track` 判定，保留原始时间材料，按提速专项 B3 处理主轨与残轨。

4 秒样本用四个非空白字符排除最短文本限制，1 至 4 秒覆盖 75%。离线读取 `00:00:01,125 --> 00:00:04,875` 得到 125 至 4 秒，两版均应为 1.125 至 4.875 秒。[时间轴](../skills/online-media-reader/scripts/omr/render.py#L7)只显示整秒，须核对解析值。混合轨中，前段覆盖 90% 不能掩盖末段格式损坏。现有分块和秒数转换可复用，引入通用字幕库会额外改变格式兼容与安装依赖。

### 2.2 B2　先识别真实元数据，再生成提示

[转写上下文](../skills/online-media-reader/scripts/omr/pipeline.py#L162)在拼入中文标签后才查汉字。即使移走标签，[抖音](../skills/online-media-reader/scripts/omr/adapters/douyin.py#L152)、[小红书](../skills/online-media-reader/scripts/omr/adapters/xiaohongshu.py#L172)和 [B 站回退分支](../skills/online-media-reader/scripts/omr/adapters/bilibili.py#L245)的合成标题仍可能触发。离线对照中，程序生成的“抖音视频 123”单独就会产生 `zh` 和标题提示。

1. 在 [ContentManifest](../skills/online-media-reader/scripts/omr/model.py#L137) 末尾增加运行时标志 `title_is_placeholder`，默认假。正常取数及不可访问分支只在实际选用合成标题时置真。真实标题和作为标题的真实描述首行不置真。展示、`to_dict` 快照与旧记录读取不变。
2. 仅在生成提示时排除占位标题。整理标题和作者的空白，丢弃空字段。在加标签和截短之前检查全部真实值有无 `U+3400–U+9FFF` 字符。命中时传 `zh`，按标题、作者顺序加现有标签，拼接后截取前 240 个字符。显示标题同为“抖音视频 123”、作者为“小林”，合成标题时只传“作者：小林”，真实同名时还传标题。
3. 无命中时返回 `(None, None)`。[转写命令](../skills/online-media-reader/scripts/omr/media.py#L145)省略 `--language` 和 `--initial-prompt`，[模型调用](../skills/online-media-reader/scripts/omr/whisper_runner.py#L24)也不传对应关键字。默认转写和原音核验共用判断，模型与缓存位置不变。

按标题前缀或正则排除占位会误伤真实同名标题。另一可行做法是让适配器只传真实标题，在展示时补标题，但需同步修改快照和其他标题读取点。单个运行时标志保留来源信息，改动范围更小。

### 2.3 B5　在形成转写轨之前核验时间

[track_from_asr_segments](../skills/online-media-reader/scripts/omr/subtitles.py#L251)目前只转换浮点数，[处理流程](../skills/online-media-reader/scripts/omr/pipeline.py#L73)随后才决定主轨或核验附轨。

按需求第 5 节建议，在现有转换点一次遍历。按原始返回顺序从 1 计数，只有去掉空白后仍有内容的字符串才检查时间。端点接受数值和能转换为有限秒数的数字字符串，排除布尔值。要求 `0 ≤ start < end`，当前 `start` 不早于上一非空段的 `start`。不与上一段的 `end` 比较，不套用在线字幕的覆盖率、时长容差或空白阈值。

发现缺字段、转换失败、溢出、非有限值或非法区间时，整轨返回前抛 `OMRError`，退出 1。例如“语音转写第 2 段结束时间早于开始时间”。不返回半轨，不排序、裁剪或猜测端点。原序号仅用于错误定位。“正常、空白、错误”的末项报第 3 段，修正后[复核编号](../skills/online-media-reader/scripts/omr/review.py#L34)仍是 1、2。

| 转写结果 | 没有可靠平台字幕 | 有可靠平台字幕且指定 `--verify-audio` |
| --- | --- | --- |
| 有效且有文字 | ASR 为主轨，按原规则生成复核材料 | 保留可靠主轨，ASR 仅作附轨，`not_required`，不抽帧 |
| 没有非空文字 | 沿用无可用全文处理，残轨不能升为主轨 | 保留可靠主轨，注明原音核验无结果，不抽帧 |
| 有文字但时间损坏 | 处理失败，不取帧、不发布 | 建议同样失败，不写错误附轨或本次新稿。此项待批准 |

离线对照中，核验返回空列表会保留可靠主轨，返回 `10 → 2` 却写入倒置附轨。仅在取帧前检查会漏掉后者。也可让转写进程校验，但主进程仍需转换和过滤，替代进程还可能绕过校验。共用转换点只需一套规则。

## 3. 第二阶段 · 图文类型、原图顺序与失败定位

### 3.1 B6　抖音入口与实际条目分别判断

[normalize_url 与 fetch](../skills/online-media-reader/scripts/omr/adapters/douyin.py#L38)已经保留展开后的 `/note/`。问题在于多处取数失败都走 [_probe_inaccessible](../skills/online-media-reader/scripts/omr/adapters/douyin.py#L288)，该函数固定构造视频清单。仅改最后一次失败会漏掉前面的预算耗尽或匿名会话异常。

先处理明确的内容访问限制。沿用官方域名、规范路径、请求 ID 校验和共享预算。只采信与请求 ID 匹配的条目，其他条目不提供判型依据。

| 已知事实 | 普通读取与只探测的共同判断 |
| --- | --- |
| 直连为空壳或没有匹配条目，仍有预算和匿名取数机会 | 按原流程尝试匿名会话，不能提前判失败 |
| 条目返回非空图集，或 `aweme_type == 2` | 不论入口，均走图文。配乐和 `video` 字段不推翻图文结论。缺图、图集结构损坏或类型冲突无法可靠判定时明确失败 |
| 匹配条目可确认是视频 | 按视频处理，仅字幕不可用时允许 ASR。`/note/` 路径不能覆盖已核实的实际类型 |
| 已明确为 `/note/<id>`，最终超时、无匹配条目、只有 ID 或不足以判型 | 报“无法取得抖音图文信息”并保留具体原因，不生成视频清单。已展开到此路径的官方短链同样处理 |
| `/video/` 或仅有 `modal_id`，未取得图文证据 | 保留原视频回退。未能展开的短链沿用原链接错误处理，不猜测目标类型 |

沿用[图文判型依据](https://github.com/coding-alchemy/harness-craft/blob/c24290ed78172688adb4b5f48668761703755884/online-media-reader/specs/2026-09-06-gallery-and-durable-evidence-design.md#L82)。本轮缺少 `/note/` 实际指向视频的独立样本。对这一路径，只有经真实页面核实并有回归覆盖的类型依据才能证明是视频。单靠配乐、封面、`video` 字段或未经验证的枚举值均不足，证据不足按无法判型处理。

[构造图集](../skills/online-media-reader/scripts/omr/adapters/douyin.py#L165)时按原序验证每张图片。同图先查 `url_list` 再查 `download_url_list`，在候选列表中按顺序取首个非空白字符串。第 2 项为 `null` 或无可用候选时报第 2 张，`["", "有效地址"]` 仍是一张图。不增加下载试探。

将规范路径判断放在适配器的共用失败出口，成功取数仍按条目分流。逐处改写提前返回也可行，但会重复同一规则。只在 `read.py` 检查原 URL 会漏掉展开后的短链和弹窗中的真实图文。

### 3.2 B7　小红书两种来源保留同一位置

[浏览器投影](../skills/online-media-reader/scripts/omr/adapters/xiaohongshu.py#L28)读取空项的属性可能提前出错。[_image_urls](../skills/online-media-reader/scripts/omr/adapters/xiaohongshu.py#L100)又会过滤空值，[fetch](../skills/online-media-reader/scripts/omr/adapters/xiaohongshu.py#L171)随后连续编号，原位置已无法还原。该函数还会为视频生成图片项，[渲染器](../skills/online-media-reader/scripts/omr/render.py#L113)据此输出错误的图文小节。

- 沿用 `type == "video"` 判定。视频跳过封面投影和图集校验，`image_items=[]`。损坏封面也不能阻断视频读取。
- 图文逐位置读取。直连使用 `imageList`，浏览器只投影需要的值，保留等长的 `imageUrls`。同图优先取 `infoList` 末项的非空白字符串地址，否则用该图的 `url`。图片或末项为 `null` 时不能访问其属性，无法取址时保留原位空值。列表类型错误不能按字符串逐字符枚举，也不能让无关笔记的异常阻断当前笔记。
- 在 Python 端统一检查当前笔记。整组缺失、空列表或列表类型错误时报图集错误，不虚构图号。按原序从 1 编号，缺项、地址缺失或全空白时报第几张缺少地址。整组通过才返回图集。无字图片只在 OCR 正常完成后认定。

在两种来源分别抛错需要维护两套诊断。让浏览器保留位置、Python 统一验证，可同时保住原序号和一致的错误出口。只隐藏渲染标题仍会留下错误清单。

### 3.3 B8　公共逐图循环补充错误上下文

在[逐图循环](../skills/online-media-reader/scripts/omr/pipeline.py#L21)中，用 `image.index` 分别标明[下载](../skills/online-media-reader/scripts/omr/media.py#L50)和 [OCR](../skills/online-media-reader/scripts/omr/ocr.py#L32) 环节，例如“第 2 张图片下载失败，原因 offline”。保留原始原因和退出码，避免重复前缀。目标路径处理、文件读写和识别进程启动时的异常也要定位到图。内容受限立即停止，用户中断按原语义退出。

[OCR 进程](../skills/online-media-reader/scripts/omr/ocr_runner.py#L81)原本就返回含字符串 `text` 的对象。离线对照中，`{}` 与 `{"text":""}` 被读成相同的空结果。必须在 `ocr_image` 读取 JSON 时区分。只有进程成功且 `text` 是空白或空字符串才返回无文字。解析失败、`null`、缺字段或非字符串均报 OCR 输出无效，由循环补图号。沿用单图 600 秒和日志隔离。

下载失败退出 4，缺 OCR 依赖退出 3，识别进程失败、超时或结果损坏退出 1。其他普通异常保留原退出码。两平台共用一处图号处理，无需把编号传入下载器和识别进程。只在循环捕获异常会漏掉原先未抛错的 `{}`，也不能在渲染时从空文字反推失败。

## 4. 第三阶段 · B 站字幕探测

**B4　先区分响应类型，再取字段。**

[B 站适配器](../skills/online-media-reader/scripts/omr/adapters/bilibili.py#L78)先取当前分 P 的 `cid` 和时长，再调用 [_probe_subtitle_tracks](../skills/online-media-reader/scripts/omr/adapters/bilibili.py#L176)。JSON `null` 可成功解析，但无法调用 `.get`。原有 `or []` 也会把损坏结构、字幕访问受限和真实空列表合并为同一种结果。

**内容限制先于字幕判断。** 两种模式在共同取数时发现内容受限均停止。若普通读取在[解析播放地址](../skills/online-media-reader/scripts/omr/adapters/bilibili.py#L120)时才发现限制，当场停止，不改走下载器。只探测不增发请求。

元数据、字幕和播放接口既要先上抛 [AccessRestrictedError](../skills/online-media-reader/scripts/omr/model.py#L40)，也要在把响应归为字幕不可访问或空媒体源之前，识别响应中明确指向视频本身的访问限制。仅字幕需登录、缺少音轨或普通接口错误不足以认定内容受限。没有确证时不猜测平台错误码。排除内容限制后按下表处理，播放器和已选正文的请求都适用第一行。

| 条件 | 结果和后续动作 |
| --- | --- |
| 字幕请求访问失败、超时或预算耗尽 | `inaccessible`，保留访问原因。若收到响应但无法解析 JSON，则为 `invalid` |
| 播放器响应及 `code` | 顶层非对象、缺码或 `code` 不是整数时为 `invalid`，布尔值不视为整数。有效非零错误码沿用 `inaccessible`，零才读取 `data` |
| `data.need_login_subtitle=1` 且没有可取候选 | `inaccessible`，说明仅字幕需登录。若有可取候选，仍验证该轨，不主动登录 |
| 无仅字幕登录限制，检查 `data.subtitle.subtitles` | 路径缺失或类型错误为 `invalid`。只有真实空列表才是 `absent`。两者均不请求正文 |
| 列表非空 | 过滤无法取址或无法排序的损坏项。无可取候选且无访问限制为 `invalid`。有候选只选优先级最高的一轨，选定后即使失败也不改取次选 |
| 已选正文为 `null`、非对象、`body` 缺失或非列表，或有文字的片段时间损坏 | `invalid`，不返回残留的可选轨，不能由普通路径重新选中 |
| 正文结构有效 | 跳过非对象或无有效文字的项。空列表或全部无文字为 `invalid`，保留“字幕文本为空”的原因。其他沿用当前分 P 时长、文字量、区间并集及缺口检查。可靠为 `usable`，质量不足为 `invalid`，合法残轨按原规则保留 |

**候选与正文。** 候选须是对象，`subtitle_url` 为非空白字符串，保留 `//` 地址补全。缺省 `lan` 按空字符串排序，类型错误跳过该项。仅对有文字的片段转换 `from`、`to`。缺值、非数值、布尔值、溢出或非有限值均属格式损坏，其余沿用在线字幕质量判断。离线对照中，完整 0 至 10 秒字幕混入起点为 `NaN` 的文字段仍被判为 `usable`，渲染才抛出 `ValueError`。

公开可读的视频仅 `usable` 默认采用字幕，其他三态均为 `use_asr`。普通读取核对实际转写与适用的无效、不可访问提示。短链、必要元数据、播放器和正文共用 [SubtitleProbeBudget](../skills/online-media-reader/scripts/omr/subtitles.py#L23)。访问重试沿用现有策略，瞬时故障最多再试一次，不能突破剩余预算。结构损坏不重试。只探测不解析播放地址，普通读取的地址获取时机不变。

直接在播放器和正文读取点验证，复用 `SubtitleProbe`。只补捕获 `AttributeError` 无法区分登录提示与空列表。跨平台响应转换层会把 B 站专有字段带入其他适配器。

## 5. 接口、验收与专项协作

### 5.1 失败与已有产物

| 边界 | 可核对的结果 |
| --- | --- |
| `--probe-only` 已知抖音图文入口最终无法判型、已取得的图集结构错误或发现内容受限 | `probing`，stderr 单个错误 JSON，`run_dir=null`，无成功决策或正式产物。公开视频仅字幕探测异常时仍返回有原因的成功决策 |
| 普通读取的 B6、B7 元数据错误 | `fetching`，平台数据错误退出 4。说明图文信息缺失或能定位的缺图编号，未进入图片下载与识别 |
| B5 转写数据损坏或 B8 单图失败 | `processing`，stderr 与运行清单的状态、阶段和原因一致。失败不进入证据发布和正文替换，不能留下可误认成功的复核包。用户中断仍退出 130 |
| 成功交付 | 从默认或显式正文均能定位对应运行的索引。检查图文原图、识别结果与编号，或视频主轨、时间轴和适用的复核证据。成功清理 `work/` 后仍可回查 |

沿用[失败出口](../skills/online-media-reader/scripts/read.py#L95)和[工作区交付](../skills/online-media-reader/scripts/omr/workspace.py#L319)。替换前失败不覆盖旧稿和旧证据，不把旧稿计入本次成功。`deliver` 成功后才进入 `complete`。清理失败时保留已发布的完整正文，记录错误并按原协议恢复。已按 `--keep-media` 完整发布的媒体仍按原约定处理，不能据此认定正文已交付。

### 5.2 直接验证方法

按[需求第 4 节](./2026-12-12-correctness-and-reliability-requirements.md#L62)逐项判断。异常用例在输入边界控制响应，保留实际解析、分流和失败出口。`OMR_FIXTURE` [直接返回清单](../skills/online-media-reader/scripts/omr/adapters/__init__.py#L11)，单独使用会跳过平台缺陷所在位置。

| 验收 | 在现有测试与真实入口检查什么 |
| --- | --- |
| A1、A7 | 在[字幕探测测试](../tests/test_subtitle_probe.py)的请求边界提供原始字幕和两级接口响应。核对秒数、当前分 P 的 `cid`、探测 JSON 和实际主轨。对照仅字幕需登录时有无候选、混合损坏项、首选失败、空文字及正常正文。无候选不取正文，只验证一轨，重试不突破预算。分别用原始受限响应和限制异常，核实发现内容受限后未调用下载器。用公开样本核实正常路径 |
| A2、A3 | [视频处理测试](../tests/test_video_pipeline.py)经真实适配器生成同名标题对照，核对命令、模型实参、默认与指定模型。中英文实录以原音或独立核实稿核对术语、数字和关键文字。用受控片段核对是否启动取帧、是否覆盖旧稿，结合[复核测试](../tests/test_review.py)逐条核对时间、帧、复核编号和附轨 |
| A4、A5 | [抖音测试](../tests/test_douyin.py)覆盖短链展开、请求 ID、匿名会话、图集候选和不可判型。[小红书测试](../tests/test_xiaohongshu.py)用相同数据走直连和实际浏览器表达式，包含空项与末项地址空白但本图有备用地址。用真实公开图文和带封面视频对照原页面、正文与索引。只传整理后的地址数组不足以验收 |
| A6 | 第 2 张注入下载和识别故障，结合 [OCR 测试](../tests/test_ocr_runner.py)在进程输出边界区分损坏与空文字。检查错误、退出码和运行清单。用[证据测试](../tests/test_evidence.py)与[交付测试](../tests/test_runtime_delivery.py)复核默认及显式输出、清理和旧稿。真实识别结果与原图逐张对应 |

一次性对照、测试运行产物与日志放在 Git 工作区外的临时目录。真实报告和持久证据使用既有持久执行根。受限、缺样或未运行时明确记录缺口，不能用替身结果或历史暂缓代替。

### 5.3 与端到端提速的关系

当修正导致字幕直读改为转写、语言选择或复核帧集合变化时，先按文字与来源核实效果。旧结果不合格时记为正确性改善，不能用不同处理路径的时差证明提速。最终性能对照使用相同的正确性规则，仅重验受影响的样本。本文不改变已批准的性能任务依赖或结案条件。

## 6. Karpathy 精简与自检

- **基线与差异。** 第 1 节列出现有契约与复现范围。B1、B4、B6–B8 纠正时间、来源和图号误判，区分损坏输出与空结果。B2 中文判据、B5 时间边界和核验损坏取舍见[需求第 5 节](./2026-12-12-correctness-and-reliability-requirements.md#L78)，均待批准。本专项未修改实现。
- **最小方案。** 第 2–4 节比较了可行位置与代价。只有占位标题的来源需跨模块传递。时间与 OCR 结果就地验证，图号在公共循环补充，状态和索引沿用原协议。
- **删除审计。** 将抖音判型条件收在第 3.1 节，删去笼统的“无法判型即报错”。主轨、附轨与空结果统一见第 2.3 节。需求给出通过条件，设计给出取证位置。未重复设计 B3、扩展附轨快照或引入新服务。
- **直接验收。** 对照探测和普通模式的实际来源，核对模型参数、原音与文字、时间与帧、图号与原图、正文与索引。错误时核对诊断及旧稿。基线复现与修复后验收分开记录。
