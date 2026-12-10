# -*- coding: utf-8 -*-
"""卡点剪辑台：本地 Web 应用（Kdenlive/MLT 引擎驱动）。"""
import json
import os
import re
import subprocess
import threading
import uuid
import webbrowser
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

import editor

BASE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.join(BASE, "work")
UPLOADS = os.path.join(WORK, "uploads")
JOBS = os.path.join(WORK, "jobs")
STATIC = os.path.join(BASE, "static")
for d in (UPLOADS, JOBS):
    os.makedirs(d, exist_ok=True)

FILES = {}
JOBS_DB = {}
LOCK = threading.Lock()


def safe_name(name):
    name = os.path.basename(name or "file")
    name = re.sub(r"[^\w.\-\u4e00-\u9fa5]+", "_", name)
    return name[:80] or "file"


def prepare_audio(path, duration, job_dir):
    """把音乐裁/循环到视频时长，返回可直接用的音频文件。"""
    out = os.path.join(job_dir, "audio.m4a")
    subprocess.check_call([
        "ffmpeg", "-v", "error", "-y", "-stream_loop", "-1", "-i", path,
        "-t", f"{duration:.3f}", "-vn", "-c:a", "aac", "-b:a", "192k", out
    ])
    return out


class Job:
    def __init__(self, jid):
        self.id = jid
        self.status = "queued"
        self.progress = 0
        self.message = "排队中"
        self.output = None
        self.error = None


def run_job(job, video_id, audio_id, beats_per_cut, zoom_style):
    try:
        job.status = "running"
        job.message = "分析素材"
        video = FILES[video_id]
        job_dir = os.path.join(JOBS, job.id)
        os.makedirs(job_dir, exist_ok=True)

        info = editor.probe(video)
        offset = editor.detect_black_start(video)
        offset = min(offset, max(0.0, info["duration"] - 2.0))
        trim = info["duration"] - offset
        if audio_id:
            audio_src = prepare_audio(FILES[audio_id], trim, job_dir)
            audio_off = 0.0
        elif info["has_audio"]:
            audio_src = video
            audio_off = offset
        else:
            raise RuntimeError("视频没有音轨，请上传一首音乐")

        job.message = "提取音频、检测节拍"
        wav = os.path.join(job_dir, "audio.wav")
        editor.extract_audio(audio_src, wav, ss=audio_off)
        beat = editor.detect_beats(wav)
        plan = editor.build_plan(beat["beats"], trim, info["fps"],
                                 beats_per_cut, zoom_style)
        if len(plan) < 2:
            raise RuntimeError("节拍点太少，换一首节奏更清晰的音乐试试")

        job.message = f"生成工程（{len(plan)} 个镜头）"
        mlt = os.path.join(job_dir, "project.mlt")
        editor.build_mlt(video, audio_src, info, plan, mlt,
                         source_offset=offset, audio_offset=audio_off)

        job.message = "Kdenlive 引擎渲染中"
        out = os.path.join(job_dir, "output.mp4")
        editor.render(mlt, out, os.path.join(job_dir, "render.log"),
                      lambda p: setattr(job, "progress", p))
        job.output = out
        job.progress = 100
        job.status = "done"
        job.message = "完成"
    except Exception as exc:  # noqa: BLE001
        job.status = "error"
        job.error = str(exc)
        job.message = "失败"


