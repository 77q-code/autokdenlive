# -*- coding: utf-8 -*-
"""卡点剪辑引擎：节拍分析 + MLT(melt) 工程生成 + 渲染。"""
import json
import math
import os
import re
import subprocess

import numpy as np
from scipy.io import wavfile
from scipy.signal import stft
from scipy.ndimage import uniform_filter1d

MELT = "melt"
FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"

ZOOM_STYLES = {
    "none": [1.0],
    "light": [1.0, 1.05, 1.0, 1.03],
    "strong": [1.0, 1.12, 1.0, 1.08, 1.0, 1.15],
}


def probe(path):
    out = subprocess.check_output([
        FFPROBE, "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", path
    ])
    data = json.loads(out)
    dur = float(data["format"]["duration"])
    video = next((s for s in data["streams"] if s["codec_type"] == "video"), None)
    if video is None:
        raise ValueError("文件里没有视频流")
    num, den = video.get("r_frame_rate", "30/1").split("/")
    fps = float(num) / float(den) if float(den) else 30.0
    return {
        "duration": dur,
        "width": int(video["width"]),
        "height": int(video["height"]),
        "fps": fps,
        "has_audio": any(s["codec_type"] == "audio" for s in data["streams"]),
    }


def extract_audio(src, wav_path, ss=0.0):
    cmd = [FFMPEG, "-v", "error", "-y"]
    if ss > 0:
        cmd += ["-ss", f"{ss:.3f}"]
    cmd += ["-i", src, "-vn", "-ac", "1", "-ar", "22050", "-f", "wav", wav_path]
    subprocess.check_call(cmd)
    return wav_path


def detect_black_start(path):
    """检测片头黑屏，返回黑屏结束时间（没有则 0）。"""
    try:
        out = subprocess.run([
            FFMPEG, "-hide_banner", "-i", path, "-vf",
            "blackdetect=d=0.1:pix_th=0.10", "-an", "-f", "null", "-"
        ], capture_output=True, text=True, timeout=120).stderr
        for line in out.splitlines():
            m = re.search(r"black_start:([\d.]+) black_end:([\d.]+)", line)
            if m:
                start, end = float(m.group(1)), float(m.group(2))
                if start < 0.3 and end > 0.5:
                    return end
    except Exception:
        pass
    return 0.0


def detect_beats(wav_path):
    sr, y = wavfile.read(wav_path)
    if y.ndim > 1:
        y = y.mean(axis=1)
    y = y.astype(np.float32) / 32768.0
    duration = len(y) / sr

    f, t, Z = stft(y, fs=sr, nperseg=1024, noverlap=768)
    mag = np.abs(Z)
    flux = np.maximum(0, np.diff(mag, axis=1)).sum(axis=0)
    flux = flux / (flux.max() + 1e-9)
    env = uniform_filter1d(flux, 3)
    hop = t[1] - t[0]

    ac = np.correlate(env - env.mean(), env - env.mean(), "full")[len(env) - 1:]
    lags = np.arange(len(ac)) * hop
    mask = (lags > 60 / 180) & (lags < 60 / 60)
    if not mask.any():
        return {"bpm": 120.0, "beats": [], "duration": duration}
    period = lags[mask][np.argmax(ac[mask])]

    best_phase, best_score = 0.0, -1.0
    for ph in np.arange(0, period, hop):
        idx = np.round(np.arange(ph, duration, period) / hop).astype(int)
        idx = idx[idx < len(env)]
        if len(idx) == 0:
            continue
        score = env[idx].sum()
        if score > best_score:
            best_score, best_phase = score, ph
    beats = [round(x, 3) for x in np.arange(best_phase, duration, period)]
    return {"bpm": round(60.0 / period, 1), "beats": beats, "duration": duration}


def build_plan(beats, duration, fps, beats_per_cut, zoom_style):
    if not beats:
        beats = [i * 0.5 for i in range(int(duration * 2))]
    step = max(1, int(beats_per_cut))
    cuts = [0.0]
    for b in beats[step::step]:
        if 0.15 < b < duration - 0.15:
            cuts.append(float(b))
    cuts.append(float(duration))
    cuts = sorted(set(round(c, 3) for c in cuts))

    merged = [cuts[0]]
    for c in cuts[1:]:
        if c - merged[-1] < 0.18:
            merged[-1] = c
        else:
            merged.append(c)
    if merged[-1] != duration:
        merged.append(duration)

    zooms = ZOOM_STYLES.get(zoom_style, [1.0])
    segments = []
    for i in range(len(merged) - 1):
        start, end = merged[i], merged[i + 1]
        if end - start < 0.05:
            continue
        z = zooms[i % len(zooms)]
        segments.append({"start": start, "end": end, "zoom": z})
    return segments


