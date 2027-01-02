# 04　抽帧失败时保全转写证据

| 元数据 | 内容 |
| --- | --- |
| 文档版本 | V0.2 |
| 文档状态 | 已批准 |
| 创建日期 | 2026-12-12 |
| 修订日期 | 2026-12-13 |
| 批准日期 | 2026-12-12 |
| 适用范围 | online-media-reader · R2、R3 · A3 |
| Agent triage 状态 | — |
| 执行状态 | 已验收，实施提交 `b79de01` |
| Blocked by | 无 |
| 共同依据 | [路线图和验证约定](./README.md) · [需求 V0.2](../../2026-12-12-end-to-end-performance-requirements.md) · [设计 V0.2](../../2026-12-12-end-to-end-performance-design.md) |

**目标**　无复核包也能回查原始转写。

## 1. 文件与接口

- 修改 `O/workspace.py:227–290`、`K/SKILL.md:20,65–73` 和 `README.md:36–59`。测试 `tests/test_evidence.py:73–102,153–167,293–312`，借用 `tests/test_review.py:355–391` 的第二条抽帧失败场景。
- 消费 `O/pipeline.py:96–101` 的 `ReviewState.unavailable` 和字幕轨。`RunWorkspace.publish_evidence(self, manifest: ContentManifest, work_dir: Path) -> None` 沿用版本 1 的索引与字幕快照。最终正文的限制说明沿用 `K/SKILL.md:40–57`。
- **非目标**　不额外存音视频，不复制已有复核包，不将看过但读不清的画面判作环境不可用。

## 2. 操作与验收

- [x] **1　写清理后回查用例。** 新增 `test_unavailable_asr_retains_cues`。按 `tests/test_runtime_delivery.py:185–211` 在同进程调用 `read.main([ASR_FIXTURE["original_url"]])`，复用假下载与两句转写，第二条取帧抛错。由 stdout 取得 `run_dir` 和状态，读取 `evidence/index.json`。

~~~python
assert payload["review_status"] == "unavailable"
assert not (run_dir / "work").exists() and not (run_dir / "review").exists()
entry, = index["entries"]
assert (entry["kind"], entry["path"]) == ("subtitle", "evidence/subtitle-cues.json")
snapshot = json.loads((run_dir / entry["path"]).read_text())
assert snapshot["track"]["kind"] == "asr"
assert set(snapshot["track"]) == {"language", "kind"}
assert snapshot["cues"] == [{"start": 0, "end": 3, "text": "转写第一句。"},
                            {"start": 4, "end": 9, "text": "转写第二句。"}]
~~~

- [x] **2　写发布失败用例。** `test_unavailable_asr_write_error` 复用上一步的入口。用 `monkeypatch` 包装 `Path.replace`，分别只在目标为本轮 `evidence/subtitle-cues.json` 或 `evidence/index.json` 时抛 `OSError`，其余调用原方法。让 `write_evidence_atomic` 自行包装错误并清理暂存。由 stderr 取 `error`，从其运行目录读取 `manifest.json`。

~~~python
assert rc != 0 and not captured.out
assert error["stage"] == state["stage"] == "evidence"
assert state["status"] == "error" and error["error"]
assert "证据写入失败" in error["error"]
assert not (run_dir / "evidence/index.json").exists()
assert not list((run_dir / "evidence").rglob("*.part"))
~~~

- [x] **3　跑红灯。** `omr_test tests/test_evidence.py -k unavailable_asr -vv`。现状索引条目为空，快照故障不会触发。已有索引故障检查应继续通过。
- [x] **4　复用发布分支。** 在图文分支之后，以有字幕轨且无 `manifest.review.path` 为写快照条件。仍先写白名单材料，再写索引。完整包只引用 `review/input.json`，保留原有异常出口。
- [x] **5　跑绿灯。** `omr_test tests/test_evidence.py tests/test_review.py tests/test_runtime_delivery.py -q`。再对完整包提交不可用及原因，验证仍指向原包。检查两类最终报告均保留 ASR 和未复核原因，要求已复核的场景不能算作成功。
- [x] **6　提交。** 核对 Skill 和 README 全部快照说明。完整包引用原输入，无包时写明快照位置和不可用状态，修正一律要求进入复核的表述，按路线图 5.3 提交 `fix(online-media-reader): 抽帧失败后保留可回查的转写证据`。

**直接验收**　无需打开已清理的工作目录即可从实际报告定位两句原文、来源和各自时间。任一发布失败均有明确诊断。

**验收结论**　第二条抽帧失败后已清理工作目录，用户仍可经正文索引查到两句 ASR 原文、起止时间及来源。完整复核包仍使用原输入，提交不可用后索引和输入字节不变。分别模拟快照与索引发布失败，两次均收到证据错误且无正式正文。定向 133 项、模块 249 项均通过，独立复审通过。
