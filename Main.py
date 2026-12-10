API_KEY = open("key.txt").read().strip()
VIDEO = "input_videos/sample.mp4.mp4"
NUM_SHORTS = 3
MODEL = "gemini-3.5-flash-lite"

import json, os, subprocess, time
from google import genai

def to_seconds(t):
    """Turns "01:30" or "00:01:30" into 90."""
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

duration = get_duration(VIDEO)
length = f"{int(duration // 60):02d}:{int(duration % 60):02d}"
print(f"Video length: {length}")

client = genai.Client(api_key=API_KEY)

print("Uploading video...")
video = client.files.upload(file=VIDEO)
while video.state.name == "PROCESSING":
    time.sleep(3)
    video = client.files.get(name=video.name)
if video.state.name == "FAILED":
    raise SystemExit("Gemini could not process the video.")

prompt = f"""Watch this video and pick the {NUM_SHORTS} best moments for short clips
(funny, surprising, emotional or especially useful). Each clip must be 20-60 seconds
and start and end at natural points. The video is {length} long (MM:SS),
so no timestamp may be later than that. Return only JSON:
[{{"start": "MM:SS", "end": "MM:SS", "title": "short title"}}]"""

resp = client.models.generate_content(
    model=MODEL,
    contents=[video, prompt],
    config={"response_mime_type": "application/json"},
)
clips = json.loads(resp.text)

os.makedirs("shorts", exist_ok=True)
for i, c in enumerate(clips, 1):
    out = f"shorts/short_{i}.mp4"
    start = to_seconds(c["start"])
    end = min(to_seconds(c["end"]), duration)

    if start >= duration or end <= start:
        print(f"Skipped clip {i}: bad times {c['start']} to {c['end']}")
        continue

    subprocess.run([
        "ffmpeg", "-y", "-ss", str(start), "-to", str(end),
        "-i", VIDEO,
        "-vf", "crop=ih*9/16:ih,scale=1080:1920",
        out,
    ], check=True)
    print(f"Saved {out}: {c['title']}")