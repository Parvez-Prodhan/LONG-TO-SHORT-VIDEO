"""
SHORTS//STUDIO - a local dashboard that turns long videos into shorts.

Run:   python dashboard.py        then open   http://127.0.0.1:5000

Files it uses (put them next to this file):
  key.txt             your Gemini API key
  youtube_key.txt     your YouTube Data API key (for the viral radar)
  client_secret.json  only needed for uploading to YouTube (OAuth)
"""
import io
import json
import os
import subprocess
import threading
import time
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen

from flask import Flask, Response, abort, jsonify, request, send_file, send_from_directory
from google import genai
from werkzeug.utils import secure_filename

BASE = os.path.dirname(os.path.abspath(__file__))
UPLOADS = os.path.join(BASE, "input_videos")
CLIPS = os.path.join(BASE, "shorts")
os.makedirs(UPLOADS, exist_ok=True)
os.makedirs(CLIPS, exist_ok=True)

MODEL = "gemini-3.5-flash-lite"

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 ** 3  # up to 8 GB uploads

JOBS = {}


def read_key(name):
    path = os.path.join(BASE, name)
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return f.read().strip() or None


# ---------------------------------------------------------------- YouTube read

def yt_api(key, endpoint, **params):
    params["key"] = key
    url = f"https://www.googleapis.com/youtube/v3/{endpoint}?{urlencode(params)}"
    try:
        with urlopen(url, timeout=20) as response:
            return json.load(response)
    except HTTPError as e:
        try:
            message = json.load(e)["error"]["message"]
        except Exception:
            message = str(e)
        raise RuntimeError(message)


def video_summary(v):
    thumbs = v["snippet"].get("thumbnails", {})
    thumb = (thumbs.get("medium") or thumbs.get("high") or thumbs.get("default") or {}).get("url", "")
    return {
        "id": v["id"],
        "title": v["snippet"]["title"],
        "channel": v["snippet"]["channelTitle"],
        "views": int(v.get("statistics", {}).get("viewCount", 0)),
        "date": v["snippet"]["publishedAt"][:10],
        "thumb": thumb,
    }


# -------------------------------------------------------------------- helpers

def to_seconds(t):
    seconds = 0.0
    for part in str(t).split(":"):
        seconds = seconds * 60 + float(part)
    return seconds


def get_duration(path):
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", path],
        capture_output=True, text=True, check=True)
    return float(result.stdout.strip())


PROMPT = """Watch this video and pick the {n} best moments for short vertical clips
(funny, surprising, emotional or especially useful). Each clip must be 15-45 seconds
and start and end at natural points, so nobody is cut off mid-sentence.
The video is {length} long (MM:SS), so no timestamp may be later than that.
Return only JSON:
[{{"start": "MM:SS", "end": "MM:SS", "title": "short title", "caption": "short caption"}}]"""


def run_job(job_id, path, count):
    job = JOBS[job_id]
    client = None
    video = None
    try:
        key = read_key("key.txt")
        if not key:
            raise RuntimeError("key.txt (Gemini key) was not found next to dashboard.py")

        duration = get_duration(path)
        length = f"{int(duration // 60):02d}:{int(duration % 60):02d}"

        job.update(stage="Sending the video to Gemini...", progress=8)
        client = genai.Client(api_key=key)
        video = client.files.upload(file=path)
        while video.state.name == "PROCESSING":
            time.sleep(3)
            video = client.files.get(name=video.name)
        if video.state.name == "FAILED":
            raise RuntimeError("Gemini could not process this video.")

        job.update(stage="Finding the best moments...", progress=35)
        resp = client.models.generate_content(
            model=MODEL,
            contents=[video, PROMPT.format(n=count, length=length)],
            config={"response_mime_type": "application/json"},
        )
        moments = json.loads(resp.text)
        if isinstance(moments, dict):
            moments = next((v for v in moments.values() if isinstance(v, list)), [])

        out_dir = os.path.join(CLIPS, job_id)
        os.makedirs(out_dir, exist_ok=True)
        total = max(len(moments), 1)

        for i, m in enumerate(moments, 1):
            job["stage"] = f"Cutting clip {i} of {len(moments)}..."
            try:
                start = to_seconds(m["start"])
                end = min(to_seconds(m["end"]), duration)
            except (KeyError, ValueError):
                continue
            if start >= duration or end <= start:
                continue

            name = f"clip_{i}.mp4"
            out = os.path.join(out_dir, name)
            result = subprocess.run(
                ["ffmpeg", "-y", "-ss", str(start), "-i", path, "-t", str(end - start),
                 "-vf", "crop=ih*9/16:ih,scale=1080:1920", "-pix_fmt", "yuv420p",
                 "-c:v", "libx264", "-c:a", "aac", "-movflags", "+faststart", out],
                capture_output=True)
            if result.returncode != 0 or not os.path.exists(out) or os.path.getsize(out) < 1024:
                continue

            job["clips"].append({
                "id": f"clip_{i}",
                "file": name,
                "title": str(m.get("title", f"Clip {i}"))[:100],
                "caption": str(m.get("caption", "")),
                "start": m["start"],
                "end": m["end"],
                "removed": False,
            })
            job["progress"] = 40 + int(60 * i / total)

        if not job["clips"]:
            raise RuntimeError("No usable clips were made. Try again or use a different video.")
        job.update(stage="Done", progress=100, status="done")
    except Exception as e:
        job.update(status="error", error=str(e), stage="Failed")
    finally:
        try:
            if client and video:
                client.files.delete(name=video.name)
        except Exception:
            pass


