# 08　转写计算方式对照

| 元数据 | 内容 |
| --- | --- |
| 文档版本 | V0.2 |
| 文档状态 | 已批准 |
| 创建日期 | 2026-12-12 |
| 修订日期 | 2026-12-16 |
| 批准日期 | 2026-12-12 |
| 适用范围 | online-media-reader · R1、R6 · A1、A4 |
| Agent triage 状态 | — |
| 执行状态 | 已按第 5 步裁决并否决本次 INT8 候选，保留原实现。 |
| Blocked by | [07 保留与转写共用合成流](./2026-12-12-07-media-reuse.md) |
| 共同依据 | [路线图和验证约定](./README.md) · [需求 V0.2](../../2026-12-12-end-to-end-performance-requirements.md) · [设计 V0.2](../../2026-12-12-end-to-end-performance-design.md) |

**目标**　核实独立语义与总耗时，给出 INT8 采用建议。

## 1. 文件与接口

- 仅在 Git 外复制 `K` 到 `$OMR_LOG/int8`。改副本的 `scripts/omr/whisper_runner.py:16–33`。正式 `O/media.py:136–159` 和 `tests/test_video_pipeline.py:523–573` 为接口参照。
- 消费 06 已通过的依赖组合与相同音频。保持 `main()` 的命令参数及分段 JSON，输出为逐对质量、耗时和采用建议，按路线图 5.4 处理。
- **非目标**　不改正式默认值，不同时改模型、候选数、提示、语言、分段策略或复核权限。

## 2. 操作与验收

- [x] **1　验证 F4 反例。** 在无可见字幕的片段上用原音或独立核实稿建立“不能提前还款”参照。向验收者提供各层都写成“能提前还款”的对照稿。应判语义错误，不能因各层一致放行。无独立参照记未证实。
- [x] **2　准备候选。** 执行 `cp -R "$K" "$OMR_LOG/int8"`。仅在副本现有 `WhisperModel` 构造处传 `compute_type="int8"`。在同一 CPU 环境核对实际计算类型和保留的解码候选数。未实际改变计算方式时不能算对照。
- [x] **3　验证同输入输出。** `RUNPY` 使用 06 验证过的依赖，`WAV`、`CASE` 见 06。将 `ASR_PROMPT` 设为同一条真实中文标题与作者经 `_transcription_context` 得到的提示。先备好相同模型缓存，下例按正序、逆序各跑一组，冷启动另用等价空缓存。`time` 包括进程启动、模型加载、解码和输出，不能当作纯推理。逐次记录退出码、时间与可逐段对时的有效 JSON。

~~~bash
normal="$O/whisper_runner.py"
candidate="$OMR_LOG/int8/scripts/omr/whisper_runner.py"
for runner in "$normal" "$candidate" "$candidate" "$normal"
do
  out="$(mktemp "$OMR_LOG/asr.XXXXXXXX")"
  time "$RUNPY" "$runner" "$WAV" small --language zh --initial-prompt "$ASR_PROMPT" \
    --download-root "$CASE/.media/tools/faster-whisper" > "$out"
  "$RUNPY" -m json.tool "$out"
done
~~~

- [x] **4　核对差异。** 按原音时间对齐两组全部片段，覆盖切分、漏段、新增、专名、单位、数字、正负号、否定和条件。记录新增复核帧数、纠正与整理返工。原音仅用于验收，日常纠正仍只引用本条登记帧。
- [x] **5　比较完整交付。** 步骤 4 已用独立参照证实真实候选新增语义错误时，按路线图 5.4 否决。F4 人为错稿仅检验判断方法。其余候选按 5.2 从正式版和副本处理相同真实视频，覆盖用户指定模型场景。确认均经原 worker 路由，逐项复查 01、02，记录完整交付差值和波动。
- [x] **6　登记结论。** 按路线图 5.3、5.4 记录实测与采用建议，不提交副本。建议采用时等待用户决定，后续正式计划应覆盖 `O/whisper_runner.py`、`tests/test_video_pipeline.py`、适用说明及 `CHANGELOG.md`。

**直接验收**　实测能区分转写进程耗时、复核负担与最终等待。新增语义错误即否决。证明效果保持且全程可重复变快才建议采用，证据不足保留现状并列缺口。

**实测结论**　同一 CPU 和 small 模型下，实际计算类型为 float32 与 int8_float32，保留 5 个解码候选。无字否定反例识别成功。三份真音各按 ABBA 实跑，另做两次空缓存。第 02 项同片 269.36–273.84 秒原音明说百分之零点二五，基线两次均写 `0-0.25%`，候选两次均写 `0-0.25`。独立听核确认单位遗漏。该段候选进程分别快 4.800 和 4.647 秒，按时长需要的帧数从 36 降到 32，另一短片从 7 增到 8。按路线图 5.4 在语义检查后否决，未进入完整交付或指定模型对照，不认定端到端提速。Git 外证据见 `/private/tmp/omr-08-check.6q2LSjvY/2026-12-16-08.md`。
