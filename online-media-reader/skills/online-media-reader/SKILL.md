---
name: online-media-reader
description: 从抖音、B站或小红书的公开单条链接读取文字内容（有界探测可靠字幕，否则下载转写；小红书与抖音图文逐图 OCR），生成标明来源的 Markdown。用户给出这三类平台的链接并想阅读其文字内容时使用，包括"读取这个视频的字幕/文字/内容""转写这个链接""OCR 这组小红书图片""读取这条抖音图文"等表述。
---

# 在线媒体文字读取

把一个受支持平台的公开单条链接转成可核对的 Markdown。

## 调用入口

```bash
python3 <SKILL目录>/scripts/read.py <URL> [--output <输出.md>] [--keep-media] [--verify-audio] [--whisper-model <模型>]
python3 <SKILL目录>/scripts/read.py <URL> --probe-only
python3 <SKILL目录>/scripts/review.py <run_dir> --corrections <corrections.json>
```

`<SKILL目录>` 是本 `SKILL.md` 所在目录。保持命令的 cwd 为用户当前执行目录，不要先切换到 Skill 目录。平台识别、字幕探测、下载、转写、OCR 和清理全部由脚本完成。普通运行默认把结果写入命令启动目录的 `.media/<平台>-<内容ID>-<时间>/content.md`；读取 stdout JSON 的 `result_path` 取得唯一正文，`run_dir/manifest.json` 用于定位和诊断。取得可用主轨时，基础视频报告依次展示"原始字幕"（主轨连续全文，无时间戳）和同源的带时间戳字幕。图文 OCR 只有逐图小节。`--output` 仅在用户明确指定其他结果路径时使用。

脚本会拒绝把持久结果写入系统临时位置：从 `/tmp` 等临时目录（含符号链接落入）启动命令或把 `--output` 指向那里时，运行直接报错，不会生成正文或证据。证据入口 `evidence/index.json` 登记正文与材料：有完整复核包时引用原 `review/input.json`，其余有字幕轨的运行（包括画面取证失败的 ASR 和仅有平台残轨的情况）登记 `evidence/subtitle-cues.json`，保留来源、原文和起止时间。图文保留逐图原图（`evidence/images/`）与 OCR 原始识别结果快照。成功清理 `work/` 后仍可回查这些材料。

只需确认能否在线取得字幕时使用 `--probe-only`，读取其 JSON；该模式会在需要时走与普通运行相同的匿名浏览器取数路径，但不下载媒体或运行 ASR。不要在 Skill 层另行浏览页面或重写平台逻辑。

## ASR 画面复核

stdout 返回 `review_required: true` 且基础读取和证据交付成功后，按本次 `review/input.json` 的连续非空字幕逐组复核。取得复核成功终态前不得把原始 ASR 当作校对版交付。不超过 4 秒的字幕登记中点，超过 4 秒登记四分之一、中点和四分之三点。只查登记，不重算时点。

1. **取图。** 正整数 `N` 是本组能看清的原图张数上限。首组可试 9 张，回图齐全、字迹清楚时下一组尽量看齐 12–13 张。字密、错位或展示截断时缩小。脚本返回连续完整字幕，首条超限时单独返回，先展示至多 `N` 张，再分次补看。按组头的起止编号和应看张数，逐条核对字幕标签 `[编号,开始秒,结束秒,原文,总帧数]`、逐图标签 `[编号,帧序号,路径]` 和实际可见的原图。漏回、对应不清或整条连标签漏显时，从 `load(JSON.stringify([run,dir])).cues` 找出缺口，只显式补读对应路径，即使已记入 `seen` 也要补看。合并此前可核对的回图，看齐后才记录本组。回查时直接看上下文里仍能核对的原图。看不清、原图已变或无法核对时，按路径补看受影响的帧。禁止抽样、缩略图、拼图、OCR 或历史答案代替实看。
2. **逐条判断。** 每条主动填一行。仅当本条逐字字幕覆盖整句、字词一致且无疑点时，填 `[编号,"same"]` 确认保留，无需另写理由。其他保留填 `[编号,"keep",理由]`，纠正填 `[编号,"correct",理由,完整替换文句,选帧序号数组]`。当组逐处核实，先看原图辨清差异处的字形和偏旁，再对照转写。普通贴字、字幕错位、文字不可辨或可能与口语不同，保留不能确定的原话，必要时注明待听校。同句有其他纠正时，替换文句中的存疑部分也要保留原转写。只按本条可归属的产品名、专名、数字或逐字字幕纠正有据部分。逐张核实每帧支持哪处改动，只选有据的本条帧。序号从 1 起，非空、不重复，不默认全选。理由用短语，局部相符点明范围，有分歧写明关键差异、疑点和取舍。无需复述整句、选帧清单或辨字过程。后续新依据影响已存判断时回查并显式订正。不得凭领域知识改写或声称已回听音频。
3. **记录。** 带本组判定传下一组的 `N`，保存成功才同次取下一组。看完全部登记帧并明确核实末组和所有疑点后，改传 `"submit"`，同次保存末组并提交，全部保留也照常提交。没有下一组不会自动提交。宿主不支持组合操作时依次执行同样的记录、核对和展示步骤。

