#!/usr/bin/env python3
"""
Loosely-coupled Video-as-Code Explainer microservice for Phone Whisper Server.
Runs on 127.0.0.1:8095 and communicates with gateway.py strictly via HTTP APIs:
  - TTS:    POST http://127.0.0.1:8080/v1/audio/speech
  - Upload: POST http://127.0.0.1:8080/v1/media/upload
"""

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional

import numpy as np
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel

PORT = int(os.environ.get("NTA_VIDEO_SERVICE_PORT", "8095"))
GATEWAY_BASE = os.environ.get("NTA_GATEWAY_BASE", "http://127.0.0.1:8080")
FFMPEG_BIN = os.environ.get("FFMPEG_PATH", "ffmpeg")
FFPROBE_BIN = os.environ.get("FFPROBE_PATH", "ffprobe")
GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODEL = os.environ.get("NTA_VIDEO_PLANNER_MODEL", "openai/gpt-oss-120b")
TTS_CACHE_DIR = os.path.join(tempfile.gettempdir(), "nta_phone_tts_cache")
OUT_DIR = os.path.join(tempfile.gettempdir(), "nta_phone_vid_outputs")

os.makedirs(TTS_CACHE_DIR, exist_ok=True)
os.makedirs(OUT_DIR, exist_ok=True)

app = FastAPI(title="NeTuArk Sovereign Video Explainer Service", version="1.0.0")
_EXECUTOR = ThreadPoolExecutor(max_workers=1)
_JOBS_LOCK = threading.Lock()
_JOBS: Dict[str, Dict[str, Any]] = {}


class ExplainerRequest(BaseModel):
    prompt: str
    contextMessages: Optional[List[Dict[str, Any]]] = None
    groqApiKey: Optional[str] = ""
    aspectRatio: Optional[str] = "16:9"
    fps: Optional[int] = 24
    burnCaptions: Optional[bool] = True
    voice: Optional[str] = "amy"


def _update_job(job_id: str, **patch: Any) -> None:
    with _JOBS_LOCK:
        if job_id in _JOBS:
            _JOBS[job_id].update(patch)
            _JOBS[job_id]["updatedAt"] = int(time.time() * 1000)


