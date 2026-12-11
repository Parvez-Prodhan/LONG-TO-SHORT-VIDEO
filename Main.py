API_KEY = open("key.txt").read().strip()
NUM_SHORTS = 3
MODEL = "gemini-3.5-flash-lite"

import glob, json, os, subprocess, time
from google import genai

client = genai.Client(api_key=API_KEY)
os.makedirs("shorts", exist_ok=True)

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

def make_shorts(path):
    name = os.path.splitext(os.path.basename(path))[0]
    done = f"shorts/{name}.done"
    if os.path.exists(done):
        return

    duration = get_duration(path)
    length = f"{int(duration // 60):02d}:{int(duration % 60):02d}"

    print(f"Uploading {path}...")
    video = client.files.upload(file=path)
    while video.state.name == "PROCESSING":
        time.sleep(3)
        video = client.files.get(name=video.name)
    if video.state.name == "FAILED":
        print("Gemini could not process this video.")
        return

    prompt = f"""Pick the {NUM_SHORTS} best moments where the streamer Lacy is the main
focus for the whole clip (big reactions, funny or surprising moments).
Do not pick moments that show him in a negative light or could mislead.
Each clip must be 15-45 seconds. The video is {length} long (MM:SS).
Return only JSON:
[{{"start": "MM:SS", "end": "MM:SS", "caption": "short caption naming Lacy"}}]"""

    resp = client.models.generate_content(
        model=MODEL,
        contents=[video, prompt],
        config={"response_mime_type": "application/json"},
    )

    for i, c in enumerate(json.loads(resp.text), 1):
        start = to_seconds(c["start"])
        end = min(to_seconds(c["end"]), duration)
        if start >= duration or end <= start:
            print(f"Skipped clip {i}: bad times")
            continue

        out = f"shorts/{name}_{i}.mp4"
        subprocess.run([
            "ffmpeg", "-y", "-ss", str(start), "-to", str(end), "-i", path,
            "-vf", "crop=ih*9/16:ih,scale=1080:1920", out,
        ], check=True)

        with open(f"shorts/{name}_{i}.txt", "w", encoding="utf-8") as f:
            f.write(f"{c['caption']} #Lacy")
        print(f"Saved {out}")

    open(done, "w").close()

for path in glob.glob("input_videos/*.mp4"):
    make_shorts(path)