### 本机固定调用

在 `functions.exec` 从同版可信 `SKILL.md` 取下方 `js` 围栏内原文，一次载入 `store("frames", 源码字符串)`。每轮一次 `store("job", {py, skill, cwd, run, dir})`，依次用读取时的解释器、同版 Skill 目录、原 cwd、本轮 `run_dir`、新建独占临时目录的绝对路径。临时目录避开 Git 工作区、正式输出和 `work/`。之后只用 `await eval(load("frames"))(操作, 判定数组)`。首次取图、查进度、已保存齐全后的提交均省略判定数组。补读时仅传路径数组，如 `await eval(load("frames"))(["review/frames/cue-0002-p75.jpg"])`。只执行固定块，判定始终作为数据传递。

```js
(async (op, rows) => {
  const {py, skill, cwd, run, dir} = load("job")
  const key = JSON.stringify([run, dir])
  const state = load(key) || {cues:{}, seen:{}}
  const quote = s => "'" + String(s).replaceAll("'", "'\\''") + "'"
  async function call(args, data="") {
    const cmd = "printf %s " + quote(data) + " | " + [py,...args].map(quote).join(" ")
    let r = await tools.exec_command({cmd, workdir:cwd, max_output_tokens:100000})
    let output = r.output
    while (r.session_id != null) {
      r = await tools.write_stdin({session_id:r.session_id, chars:"", max_output_tokens:100000})
      output += r.output
    }
    if (r.exit_code !== 0) throw Error(output || "结果不明，先回查")
    return output
  }
  let paths = op
  if (!Array.isArray(op)) {
    let data = ""
    if (rows !== undefined) {
      const decisions = rows.map(row => {
        if (!Array.isArray(row)) throw Error("判定须为短行")
        if (row[1] === "same") row = [row[0],"keep","整句一致",...row.slice(2)]
        const [id,decision,reason,text,use] = row
        const width = decision === "keep" ? 3 : decision === "correct" ? 5 : 0
        const flag = row[width]
        const revise = row.length === width+1 && flag?.revise === true && Object.keys(flag).length === 1
        if (!width || (row.length !== width && !revise)) throw Error("字幕 "+id+" 的动作或字段数量有误")
        if (!state.cues[id]) throw Error("未登记字幕 "+id)
        const item = {id,decision,reason}
        if (decision === "correct") Object.assign(item,{text,use})
        if (revise) item.revise = true
        return item
      })
      const frames = decisions.flatMap(d => state.cues[d.id].frames.map(path =>
        ({path, sha256:state.seen[path]})))
      data = JSON.stringify({received:{...state.origin,frames}, decisions})
        .replace(/[^\x00-\x7f]/g, c => "\\u"+c.charCodeAt(0).toString(16).padStart(4,"0"))
    }
    const submit = op === "submit"
    const args = submit ? ["--submit"] : ["--next", op]
    const page = JSON.parse(await call([skill+"/scripts/frames.py",run,dir,...args],data))
    if (submit) return text(page)
    const {run_dir,input_sha256,cues,confirmed,remaining} = page
    if (state.origin && (run_dir !== state.origin.run_dir || input_sha256 !== state.origin.input_sha256))
      throw Error("运行或输入改变，停止复用")
    state.origin = {run_dir,input_sha256}
    for (const c of cues) state.cues[c.id] = c
    store(key,state)
    const total = confirmed + remaining
    if (!cues.length) return text({confirmed,total})
    const registered = cues.flatMap(c => c.frames)
    text({first:cues[0].id,last:cues.at(-1).id,expected_frames:registered.length,confirmed,total})
    paths = registered.filter(p => !state.seen[p]).slice(0,op)
  }
  const segment = `import sys,base64,hashlib,json