def _frames(t, fps):
    return int(round(t * fps))


def _geometry(width, height, zoom):
    if abs(zoom - 1.0) < 1e-3:
        return None
    w = int(round(width * zoom))
    h = int(round(height * zoom))
    x = -int(round((w - width) / 2))
    y = -int(round((h - height) / 2))
    return f"0={x}/{y}:{w}x{h}:100"


def build_mlt(video_path, audio_path, info, segments, mlt_path,
              source_offset=0.0, audio_offset=0.0):
    """生成 MLT 工程；video 负责画面，audio 轨负责连续声音。"""
    width, height, fps = info["width"], info["height"], info["fps"]
    total_frames = _frames(info["duration"] - source_offset, fps)
    off_frames = _frames(source_offset, fps)
    root = os.path.dirname(os.path.abspath(video_path))
    video_name = os.path.basename(video_path)
    audio_name = os.path.basename(audio_path) if audio_path else video_name
    audio_root = os.path.dirname(os.path.abspath(audio_path)) if audio_path else root

    lines = []
    lines.append('<?xml version="1.0" encoding="utf-8"?>')
    lines.append(f'<mlt LC_NUMERIC="C" root="{audio_root}">')
    lines.append(
        f' <profile description="{width}x{height} {fps:g} fps" width="{width}" height="{height}" '
        f'progressive="1" frame_rate_num="{int(round(fps))}" frame_rate_den="1" '
        f'sample_aspect_num="1" sample_aspect_den="1" display_aspect_num="{width}" '
        f'display_aspect_den="{height}" colorspace="709"/>'
    )

    # 画面轨：每个切片一个 producer，带缩放
    video_producers = []
    for i, seg in enumerate(segments):
        in_f = off_frames + _frames(seg["start"], fps)
        out_f = max(in_f, off_frames + _frames(seg["end"], fps) - 1)
        pid = f"v{i}"
        video_producers.append((pid, in_f, out_f))
        lines.append(f' <producer id="{pid}" in="{in_f}" out="{out_f}">')
        lines.append(f'  <property name="resource">{video_name}</property>')
        lines.append('  <property name="mlt_service">avformat-novalidate</property>')
        lines.append(f'  <property name="length">{total_frames}</property>')
        geo = _geometry(width, height, seg.get("zoom", 1.0))
        if geo:
            lines.append('  <filter id="aff' + str(i) + '">')
            lines.append('   <property name="mlt_service">affine</property>')
            lines.append(f'   <property name="transition.geometry">{geo}</property>')
            lines.append('   <property name="transition.fill">1</property>')
            lines.append('  </filter>')
        lines.append(' </producer>')
    lines.append(' <playlist id="vplaylist">')
    for pid, in_f, out_f in video_producers:
        lines.append(f'  <entry producer="{pid}" in="0" out="{out_f - in_f}"/>')
    lines.append(' </playlist>')

    # 声音轨：整段连续播放（视频原声或外部音乐）
    a_off = _frames(audio_offset, fps)
    lines.append(f' <producer id="aprod" in="{a_off}" out="{a_off + total_frames - 1}">')
    lines.append(f'  <property name="resource">{audio_name}</property>')
    lines.append('  <property name="mlt_service">avformat-novalidate</property>')
    lines.append(f'  <property name="length">{_frames(info["duration"], fps)}</property>')
    lines.append(' </producer>')
    lines.append(' <playlist id="aplaylist">')
    lines.append(f'  <entry producer="aprod" in="{a_off}" out="{a_off + total_frames - 1}"/>')
    lines.append(' </playlist>')

    lines.append(f' <tractor id="tractor0" in="0" out="{total_frames - 1}">')
    lines.append('  <track hide="audio" producer="vplaylist"/>')
    lines.append('  <track hide="video" producer="aplaylist"/>')
    lines.append(' </tractor>')
    lines.append('</mlt>')

    xml = "\n".join(lines)
    with open(mlt_path, "w", encoding="utf-8") as fh:
        fh.write(xml)
    return mlt_path


def render(mlt_path, out_path, log_path=None, progress=None):
    cmd = [
        "stdbuf", "-oL", "-eL", MELT, mlt_path,
        "-consumer", f"avformat:{out_path}",
        "vcodec=libx264", "crf=20", "preset=veryfast",
        "acodec=aac", "ab=192k", "ar=48000",
        "real_time=-1",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1)
    lines = []
    for line in proc.stdout:
        lines.append(line)
        if log_path:
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(line)
        m = re.search(r"percentage:\s*(\d+)", line)
        if m and progress:
            progress(int(m.group(1)))
    code = proc.wait()
    if code != 0:
        tail = "".join(lines[-15:])
        raise RuntimeError(f"melt 渲染失败（退出码 {code}）\n{tail}")
    return out_path
