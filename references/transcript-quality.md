# 逐字稿复核与校验

保留原始 `result.json`。先从 `transcript.segments` 读前后段与可疑时间点，再编辑最终稿。

1. 优先核对数字、单位、否定词、人物、产品名和英文字母缩写。先看原字幕、画面或重听音频；证据不足时不要把上下文推测当作准确还原。
2. 有本地媒体时，可把关键时间点前后约 15–40 秒切到任务临时目录，复用同一脚本，用已缓存的更大模型做第二遍。两个模型一致也可能误识别；以能核实的原片为准。

~~~bash
ffmpeg -hide_banner -loglevel error -ss 00:08:20 -i "<已有媒体>" -t 30 -vn "$WORK_DIR/clip.wav"
python3 scripts/video_processor.py --from-file "$WORK_DIR/clip.wav" \
  --model-size large-v3 --output-dir "$WORK_DIR/clip-result" > "$WORK_DIR/clip-result.json"
~~~

3. 把核实过的非标点修改单独记录到 `revisions.json`。`start` / `end` 是从 1 开始的源段编号，包含两端；`text` 是该范围完整的修订文字或译文，不是单个替换词。范围按顺序排列，互不重叠，每项最多 20 段。中文只登记实际改动范围；非中文译文按连续范围覆盖全部源段。不要拿已经生成的整篇稿倒推映射来消除校验报错。

~~~json
[
  {"start": 12, "end": 12, "text": "我们在金工车间做过这项实验。"},
  {"start": 24, "end": 25, "text": "完整保留第 24 至 25 段的内容。"}
]
~~~

~~~bash
python3 scripts/verify_summary.py "$WORK_DIR/result.json" "$WORK_DIR/summary.md" \
  --revisions "$WORK_DIR/revisions.json"
~~~

校验会忽略换行、普通标点和空格，比较登记后的文本顺序与覆盖，保留数字、百分号及小数点。中文数字改成阿拉伯数字也算有意修正。出现不符时从返回的首个源段核查；脚本通过只说明五栏目和已登记的逐字稿没有结构性遗漏，不代表术语或译文语义已核实。
