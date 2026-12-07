# Seedance Studio - short drama video production pipeline
# Backend: FastAPI, Model: doubao-seedance (Volcengine Ark)
# Post: Edge TTS narration + auto subtitles + BGM mixing + ffmpeg compose

import asyncio
import base64
import json
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import edge_tts
import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, UploadFile, File
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import os

BASE_DIR = Path(__file__).parent
DATA_DIR = BASE_DIR / "data"
VIDEOS_DIR_NAME = "videos"
load_dotenv(BASE_DIR / ".env")

ARK_API_KEY = os.getenv("ARK_API_KEY", "")
ARK_BASE = os.getenv("ARK_BASE", "https://ark.cn-beijing.volces.com/api/v3")
SEEDANCE_MODEL = os.getenv("SEEDANCE_MODEL", "doubao-seedance-1-0-lite-t2v-250428")
DEFAULT_DURATION = int(os.getenv("DEFAULT_DURATION", "10"))
DEFAULT_RESOLUTION = os.getenv("DEFAULT_RESOLUTION", "720p")
DEFAULT_RATIO = os.getenv("DEFAULT_RATIO", "16:9")
DEFAULT_VOICE = os.getenv("DEFAULT_VOICE", "zh-CN-YunxiNeural")


def _find_ffmpeg() -> str | None:
    p = os.getenv("FFMPEG_PATH", "") or shutil.which("ffmpeg")
    if p:
        return p
    bundled = BASE_DIR / "tools" / "ffmpeg.exe"
    return str(bundled) if bundled.exists() else None


FFMPEG_PATH = _find_ffmpeg()

DATA_DIR.mkdir(exist_ok=True)

app = FastAPI(title="Seedance Studio")

VOICES = {
    "zh-CN-XiaoxiaoNeural": "晓晓 · 女声",
    "zh-CN-YunxiNeural": "云希 · 男声",
    "zh-CN-YunyangNeural": "云扬 · 男声播音",
    "zh-CN-YunjianNeural": "云健 · 男声纪录片",
    "zh-CN-XiaoyiNeural": "晓伊 · 女声年轻",
    "zh-CN-YunxiaNeural": "云夏 · 男声少年",
    "zh-HK-HiuMaanNeural": "中国香港 · 晓曼",
    "zh-TW-HsiaoChenNeural": "中国台湾 · 晓臻",
}

SRT_MAX_CHARS = 14  # 每条字幕最多字符数
SUBTITLE_STYLE = ("FontName=Microsoft YaHei,PrimaryColour=&H00FFFFFF&,"
                  "OutlineColour=&H90000000&,Outline=1,Shadow=0,Bold=1,MarginV=30")


# ---------- storage ----------

def _proj_file(pid: str) -> Path:
    return DATA_DIR / pid / "project.json"


def load_project(pid: str) -> dict:
    f = _proj_file(pid)
    if not f.exists():
        raise HTTPException(404, "project not found")
    return json.loads(f.read_text(encoding="utf-8"))


def save_project(pid: str, data: dict) -> None:
    (DATA_DIR / pid).mkdir(exist_ok=True)
    _proj_file(pid).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def list_projects() -> list[dict]:
    out = []
    for d in sorted(DATA_DIR.iterdir(), reverse=True):
        f = d / "project.json"
        if f.exists():
            out.append(json.loads(f.read_text(encoding="utf-8")))
    return out


# ---------- models ----------

class ProjectIn(BaseModel):
    name: str


class SegmentIn(BaseModel):
    title: str = "新片段"
    prompt: str = ""
    narration: str = ""


class SegmentPatch(BaseModel):
    title: str | None = None
    prompt: str | None = None
    narration: str | None = None
    voice: str | None = None


class RefUrlIn(BaseModel):
    url: str


# 参考素材：首帧图/参考图/参考视频/参考音频
REF_MIME = {
    "image": {"jpg": "jpeg", "jpeg": "jpeg", "png": "png", "webp": "webp", "gif": "gif", "bmp": "bmp"},
    "audio": {"mp3": "mpeg", "wav": "wav", "m4a": "mp4", "aac": "aac", "ogg": "ogg", "flac": "flac"},
}
REF_ACCEPT_MEDIA = {"first_frame": "image", "images": "image", "audios": "audio"}


