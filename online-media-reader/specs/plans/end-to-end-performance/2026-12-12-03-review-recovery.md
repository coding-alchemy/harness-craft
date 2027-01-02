# 03　复核准入与中断恢复

| 元数据 | 内容 |
| --- | --- |
| 文档版本 | V0.2 |
| 文档状态 | 已批准 |
| 创建日期 | 2026-12-12 |
| 修订日期 | 2026-12-16 |
| 批准日期 | 2026-12-12 |
| 适用范围 | online-media-reader · R2、R3 · A3 |
| Agent triage 状态 | — |
| 执行状态 | 已重新验收，原实施提交 `b531ce8`、`eb052e9`，后续修复 `a34053e`、`36c7d5a`、`ee4308e` |
| Blocked by | 无 |
| 共同依据 | [路线图和验证约定](./README.md) · [需求 V0.2](../../2026-12-12-end-to-end-performance-requirements.md) · [设计 V0.2](../../2026-12-12-end-to-end-performance-design.md) |

**目标**　拒绝未交付的基础稿，合法重试不重复转写。

## 1. 文件与接口

- 修改 `S/review.py:38–82`、`O/review.py:134–221,232–284`、`K/SKILL.md:37–38` 和 `README.md:59`。沿用 `O/workspace.py:122–163,334–391` 的加载、清理中断识别和失败记录。测试扩充 `tests/test_review.py:431–483,654–711,713–1116`。
- 新增 `omr.review.require_review_base(workspace)`，返回经核对的复核输入和已存纠正（确实不存在时后者为 `None`），失败抛 `OMRError`。`apply(workspace, corrections_path, *, base=None)` 复用准入结果，未传时走同一检查。CLI 在准入后才启动尝试。
- **非目标**　不增加持久状态或版本，不恢复未交付的读取任务，不放宽已完成终态。

## 2. 操作与验收

- [x] **1　写 F3 连续拒绝用例。** `test_refuse_unfinished_read_twice` 通过 `run_read` 加 `--output` 建立独立目录。分别还原证据失败、成功清单对应的显式正文被其他运行替换、`running/delivering` 留旧稿无诊断、读取清理失败、写成功清单后仍留 `work/` 且无纠正、索引损坏或指向别稿。另对 `error/cleanup/pending`、清理未完成的 `success/complete/pending` 构造损坏的 `review/corrections.json`，含非法 JSON、`null`、未知结果、`{"result":"reviewed"}` 和空白不可用原因。覆盖曾误记为 `error/reviewing`、仍留读取 `work/` 且无纠正的旧记录。每种初态分别试 `{"reviewed_cue_ids":[1,2],"corrections":[]}` 和 `{"result":"unavailable","reason":"无法看图"}`。`paths` 含清单、实际输出、输入、索引和正式纠正。

~~~python
before = [p.read_bytes() if p.exists() else None for p in paths]
for _ in range(2):
    failed = submit(run_dir, request_body, work_root)
    assert failed.returncode != 0 and json.loads(failed.stderr)["status"] == "error"
    assert [p.read_bytes() if p.exists() else None for p in paths] == before
~~~

- [x] **2　跑红灯。** `omr_test tests/test_review.py -k refuse_unfinished_read_twice -vv`。现状可能直接返回成功或将旧阶段改写为 `reviewing`。
- [x] **3　写合法重试回归。** `test_resume_through_cli` 从 `prepared_review_submission` 出发，按原用例在保存纠正后分别打断正文、清单或清理。包含清理中断经 `load` 还原的情形。复用有效请求，另测去掉 `evidence_path` 的旧清单首次提交，以及重复拼帧路径被拒后改正。下例验证 CLI 恢复。另在同进程恢复用例中用 `monkeypatch` 令调用 `media.transcribe_audio` 立即失败，验证恢复不会转写。`submit` 子进程不继承 `run_read` 局部设置的调用日志。