def youtube_service():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    scopes = ["https://www.googleapis.com/auth/youtube.upload"]
    token_path = os.path.join(BASE, "token.json")
    secret_path = os.path.join(BASE, "client_secret.json")

    creds = None
    if os.path.exists(token_path):
        creds = Credentials.from_authorized_user_file(token_path, scopes)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not os.path.exists(secret_path):
                raise RuntimeError("client_secret.json was not found next to dashboard.py")
            flow = InstalledAppFlow.from_client_secrets_file(secret_path, scopes)
            creds = flow.run_local_server(port=0)
        with open(token_path, "w", encoding="utf-8") as f:
            f.write(creds.to_json())
    return build("youtube", "v3", credentials=creds)


# ---------------------------------------------------------------------- routes

@app.get("/")
def index():
    return Response(HTML, mimetype="text/html")


@app.get("/api/status")
def status():
    return jsonify(
        gemini=bool(read_key("key.txt")),
        youtube=bool(read_key("youtube_key.txt")),
        upload=os.path.exists(os.path.join(BASE, "client_secret.json")),
    )


CATEGORIES = {
    "streamers": {"q": "streamer highlights live stream"},
    "gaming": {"cat": "20"},
    "sports": {"cat": "17"},
    "music": {"cat": "10"},
    "fitness": {"q": "fitness workout gym"},
    "comedy": {"cat": "23"},
    "entertainment": {"cat": "24"},
    "tech": {"cat": "28"},
}


