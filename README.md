# voiceover-pause-cut · 口播停顿精剪

一个基于 **ffmpeg** 的口播停顿自动精剪技能（豆包 / 豆包办公 User Skill）。
自动检测并剪掉口播、配音、播客、讲课、访谈、短视频人声里的**长停顿、空白、沉默、卡顿留白**，音视频同步精剪，同时保留自然节奏，让成片连贯不生硬。

- 本地处理，不上传素材、不依赖云端
- 支持视频（mp4 / mov / mkv …）与纯音频（wav / m4a / mp3 …）
- 输出成片 + 剪辑报告（JSON / TXT）+ 剪辑点表（EDL JSON）
- 仅依赖系统 `ffmpeg` / `ffprobe` 与 Python 3 标准库

## 为什么剪完不生硬

简单的“一键去静音”容易切掉尾音、产生爆音、把节奏剪得像机关枪。本技能采用以下策略：

1. **只删长停顿，保留短停顿**：默认 0.6s 以下的句读、换气保留，维持自然节奏。
2. **两端留呼吸余量（pad）**：每个被删停顿头尾各保留约 0.1–0.15s，避免切掉辅音、尾音。
3. **切点微淡入淡出**：每个拼接点音频加 8ms 淡入淡出，消除硬切爆音。
4. **音视频同一组时间区间切割**：视频 `trim` 与音频 `atrim` 使用完全相同的起止时间，拼接后口型与声音同步。
5. **碎片合并**：两个长停顿之间只剩极短语音时一并清除，避免卡顿。

## 安装

### 作为豆包用户技能

把本仓库放到豆包工作区的用户技能目录：

```text
<workspace>/workspace/.user_skills/voiceover-pause-cut/
├── SKILL.md
├── agents/
├── scripts/
└── references/
```

重启 / 新开会话后，直接用自然语言触发，例如：

> “帮我把这段口播里的停顿剪掉，保持连贯。”

### 作为独立脚本使用

```bash
# 依赖
sudo apt install ffmpeg          # Debian/Ubuntu；macOS: brew install ffmpeg

# 先出剪辑方案（不渲染），确认删几段、成片多长
python3 scripts/cut_pauses.py 口播.mp4 --mode plan

# 确认后渲染成片（默认输出 口播_cut.mp4）
python3 scripts/cut_pauses.py 口播.mp4 --mode auto

# 只检测停顿分布
python3 scripts/detect_pauses.py 口播.mp4 --json-out detect.json
```

## 节奏档位

| 档位 | 适用内容 | min-cut / pad |
|---|---|---|
| `natural`（默认） | 播客、讲课、访谈、情感口播 | 0.60s / 0.15s |
| `tight` | 抖音 / 视频号口播、带货、快节奏解说 | 0.45s / 0.10s |
| `compact` | 高密度资讯、教程、极致紧凑精剪 | 0.35s / 0.08s |

```bash
python3 scripts/cut_pauses.py 口播.mp4 --mode auto --rhythm tight
```

## 常用参数

| 参数 | 默认 | 说明 |
|---|---|---|
| `--rhythm` | `natural` | 节奏档位：natural / tight / compact |
| `--noise-db` | `-35` | 静音判定阈值（dB）；底噪大调到 `-30`，录音干净调到 `-40` |
| `--min-cut` | 随档位 | 超过多少秒的停顿才删 |
| `--pad` | 随档位 | 每个删除段两端保留的呼吸余量（秒） |
| `--fade-ms` | `8` | 切点音频微淡入淡出（毫秒），防爆音 |
| `--merge-gap` | `0.06` | 短于该秒数的语音碎片并入删除 |
| `--keep-edge-silence` | 关 | 保留片头片尾静音（默认删除） |
| `--edl` | 无 | 额外导出剪辑点表（JSON） |
| `--plan-json` | 无 | 复用检测结果，跳过重复检测 |

更多调优与排障（爆音、切尾音、底噪误判、音画不同步等）见
[`references/tuning-guide.md`](references/tuning-guide.md)。

## 目录结构

```text
voiceover-pause-cut/
├── SKILL.md                        # 技能入口（供 AI Agent 读取）
├── README.md                       # 本文件（面向人类访客）
├── agents/
│   ├── doubao.yaml                 # 豆包技能面板元数据
│   └── openai.yaml
├── scripts/
│   ├── detect_pauses.py            # ffmpeg silencedetect 停顿检测
│   └── cut_pauses.py               # 区间决策 + 音视频同步精剪 + 报告/EDL
└── references/
    ├── tuning-guide.md             # 阈值调优与排障指南
    └── jianying-integration.md     # 剪映对接与口头禅删除扩展
```

## 边界与扩展

- 本技能删除的是**无声的停顿 / 空白**；“嗯、啊、呃、那个”等**有声口头禅**需要语音识别（ASR）时间戳，扩展方案见 [`references/jianying-integration.md`](references/jianying-integration.md)。
- 不负责加字幕、配乐、转场或画面精修；产出的成片可直接导入剪映继续包装。
- 本技能不改变语速，只删除空白区间。

## 许可

可自由使用与修改。建议在公开仓库中自行补充 LICENSE（如 MIT）。