def _norm_refs(seg: dict) -> dict:
    refs = seg.setdefault("refs", {})
    refs.setdefault("first_frame", None)
    refs.setdefault("images", [])
    refs.setdefault("videos", [])
    refs.setdefault("audios", [])
    return refs


def _ref_data_uri(entry: dict, group: str) -> str:
    """参考素材 → Ark url 字段：本地文件转 Base64 data URI，URL 直接透传。"""
    if entry.get("url"):
        return entry["url"]
    f = DATA_DIR / entry["file"]
    if not f.is_file():
        raise HTTPException(400, f"参考素材文件缺失，请重新上传: {entry.get('name')}")
    suffix = f.suffix.lstrip(".").lower()
    mime = REF_MIME[group].get(suffix)
    if not mime:
        raise HTTPException(400, f"不支持的{group}格式: .{suffix}")
    return f"data:{group}/{mime};base64,{base64.b64encode(f.read_bytes()).decode()}"


# ---------- Ark client ----------

def _headers() -> dict:
    if not ARK_API_KEY:
        raise HTTPException(400, "ARK_API_KEY 未配置，请在 .env 中填写后重启服务")
    return {"Authorization": f"Bearer {ARK_API_KEY}", "Content-Type": "application/json"}


def build_prompt(prompt: str, settings: dict) -> str:
    text = prompt.strip()
    flags = []
    for flag, val in (("--duration", settings.get("duration")),
                      ("--resolution", settings.get("resolution")),
                      ("--ratio", settings.get("ratio"))):
        if val and f"{flag} " not in text:
            flags.append(f"{flag} {val}")
    if "--watermark" not in text:
        flags.append("--watermark false")
    return text + (" " + " ".join(flags) if flags else "")


async def ark_create_task(prompt: str, first_frame_b64: str | None, settings: dict,
                          refs: dict | None = None) -> str:
    """Create a generation task.

    Seedance 2.x: ratio/duration/watermark/generate_audio as explicit body params,
    plus reference_image / reference_video / reference_audio multimodal content.
    Seedance 1.x: --flags appended into the prompt text (legacy).
    """
    refs = refs or {}
    content: list[dict] = []
    if first_frame_b64:
        content.append({"type": "image_url", "role": "first_frame",
                        "image_url": {"url": f"data:image/jpeg;base64,{first_frame_b64}"}})
    if SEEDANCE_MODEL.startswith("doubao-seedance-2"):
        content.append({"type": "text", "text": prompt})
        for img in refs.get("images", []):
            content.append({"type": "image_url", "role": "reference_image",
                            "image_url": {"url": _ref_data_uri(img, "image")}})
        for vid in refs.get("videos", []):
            content.append({"type": "video_url", "role": "reference_video",
                            "video_url": {"url": vid["url"]}})
        for aud in refs.get("audios", []):
            content.append({"type": "audio_url", "role": "reference_audio",
                            "audio_url": {"url": _ref_data_uri(aud, "audio")}})
        if refs.get("audios") and not (first_frame_b64 or refs.get("images") or refs.get("videos")):
            raise HTTPException(400, "Seedance 2.0 不可单独输入参考音频，请至少添加 1 张首帧图/参考图或 1 个参考视频")
        body = {"model": SEEDANCE_MODEL, "content": content,
                "ratio": settings.get("ratio", DEFAULT_RATIO),
                "duration": int(settings.get("duration", DEFAULT_DURATION)),
                "watermark": False,
                "generate_audio": bool(settings.get("generate_audio", True))}
    else:
        content.append({"type": "text", "text": build_prompt(prompt, settings)})
        body = {"model": SEEDANCE_MODEL, "content": content}
    async with httpx.AsyncClient(timeout=120) as cli:
        r = await cli.post(f"{ARK_BASE}/contents/generations/tasks", headers=_headers(), json=body)
        if r.status_code != 200:
            raise HTTPException(r.status_code, f"Ark 创建任务失败: {r.text}")
        return r.json()["id"]


