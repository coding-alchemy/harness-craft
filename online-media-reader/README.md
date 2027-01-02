# 在线媒体文字读取（online-media-reader）

本模块提供一个可安装的 Agent Skill，唯一 Skill 源目录为 [skills/online-media-reader/](./skills/online-media-reader/)：入口 [SKILL.md](./skills/online-media-reader/SKILL.md)、主读取 [scripts/read.py](./skills/online-media-reader/scripts/read.py)、画面分组 [scripts/frames.py](./skills/online-media-reader/scripts/frames.py)、正式复核 [scripts/review.py](./skills/online-media-reader/scripts/review.py)、正文组装 [scripts/assemble.py](./skills/online-media-reader/scripts/assemble.py) 与条件依赖声明 [requirements.txt](./skills/online-media-reader/requirements.txt) 都在该目录内，随 Skill 整体安装。项目文档、测试和安装器留在仓库中，不随 Skill 安装。它从抖音、B站和小红书的公开单条链接自适应取得文字内容，输出标明来源的 Markdown。

[v0.1.0 架构与实现](./docs/architecture.md)涵盖三平台适配、文字来源选择、画面复核、证据保存与端到端耗时，并提供可离线运行的示例。未发布的复核与组装流程见[变更日志](./CHANGELOG.md#未发布)和[当前指引](./skills/online-media-reader/SKILL.md)。

## 安装

```bash
# Codex：安装/更新到 ${CODEX_HOME:-~/.codex}/skills/online-media-reader
python3 online-media-reader/install_skill.py
# 受管文件冲突时默认拒绝；确认替换后使用：
python3 online-media-reader/install_skill.py --force
```

安装器只依赖 Python 标准库，把 Skill 源目录的全部发布文件复制到 `${CODEX_HOME:-~/.codex}/skills/online-media-reader`；相同内容与权限的重复安装成功且不重写文件，目标中的未知文件保留，不创建依赖、模型、浏览器、配置或凭据。其他兼容 Agent Skills 的工具可直接把整个 `skills/online-media-reader/` 复制到目标 Skill 根目录（不要只复制 `SKILL.md`）。

安装后从安装目录内的 [requirements.txt](./skills/online-media-reader/requirements.txt) 按实际使用的处理分支显式安装依赖，例如：

```bash
pip install -r "${CODEX_HOME:-$HOME/.codex}/skills/online-media-reader/requirements.txt"
```

条件依赖清单见下文"条件依赖"。

## 使用

`<SKILL目录>` 指已安装或已复制的 `online-media-reader` Skill 目录（源码内即 `online-media-reader/skills/online-media-reader`）：

```bash
python3 <SKILL目录>/scripts/read.py <URL> [--output 结果.md] [--keep-media] [--verify-audio] [--whisper-model small]
python3 <SKILL目录>/scripts/read.py <URL> --probe-only
python3 <SKILL目录>/scripts/review.py <run_dir> --corrections <corrections.json>
```

处理路径自适应：脚本在 30 秒总预算内只验证最高优先级的平台字幕（人工 > 自动，中文优先），可靠时直接采用；字幕缺失、不可访问、无效或超时则下载媒体并用 faster-whisper 转写。真实标题（含用作标题的描述首行）或作者含汉字（U+3400–U+9FFF）时，脚本指定中文并用这些真实字段生成短提示。其余情况由模型自动识别语言。`--probe-only` 只输出机器可读的字幕可用性决策，不下载媒体或运行 ASR；`--verify-audio` 可在字幕可靠时附加 ASR 核验。核验无文字时保留可靠字幕并注明无结果。有文字的转写段时间损坏时，主轨转写和原音核验均报原始段号，已有正文保留。小红书与抖音图文按页面原始顺序逐图 PaddleOCR（抖音支持 `/note/<id>` 详情、官方短链与 `modal_id` 入口，图文不进入视频下载或 ASR）。下载或 OCR 失败时报原图编号、环节和原因，并保留已有正文与证据。只有 OCR 成功返回空文字才在原图位置标注“未识别到文字”。平台 AI 摘要只作为补充，不替代正文。

有可用主轨时，`read.py` 成功表示基础报告已就绪，报告展示同源的原始字幕（无时间戳全文）和时间轴。适用的画面复核结束后，Agent 依次写作并核对完整字幕、完整版内容和一句话概括，再用 [`scripts/assemble.py`](./skills/online-media-reader/scripts/assemble.py) 组装、独立复读并核准发布。最终交付为同一 `result_path` 的阅读稿和可打开的 `evidence/verification.md`。记录写入中断时可核对版本后单独补写。没有可用主轨时，说明未取得全文，交付基础报告及证据索引，并保留标为可能不完整的平台时间轨。详见[阅读整理与交付](./skills/online-media-reader/SKILL.md#阅读整理与交付)。

ASR 成为主文字源且画面复核包齐备时，主入口返回 `review_required: true`，证据索引引用原 `review/input.json`。Agent 按 [ASR 画面复核](./skills/online-media-reader/SKILL.md#asr-画面复核) 用 `frames.py` 连续分组，逐条核实全部登记原帧，只补缺失、截断或对应不清的帧，记录保留或纠正的依据。每条纠正须提供完整替换文句并选择本条证据帧。核实全部判断后，辅助脚本汇总并调用 `review.py`，零纠正也提交。正式入口校验编号覆盖、替换文字非空和证据帧归属后原子重渲染唯一正文。确实无法看图时直接向正式入口提交 `unavailable` 及原因，保留原包。

画面取证失败时，主入口直接返回 `review_status: unavailable` 及原因，证据索引登记 `evidence/subtitle-cues.json`，保留本次 ASR 来源、原文和起止时间。两种不可用情形均以原始 ASR 整理，最终正文说明未完成画面复核及原因。快照或索引发布失败时，主入口返回 `stage: evidence` 的错误。

普通运行默认在命令启动目录生成：

```text
.media/<平台>-<内容ID>-<时间>/
├── content.md
├── manifest.json              # 含 evidence_path 指向证据入口
├── evidence/
│   ├── index.json             # 证据入口：正文位置与材料清单
│   ├── subtitle-cues.json     # 有字幕轨、无复核包时的 cue 快照，包含仅有平台残轨的情形
│   ├── ocr-snapshot.json      # 图文运行的逐图 OCR 原始识别结果
│   ├── images/                # 图文运行的逐图原图
│   └── verification.md        # Agent 整理核对记录（交付时写入）
├── review/                    # ASR 主轨画面复核包齐备时
│   ├── input.json             # 原始 cue 与证据映射
│   ├── corrections.json       # 复核入口保存的纠正记录
│   └── frames/                # 每个 cue 最多三张证据帧
└── artifacts/source.<ext>     # 仅 --keep-media
```

持久结果与证据禁止写入 `/tmp` 等系统临时目录：从临时目录（含符号链接落入）启动命令或把 `--output` 指向临时位置时明确报错，不生成正式结果。成功清理 `work/` 不影响 `evidence/`；OCR 原图默认保留，不依赖 `--keep-media`。

stdout JSON 的 `result_path` 指向唯一正文，`run_dir` 指向本次运行目录；待复核的 ASR 运行同时返回 `review_required: true` 和 `review_path`，复核入口完成后 stdout 与 `manifest.json` 的 `review_status` 给出终态。成功后中间目录 `work/` 被删除，已有的 `review/` 随结果保留，复核临时视频在取帧后删除；失败时 stderr JSON 返回失败 `stage`、`error` 和 `run_dir`，并保留非 Cookie 中间材料。Ctrl-C 同样返回结构化错误并删除 Cookie。`--output` 是显式兼容覆盖，不会额外生成 `content.md`；正文和 `--keep-media` 媒体只有在原子发布成功后才成为正式结果。

复核提交前会核对本次基础正文、复核输入和已声明的证据索引。基础读取未完成时，复核入口返回诊断并保留原清单及正文。复核中断且纠正已保存时，使用原请求重试：普通请求只填 `reviewed_cue_ids` 和 `corrections`，不可用请求沿用 `result=unavailable` 与原原因。

遇到登录墙、验证码、私密内容或依赖缺失时报错并指出失败阶段，不自动登录或绕过限制。OCR worker 每张图限时 600 秒，超时或失败按编号明确报错；面积超过上限（约 160 万像素）的图片在识别前等比缩小，规避 paddle 3.0 在 macOS x86_64 上对大图输入的段错误。

## 条件依赖

脚本不自动安装依赖。按实际使用的处理分支配置（[requirements.txt](./skills/online-media-reader/requirements.txt)）：

- 字幕直读：无额外依赖，可跳过语音转写依赖；
- 媒体下载：已有可用直连时无需额外下载器，否则使用 `yt-dlp`；抖音匿名会话另需 Playwright 浏览器能力；
- 语音转写：`ffmpeg`、`faster-whisper==1.2.1` 和 `av==14.2.0`。这组 Python 包已在 macOS 26.7（arm64）、Python 3.12.14 的干净环境中安装并完成中文 WAV 转写。搭配 PyAV 19.0.2 时曾出现 WAV 解码错误 `metadata_errors`。
- 图片 OCR：`paddleocr`。

需要安装时先取得用户授权，不默认写入 `/usr/local/bin`。已有依赖按需下载的 Whisper 与 PaddleOCR 模型固定写入执行目录的 `.media/tools/faster-whisper/` 和 `.media/tools/paddleocr/`；OCR 图片格式转换只写入本次运行的 `work/`。

## 测试

```bash
python3 -m pytest tests/ -q
# 也可在仓库根目录运行：python3 -m pytest online-media-reader/tests -q
```

全量测试需要本地 Playwright 和 Chromium，安装方法见[依赖说明](./skills/online-media-reader/requirements.txt#L17)。小红书页面测试会启动 Chromium 读取本地样本。测试不访问真实网络，下载与识别使用替代命令（临时 PATH 与 `OMR_WHISPER_BIN` / `OMR_OCR_BIN`）。其中 `tests/test_online_media_reader_installer.py` 覆盖安装器合同与脱离源码启动验收（共享合同实现见仓库根 [tests/installer_contract.py](../tests/installer_contract.py)）。