p,i,n=sys.argv[1:]
b=open(p,"rb").read()
assert b.startswith(bytes.fromhex("ffd8ff"))
s=base64.b64encode(b).decode()
print(json.dumps([p,hashlib.sha256(b).hexdigest(),len(s),s[int(i):int(i)+int(n)]]))`
  const labeled = new Set()
  for (const path of new Set(paths)) {
    const c = Object.values(state.cues).find(c => c.frames.includes(path))
    if (!c) throw Error("未登记路径 "+path)
    delete state.seen[path]
    store(key,state)
    if (!labeled.has(c.id)) {
      text([c.id,c.start,c.end,c.original_text,c.frames.length])
      labeled.add(c.id)
    }
    text([c.id,c.frames.indexOf(path)+1,path])
    const file = state.origin.run_dir+"/"+path
    try {
      const {image_url} = await tools.view_image({path:file})
      const [,body] = image_url.match(/^data:(?:image\/jpeg|application\/octet-stream);base64,(.+)$/)
      let sha256, size = Math.min(body.length, 280000)
      for (let i=0; i<body.length;) {
        const raw = await call(["-c",segment,file,i,size])
        let part
        try { part = JSON.parse(raw) } catch {
          if (size <= 1024) throw Error("核对输出截断")
          size = Math.floor(size/2)
          continue
        }
        const [p,h,total,s] = part
        if (p !== file || total !== body.length || (sha256 && h !== sha256) ||
            s !== body.slice(i,i+size)) throw Error("原帧不符")
        sha256 = h
        i += s.length
      }
      image("data:image/jpeg;base64,"+body)
      state.seen[path] = sha256
      store(key,state)
    } catch { text({缺图:path}) }
  }
})
```

### 中断与终态

- 记录失败停在本组，保留回图。新增或订正结果不明时，先查 `dir/decisions.json` 的 `run_dir`、`input_sha256` 和对应 `items`。逐编号对照本次判定、理由、适用的整句和选帧、实收路径及摘要（`load(JSON.stringify([run,dir]))` 的 `origin`、`cues` 和 `seen`）。完全一致就沿用，确认未写入才补记，有疑问停下核实。计数仅定位进度。原图改变时补看受影响的帧，重核该条。只有替换已存判断时才在完整短行末尾追加 `{"revise":true}`。
- `--submit` 重验全部帧，汇总 `dir/request.json` 并调用同版 `review.py`。普通请求仅含 `reviewed_cue_ids` 和 `corrections`（零纠正为空数组）。只有确实无法看图时，直接用原入口提交 `{"result":"unavailable","reason":"原因"}`，保留原始 ASR 并如实告知。漏图或辅助失败须先解决。
- 提交结果不明先核对本轮清单、正式纠正与清理状态。请求被拒且未保存正式纠正才可修正重交。纠正已保存后中断（含清理中断）只用原请求经 `review.py` 恢复，不可用请求沿用原原因。成功返回 `review_status` 为 `reviewed` 或 `unavailable` 才是终态。终态禁止再提交，清理本次临时判定、请求和回图记录，再按下节整理最新正文。

## 阅读整理与交付

`read.py` 返回成功表示基础报告就绪。图文 OCR 只按图交付，`--probe-only` 不做整理。视频缺少"原始字幕"全文时，向用户说明未取得可用全文，提供基础报告及证据索引位置。平台残轨按带时间的原在线字幕保留，正文和索引均标明可能不完整。无全文时跳过下列三项整理及画面复核。

取得可用主轨全文后，用实际运行读取与复核的同一 Python 解释器调用 `scripts/assemble.py`。`PY` 为该解释器，`S` 为 Skill 目录，`PARTS` 是 Git 工作区和已清理的 `work/` 之外的本任务独占临时目录。等画面复核进入终态再读；可靠字幕直接从基础稿读取。

```bash
"$PY" "$S/scripts/assemble.py" source "$RUN_DIR"
"$PY" "$S/scripts/assemble.py" prepare "$RUN_DIR" --base "$BASE" --parts "$PARTS"
"$PY" "$S/scripts/assemble.py" publish "$RUN_DIR" --draft-version "$DRAFT_VERSION" < "$NOTES"
```

