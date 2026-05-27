# 安装指南

首次使用前需要安装以下工具。只需要安装一次。

## 1. 安装 Homebrew（如果还没有）

```bash
/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
```

## 2. 安装 ffmpeg

```bash
brew install ffmpeg
```

验证：`ffmpeg -version`

## 3. 安装 yt-dlp

```bash
brew install yt-dlp
```

验证：`yt-dlp --version`

## 4. 安装 Python 依赖

```bash
pip3 install faster-whisper
```

首次运行时会自动下载 Whisper large-v3 模型（约 3GB），需要几分钟时间。

验证：`python3 -c "from faster_whisper import WhisperModel; print('OK')"`

## 一键安装

如果以上都没装，可以一次性运行：

```bash
# 安装 ffmpeg + yt-dlp
brew install ffmpeg yt-dlp

# 安装 Python 依赖
pip3 install faster-whisper
```

完成！之后直接说「总结这个视频」+ 链接即可使用。
