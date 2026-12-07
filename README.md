# Seedance Studio · 短剧生产流水线

本地 Web 系统：剧本/分镜提示词 → 调用 Seedance（火山引擎 Ark）生成视频片段 → **配音（Edge TTS）+ 自动字幕 + BGM 混音** → 合并成片。

> **Seedance 2.0 已适配**：`doubao-seedance-2-x` 系列模型自动使用显式参数协议（`ratio`/`duration`/`watermark`/`generate_audio`），支持模型生成音频；「保留原声」开启后，配音会与 AI 原声、BGM 三路混音。1.x 模型仍走 `--flags` 文本协议。

## 后期能力（借鉴 MoneyPrinterTurbo）

- **配音**：Edge TTS（微软免费，无需 API Key），8 种中/港/台音色，按片段独立选择
- **字幕**：TTS 时间戳自动对齐生成 SRT，ffmpeg 硬字幕烧录，字号可调
- **BGM**：项目级上传背景音乐，独立音量控制，与配音自动混音
- **合成**：`ffmpeg` 已随 `tools/` 目录自带（无需安装），片段合成后一键拼接成片

## 启动

```bash
cd seedance-studio
python -m pip install -r requirements.txt
copy .env.example .env     # 填写 ARK_API_KEY
python -m uvicorn server:app --host 127.0.0.1 --port 8000
```

或直接双击 `start.bat`（需先配置 .env）。

浏览器打开 **http://127.0.0.1:8000**

## 使用流程

1. **新建项目**（如「重生之都市巅峰」）
2. **添加片段**：把即梦段落式分镜提示词（每段 15 秒）粘贴进每个片段的文本框；片段可多段，按顺序排列
3. （可选）**首帧图**：上传角色资产图/场景图作为图生视频首帧，提升角色一致性
4. **渲染**：单段点「▶ 渲染」，或「▶ 全部渲染」；状态每 5 秒自动轮询
5. **配音**：每个片段填写旁白/台词文本、选音色，点「🎙 配音+字幕」——自动 TTS 配音 + 字幕烧录 + BGM 混音
6. **合并成片**：全部完成后点「🎞 合并成片」，输出 `data/<项目>/videos/final.mp4`

## 配置项（.env）

| 变量 | 说明 |
|------|------|
| `ARK_API_KEY` | 火山引擎 Ark 密钥（必填） |
| `SEEDANCE_MODEL` | 模型 ID：t2v 文生 / i2v 图生 / pro 高质量 |
| `DEFAULT_DURATION` | 默认 10 秒（可 5/10/12） |
| `DEFAULT_RESOLUTION` | 480p / 720p / 1080p |
| `DEFAULT_VOICE` | 默认配音音色（界面可按片段覆盖） |
| `FFMPEG_PATH` | 可选；默认优先使用 `tools/ffmpeg.exe`（已自带） |

提示词末尾自动追加 `--duration/--resolution/--ratio/--watermark false`；你手动写了的参数不会被覆盖。

## 目录结构

- `tools/ffmpeg.exe` — 自带 ffmpeg（gyan essentials 构建，含字幕烧录能力）
- `data/<项目id>/project.json` — 项目与片段数据
- `data/<项目id>/videos/<片段id>.mp4` — Seedance 原始片段
- `data/<项目id>/videos/<片段id>_final.mp4` — 配音+字幕+BGM 后的片段
- `data/<项目id>/videos/final.mp4` — 合并成片
- `data/<项目id>/tts/`、`srts/` — 配音音频与字幕文件

## 与剧本工作流衔接

`剧本/第01集.md` → 逐段转化为即梦段落式分镜提示词 → 粘贴进本系统 → 出片。