先读 `source` stdout 首行 JSON 和随后输出的最新原始字幕。核对 `result_path`、`source_text`、处理路径、复核终态和证据索引。旧清单缺索引字段时，以正文可打开的本次索引核实。缺必需材料或来源冲突时保留旧稿，报告缺口。`skipped` 沿基础报告规则交付。输出截断时用 JSON 的路径和从零开始的字节范围 `[start,end)`，在同一版本的文件中按连续范围补读至末尾。将首行中的 `base` 完整原样保存在 `BASE` 中，作为单个参数传递。

用同一版全文按以下顺序写入三份 UTF-8 片段，省去外层标题。上一项生成并核对后再处理下一项。

1. **完整字幕**（`transcript.md`）按语义补齐必要标点，合并被 cue 切开的句子，按自然语义分段，去除时间戳。逐句与原始字幕对照，保留全部字词、原有顺序、重复、口语及专有名词，原样保留小数点、正负号、缩写及 URL 内的符号。识别疑点保留原文。

2. **完整版内容**（`article.md`）只依据原始字幕全文，按原始顺序逐段处理并核对，检查跨段因果、条件、指代、观点、例外、不确定性和结论。遇到分类，结合设问和上下文区分举例与定义。原文仅举例时，先写具体情形，再说明它属于哪一类。原文给出定义时，保留它限定的范围和必要条件。沿用原文有依据的人称、视角和称谓。原文未交代身份时，沿用第一人称或用“作者”等中性称谓转述，标题和账号只作来源信息。按主题和论述关系写成能独立连续阅读的完整文章，覆盖所有实质信息，包括解释、论据、例子、名称、数字和单位、步骤及依赖、限制与例外。口语可书面化，无新增信息的重复表达可合并。结构随原文确定，可用小标题、段落或列表组织成连贯文章。避免通篇罗列要点、套用固定模板、按压缩比例缩写或直接抄录字幕。内部小标题用 `###` 或更深层级。保留作者立场、判断的不确定程度、原文冲突和识别疑点，不增补内容、外部知识、事实核查或翻译。

3. **一句话概括**（`summary.md`）从原始字幕整体提炼一个完整句子，可参考已核对的完整版内容。表达最核心的主题和结论或价值。成句后回到同版原句和相邻上下文逐一核对句中的判断，确认谁在什么条件下能得出什么结论。压缩时保留结论成立所需的条件、因果方向、否定、频率、可能性和作者立场，避免堆叠细节或照抄标题。

### 组装、复读与发布

1. 终态为 `reviewed` 或 `unavailable` 时，正文来源区须有独立于“处理路径”的画面复核说明。检查 `source_text`，保留已有准确说明，缺失时将说明写成 `review-note.md` 中的一条 Markdown 列表项。`reviewed` 写明已完成画面复核及校对结果，零纠正也写明。`unavailable` 依据原始 ASR 整理，按 `review_reason` 说明未完成复核的原因。已有说明与终态冲突且无法同时保留现有字节并准确说明时，保留旧稿并报告缺口。
2. 调用 `prepare`，分别读取首行 JSON 和从磁盘读回的整稿，保留完整的 `draft_version` 为 `DRAFT_VERSION`。独立读完这份临时稿，按 `draft_path` 和字节范围补齐截断。逐句、逐段对照同版原始字幕及适用证据，复查三项语义、来源和章节衔接，逐项处理 `questions`。文章称谓和概括的结论、条件以同版原句为准。涉及分类时，用原文未作判断的情形反查，改写若擅自将它归入或排除，须退修。从临时稿来源区确认适用的画面复核说明确已写入且与终态一致，再核实概括、文章、完整字幕各一次且此序排列、来源和探测提示受保护、原始字幕至文末逐字节保留。
3. 退修、取消、放弃或强制终止后恢复时，按 `DRAFT_VERSION` 清理临时稿。只删除路径为 `draft_path` 且通过 `lstat` 确认为普通文件、设备号和文件号等于 `file_id` 的文件。退修后按生成顺序重新核对受影响片段，重做 `prepare` 和独立整稿复读。主轨变化时重读最新原文并重做三项。边界不明时按标题与上下文复读定位，仍有歧义则保留旧稿并说明。
4. 全部必需检查通过才调用 `publish`。重整前先读旧 `evidence/verification.md`（如有），打开仍适用的材料引用核实，并将这些链接保留在本轮 `sources`，过期引用剔除。针对当前稿重写逐段核对与整稿结论，核实记录中谁做了什么、什么发生了变化。核实仍适用的演练和缺口，演练经过可写在 `semantic`。将当前稿的核对意见作为 JSON 从 stdin 交给脚本，例如 `{"approved":true,"sources":"本轮逐段来源核对","semantic":"本轮独立整稿复读与歧义处理结论","gaps":["失败：隔离副本的记录写入演练失败","未验：未独立听校原音"]}`。在 `gaps` 用“失败：”登记仍适用的失败演练结果，用“经批准暂缓：”登记已获批准的暂缓，其余缺口登记为未验。材料链接只引用本次 `evidence/` 和 `review/` 的实际文件，相对路径从记录所在目录解析，例如 `[校对前原文](../review/input.json)`。
5. 读取发布结果的 `replaced` 和 `record_ready`。替换前出错时说明缺口。已换正文但记录未就绪时说明交付未完成，确认同版意见和证据后以同一个 `DRAFT_VERSION` 和 stdin 加 `--record-only` 补写并回查，补写计入交付时间。最终从实际位置打开并核对唯一 `result_path`、核对记录和证据后再告知用户。任务结束清理本次片段，保留持久证据。