def _normalize_narration(raw: str) -> str:
    s = str(raw or "")
    s = re.sub(r"```[\s\S]*?```", " ", s)
    s = re.sub(r"`([^`]+)`", r"\1", s)
    s = re.sub(r"https?://\S+", "", s, flags=re.IGNORECASE)
    s = re.sub(r"[*_~#>|]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _probe_media(file_path: str) -> Dict[str, Any]:
    res = subprocess.run(
        [FFPROBE_BIN, "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", file_path],
        capture_output=True,
        text=True,
        check=True,
    )
    info = json.loads(res.stdout or "{}")
    dur_s = float((info.get("format") or {}).get("duration") or 0.0)
    streams = info.get("streams") or []
    return {
        "durationMs": round(dur_s * 1000),
        "videoStream": next((s for s in streams if s.get("codec_type") == "video"), None),
        "audioStream": next((s for s in streams if s.get("codec_type") == "audio"), None),
    }


def _build_word_timings(text: str, duration_ms: int) -> List[Dict[str, Any]]:
    words = [w for w in text.split() if w]
    if not words or duration_ms <= 0:
        return []
    weights = [max(1, len(w)) for w in words]
    total_w = sum(weights)
    cursor = 0.0
    out = []
    for w, wt in zip(words, weights):
        span = (wt / total_w) * duration_ms
        out.append({"word": w, "startMs": round(cursor), "endMs": round(cursor + span)})
        cursor += span
    return out


def _synthesize_scene_audio(text: str, voice: str, work_dir: str, scene_id: str) -> Dict[str, Any]:
    norm = _normalize_narration(text) or "Explainer scene."
    key = hashlib.sha256(f"piper|{voice}|{norm}".encode("utf-8")).hexdigest()
    cached_wav = os.path.join(TTS_CACHE_DIR, f"{key}.wav")
    scene_wav = os.path.join(work_dir, f"{scene_id}.wav")

    if not os.path.exists(cached_wav) or os.path.getsize(cached_wav) < 256:
        raw_tts = os.path.join(work_dir, f"{scene_id}_raw_tts")
        synthesized = False
        try:
            req = urllib.request.Request(
                f"{GATEWAY_BASE}/v1/audio/speech",
                data=json.dumps({"input": norm, "voice": voice or "amy", "speed": 1.0}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=25) as resp:
                audio_bytes = resp.read()
                if len(audio_bytes) > 256:
                    with open(raw_tts, "wb") as f:
                        f.write(audio_bytes)
                    subprocess.run(
                        [
                            FFMPEG_BIN, "-y", "-i", raw_tts,
                            "-ar", "48000", "-ac", "2",
                            "-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
                            cached_wav,
                        ],
                        capture_output=True,
                        check=True,
                    )
                    synthesized = True
        except Exception as e:
            print(f"[VideoExplainer] Local Piper TTS fallback for {scene_id}: {e}")

        if not synthesized:
            est_sec = max(2.2, min(10.0, len(norm.split()) * 0.42))
            subprocess.run(
                [
                    FFMPEG_BIN, "-y", "-f", "lavfi",
                    "-i", f"anullsrc=r=48000:cl=stereo:d={est_sec:.2f}",
                    cached_wav,
                ],
                capture_output=True,
                check=True,
            )

    shutil.copy2(cached_wav, scene_wav)
    probe = _probe_media(scene_wav)
    audio_dur_ms = max(1200, probe["durationMs"])
    return {
        "wavPath": scene_wav,
        "audioDurationMs": audio_dur_ms,
        "wordTimings": _build_word_timings(norm, audio_dur_ms),
    }


def _fallback_storyboard(prompt: str, aspect_ratio: str, fps: int) -> Dict[str, Any]:
    topic = re.sub(r"@?netuark\s*ai|/video", "", prompt, flags=re.IGNORECASE).strip()
    topic = re.sub(
        r"\b(?:make|create|generate|build|render|produce)\s+(?:a\s+|an\s+)?(?:short\s+)?(?:video\s+explainer|explainer\s+video|animated\s+video|video)\s*(?:on|about|for|of)?",
        "",
        topic,
        flags=re.IGNORECASE,
    ).strip()[:80] or "Key Concept Explainer"
    return {
        "title": topic,
        "aspect_ratio": "9:16" if aspect_ratio == "9:16" else "16:9",
        "fps": fps,
        "scenes": [
            {
                "id": "scene_01",
                "title": topic,
                "bullets": ["Core Overview", "Why It Matters", "Step-by-Step Breakdown"],
                "narration": f"Let us break down {topic} in clear and simple steps.",
                "min_duration_sec": 3.0,
                "tail_padding_sec": 0.45,
            },
            {
                "id": "scene_02",
                "title": "How It Works",
                "bullets": ["Structured Inputs", "Deterministic Processing", "Reliable Output"],
                "narration": f"At its core, {topic} connects structured inputs through a clear pipeline to deliver reliable results.",
                "min_duration_sec": 3.5,
                "tail_padding_sec": 0.45,
            },
            {
                "id": "scene_03",
                "title": "Key Takeaway",
                "bullets": ["Fast Execution", "Scalable Design", "Ready for Production"],
                "narration": f"Understanding this foundation makes it straightforward to apply {topic} in real systems.",
                "min_duration_sec": 3.0,
                "tail_padding_sec": 0.5,
            },
        ],
    }


def _plan_storyboard(prompt: str, context_messages: List[Dict[str, Any]], groq_api_key: str, aspect_ratio: str, fps: int) -> Dict[str, Any]:
    key = (groq_api_key or os.environ.get("GROQ_API_KEY") or "").strip()
    if not key:
        return _fallback_storyboard(prompt, aspect_ratio, fps)

    ctx_lines = "\n".join(
        f"- {m.get('sender', 'user')}: {str(m.get('text', ''))[:160]}"
        for m in (context_messages or [])[-5:]
    )
    sys_prompt = (
        "You are an expert educational video director. Return ONLY valid JSON.\n"
        'Schema: {"title":"concise topic title (3-7 words)","scenes":[{"id":"scene_01","title":"specific concept title","diagram_type":"flow|comparison|formula|timeline","nodes":["Step/Node 1","Step/Node 2","Step/Node 3"],"bullets":["concrete insight 1","concrete insight 2","concrete insight 3"],"formula":"optional key equation or rule","narration":"15 to 30 clear spoken words explaining the actual concept with real technical details, no markdown or emojis"}]}\n'
        "Create 3 to 4 deeply informative, specific scenes teaching the exact topic. Never use generic filler like 'Core Overview' or 'Why It Matters'."
    )
    user_prompt = f"Topic: {prompt}\n{('Context:\n' + ctx_lines) if ctx_lines else ''}"
    for model_name in (GROQ_MODEL, "qwen/qwen3.8-27b", "openai/gpt-oss-20b"):
        try:
            req = urllib.request.Request(
                GROQ_CHAT_URL,
                data=json.dumps({
                    "model": model_name,
                    "messages": [
                        {"role": "system", "content": sys_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    "temperature": 0.35,
                    "max_tokens": 1800,
                }).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {key}",
                    "Content-Type": "application/json",
                    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
                    "Accept": "application/json",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=25) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
            content = (raw.get("choices") or [{}])[0].get("message", {}).get("content", "").strip()
            content = re.sub(r"<think>[\s\S]*?</think>", "", content, flags=re.IGNORECASE).strip()
            content = re.sub(r"^```json\s*|```$", "", content, flags=re.IGNORECASE).strip()
            m_json = re.search(r"\{[\s\S]*\}", content)
            if m_json:
                content = m_json.group(0)
            parsed = json.loads(content)
            scenes = []
            for idx, sc in enumerate((parsed.get("scenes") or [])[:5]):
                scenes.append({
                    "id": f"scene_{idx + 1:02d}",
                    "title": str(sc.get("title") or f"Scene {idx + 1}")[:70],
                    "diagram_type": str(sc.get("diagram_type") or ("flow" if idx % 2 == 0 else "timeline")).lower(),
                    "nodes": [str(n)[:32] for n in (sc.get("nodes") or sc.get("bullets") or [])[:4]],
                    "bullets": [str(b)[:68] for b in (sc.get("bullets") or [])[:4]] or ["Key Insight"],
                    "formula": str(sc.get("formula") or "")[:90],
                    "narration": str(sc.get("narration") or sc.get("title") or "Let us look at this step.")[:420],
                    "min_duration_sec": 3.0,
                    "tail_padding_sec": 0.45,
                })
            if len(scenes) >= 2:
                return {
                    "title": str(parsed.get("title") or "Explainer Video")[:90],
                    "aspect_ratio": "9:16" if aspect_ratio == "9:16" else "16:9",
                    "fps": fps,
                    "scenes": scenes,
                }
        except urllib.error.HTTPError as he:
            err_body = he.read().decode("utf-8", "ignore")[:240]
            print(f"[VideoExplainer] Groq planner HTTP {he.code} on {model_name}: {err_body}")
        except Exception as e:
            print(f"[VideoExplainer] Groq planner fallback on {model_name}: {e}")
    return _fallback_storyboard(prompt, aspect_ratio, fps)


def _load_font(size: int, bold: bool = False) -> ImageFont.ImageFont:
    candidates = [
        "/data/data/com.termux/files/usr/share/fonts/TTF/DejaVuSans-Bold.ttf" if bold else "/data/data/com.termux/files/usr/share/fonts/TTF/DejaVuSans.ttf",
        "/system/fonts/Roboto-Bold.ttf" if bold else "/system/fonts/Roboto-Regular.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for p in candidates:
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                pass
    return ImageFont.load_default()


def _wrap_text(text: str, max_chars: int) -> List[str]:
    words = text.split()
    lines, cur = [], ""
    for w in words:
        if len(cur) + len(w) + 1 <= max_chars:
            cur = f"{cur} {w}".strip()
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines[:3]


def _render_scene_pil_to_mp4(scene: Dict[str, Any], idx: int, total_scenes: int, wav_path: str, out_mp4: str, width: int, height: int, fps: int, duration_ms: int) -> None:
    total_frames = max(1, math.ceil((duration_ms / 1000.0) * fps))
    exact_sec = f"{duration_ms / 1000.0:.3f}"

    font_badge = _load_font(22, bold=True)
    font_title = _load_font(44 if width >= height else 34, bold=True)
    font_bullet = _load_font(24 if width >= height else 20, bold=False)

    # Precompute static dark gradient background with numpy
    y_grad = np.linspace(0, 1, height, dtype=np.float32)[:, None]
    x_grad = np.linspace(0, 1, width, dtype=np.float32)[None, :]
    base_r = (11 + 14 * x_grad + 8 * y_grad).clip(0, 255).astype(np.uint8)
    base_g = (15 + 18 * y_grad + 6 * x_grad).clip(0, 255).astype(np.uint8)
    base_b = (28 + 30 * y_grad + 18 * (1 - x_grad)).clip(0, 255).astype(np.uint8)
    bg_arr = np.stack([base_r, base_g, base_b], axis=-1)
    base_img = Image.fromarray(bg_arr, mode="RGB")

    ffmpeg_cmd = [
        FFMPEG_BIN, "-y",
        "-f", "rawvideo",
        "-vcodec", "rawvideo",
        "-pix_fmt", "rgb24",
        "-s", f"{width}x{height}",
        "-r", str(fps),
        "-i", "pipe:0",
        "-i", wav_path,
        "-af", "apad",
        "-t", exact_sec,
        "-c:v", "libx264",
        "-preset", "ultrafast",
        "-crf", "23",
        "-pix_fmt", "yuv420p",
        "-r", str(fps),
        "-g", str(fps * 2),
        "-c:a", "aac",
        "-b:a", "128k",
        "-ar", "48000",
        "-ac", "2",
        out_mp4,
    ]

    proc = subprocess.Popen(ffmpeg_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    title_lines = _wrap_text(scene["title"], 28 if width >= height else 20)
    bullets = scene.get("bullets") or []

    try:
        for f_idx in range(total_frames):
            p = f_idx / max(1, total_frames - 1)
            img = base_img.copy()
            draw = ImageDraw.Draw(img, "RGBA")

            # Animated accent orb
            orb_x = int(width * 0.78 + math.sin(p * 6.283) * 45)
            orb_y = int(height * 0.24 + math.cos(p * 6.283) * 28)
            draw.ellipse((orb_x - 160, orb_y - 160, orb_x + 160, orb_y + 160), fill=(56, 189, 248, 36))
            draw.ellipse((int(width * 0.12) - 120, int(height * 0.78) - 120, int(width * 0.12) + 120, int(height * 0.78) + 120), fill=(167, 139, 250, 32))

            margin_x = int(width * 0.08)
            cur_y = int(height * 0.10)

            draw.text((margin_x, cur_y), f"SCENE {idx + 1} / {total_scenes}", font=font_badge, fill=(56, 189, 248, 255))
            cur_y += 38

            for line in title_lines:
                draw.text((margin_x, cur_y), line, font=font_title, fill=(248, 250, 252, 255))
                cur_y += 50

            cur_y += 14
            # Visual Diagram Strip (Flow nodes / Formula box)
            nodes = scene.get("nodes") or []
            formula = scene.get("formula") or ""
            diagram_type = scene.get("diagram_type") or "flow"

            if formula and diagram_type == "formula":
                f_h = 62
                draw.rounded_rectangle(
                    (margin_x, cur_y, width - margin_x, cur_y + f_h),
                    radius=14,
                    fill=(30, 41, 59, 235),
                    outline=(167, 139, 250, 200),
                    width=2,
                )
                draw.text((margin_x + 22, cur_y + 17), formula, font=font_bullet, fill=(196, 181, 253, 255))
                cur_y += f_h + 18
            elif nodes and len(nodes) >= 2:
                n_cnt = min(4, len(nodes))
                gap = 26
                total_w = width - 2 * margin_x
                box_w = (total_w - gap * (n_cnt - 1)) // n_cnt
                box_h = 64
                for ni in range(n_cnt):
                    reveal_n = max(0.0, min(1.0, (p - ni * 0.12) / 0.18))
                    if reveal_n <= 0.02:
                        continue
                    bx = margin_x + ni * (box_w + gap)
                    active_node = (p >= ni / n_cnt) and (p <= (ni + 1.15) / n_cnt)
                    border_col = (56, 189, 248, 240) if active_node else (71, 85, 105, int(180 * reveal_n))
                    fill_col = (14, 55, 84, int(230 * reveal_n)) if active_node else (19, 26, 42, int(210 * reveal_n))
                    draw.rounded_rectangle((bx, cur_y, bx + box_w, cur_y + box_h), radius=12, fill=fill_col, outline=border_col, width=2)
                    label = nodes[ni][:20]
                    draw.text((bx + 14, cur_y + 19), label, font=font_badge, fill=(248, 250, 252, int(255 * reveal_n)))
                    if ni < n_cnt - 1:
                        ax1 = bx + box_w + 4
                        ax2 = bx + box_w + gap - 4
                        ay = cur_y + box_h // 2
                        draw.line((ax1, ay, ax2, ay), fill=(56, 189, 248, int(220 * reveal_n)), width=3)
                        draw.polygon([(ax2, ay), (ax2 - 8, ay - 5), (ax2 - 8, ay + 5)], fill=(56, 189, 248, int(220 * reveal_n)))
                cur_y += box_h + 20

            for b_idx, b_text in enumerate(bullets):
                reveal = max(0.0, min(1.0, (p - b_idx * 0.15) / 0.2))
                if reveal <= 0.02:
                    continue
                alpha = int(255 * reveal)
                y_off = int((1.0 - reveal) * 16)
                card_top = cur_y + y_off
                card_h = 52
                if card_top + card_h > int(height * 0.84):
                    break
                draw.rounded_rectangle(
                    (margin_x, card_top, width - margin_x, card_top + card_h),
                    radius=14,
                    fill=(19, 26, 42, int(220 * reveal)),
                    outline=(56, 189, 248, int(110 * reveal)),
                    width=2,
                )
                draw.ellipse((margin_x + 20, card_top + 20, margin_x + 32, card_top + 32), fill=(56, 189, 248, alpha))
                draw.text((margin_x + 48, card_top + 12), b_text, font=font_bullet, fill=(241, 245, 249, alpha))
                cur_y += card_h + 12

            # Progress bar (below subtitle safe zone)
            bar_y = int(height * 0.955)
            bar_w = width - 2 * margin_x
            draw.rounded_rectangle((margin_x, bar_y, margin_x + bar_w, bar_y + 8), radius=4, fill=(255, 255, 255, 35))
            fill_w = max(8, int(bar_w * p))
            draw.rounded_rectangle((margin_x, bar_y, margin_x + fill_w, bar_y + 8), radius=4, fill=(56, 189, 248, 255))

            proc.stdin.write(img.tobytes())

        proc.stdin.close()
        _, stderr_b = proc.communicate(timeout=90)
        if proc.returncode != 0:
            raise RuntimeError(f"ffmpeg scene render failed: {stderr_b.decode('utf-8', 'ignore')[-400:]}")
    except Exception:
        proc.kill()
        raise


def _format_ass_time(ms: int) -> str:
    cs = max(0, round(ms / 10))
    s, cs = divmod(cs, 100)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _build_ass(scene_timelines: List[Dict[str, Any]], width: int, height: int) -> str:
    margin_v = round(height * 0.09)
    font_size = 32 if width >= height else 28
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Default,DejaVu Sans,{font_size},&H00FFFFFF,&H0038BDF8,&H00000000,&H99000000,-1,0,0,0,100,100,0,0,3,2,0,2,48,48,{margin_v},1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    offset_ms = 0
    for sc in scene_timelines:
        words = sc.get("wordTimings") or []
        for i in range(0, len(words), 6):
            chunk = words[i:i + 6]
            start_ms = offset_ms + chunk[0]["startMs"]
            end_ms = offset_ms + chunk[-1]["endMs"]
            txt = " ".join(w["word"] for w in chunk).replace("{", "").replace("}", "")
            if txt:
                lines.append(f"Dialogue: 0,{_format_ass_time(start_ms)},{_format_ass_time(end_ms)},Default,,0,0,0,,{txt}")
        offset_ms += sc["durationMs"]
    return "\n".join(lines) + "\n"


def _upload_to_local_media(mp4_path: str) -> Optional[str]:
    boundary = "----NTAPhoneExplainer" + uuid.uuid4().hex[:12]
    filename = os.path.basename(mp4_path)
    with open(mp4_path, "rb") as f:
        data = f.read()
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: video/mp4\r\n\r\n"
    ).encode("utf-8") + data + f"\r\n--{boundary}--\r\n".encode("utf-8")
    req = urllib.request.Request(
        f"{GATEWAY_BASE}/v1/media/upload",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}", "Content-Length": str(len(body))},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=45) as resp:
        res = json.loads(resp.read().decode("utf-8") or "{}")
    return res.get("url") or res.get("videoUrl") or res.get("fileUrl") or (
        f"https://phone-whisper-server.pages.dev/v1/media/file/{res['filename']}" if res.get("filename") else None
    )


def _run_job(job_id: str, payload: Dict[str, Any]) -> None:
    work_dir = tempfile.mkdtemp(prefix=f"nta_phone_vid_{job_id}_")
    try:
        _update_job(job_id, status="planning", stageLabel="Planning explainer storyboard...", progress=10)
        aspect_ratio = payload.get("aspectRatio") or "16:9"
        fps = max(15, min(30, int(payload.get("fps") or 24)))
        width, height = (720, 1280) if aspect_ratio == "9:16" else (1280, 720)

        sb = _plan_storyboard(
            payload.get("prompt", ""),
            payload.get("contextMessages") or [],
            payload.get("groqApiKey") or "",
            aspect_ratio,
            fps,
        )
        scenes = sb["scenes"]
        total_scenes = len(scenes)
        _update_job(job_id, status="tts", title=sb["title"], totalScenes=total_scenes, stageLabel=f"Synthesizing voice ({total_scenes} scenes)...", progress=25)

        tts_assets = []
        for sc in scenes:
            tts = _synthesize_scene_audio(sc["narration"], payload.get("voice") or "amy", work_dir, sc["id"])
            dur_ms = max(round(sc.get("min_duration_sec", 3.0) * 1000), tts["audioDurationMs"] + round(sc.get("tail_padding_sec", 0.45) * 1000))
            tts_assets.append((sc, tts, dur_ms))

        clips = []
        timelines = []
        for idx, (sc, tts, dur_ms) in enumerate(tts_assets):
            pct = 35 + round(((idx + 1) / total_scenes) * 45)
            _update_job(job_id, status="rendering", currentScene=idx + 1, stageLabel=f"Rendering scene {idx + 1}/{total_scenes} on phone...", progress=pct)
            out_seg = os.path.join(work_dir, f"{sc['id']}.mp4")
            _render_scene_pil_to_mp4(sc, idx, total_scenes, tts["wavPath"], out_seg, width, height, fps, dur_ms)
            clips.append(out_seg)
            timelines.append({"id": sc["id"], "title": sc["title"], "durationMs": dur_ms, "wordTimings": tts["wordTimings"]})

        _update_job(job_id, status="stitching", stageLabel="Stitching scenes & burning captions...", progress=86)
        concat_txt = os.path.join(work_dir, "concat.txt")
        with open(concat_txt, "w", encoding="utf-8") as f:
            for c in clips:
                f.write(f"file '{c}'\n")
        raw_concat = os.path.join(work_dir, "raw_concat.mp4")
        subprocess.run([FFMPEG_BIN, "-y", "-f", "concat", "-safe", "0", "-i", concat_txt, "-c", "copy", raw_concat], capture_output=True, check=True)

        final_mp4 = os.path.join(OUT_DIR, f"{job_id}.mp4")
        if payload.get("burnCaptions", True):
            ass_path = os.path.join(work_dir, "captions.ass")
            with open(ass_path, "w", encoding="utf-8") as f:
                f.write(_build_ass(timelines, width, height))
            esc_ass = ass_path.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
            subprocess.run(
                [
                    FFMPEG_BIN, "-y", "-i", raw_concat,
                    "-vf", f"ass='{esc_ass}',scale=out_range=tv,format=yuv420p",
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
                    "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", final_mp4,
                ],
                capture_output=True,
                check=True,
            )
        else:
            subprocess.run([FFMPEG_BIN, "-y", "-i", raw_concat, "-c", "copy", "-movflags", "+faststart", final_mp4], capture_output=True, check=True)

        probe = _probe_media(final_mp4)
        _update_job(job_id, status="uploading", stageLabel="Uploading video to phone media cluster...", progress=95)
        video_url = None
        try:
            video_url = _upload_to_local_media(final_mp4)
        except Exception as ue:
            print(f"[VideoExplainer] Local media upload fallback: {ue}")

        _update_job(
            job_id,
            status="ready",
            stageLabel="Ready",
            progress=100,
            videoUrl=video_url,
            filePath=final_mp4,
            durationMs=probe["durationMs"],
            title=sb["title"],
        )
    except Exception as exc:
        print(f"[VideoExplainer] Job {job_id} error: {exc}")
        _update_job(job_id, status="error", stageLabel="Failed", error=str(exc))
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


@app.get("/api/ai/explainer-video/health")
def health():
    return {"status": "ok", "service": "video_explainer_service", "port": PORT, "gateway": GATEWAY_BASE}


@app.post("/api/ai/explainer-video")
def create_job(req: ExplainerRequest):
    if not req.prompt or not req.prompt.strip():
        raise HTTPException(status_code=400, detail="Missing prompt")
    job_id = "vid_" + uuid.uuid4().hex[:12]
    with _JOBS_LOCK:
        _JOBS[job_id] = {
            "jobId": job_id,
            "status": "queued",
            "stageLabel": "Queued on phone server...",
            "progress": 2,
            "createdAt": int(time.time() * 1000),
            "updatedAt": int(time.time() * 1000),
            "videoUrl": None,
            "filePath": None,
            "error": None,
        }
    _EXECUTOR.submit(_run_job, job_id, req.dict())
    return JSONResponse(status_code=202, content={"success": True, "jobId": job_id, "status": "queued", "stageLabel": "Queued on phone server..."})


@app.get("/api/ai/explainer-video/{job_id}")
def get_status(job_id: str):
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        return {k: v for k, v in job.items() if k != "filePath"}


@app.get("/api/ai/explainer-video/{job_id}/file")
def get_file(job_id: str):
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        fp = job.get("filePath") if job else None
    if not fp or not os.path.exists(fp):
        raise HTTPException(status_code=404, detail="Video file not ready")
    return FileResponse(fp, media_type="video/mp4", filename=f"{job_id}.mp4")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="info")