@app.get("/api/trending")
def trending():
    key = read_key("youtube_key.txt")
    if not key:
        return jsonify(error="youtube_key.txt was not found next to dashboard.py"), 400
    channel = request.args.get("channel", "").strip()
    category = request.args.get("category", "").strip().lower()
    try:
        if channel:
            if not channel.startswith("@"):
                channel = "@" + channel
            found = yt_api(key, "channels", part="contentDetails", forHandle=channel)
            if not found.get("items"):
                return jsonify(error=f"Channel {channel} was not found. Check the handle."), 404
            uploads = found["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]
            items = yt_api(key, "playlistItems", part="contentDetails",
                           playlistId=uploads, maxResults=25)["items"]
            ids = ",".join(i["contentDetails"]["videoId"] for i in items)
            raw = yt_api(key, "videos", part="snippet,statistics", id=ids)["items"] if ids else []
        elif category in CATEGORIES:
            spec = CATEGORIES[category]
            since = (datetime.now(timezone.utc) - timedelta(days=14)).strftime("%Y-%m-%dT%H:%M:%SZ")
            params = dict(part="id", type="video", order="viewCount", maxResults=24,
                          publishedAfter=since, relevanceLanguage="en")
            if "q" in spec:
                params["q"] = spec["q"]
            if "cat" in spec:
                params["videoCategoryId"] = spec["cat"]
            found = yt_api(key, "search", **params).get("items", [])
            ids = ",".join(i["id"]["videoId"] for i in found if i.get("id", {}).get("videoId"))
            raw = yt_api(key, "videos", part="snippet,statistics", id=ids)["items"] if ids else []
        else:
            raw = yt_api(key, "videos", part="snippet,statistics", chart="mostPopular",
                         regionCode="US", maxResults=24)["items"]
    except Exception as e:
        return jsonify(error=str(e)), 502
    videos = sorted((video_summary(v) for v in raw), key=lambda v: v["views"], reverse=True)
    return jsonify(videos=videos)


@app.post("/api/jobs")
def create_job():
    file = request.files.get("video")
    if not file or not file.filename:
        return jsonify(error="No video was sent."), 400
    try:
        count = max(1, min(10, int(request.form.get("count", 3))))
    except ValueError:
        count = 3
    job_id = uuid.uuid4().hex[:10]
    name = secure_filename(file.filename) or "video.mp4"
    path = os.path.join(UPLOADS, f"{job_id}_{name}")
    file.save(path)
    JOBS[job_id] = {"id": job_id, "status": "working", "stage": "Starting...",
                    "progress": 3, "clips": [], "error": None}
    threading.Thread(target=run_job, args=(job_id, path, count), daemon=True).start()
    return jsonify(id=job_id)


@app.get("/api/jobs/<job_id>")
def get_job(job_id):
    job = JOBS.get(job_id)
    if not job:
        abort(404)
    return jsonify(job)


@app.post("/api/jobs/<job_id>/clips/<clip_id>/toggle")
def toggle_clip(job_id, clip_id):
    job = JOBS.get(job_id)
    if not job:
        abort(404)
    for clip in job["clips"]:
        if clip["id"] == clip_id:
            clip["removed"] = not clip["removed"]
            return jsonify(removed=clip["removed"])
    abort(404)


@app.get("/clips/<job_id>/<path:filename>")
def serve_clip(job_id, filename):
    if job_id not in JOBS:
        abort(404)
    return send_from_directory(os.path.join(CLIPS, job_id), filename)


@app.get("/api/jobs/<job_id>/download")
def download(job_id):
    job = JOBS.get(job_id)
    if not job:
        abort(404)
    kept = [c for c in job["clips"] if not c["removed"]]
    if not kept:
        return jsonify(error="No clips are kept."), 400
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
        lines = []
        for c in kept:
            z.write(os.path.join(CLIPS, job_id, c["file"]), c["file"])
            lines.append(f"{c['file']}\n  title: {c['title']}\n  caption: {c['caption']}\n")
        z.writestr("captions.txt", "\n".join(lines))
    buffer.seek(0)
    return send_file(buffer, mimetype="application/zip", as_attachment=True,
                     download_name=f"shorts_{job_id}.zip")


@app.post("/api/jobs/<job_id>/youtube")
def upload_youtube(job_id):
    job = JOBS.get(job_id)
    if not job:
        abort(404)
    body = request.get_json(silent=True) or {}
    if not body.get("confirm"):
        return jsonify(error="Please confirm you have the right to post this footage."), 400
    privacy = body.get("privacy", "private")
    if privacy not in ("private", "unlisted", "public"):
        privacy = "private"
    kept = [c for c in job["clips"] if not c["removed"]]
    if not kept:
        return jsonify(error="No clips are kept."), 400
    try:
        from googleapiclient.http import MediaFileUpload
        yt = youtube_service()
        links = []
        for c in kept:
            media = MediaFileUpload(os.path.join(CLIPS, job_id, c["file"]),
                                    mimetype="video/mp4", chunksize=-1, resumable=True)
            req = yt.videos().insert(
                part="snippet,status",
                body={
                    "snippet": {
                        "title": f"{c['title'][:90]} #Shorts",
                        "description": c["caption"],
                        "categoryId": "22",
                    },
                    "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False},
                },
                media_body=media,
            )
            response = None
            while response is None:
                _, response = req.next_chunk()
            links.append({"title": c["title"], "url": f"https://youtube.com/shorts/{response['id']}"})
        return jsonify(links=links)
    except Exception as e:
        return jsonify(error=str(e)), 500


# ------------------------------------------------------------------------ page

HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Shorts Studio</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Bricolage+Grotesque:opsz,wght@12..96,600..800&family=Instrument+Sans:wght@400..600&display=swap" rel="stylesheet">
<style>
:root{
  --bg:#151827;--slab:#1f2338;--slab2:#282d49;--edge:#0b0d1b;--text:#eef0ff;--muted:#9298ba;
  --blue:#7b8cff;--blue-edge:#3d49c4;--yellow:#ffd04d;--ok:#4be3ac;--bad:#ff6b81;
  --hi:inset 0 1px 0 rgba(255,255,255,.08);
  --head:'Bricolage Grotesque',system-ui,sans-serif;
}
*{box-sizing:border-box;margin:0}
html{background:var(--bg)}
body{background:radial-gradient(1000px 520px at 8% -8%,rgba(123,140,255,.2),transparent 60%),radial-gradient(900px 500px at 100% 0,rgba(255,208,77,.07),transparent 55%),var(--bg);background-attachment:fixed;color:var(--text);font-family:'Instrument Sans',system-ui,sans-serif;font-size:16px;line-height:1.45;min-height:100vh;overflow-x:hidden}
:focus-visible{outline:3px solid var(--blue);outline-offset:3px}

header{display:flex;align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap;padding:18px 28px}
.brand{display:flex;align-items:center;gap:14px;font-family:var(--head);font-weight:800;font-size:22px;letter-spacing:-.01em}
.mark{width:24px;height:34px;border-radius:7px;background:linear-gradient(160deg,#a3aeff,#6473f6);box-shadow:0 4px 0 var(--blue-edge),0 10px 16px rgba(0,0,0,.4);position:relative;transform:rotate(-7deg)}
.mark::after{content:"";position:absolute;left:9px;top:11px;border-left:9px solid #fff;border-top:6px solid transparent;border-bottom:6px solid transparent}
.status{display:flex;gap:10px;flex-wrap:wrap}
.pill{display:flex;align-items:center;gap:8px;font-size:13px;font-weight:500;color:var(--muted);padding:6px 12px;border-radius:99px;background:var(--slab);box-shadow:var(--hi),0 3px 0 var(--edge)}
.pill i{width:8px;height:8px;border-radius:50%;background:var(--bad)}
.pill.on{color:var(--text)}.pill.on i{background:var(--ok)}

main{max-width:1180px;margin:0 auto;padding:18px 22px 170px;display:grid;gap:36px}
.panel{background:linear-gradient(180deg,#242946,#1d2136);border:1px solid rgba(255,255,255,.05);border-radius:24px;padding:26px;box-shadow:var(--hi),0 7px 0 var(--edge),0 30px 50px rgba(0,0,0,.35)}
h2{display:flex;align-items:center;gap:12px;font-family:var(--head);font-weight:700;font-size:24px;letter-spacing:-.01em}
.step{width:30px;height:30px;border-radius:50%;display:grid;place-items:center;background:var(--slab2);box-shadow:var(--hi),0 3px 0 var(--edge);font-size:15px;font-weight:800;color:var(--yellow)}
.sub{color:var(--muted);margin:8px 0 22px;max-width:62ch}

input[type=text],select{background:#11142a;border:1px solid rgba(255,255,255,.07);color:var(--text);border-radius:12px;padding:10px 14px;font:inherit;box-shadow:inset 0 2px 6px rgba(0,0,0,.45)}
input[type=text]::placeholder{color:#6d7396}
select option{background:#171a2e}

.btn,.chip{cursor:pointer;border:0;font-family:var(--head);font-weight:700;transition:transform .12s,box-shadow .12s,opacity .15s}
.btn{padding:11px 20px;border-radius:14px;font-size:15px;color:#0b0e2a;background:linear-gradient(180deg,#95a2ff,#6b7bff);box-shadow:0 4px 0 var(--blue-edge),0 12px 20px rgba(107,123,255,.25)}
.btn:hover{transform:translateY(-1px);box-shadow:0 5px 0 var(--blue-edge),0 14px 22px rgba(107,123,255,.3)}
.btn:active{transform:translateY(4px);box-shadow:0 0 0 var(--blue-edge)}
.btn.ghost{color:var(--text);background:var(--slab2);box-shadow:var(--hi),0 4px 0 var(--edge)}
.btn.ghost:hover{box-shadow:var(--hi),0 5px 0 var(--edge)}
.btn.ghost:active{box-shadow:var(--hi),0 0 0 var(--edge)}
.btn.rose{color:#2d0813;background:linear-gradient(180deg,#ff8c9d,#ff5e78);box-shadow:0 4px 0 #b3344b,0 12px 20px rgba(255,94,120,.22)}
.btn.rose:hover{box-shadow:0 5px 0 #b3344b,0 14px 22px rgba(255,94,120,.28)}
.btn.rose:active{box-shadow:0 0 0 #b3344b}
.btn:disabled{opacity:.4;cursor:not-allowed;transform:translateY(0);pointer-events:none}

.controls{display:flex;flex-wrap:wrap;gap:16px 24px;align-items:center;justify-content:space-between}
.cats{display:flex;flex-wrap:wrap;gap:10px}
.chip{padding:9px 15px;border-radius:12px;font-size:14px;color:var(--text);background:var(--slab2);box-shadow:var(--hi),0 3px 0 var(--edge)}
.chip:hover{transform:translateY(-1px)}
.chip[aria-pressed=true]{color:#0b0e2a;background:linear-gradient(180deg,#95a2ff,#6b7bff);box-shadow:0 3px 0 var(--blue-edge);transform:translateY(2px)}
.find{display:flex;gap:10px;align-items:center}
.find input{width:190px}
.find .btn{padding:9px 16px;font-size:14px}

.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:24px;margin-top:26px}
.empty{grid-column:1/-1;color:var(--muted);padding:34px 0;text-align:center}
.card{border-radius:16px;overflow:hidden;background:var(--slab2);cursor:pointer;box-shadow:var(--hi),0 5px 0 var(--edge),0 16px 26px rgba(0,0,0,.3);transition:transform .12s ease-out,box-shadow .2s}
.card:hover{box-shadow:var(--hi),0 5px 0 var(--edge),0 22px 34px rgba(0,0,0,.4)}
.thumb{position:relative;aspect-ratio:16/9;background:#11142a}
.thumb img{width:100%;height:100%;object-fit:cover;display:block}
.rank{position:absolute;left:10px;top:10px;font-family:var(--head);font-weight:800;font-size:12px;padding:3px 9px;border-radius:8px;background:rgba(11,13,27,.85)}
.views{position:absolute;right:10px;bottom:10px;font-family:var(--head);font-weight:800;font-size:12px;padding:3px 9px;border-radius:8px;color:#2a2000;background:var(--yellow);box-shadow:0 2px 0 #a98613}
.cbody{padding:14px 16px 16px}
.ctitle{font-weight:600;line-height:1.35;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;min-height:2.7em}
.cmeta{display:flex;justify-content:space-between;gap:10px;margin-top:10px;color:var(--muted);font-size:13px}
.cmeta .ch{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.cmeta .dt{flex:none}

#drop{position:relative;border-radius:18px;padding:46px 20px;text-align:center;cursor:pointer;background:#11142a;box-shadow:inset 0 5px 14px rgba(0,0,0,.5),0 1px 0 rgba(255,255,255,.06);transition:box-shadow .2s,background .2s}
#drop::before,#drop::after{content:"";position:absolute;left:18px;right:18px;height:7px;border-radius:2px;background:repeating-linear-gradient(90deg,#272c47 0 12px,transparent 12px 26px)}
#drop::before{top:12px}#drop::after{bottom:12px}
#drop:hover,#drop.over{background:#141838;box-shadow:inset 0 5px 14px rgba(0,0,0,.5),0 0 0 2px var(--blue)}
#drop svg{width:34px;height:34px;color:var(--blue);margin-bottom:8px}
#drop .big{font-family:var(--head);font-weight:700;font-size:19px}
#drop .small{color:var(--muted);margin-top:2px}
.row{display:flex;flex-wrap:wrap;gap:14px;align-items:center}
.range{display:flex;align-items:center;gap:12px;color:var(--muted)}
.range b{font-family:var(--head);color:var(--text);min-width:1.4em;text-align:center;font-size:18px}
input[type=range]{accent-color:var(--blue);width:170px}
.prog{margin-top:22px;display:none}
.track{height:14px;border-radius:99px;background:#11142a;box-shadow:inset 0 2px 5px rgba(0,0,0,.55);overflow:hidden}
.fill{height:100%;width:0;border-radius:99px;background:linear-gradient(90deg,var(--blue),var(--ok),var(--blue));background-size:200% 100%;animation:flow 2.4s linear infinite;transition:width .5s;box-shadow:0 0 0 1px rgba(255,255,255,.1) inset}
@keyframes flow{to{background-position:-200% 0}}
#stage{margin-top:10px;color:var(--muted)}

.clips{grid-template-columns:repeat(auto-fill,minmax(200px,1fr))}
.clip{border-radius:18px;overflow:hidden;background:var(--slab2);box-shadow:var(--hi),0 6px 0 var(--edge),0 22px 34px rgba(0,0,0,.4);transition:transform .12s ease-out,opacity .25s,filter .25s}
.clip video{width:100%;aspect-ratio:9/16;object-fit:cover;display:block;background:#000}
.clip .cbody{display:grid;gap:10px;padding:12px 14px 14px}
.clip .ccap{color:var(--muted);font-size:14px;line-height:1.35;max-height:3.9em;overflow:hidden}
.clip .btn{padding:8px 12px;font-size:13px}
.clip.off{opacity:.3;filter:grayscale(1);box-shadow:var(--hi),0 2px 0 var(--edge)}
#result{margin-top:20px;display:grid;gap:6px}
#result a{color:var(--ok)}

#bar{position:fixed;left:50%;bottom:18px;transform:translateX(-50%);width:min(1100px,calc(100% - 28px));z-index:20;padding:14px 18px;border-radius:20px;display:none;align-items:center;gap:14px;flex-wrap:wrap;background:linear-gradient(180deg,#2a2f4d,#21253f);box-shadow:var(--hi),0 6px 0 var(--edge),0 24px 44px rgba(0,0,0,.5)}
#kept{font-family:var(--head);font-weight:800;font-size:17px;margin-right:auto}
.rights{display:flex;align-items:center;gap:9px;color:var(--muted);font-size:14px;line-height:1.25;max-width:330px}
.rights input{accent-color:#ff5e78;width:18px;height:18px;flex:none}

#modal{position:fixed;inset:0;z-index:50;background:rgba(8,9,20,.82);backdrop-filter:blur(8px);display:none;align-items:center;justify-content:center;padding:20px}
#modal .box{width:min(960px,100%);border-radius:20px;overflow:hidden;background:var(--slab);box-shadow:var(--hi),0 7px 0 var(--edge),0 40px 80px rgba(0,0,0,.6)}
#modal iframe{width:100%;aspect-ratio:16/9;border:0;display:block;background:#000}
#modal .meta{display:flex;justify-content:space-between;gap:16px;padding:14px 18px;align-items:center;font-weight:600}
#modal a{color:var(--blue);white-space:nowrap}
#toasts{position:fixed;right:20px;top:20px;z-index:60;display:grid;gap:12px}
.toast{padding:12px 16px;border-radius:14px;background:var(--slab2);border-left:5px solid var(--blue);max-width:380px;box-shadow:var(--hi),0 4px 0 var(--edge),0 18px 30px rgba(0,0,0,.4)}
.toast.bad{border-left-color:var(--bad)}

@media(max-width:640px){header{padding:14px 16px}main{padding:10px 14px 190px}.panel{padding:20px 16px}.find,.find input{width:100%}.find{order:2}#bar{bottom:10px}}
@media(prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
</style>
</head>
<body>
<header>
  <div class="brand"><div class="mark"></div>Shorts Studio</div>
  <div class="status">
    <div class="pill" id="cGemini"><i></i>Gemini key</div>
    <div class="pill" id="cYoutube"><i></i>YouTube key</div>
    <div class="pill" id="cUpload"><i></i>Upload login</div>
  </div>
</header>

<main>
  <section class="panel">
    <h2><span class="step">1</span>Find videos</h2>
    <p class="sub">See what is getting the most views this fortnight. Pick a category, or look up one channel. Click a video to watch it here.</p>
    <div class="controls">
      <div class="cats" id="cats" role="group" aria-label="Category">
        <button class="chip" data-cat="" aria-pressed="true">Trending</button>
        <button class="chip" data-cat="streamers" aria-pressed="false">Streamers</button>
        <button class="chip" data-cat="gaming" aria-pressed="false">Gaming</button>
        <button class="chip" data-cat="sports" aria-pressed="false">Sports</button>
        <button class="chip" data-cat="music" aria-pressed="false">Music</button>
        <button class="chip" data-cat="fitness" aria-pressed="false">Fitness</button>
        <button class="chip" data-cat="comedy" aria-pressed="false">Comedy</button>
        <button class="chip" data-cat="entertainment" aria-pressed="false">Entertainment</button>
        <button class="chip" data-cat="tech" aria-pressed="false">Tech</button>
      </div>
      <div class="find">
        <input type="text" id="channel" placeholder="Channel, like @name" aria-label="Channel handle">
        <button class="btn" id="scan">Scan</button>
      </div>
    </div>
    <div class="grid" id="radar"><div class="empty">Choose a category or look up a channel.</div></div>
  </section>

  <section class="panel">
    <h2><span class="step">2</span>Make shorts</h2>
    <p class="sub">Add a long video you own or have permission to use. The AI picks the best moments and cuts them into vertical shorts.</p>
    <div id="drop" tabindex="0" role="button" aria-label="Choose a video file">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 16V4"/><path d="m7 9 5-5 5 5"/><path d="M5 20h14"/></svg>
      <div class="big" id="dropText">Drop a video here</div>
      <div class="small" id="dropSub">or click to choose a file</div>
      <input type="file" id="file" accept="video/*" hidden>
    </div>
    <div class="row" style="margin-top:18px">
      <div class="range">How many shorts <input type="range" id="count" min="1" max="10" value="3" aria-label="Number of shorts"><b id="countV">3</b></div>
      <button class="btn" id="go" disabled style="margin-left:auto">Generate shorts</button>
    </div>
    <div class="prog" id="prog">
      <div class="track"><div class="fill" id="fill"></div></div>
      <div id="stage"></div>
    </div>
  </section>

  <section class="panel" id="clipsPanel" style="display:none">
    <h2><span class="step">3</span>Review your shorts</h2>
    <p class="sub">Watch each one. Remove any you do not like, then download or upload the rest.</p>
    <div class="grid clips" id="clips"></div>
    <div id="result"></div>
  </section>
</main>

<div id="bar">
  <div id="kept">0 shorts kept</div>
  <button class="btn ghost" id="dl">Download zip</button>
  <select id="privacy" aria-label="Privacy"><option value="private">Private</option><option value="unlisted">Unlisted</option><option value="public">Public</option></select>
  <label class="rights"><input type="checkbox" id="rights"> I own this footage or have permission to post it</label>
  <button class="btn rose" id="up" disabled>Upload to YouTube</button>
</div>

<div id="modal"><div class="box">
  <iframe id="player" allow="autoplay; encrypted-media; fullscreen" allowfullscreen title="Video player"></iframe>
  <div class="meta"><span id="mTitle"></span><a id="mLink" target="_blank" rel="noopener">Open on YouTube</a></div>
</div></div>
<div id="toasts"></div>

<script>
const $ = s => document.querySelector(s);
const fmt = n => new Intl.NumberFormat('en', {notation: 'compact'}).format(n);
function el(tag, props = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k === 'class') e.className = v;
    else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
    else e.setAttribute(k, v);
  }
  for (const kid of kids) e.append(kid);
  return e;
}
function toast(msg, bad) {
  const t = el('div', {class: 'toast' + (bad ? ' bad' : '')}, msg);
  $('#toasts').append(t);
  setTimeout(() => t.remove(), 6500);
}
const canTilt = matchMedia('(hover:hover) and (prefers-reduced-motion:no-preference)').matches;
function tilt(node, max) {
  if (!canTilt) return node;
  node.addEventListener('pointermove', e => {
    const r = node.getBoundingClientRect();
    const x = (e.clientX - r.left) / r.width - .5, y = (e.clientY - r.top) / r.height - .5;
    node.style.transform = 'perspective(900px) rotateX(' + (-y * max).toFixed(2) + 'deg) rotateY(' + (x * max).toFixed(2) + 'deg) translateY(-4px)';
  });
  node.addEventListener('pointerleave', () => { node.style.transform = ''; });
  return node;
}
let currentJob = null, chosen = null, activeCat = '';

fetch('/api/status').then(r => r.json()).then(s => {
  $('#cGemini').classList.toggle('on', s.gemini);
  $('#cYoutube').classList.toggle('on', s.youtube);
  $('#cUpload').classList.toggle('on', s.upload);
  if (s.youtube) scan();
  else $('#radar').replaceChildren(el('div', {class: 'empty'}, 'Add youtube_key.txt next to dashboard.py to see videos here.'));
});

/* ---- 1 find videos ---- */
function setCat(cat) {
  activeCat = cat;
  document.querySelectorAll('.chip').forEach(c => c.setAttribute('aria-pressed', String(c.dataset.cat === cat)));
}
document.querySelectorAll('.chip').forEach(c => c.addEventListener('click', () => {
  setCat(c.dataset.cat);
  $('#channel').value = '';
  scan();
}));
$('#scan').addEventListener('click', scan);
$('#channel').addEventListener('keydown', e => { if (e.key === 'Enter') scan(); });

async function scan() {
  const channel = $('#channel').value.trim();
  if (channel) document.querySelectorAll('.chip').forEach(c => c.setAttribute('aria-pressed', 'false'));
  const btn = $('#scan');
  btn.disabled = true;
  $('#radar').replaceChildren(el('div', {class: 'empty'}, 'Loading videos...'));
  try {
    const q = new URLSearchParams({channel: channel, category: activeCat});
    const r = await fetch('/api/trending?' + q);
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || 'Request failed');
    if (!d.videos.length) { $('#radar').replaceChildren(el('div', {class: 'empty'}, 'No videos found. Try another category.')); return; }
    $('#radar').replaceChildren(...d.videos.map((v, i) => card(v, i + 1)));
  } catch (e) {
    $('#radar').replaceChildren(el('div', {class: 'empty'}, 'Could not load videos.'));
    toast(e.message, true);
  } finally { btn.disabled = false; }
}
function card(v, rank) {
  const thumb = el('div', {class: 'thumb'},
    el('img', {src: v.thumb, loading: 'lazy', alt: ''}),
    el('div', {class: 'rank'}, String(rank)),
    el('div', {class: 'views'}, fmt(v.views) + ' views'));
  const body = el('div', {class: 'cbody'},
    el('div', {class: 'ctitle'}, v.title),
    el('div', {class: 'cmeta'}, el('span', {class: 'ch'}, v.channel), el('span', {class: 'dt'}, v.date)));
  const node = el('div', {class: 'card', tabindex: '0', role: 'button', onclick: () => openPlayer(v)}, thumb, body);
  node.addEventListener('keydown', e => { if (e.key === 'Enter') openPlayer(v); });
  return tilt(node, 7);
}
function openPlayer(v) {
  $('#player').src = 'https://www.youtube.com/embed/' + v.id + '?autoplay=1&rel=0';
  $('#mTitle').textContent = v.title;
  $('#mLink').href = 'https://youtu.be/' + v.id;
  $('#modal').style.display = 'flex';
}
function closePlayer() { $('#modal').style.display = 'none'; $('#player').src = ''; }
$('#modal').addEventListener('click', e => { if (e.target.id === 'modal') closePlayer(); });
document.addEventListener('keydown', e => { if (e.key === 'Escape') closePlayer(); });

/* ---- 2 make shorts ---- */
const drop = $('#drop'), fileInput = $('#file');
drop.addEventListener('click', () => fileInput.click());
drop.addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); fileInput.click(); } });
['dragenter', 'dragover'].forEach(ev => drop.addEventListener(ev, e => { e.preventDefault(); drop.classList.add('over'); }));
['dragleave', 'drop'].forEach(ev => drop.addEventListener(ev, e => { e.preventDefault(); drop.classList.remove('over'); }));
drop.addEventListener('drop', e => setFile(e.dataTransfer.files[0]));
fileInput.addEventListener('change', () => setFile(fileInput.files[0]));
$('#count').addEventListener('input', e => $('#countV').textContent = e.target.value);
function setFile(f) {
  if (!f) return;
  if (!f.type.startsWith('video/') && !/\.(mp4|mov|mkv|webm|avi)$/i.test(f.name)) { toast('Choose a video file (mp4, mov, mkv, webm or avi).', true); return; }
  chosen = f;
  $('#dropText').textContent = f.name;
  $('#dropSub').textContent = (f.size / 1048576).toFixed(1) + ' MB. Click to choose a different file.';
  $('#go').disabled = false;
}
function setProgress(p, text) {
  $('#prog').style.display = 'block';
  $('#fill').style.width = p + '%';
  $('#stage').textContent = text;
}
function postVideo(fd, onProgress) {
  return new Promise((resolve, reject) => {
    const x = new XMLHttpRequest();
    x.open('POST', '/api/jobs');
    x.upload.onprogress = e => { if (e.lengthComputable) onProgress(e.loaded / e.total); };
    x.onload = () => {
      let d = {};
      try { d = JSON.parse(x.responseText); } catch (e) {}
      x.status < 300 ? resolve(d) : reject(new Error(d.error || 'Upload failed'));
    };
    x.onerror = () => reject(new Error('Network error. Is dashboard.py still running?'));
    x.send(fd);
  });
}
$('#go').addEventListener('click', async () => {
  $('#go').disabled = true;
  $('#clips').replaceChildren();
  $('#clipsPanel').style.display = 'none';
  $('#bar').style.display = 'none';
  $('#result').replaceChildren();
  try {
    const fd = new FormData();
    fd.append('video', chosen);
    fd.append('count', $('#count').value);
    setProgress(0, 'Loading the video into the app...');
    const job = await postVideo(fd, f => setProgress(Math.round(f * 6), 'Loading the video into the app... ' + Math.round(f * 100) + '%'));
    currentJob = job.id;
    await poll(job.id);
  } catch (e) { toast(e.message, true); }
  $('#go').disabled = false;
});
async function poll(id) {
  while (true) {
    const r = await fetch('/api/jobs/' + id);
    if (!r.ok) throw new Error('Lost the job. Restart dashboard.py and try again.');
    const j = await r.json();
    setProgress(j.progress, j.stage);
    renderClips(j);
    if (j.status === 'done') { toast('Your shorts are ready.'); return; }
    if (j.status === 'error') { toast(j.error || 'Something went wrong.', true); return; }
    await new Promise(res => setTimeout(res, 2000));
  }
}

/* ---- 3 review ---- */
function renderClips(j) {
  if (!j.clips.length) return;
  $('#clipsPanel').style.display = 'block';
  const wrap = $('#clips');
  for (const c of j.clips) {
    if (!document.getElementById('c-' + c.id)) wrap.append(build(c));
  }
  updateBar();
}
function build(c) {
  const btn = el('button', {class: 'btn ghost'}, 'Remove');
  const node = el('div', {class: 'clip', id: 'c-' + c.id},
    el('video', {src: '/clips/' + currentJob + '/' + c.file, controls: '', preload: 'metadata', playsinline: ''}),
    el('div', {class: 'cbody'},
      el('div', {class: 'ctitle'}, c.title),
      el('div', {class: 'ccap'}, c.caption),
      btn));
  btn.addEventListener('click', async () => {
    const r = await fetch('/api/jobs/' + currentJob + '/clips/' + c.id + '/toggle', {method: 'POST'});
    if (!r.ok) { toast('Could not update the short. Try again.', true); return; }
    const d = await r.json();
    node.classList.toggle('off', d.removed);
    btn.textContent = d.removed ? 'Restore' : 'Remove';
    updateBar();
  });
  return tilt(node, 5);
}
function keptCount() { return document.querySelectorAll('.clip:not(.off)').length; }
function updateBar() {
  const n = keptCount();
  $('#bar').style.display = 'flex';
  $('#kept').textContent = n + (n === 1 ? ' short kept' : ' shorts kept');
  $('#dl').disabled = n === 0;
  $('#up').disabled = n === 0 || !$('#rights').checked;
}
$('#rights').addEventListener('change', updateBar);
$('#dl').addEventListener('click', () => { window.location = '/api/jobs/' + currentJob + '/download'; });
$('#up').addEventListener('click', async () => {
  const btn = $('#up');
  btn.disabled = true;
  btn.textContent = 'Uploading...';
  toast('Uploading. The first time, a Google sign-in window opens.');
  try {
    const r = await fetch('/api/jobs/' + currentJob + '/youtube', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({confirm: $('#rights').checked, privacy: $('#privacy').value})
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || 'Upload failed');
    $('#result').replaceChildren(...d.links.map(l => el('div', {}, 'Uploaded: ', el('a', {href: l.url, target: '_blank', rel: 'noopener'}, l.title))));
    toast('Uploaded to YouTube.');
  } catch (e) { toast(e.message, true); }
  btn.textContent = 'Upload to YouTube';
  updateBar();
});
</script>
</body>
</html>
"""

if __name__ == "__main__":
    print("Open http://127.0.0.1:5000 in your browser")
    app.run(host="127.0.0.1", port=5000, debug=False)