~~~python
assert submit(run_dir, {"result": "unavailable", "reason": "改为不可用"}, work_root).returncode != 0
assert submit(run_dir, VALID_CORRECTIONS, work_root).returncode == 0
assert "画面纠正第一句。" in (run_dir / "content.md").read_text()
assert submit(run_dir, VALID_CORRECTIONS, work_root).returncode != 0
~~~

- [x] **4　实现准入。** 在 `load` 后、`start_review_attempt` 前按设计 3.3 判断，仅考虑 `pending`。明确区分纠正文件不存在与存在但无效。文件存在时先解析为对象并核对结果类型。`reviewed` 复用 `_validate_reviewed` 核对全量编号、纠正与证据归属，`unavailable` 复用 `_validate_unavailable` 核实原因。比对规范化结果与已存记录。已有文件解析为 `null` 也算损坏。损坏、读取失败或不一致均前置拒绝，不当作未提交。

  `success/complete` 允许清理完成的首次提交或有效恢复。`error/reviewing` 只允许合法尝试重试，`error/cleanup` 必须有有效已存纠正。仍留读取 `work/` 且无有效纠正时均拒绝。核对 `input.json` 中 `content.platform`、`content.canonical_url` 和清单一致，`review_path` 对应本次 `run_dir/review`。检查实际正文来源，已声明索引时用 `evidence_link()` 核实正文链接、索引所指正文及本次 `review/input.json`。兼容显式输出与无索引字段的旧清单，恢复时正文可能已更新。
- [x] **5　区分失败出口。** 在 `main(argv=None) -> int` 中用局部变量接收加载结果，准入通过后才赋给异常出口的 `workspace` 并调用 `start_review_attempt()`。前置拒绝只返回含运行目录和原因的诊断。把 `_load_input` 里对输入格式版本的检查留到 `apply` 校验时执行，避免改变 `incompatible-input-version` 用例要求的 `error/reviewing`。保留合法尝试的最新失败记录，继续比对本次请求规范化结果与已存纠正。在使用说明中写清重试须用原请求，普通请求不提交系统补入的 `result=reviewed`。
- [x] **6　跑绿灯。** `omr_test tests/test_review.py tests/test_runtime_delivery.py -q`。核对两次拒绝均无写入、合法恢复为同一正文、未存纠正时可改正请求，终态不可再改。不可用请求另用原原因重试。
- [x] **7　提交。** 按路线图 5.3 提交 `fix(online-media-reader): 在复核写入前核实基础交付`。

**直接验收**　错误阶段、原诊断和旧稿在前置拒绝后保持原样。已落盘的有效纠正只允许一致恢复，恢复前后没有重复转写。

**验收结论**　未交付基础稿、同 URL 换稿、基础清理未完成和已存纠正损坏时，两种请求均连续拒绝，诊断、正文及持久材料保持原样。旧清单可识别正文指向其他运行的索引，有效同源链接在重渲染后仍可回查。合法原请求恢复同一正文和终态，转写调用为零。独立复审通过。

**独立评审后的复验**　实际读取和复核入口对截断正文、末条时间轴缺失、无索引的同源换稿、空或少登记、原文或时间及帧路径错配、来源或标题前缀不一致等异常，两类提交连续拒绝且原记录保持原样。已保存合法纠正时，原稿和同一纠正实际生成的稿件均可恢复。历史无索引且使用旧标题的已交付正文、显式输出、正常不可用和零纠正均已复核，原请求恢复不重新转写。登记校验覆盖实际文件，不代替当轮查看原帧和逐条判断。

**全分支复审补验**　换行结尾的链接、含空行的作者和含平台行的标题均能读取。原准入以首个空行反向切分来源区，两类提交都可能误拒。改为按既有渲染结果核对完整正文，旧清单仍核实正文所载索引的归属。原六例及两个正常对照均进入正确终态。错稿与错误索引仍被拒绝，旧标题和中断恢复可用。真实对照留存的 30 份复核稿在补验中与预期一致，截断副本均被拒绝。记录见 `/private/tmp/omr-10-check.TISeydO2/review03/`。
