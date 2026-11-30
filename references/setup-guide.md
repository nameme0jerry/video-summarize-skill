# 依赖与故障排查

从技能目录运行脚本。按实际路径检查依赖；安装命令供用户选择执行。

| 处理路径 | 依赖 |
| --- | --- |
| YouTube 字幕 | yt-dlp |
| B站字幕（快车道） | yt-dlp（公开字幕）；可选 `bili` CLI（已登录时可读取需登录的 CC/AI 字幕） |
| YouTube / B站音频 | yt-dlp、`mlx-whisper`（Apple Silicon 可选 GPU 加速）或 `faster-whisper` |
| 抖音 | yt-dlp（首次尝试）、Playwright 和 Chromium（播放器回退）、`mlx-whisper` 或 `faster-whisper` |
| 本地音视频 | `mlx-whisper`（可选）或 `faster-whisper`；不需要 yt-dlp |

~~~bash
command -v yt-dlp && yt-dlp --version
python3 -c "import sys; print(sys.executable); from faster_whisper import WhisperModel"
command -v mlx_whisper || python3 -c "import mlx_whisper"
python3 -c "from playwright.sync_api import sync_playwright"
command -v ffprobe
~~~

如有多个 Python，使用能导入所需依赖的解释器。安装时用相同解释器执行 `-m pip`；不要假定 `pip3` 和 `python3` 指向同一环境。已有 Homebrew / `uv` 时可按需安装：

~~~bash
brew install yt-dlp
brew install ffmpeg
python3 -m pip install faster-whisper
python3 -m pip install playwright
python3 -m playwright install chromium
# macOS Apple Silicon 可选安装 MLX GPU 加速（Python >= 3.10，可用 uv 独立安装且不影响现有 Python 3.9）：
uv tool install --python 3.12 mlx-whisper
~~~

- `ffprobe` 用来检查音频流和时长；本地和抖音路径缺少它时可用 faster-whisper 的 PyAV。局部复核切片需要 `ffmpeg`。
- 转写默认 `--backend auto`（默认模型 `medium`）：在 macOS `arm64` 上若检测到 `mlx-whisper`（当前 Python 或 `uv tool` 独立环境）会自动启用 Apple Silicon GPU 加速；未安装时保持 `faster-whisper` CPU/int8，首次使用未缓存模型会下载。长片可能比原片时长跑得更久，根据实时进度汇报，不给固定倍速或完成时间。可手动用 `--model-size small` 换取速度，或 `--model-size large-v3` 配合 MLX 提速复核，涉及数字和专名时需复核。
- `yt-dlp` 调用会自动探测当前版本是否支持 `--no-plugin-dirs`、`--no-js-runtimes`、`--no-remote-components` 并按支持项注入隔离参数，兼容旧版 `yt-dlp`。
- Chromium 必须能以有界面模式启动；无桌面、被沙箱限制或独立浏览器出现验证页时，优先用已有音视频文件接续。不会接管个人浏览器或读取其 Cookies。
- 若 `strategy_log` 显示提取器 403，而正常浏览器可播放，先检查播放器阶段是否获得完整音轨。不要把升级 yt-dlp、复制 Cookies 或反复运行当作 403 的默认解法。分享页没有 SSR 媒体字段也不代表视频被删。