## 自适应决策顺序

脚本按以下顺序决定文字来源，输出中的"处理路径"字段标明实际来源：

1. 视频以 ASR 为稳定默认路径，同时给平台字幕探测最多 30 秒总预算。脚本只验证最高优先级的一轨：中文人工字幕 → 中文自动字幕 → 平台默认人工字幕 → 平台默认自动字幕。
2. 字幕已下载且质量可靠时直接采用，不下载媒体、不转写；仅使用 `--keep-media` 时下载媒体但仍不转写。
3. 字幕缺失、不可访问、无效、明显不完整、探测超时或与页面信息冲突时，脚本立即下载媒体并用 faster-whisper 转写。真实标题（含用作标题的描述首行）或作者含汉字（U+3400–U+9FFF）时，脚本指定中文并用这些真实字段生成短提示。其余情况由模型自动识别语言。用户要求原音核验时传入 `--verify-audio`，保留可靠字幕为主正文，有文字的核验结果附为独立轨，核验无文字时注明无结果。转写段有文字但时间损坏时，脚本报告原始段号并停止交付，保留已有正文。默认模型为 small，可用 `--whisper-model` 指定。ASR 成为主文字源时，画面复核包齐备才返回 `review_required: true`；画面取证失败则返回 `review_status: unavailable` 和原因，直接依据原始 ASR 整理。
4. 小红书与抖音图文按页面原始顺序逐图 OCR；每张图片一个独立小节，仅当 OCR 成功返回空文字时，在原图小节写明"未识别到文字"。抖音图文（`/note/<id>` 详情地址、官方短链或 `modal_id` 取到的图文条目）不进入视频下载、ASR 或视频复核；缺图时报告可定位的图片编号。下载或 OCR 失败（含超时与无效输出）时，从 stderr JSON 报告原图编号、失败环节和原因。已有正文保留。
5. 平台 AI 摘要只作为补充信息输出，不替代字幕或转写。

## 停止条件

字幕探测由脚本确定性完成；一次瞬时网络故障可在 30 秒剩余预算内重试。探测失败后直接采用脚本给出的 ASR 决策。内容本身遇到登录墙、验证码、私密、地区限制或依赖缺失（yt-dlp、ffmpeg、faster-whisper、PaddleOCR）时，读取 stderr JSON，报告 `stage`、`error` 和 `run_dir`。

成功后删除 `work/`；已有的 ASR 复核包及纠正记录随结果保留，复核所需的临时视频在取帧后删除。证据快照或索引发布失败时，按 stderr 的 `stage: evidence` 报告诊断。失败保留其中的非 Cookie 材料供诊断。`--keep-media` 只在完整下载并原子发布后生成 `run_dir/artifacts/source.<ext>`，永不保留 Cookie。Whisper 与 PaddleOCR 模型固定落在执行目录 `.media/tools/`，图片格式转换位于本次 `work/`。脚本不自动安装依赖；确需安装时先取得用户授权，不默认写入全局目录。
