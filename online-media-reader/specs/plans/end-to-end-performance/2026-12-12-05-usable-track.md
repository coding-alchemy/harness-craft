# 05　区分残轨与可用主轨

| 元数据 | 内容 |
| --- | --- |
| 文档版本 | V0.2 |
| 文档状态 | 已批准 |
| 创建日期 | 2026-12-12 |
| 修订日期 | 2026-12-13 |
| 批准日期 | 2026-12-12 |
| 适用范围 | online-media-reader · R4、R6 · A7 |
| Agent triage 状态 | — |
| 执行状态 | 已验收，实施提交 `f78dace`、`c4c5bb5` |
| Blocked by | 无，04 已验收 |
| 共同依据 | [路线图和验证约定](./README.md) · [需求 V0.2](../../2026-12-12-end-to-end-performance-requirements.md) · [设计 V0.2](../../2026-12-12-end-to-end-performance-design.md) |

**目标**　没有可用全文时只保留带来源的时间材料。

## 1. 文件与接口

- 修改 `O/model.py:137–159`、`O/pipeline.py:43–92`、`O/render.py:89–108`、`O/workspace.py:251–271`、`K/SKILL.md:57`。测试 `tests/test_evidence.py:24–65,134–151`，复用 `tests/test_video_pipeline.py:177–204,226–277`。
- 消费 04 的无包快照分支。给 `ContentManifest` 末尾增加仅供本次运行的 `primary_available: bool = True`。存在首轨且此标记为真才有可用主轨。无可用主轨不进入复核重渲染，不给持久协议加字段。
- **非目标**　不改字幕优先级、可靠性阈值或既有核验附轨，不丢弃残轨证据。

## 2. 操作与验收

- [x] **1　写残轨反例。** 在 `tests/test_evidence.py` 从 `test_video_pipeline` 引入 `INCOMPLETE_FIXTURE`。

~~~python
def test_partial_track_with_empty_asr_is_not_a_transcript(work_root):
    fixture = write_fixture(work_root, "partial.json", INCOMPLETE_FIXTURE)
    p = _payload(run_default(INCOMPLETE_FIXTURE["original_url"], work_root, fixture, EMPTY_WHISPER))
    body = Path(p["result_path"]).read_text()
    root = Path(p["run_dir"])
    entry, = json.loads((root / "evidence/index.json").read_text())["entries"]
    assert "## 原始字幕" not in body and "可能不完整" in body
    assert "[00:00:00 → 00:00:06] 仅有的少量自动字幕。" in body
    assert "主轨原文" not in entry["note"] and "可能不完整" in entry["note"]
    assert json.loads((root / entry["path"]).read_text())["track"]["kind"] == "auto"
~~~

- [x] **2　跑红灯。** `omr_test tests/test_evidence.py -k partial_track_with_empty_asr -vv`。当前会展示原始字幕，索引误称主轨。
- [x] **3　统一选轨。** `pipeline.process(manifest: ContentManifest, workdir: Path, artifacts_dir: Path, keep_media=False, verify_audio=False, whisper_model="small") -> ContentManifest` 在 ASR 为空时依据 `reliable` 设置标记。保留可靠主轨，残轨仍留在 `subtitle_tracks`。可靠直读和有结果时按照既有选轨，首轨可用。
- [x] **4　应用同一判断。** `render_markdown(manifest, evidence_link=None)` 只为可用主轨生成连续全文。时间材料和 04 的索引说明同时标出原在线来源和“可能不完整”。无任何轨时维持空索引。同步 Skill 无全文交付说明。
- [x] **5　跑绿灯。** `omr_test tests/test_evidence.py tests/test_video_pipeline.py tests/test_render.py tests/test_review.py -q`。从实际报告核对可靠字幕加空核验、可靠字幕加附轨、ASR 加原残轨、残轨加空转写、完全无轨五种情况。后两种都不生成三项派生内容，不能计入正常交付。
- [x] **6　提交。** 按路线图 5.3 提交 `fix(online-media-reader): 残缺平台字幕仅作为时间材料`。

**直接验收**　无全文时正文和索引均不会把残轨标作主轨，仍能回查带时间的原文。可靠字幕在核验无结果时保留全文。

**验收结论**　五种确定性输入经实际入口核对。可靠字幕在空核验时保留全文，有转写时保持附轨。残轨加空转写时仅保留来源和时间材料，快照保留原字与换行。时间行中的多行文字无法生成独立全文标题。空轨索引无条目。两种无全文场景均跳过整理。初次模块 250 项通过，边界修复后定向 26 项与五种直接情形重新通过，独立复审通过。