async def ark_query_task(task_id: str) -> dict:
    async with httpx.AsyncClient(timeout=60) as cli:
        r = await cli.get(f"{ARK_BASE}/contents/generations/tasks/{task_id}", headers=_headers())
        if r.status_code != 200:
            raise HTTPException(r.status_code, f"Ark 查询失败: {r.text}")
        return r.json()


# ---------- TTS + subtitles ----------

async def synth_tts(text: str, voice: str, out_mp3: Path) -> list[dict]:
    """Edge TTS synth, returns boundary marks (offset/dur in 100ns ticks).

    edge-tts 7.x emits SentenceBoundary; older versions emit WordBoundary.
    """
    buf, marks = bytearray(), []
    com = edge_tts.Communicate(text, voice)
    async for chunk in com.stream():
        if chunk["type"] == "audio":
            buf.extend(chunk["data"])
        elif chunk["type"] in ("WordBoundary", "SentenceBoundary"):
            marks.append({"off": chunk["offset"], "dur": chunk["duration"], "text": chunk["text"]})
    if not buf:
        raise HTTPException(500, "TTS 合成失败（无音频返回），请检查网络")
    if not marks:
        raise HTTPException(500, "TTS 未返回时间戳标记，无法生成字幕")
    out_mp3.parent.mkdir(exist_ok=True)
    out_mp3.write_bytes(bytes(buf))
    return marks