class Handler(BaseHTTPRequestHandler):
    server_version = "AutoCut/0.1"

    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            self._file(os.path.join(STATIC, "index.html"), "text/html")
        elif path.startswith("/static/"):
            name = os.path.basename(path)
            ctype = "text/css" if name.endswith(".css") else "application/javascript"
            self._file(os.path.join(STATIC, name), ctype)
        elif path.startswith("/api/job/"):
            jid = path.rsplit("/", 1)[-1]
            job = JOBS_DB.get(jid)
            if not job:
                return self._json({"error": "任务不存在"}, 404)
            self._json({"status": job.status, "progress": job.progress,
                        "message": job.message, "error": job.error,
                        "has_output": bool(job.output)})
        elif path == "/api/preview":
            jid = (parse_qs(parsed.query).get("id") or [""])[0]
            job = JOBS_DB.get(jid)
            if not job or not job.output or not os.path.exists(job.output):
                return self._json({"error": "文件不存在"}, 404)
            self._file(job.output, "video/mp4")
        elif path == "/api/download":
            jid = (parse_qs(parsed.query).get("id") or [""])[0]
            job = JOBS_DB.get(jid)
            if not job or not job.output or not os.path.exists(job.output):
                return self._json({"error": "文件不存在"}, 404)
            fname = (parse_qs(parsed.query).get("name") or [job.id])[0]
            self._file(job.output, "video/mp4", attachment=safe_name(fname) + ".mp4")
        else:
            self._json({"error": "not found"}, 404)

    def _file(self, path, ctype, attachment=None):
        if not os.path.exists(path):
            return self._json({"error": "not found"}, 404)
        size = os.path.getsize(path)
        self.send_response(200)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if "text" in ctype or "javascript" in ctype else ""))
        self.send_header("Content-Length", str(size))
        if attachment:
            self.send_header("Content-Disposition", f'attachment; filename="{attachment}"')
        self.end_headers()
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/api/upload":
            qs = parse_qs(parsed.query)
            name = safe_name((qs.get("name") or ["file"])[0])
            length = int(self.headers.get("Content-Length") or 0)
            fid = uuid.uuid4().hex[:12]
            dest = os.path.join(UPLOADS, f"{fid}_{name}")
            with open(dest, "wb") as fh:
                remaining = length
                while remaining > 0:
                    chunk = self.rfile.read(min(1 << 20, remaining))
                    if not chunk:
                        break
                    fh.write(chunk)
                    remaining -= len(chunk)
            FILES[fid] = dest
            try:
                info = editor.probe(dest)
                meta = {"duration": round(info["duration"], 2), "width": info["width"],
                        "height": info["height"], "has_audio": info["has_audio"]}
            except Exception:
                meta = {}
            return self._json({"id": fid, "name": name, "meta": meta})

        if path == "/api/analyze":
            data = self._read_json()
            video = FILES.get(data.get("video"))
            if not video:
                return self._json({"error": "请先上传视频"}, 400)
            try:
                info = editor.probe(video)
                offset = editor.detect_black_start(video)
                offset = min(offset, max(0.0, info["duration"] - 2.0))
                trim = info["duration"] - offset
                job_dir = os.path.join(WORK, "tmp")
                os.makedirs(job_dir, exist_ok=True)
                wav = os.path.join(job_dir, "analyze.wav")
                audio_id = data.get("audio")
                if audio_id:
                    src = prepare_audio(FILES[audio_id], trim, job_dir)
                    editor.extract_audio(src, wav)
                else:
                    editor.extract_audio(video, wav, ss=offset)
                beat = editor.detect_beats(wav)
                self._json({"bpm": beat["bpm"], "beats": len(beat["beats"]),
                            "duration": round(beat["duration"], 2),
                            "offset": round(offset, 2),
                            "fps": info["fps"], "has_audio": info["has_audio"]})
            except Exception as exc:  # noqa: BLE001
                self._json({"error": str(exc)}, 500)
            return

        if path == "/api/render":
            data = self._read_json()
            video = data.get("video")
            if not video or video not in FILES:
                return self._json({"error": "请先上传视频"}, 400)
            audio = data.get("audio") or None
            if audio and audio not in FILES:
                return self._json({"error": "音频不存在"}, 400)
            jid = uuid.uuid4().hex[:12]
            job = Job(jid)
            JOBS_DB[jid] = job
            t = threading.Thread(target=run_job, args=(
                job, video, audio, int(data.get("beats_per_cut", 4)),
                data.get("zoom", "light")), daemon=True)
            t.start()
            return self._json({"job": jid})
        self._json({"error": "not found"}, 404)


def main():
    port = int(os.environ.get("AUTOCUT_PORT", "8765"))
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"卡点剪辑台已启动：http://127.0.0.1:{port}")
    if not os.environ.get("AUTOCUT_NO_BROWSER"):
        try:
            webbrowser.open(f"http://127.0.0.1:{port}")
        except Exception:
            pass
    srv.serve_forever()


if __name__ == "__main__":
    main()
