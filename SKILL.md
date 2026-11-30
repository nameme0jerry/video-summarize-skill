---
name: video-summarizer
description: 总结 B站、抖音、YouTube 视频或用户提供的本地音视频，输出简体中文的固定格式总结和完整逐字稿。YouTube 与 B站优先读字幕；音频转写在 Apple Silicon 上优先支持 MLX GPU 加速并回退 faster-whisper。
---

# Video Summarizer

## 1. 获取文字稿

每次用独立临时目录。脚本的 stdout 只写最终 JSON，进度在 stderr；不要从终端截取长逐字稿。

~~~bash
WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/video-summary.XXXXXX")"
python3 scripts/video_processor.py "<视频链接>" --output-dir "$WORK_DIR" > "$WORK_DIR/result.json"
~~~

已有本地音视频时，直接用同一入口，不重新下载。可选 `--title` 指定视频标题：

~~~bash
python3 scripts/video_processor.py --from-file "<音视频路径>" --output-dir "$WORK_DIR" > "$WORK_DIR/result.json"
~~~

- **YouTube**：优先尝试可解析的 VTT/SRT 字幕，无可用字幕再转写音频。仅需字幕时用 `--subs-only`。
- **B站**：优先尝试获取已有 CC/AI 字幕（先试 `yt-dlp` 公开字幕，单 P 视频在已安装 `bili` CLI 时再尝试其带时间线字幕），无可用字幕再下载音频转写。支持 `b23.tv` 与 `--subs-only`。
- **抖音**：解析短链，限时尝试一次 yt-dlp；失败后用独立的有界面 Chromium 从播放器获取媒体，优先音轨。不会复制浏览器 Cookies 或重试各个浏览器登录态。会检查音频流和时长，拒绝纯画面轨道与明显不完整的分片。
- **yt-dlp 隔离**：调用 `yt-dlp` 时会自动探测并追加当前版本支持的执行隔离参数（`--no-plugin-dirs`、`--no-js-runtimes`、`--no-remote-components`），避免外部插件或远程提取器脚本干扰。
- **本地文件与转写加速**：不需要 yt-dlp；转写默认 `--backend auto`——在 macOS Apple Silicon 上若检测到 `mlx-whisper`（本解释器或 `uv tool` 环境）则优先启用 MLX GPU 加速，未安装或运行受阻时自动回退 `faster-whisper`（CPU/int8，默认 `medium`，仅在内存错误时尝试更小模型）。也可用 `--backend mlx|faster-whisper` 显式指定。缺依赖时按 [安装指南](references/setup-guide.md) 指出当前路径缺什么，不自行安装。
- **长任务**：stderr 会在转写开始、结束和运行期间约每 30 秒输出阶段、已处理的音频位置和耗时。段数是已识别数量，没有预先估算的总段数；`segments.partial.jsonl` 是运行中或失败时的检查材料，不可当作完整稿或续跑文件。

若失败，先读 `error`、`error_code` 和可用的 `strategy_log`、`next_actions`。抖音提取器的 403 或 Cookie 提示不代表视频被删；播放器没暴露媒体也不等于私密。浏览器回退失败时，优先用可播放的正常浏览器确认链接；如果已有可用音视频，直接走 `--from-file`。没有可用媒体时说明具体失败阶段，不盲目升级工具或重复跑整条链。转写失败但 JSON 已有 `audio_path` 时，解决依赖或模型问题后复用文件。

成功后读取 `transcript.segments`（含 `start`、`end`、`text`）和 `transcript.full_text`。长片按段分批阅读，时间戳以 `segments` 为准。核对首尾与已知视频时长；留白可能是静音或无字幕片头片尾，发现可疑空档要查原视频。可用的 `screenshots` 是封面/缩略图；没有就用标题和文字稿。不能用识别语言概率判断逐字稿准确率。

## 2. 按固定格式生成

用视频实际内容写摘要、亮点和章节；覆盖核心观点、例子、数字及结论，勿补写视频中没有的信息。输出简体中文，保留关键术语原文，不使用 emoji。

~~~markdown
## 视频标题

**摘要**
（一段话概括背景、人物和核心观点）

**亮点汇总**
- [01:14] （亮点及其上下文）

**关键词**
#关键词1 #关键词2 #关键词3

**分段视频总结**

（00:00 - 小标题）
（该时间段的重点，通常 2–4 句话）

**全文逐字稿（必须完整输出）**

（按源段顺序输出全文，无时间戳。中文整理标点并修正核实过的识别错误；其他语言逐段完整翻译。）
~~~

亮点用 `[MM:SS]` 定位；章节从 `00:00` 开始，按主题和时长决定切点。优先复核会改变意义的专名、缩写、术语、数字和否定词；需要重听或局部二次转写时，按 [逐字稿复核与校验](references/transcript-quality.md) 操作。无法核实的用语在聊天交付说明里标明，不拿猜测替换原话。

## 3. 校验并交付

先把最终 Markdown 写入任务临时目录，运行校验。翻译或有意修正时，按复核指南提供 `--revisions`。

~~~bash
python3 scripts/verify_summary.py "$WORK_DIR/result.json" "$WORK_DIR/summary.md"
~~~

修复不符的栏目、漏段或顺序问题后再交付。脚本检查文本覆盖与顺序，不判断翻译和事实是否准确；另外人工对照总结、关键数字、时间戳和主要结论。

普通视频总结交付到 `~/Desktop/Obsidian/Projects/视频总结/`，并在聊天中给文件链接。文件名为 `视频标题_YYYYMMDD.md`，去除路径字符；同名时添加序号，保留已有文件。先完成并校验临时稿，再以不覆盖方式保存，读回确认与临时稿一致。遇到写入限制时使用实际环境的权限流程；只有写入和读回成功才报告已保存。用户要求只在聊天交付，或任务属于用户的媒体创作且未明确要求保存时，按用户要求在聊天交付。

不要写入 `~/Desktop/知识库`、索引或日志。临时媒体和复核片段留在任务目录，交付后可清理本次产生的临时文件。