def _ts(sec: float) -> str:
    ms = int(round(sec * 1000))
    h, r = divmod(ms, 3600000)
    m, r = divmod(r, 60000)
    s, ms = divmod(r, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def build_srt(marks: list[dict], max_chars: int = SRT_MAX_CHARS) -> str:
    lines, cur, chars = [], [], 0
    breaks = ("。", "，", "！", "？", "…", ".", ",", "!", "?", ";", "；", ":")
    for mk in marks:
        cur.append(mk)
        chars += len(mk["text"])
        if chars >= max_chars or mk["text"].endswith(breaks):
            lines.append(cur)
            cur, chars = [], 0
    if cur:
        lines.append(cur)
    out = []
    for i, ln in enumerate(lines, 1):
        t0 = ln[0]["off"] / 1e7
        t1 = (ln[-1]["off"] + ln[-1]["dur"]) / 1e7
        out.append(f"{i}\n{_ts(t0)} --> {_ts(t1)}\n{''.join(m['text'] for m in ln)}\n")
    return "\n".join(out)


def _run_ffmpeg(cmd: list[str], cwd: Path) -> None:
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if p.returncode != 0:
        raise HTTPException(500, f"ffmpeg 处理失败: {p.stderr[-1200:]}\nCMD: {cmd}\nFFMPEG_PATH={FFMPEG_PATH}")


# ---------- API: projects ----------

@app.post("/api/projects")
async def create_project(inp: ProjectIn):
    pid = uuid.uuid4().hex[:8]
    data = {"id": pid, "name": inp.name, "settings": {
        "duration": DEFAULT_DURATION, "resolution": DEFAULT_RESOLUTION,
        "ratio": DEFAULT_RATIO, "fontsize": 14, "bgm_volume": 0.3,
        "generate_audio": True, "keep_video_audio": False},
        "segments": []}
    save_project(pid, data)
    return data


@app.get("/api/projects")
async def get_projects():
    return list_projects()


@app.get("/api/projects/{pid}")
async def get_project(pid: str):
    return load_project(pid)


@app.delete("/api/projects/{pid}")
async def delete_project(pid: str):
    load_project(pid)
    shutil.rmtree(DATA_DIR / pid, ignore_errors=True)
    return {"ok": True}


@app.put("/api/projects/{pid}/settings")
async def update_settings(pid: str, duration: int | None = None, resolution: str | None = None,
                          ratio: str | None = None, fontsize: int | None = None,
                          bgm_volume: float | None = None, generate_audio: bool | None = None,
                          keep_video_audio: bool | None = None):
    data = load_project(pid)
    s = data["settings"]
    for k, v in (("duration", duration), ("resolution", resolution), ("ratio", ratio),
                 ("fontsize", fontsize), ("bgm_volume", bgm_volume),
                 ("generate_audio", generate_audio), ("keep_video_audio", keep_video_audio)):
        if v is not None:
            s[k] = v
    save_project(pid, data)
    return data


@app.post("/api/projects/{pid}/bgm")
async def upload_bgm(pid: str, file: UploadFile = File(...)):
    load_project(pid)
    ext = Path(file.filename or "bgm.mp3").suffix or ".mp3"
    dest = DATA_DIR / pid / f"bgm{ext}"
    dest.write_bytes(await file.read())
    data = load_project(pid)
    data["settings"]["bgm"] = f"bgm{ext}"
    save_project(pid, data)
    return data["settings"]


@app.delete("/api/projects/{pid}/bgm")
async def delete_bgm(pid: str):
    data = load_project(pid)
    data["settings"].pop("bgm", None)
    save_project(pid, data)
    for f in (DATA_DIR / pid).glob("bgm.*"):
        f.unlink(missing_ok=True)
    return {"ok": True}


# ---------- API: segments ----------

@app.post("/api/projects/{pid}/segments")
async def add_segment(pid: str, inp: SegmentIn):
    data = load_project(pid)
    seg = {"id": uuid.uuid4().hex[:8], "title": inp.title, "prompt": inp.prompt,
           "narration": inp.narration, "voice": DEFAULT_VOICE,
           "refs": {"first_frame": None, "images": [], "videos": [], "audios": []},
           "task_id": None, "status": "draft", "video_url": None,
           "post": "none", "post_error": None, "error": None}
    data["segments"].append(seg)
    save_project(pid, data)
    return seg


@app.patch("/api/segments/{seg_id}")
async def patch_segment(seg_id: str, inp: SegmentPatch):
    for data in list_projects():
        for seg in data["segments"]:
            if seg["id"] == seg_id:
                for k in ("title", "prompt", "narration", "voice"):
                    v = getattr(inp, k)
                    if v is not None:
                        seg[k] = v
                        if k in ("narration", "voice") and seg.get("post") == "done":
                            seg["post"] = "stale"
                save_project(data["id"], data)
                return seg
    raise HTTPException(404, "segment not found")


@app.delete("/api/segments/{seg_id}")
async def delete_segment(seg_id: str):
    for data in list_projects():
        if any(s["id"] == seg_id for s in data["segments"]):
            data["segments"] = [s for s in data["segments"] if s["id"] != seg_id]
            save_project(data["id"], data)
            for name in (f"{seg_id}.mp4", f"{seg_id}_final.mp4"):
                (DATA_DIR / data["id"] / VIDEOS_DIR_NAME / name).unlink(missing_ok=True)
            for f in (DATA_DIR / data["id"] / "refs").glob(f"{seg_id}_*"):
                f.unlink(missing_ok=True)
            return {"ok": True}
    raise HTTPException(404, "segment not found")


# ---------- API: segment references (首帧图 / 参考图 / 参考视频 / 参考音频) ----------

async def _find_segment(seg_id: str):
    for data in list_projects():
        for seg in data["segments"]:
            if seg["id"] == seg_id:
                return data, seg
    raise HTTPException(404, "segment not found")


async def _add_ref_file(seg_id: str, kind: str, file: UploadFile):
    data, seg = await _find_segment(seg_id)
    group = REF_ACCEPT_MEDIA.get(kind)
    if not group:
        raise HTTPException(400, f"不支持上传的素材类型: {kind}")
    suffix = (Path(file.filename or "").suffix or ("." + ("jpg" if group == "image" else "mp3"))).lower()
    if group == "image" and suffix.lstrip(".") not in REF_MIME["image"]:
        raise HTTPException(400, f"不支持的图片格式: {suffix}，仅支持 jpg/png/webp/gif/bmp")
    if group == "audio" and suffix.lstrip(".") not in REF_MIME["audio"]:
        raise HTTPException(400, f"不支持的音频格式: {suffix}，仅支持 mp3/wav/m4a/aac/ogg/flac")
    refs = _norm_refs(seg)
    idx = len(refs[kind])
    fname = f"{seg_id}_{kind}_{idx}{suffix}"
    dest = DATA_DIR / data["id"] / "refs"
    dest.mkdir(exist_ok=True)
    (dest / fname).write_bytes(await file.read())
    entry = {"name": file.filename or fname, "file": f"{data['id']}/refs/{fname}"}
    if kind == "first_frame":
        old = refs["first_frame"]
        if old and old.get("file"):
            (DATA_DIR / old["file"]).unlink(missing_ok=True)
        refs["first_frame"] = entry
    else:
        refs[kind].append(entry)
    save_project(data["id"], data)
    return seg


@app.post("/api/segments/{seg_id}/refs/first_frame")
async def add_ref_first_frame(seg_id: str, file: UploadFile = File(...)):
    return await _add_ref_file(seg_id, "first_frame", file)


@app.post("/api/segments/{seg_id}/refs/images")
async def add_ref_image(seg_id: str, file: UploadFile = File(...)):
    return await _add_ref_file(seg_id, "images", file)


@app.post("/api/segments/{seg_id}/refs/audios")
async def add_ref_audio(seg_id: str, file: UploadFile = File(...)):
    return await _add_ref_file(seg_id, "audios", file)


@app.post("/api/segments/{seg_id}/refs/videos")
async def add_ref_video(seg_id: str, inp: RefUrlIn):
    data, seg = await _find_segment(seg_id)
    url = inp.url.strip()
    if not url.lower().startswith(("http://", "https://", "asset://")):
        raise HTTPException(400, "参考视频仅支持公网 URL（Ark video_url 不接受 Base64），请填写 http(s):// 地址")
    refs = _norm_refs(seg)
    refs["videos"].append({"name": url, "url": url})
    save_project(data["id"], data)
    return seg


@app.delete("/api/segments/{seg_id}/refs/{kind}/{idx}")
async def del_ref(seg_id: str, kind: str, idx: int):
    data, seg = await _find_segment(seg_id)
    refs = _norm_refs(seg)
    if kind not in refs:
        raise HTTPException(400, f"未知素材类型: {kind}")
    if kind == "first_frame":
        entry = refs["first_frame"]
        refs["first_frame"] = None
    else:
        if not (0 <= idx < len(refs[kind])):
            raise HTTPException(404, "素材索引不存在")
        entry = refs[kind].pop(idx)
    if entry and entry.get("file"):
        (DATA_DIR / entry["file"]).unlink(missing_ok=True)
    save_project(data["id"], data)
    return seg


@app.get("/api/segments/{seg_id}/refs/{kind}/{idx}")
async def get_ref(seg_id: str, kind: str, idx: int):
    _, seg = await _find_segment(seg_id)
    refs = _norm_refs(seg)
    if kind not in refs:
        raise HTTPException(400, f"未知素材类型: {kind}")
    entry = refs["first_frame"] if kind == "first_frame" else (
        refs[kind][idx] if 0 <= idx < len(refs[kind]) else None)
    if not entry or not entry.get("file"):
        raise HTTPException(404, "素材不存在")
    f = DATA_DIR / entry["file"]
    if not f.is_file():
        raise HTTPException(404, "素材文件缺失")
    group = REF_ACCEPT_MEDIA.get(kind, "image")
    mime = REF_MIME[group].get(f.suffix.lstrip(".").lower(), "application/octet-stream")
    return FileResponse(f, media_type=f"{group}/{mime}")


@app.post("/api/segments/{seg_id}/render")
async def render_segment(seg_id: str, file: UploadFile | None = None):
    for data in list_projects():
        for seg in data["segments"]:
            if seg["id"] == seg_id:
                if not seg["prompt"].strip():
                    raise HTTPException(400, "分镜提示词为空")
                b64 = None
                if file is not None:
                    raw = await file.read()
                    if raw:
                        b64 = base64.b64encode(raw).decode()
                refs = _norm_refs(seg)
                if not b64 and refs.get("first_frame"):
                    b64 = base64.b64encode((DATA_DIR / refs["first_frame"]["file"]).read_bytes()).decode() \
                        if (DATA_DIR / refs["first_frame"]["file"]).is_file() else None
                task_refs = {k: refs.get(k, []) for k in ("images", "videos", "audios")}
                prompt = seg["prompt"]
                seg["task_id"] = await ark_create_task(prompt, b64, data["settings"], task_refs)
                seg["status"] = "submitted"
                seg["submitted_at"] = int(time.time())
                seg["error"] = None
                save_project(data["id"], data)
                return seg
    raise HTTPException(404, "segment not found")


@app.get("/api/segments/{seg_id}/status")
async def segment_status(seg_id: str, download: bool = True):
    for data in list_projects():
        for seg in data["segments"]:
            if seg["id"] == seg_id:
                if not seg.get("task_id"):
                    return seg
                if seg["status"] in ("done", "failed"):
                    return seg
                res = await ark_query_task(seg["task_id"])
                status = res.get("status")
                if status == "succeeded":
                    seg["status"] = "done"
                    seg["video_url"] = res["content"]["video_url"]
                    if download:
                        vid_dir = DATA_DIR / data["id"] / VIDEOS_DIR_NAME
                        vid_dir.mkdir(exist_ok=True)
                        dest = vid_dir / f"{seg_id}.mp4"
                        tmp = vid_dir / f"{seg_id}_dl.mp4"
                        async with httpx.AsyncClient(timeout=600) as cli:
                            r = await cli.get(seg["video_url"])
                            r.raise_for_status()
                            tmp.write_bytes(r.content)
                        # faststart 重封装：moov 移到文件头，保证浏览器/内嵌面板可流式播放
                        if FFMPEG_PATH:
                            try:
                                _run_ffmpeg([FFMPEG_PATH, "-y", "-i", str(tmp),
                                             "-c", "copy", "-movflags", "+faststart", str(dest)], vid_dir)
                                tmp.unlink(missing_ok=True)
                            except HTTPException:
                                tmp.replace(dest)
                        else:
                            tmp.replace(dest)
                        seg["local_file"] = str(dest.relative_to(DATA_DIR))
                elif status == "failed":
                    seg["status"] = "failed"
                    seg["error"] = json.dumps(res, ensure_ascii=False)[:500]
                else:
                    seg["status"] = "running"
                save_project(data["id"], data)
                return seg
    raise HTTPException(404, "segment not found")


@app.get("/api/segments/{seg_id}/video")
async def segment_video(seg_id: str, final: bool = False):
    for data in list_projects():
        for seg in data["segments"]:
            if seg["id"] == seg_id:
                name = f"{seg_id}_final.mp4" if final else f"{seg_id}.mp4"
                local = DATA_DIR / data["id"] / VIDEOS_DIR_NAME / name
                if local.exists():
                    return FileResponse(local, media_type="video/mp4")
                raise HTTPException(404, "视频不存在或尚未下载")
    raise HTTPException(404, "segment not found")


# ---------- API: postprocess (TTS + subtitles + BGM) ----------

@app.post("/api/segments/{seg_id}/postprocess")
async def postprocess_segment(seg_id: str):
    if not FFMPEG_PATH:
        raise HTTPException(400, "未检测到 ffmpeg，无法合成")
    for data in list_projects():
        for seg in data["segments"]:
            if seg["id"] == seg_id:
                if seg["status"] != "done":
                    raise HTTPException(400, "请先完成 Seedance 渲染")
                narration = (seg.get("narration") or "").strip()
                if not narration:
                    raise HTTPException(400, "旁白/台词文本为空，请先填写")
                pid = data["id"]
                proj = DATA_DIR / pid
                video = proj / VIDEOS_DIR_NAME / f"{seg_id}.mp4"
                if not video.exists():
                    raise HTTPException(404, "原视频文件缺失")
                seg["post"] = "processing"
                seg["post_error"] = None
                save_project(pid, data)
                try:
                    voice = seg.get("voice") or DEFAULT_VOICE
                    marks = await synth_tts(narration, voice, proj / "tts" / f"{seg_id}.mp3")
                    srt_path = proj / "srts" / f"{seg_id}.srt"
                    srt_path.parent.mkdir(exist_ok=True)
                    srt_path.write_text(build_srt(marks), encoding="utf-8")

                    s = data["settings"]
                    fontsize = s.get("fontsize", 14)
                    out = proj / VIDEOS_DIR_NAME / f"{seg_id}_final.mp4"
                    bgm_name = s.get("bgm")
                    bgm = proj / bgm_name if bgm_name else None
                    keep_va = bool(s.get("keep_video_audio")) and bool(s.get("generate_audio", True))
                    # 统一使用 posix 风格相对路径（配合 cwd），避免 ffmpeg 在
                    # Windows 下解析含反斜杠/盘符的路径参数时出错
                    args = [FFMPEG_PATH, "-y", "-i", video.relative_to(proj).as_posix()]
                    if bgm and bgm.is_file():
                        if keep_va:
                            # Seedance 2.0 generate_audio 产出的原声也参与混音
                            args += ["-i", f"tts/{seg_id}.mp3", "-i", bgm_name,
                                     "-filter_complex",
                                     f"[0:a]volume=0.6[va];[1:a]volume=1[v];[2:a]volume={s.get('bgm_volume', 0.3)}[b];"
                                     f"[v][va][b]amix=inputs=3:duration=first[aout]"]
                        else:
                            args += ["-i", f"tts/{seg_id}.mp3", "-i", bgm_name,
                                     "-filter_complex",
                                     f"[1:a]volume=1[v];[2:a]volume={s.get('bgm_volume', 0.3)}[b];"
                                     f"[v][b]amix=inputs=2:duration=first[aout]"]
                        amap = ["-map", "0:v", "-map", "[aout]"]
                    elif keep_va:
                        args += ["-i", f"tts/{seg_id}.mp3",
                                 "-filter_complex",
                                 f"[0:a]volume=0.6[va];[1:a]volume=1[v];"
                                 f"[v][va]amix=inputs=2:duration=first[aout]"]
                        amap = ["-map", "0:v", "-map", "[aout]"]
                    else:
                        args += ["-i", f"tts/{seg_id}.mp3"]
                        amap = ["-map", "0:v", "-map", "1:a"]
                    args += amap + [
                        "-vf", f"subtitles=srts/{seg_id}.srt:force_style='{SUBTITLE_STYLE},FontSize={fontsize}'",
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                        "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
                        out.relative_to(proj).as_posix()]
                    await asyncio.to_thread(_run_ffmpeg, args, proj)
                    seg["post"] = "done"
                except HTTPException as e:
                    seg["post"] = "failed"
                    seg["post_error"] = str(e.detail)
                except Exception as e:  # noqa: BLE001
                    seg["post"] = "failed"
                    seg["post_error"] = str(e)[:300]
                save_project(pid, data)
                return seg
    raise HTTPException(404, "segment not found")


# ---------- API: merge ----------

@app.post("/api/projects/{pid}/merge")
async def merge_project(pid: str):
    if not FFMPEG_PATH:
        raise HTTPException(400, "未检测到 ffmpeg。请安装 ffmpeg 或在 .env 配置 FFMPEG_PATH 后重启")
    data = load_project(pid)
    vids = []
    for s in data["segments"]:
        if s["status"] != "done":
            continue
        final = DATA_DIR / pid / VIDEOS_DIR_NAME / f"{s['id']}_final.mp4"
        raw = DATA_DIR / pid / VIDEOS_DIR_NAME / f"{s['id']}.mp4"
        vids.append(final if final.exists() else raw)
    missing = [s["title"] for s in data["segments"] if s["status"] != "done"]
    if not vids:
        raise HTTPException(400, "没有已完成渲染的片段")
    lst = DATA_DIR / pid / "concat.txt"
    lst.write_text("\n".join(f"file '{v.resolve()}'" for v in vids), encoding="utf-8")
    out = DATA_DIR / pid / VIDEOS_DIR_NAME / "final.mp4"
    cmd = [FFMPEG_PATH, "-y", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(out)]
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise HTTPException(500, f"ffmpeg 合并失败: {p.stderr[-500:]}")
    return {"file": str(out), "skipped": missing}


@app.get("/api/projects/{pid}/final")
async def final_video(pid: str):
    out = DATA_DIR / pid / VIDEOS_DIR_NAME / "final.mp4"
    if not out.exists():
        raise HTTPException(404, "请先执行合并")
    return FileResponse(out, media_type="video/mp4")


@app.get("/api/voices")
async def voices():
    return VOICES


@app.get("/api/config")
async def config():
    return {"key_set": bool(ARK_API_KEY), "model": SEEDANCE_MODEL,
            "ffmpeg": bool(FFMPEG_PATH), "base": ARK_BASE}


app.mount("/", StaticFiles(directory=BASE_DIR / "static", html=True), name="static")
