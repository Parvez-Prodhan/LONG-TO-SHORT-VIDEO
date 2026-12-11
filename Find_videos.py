import json
from urllib.parse import urlencode
from urllib.request import urlopen

KEY = open("youtube_key.txt").read().strip()
CHANNEL = "@PUT_LACY_HANDLE_HERE"

def api(endpoint, **params):
    params["key"] = KEY
    url = f"https://www.googleapis.com/youtube/v3/{endpoint}?{urlencode(params)}"
    with urlopen(url) as response:
        return json.load(response)

channel = api("channels", part="contentDetails", forHandle=CHANNEL)
if not channel.get("items"):
    raise SystemExit("Channel not found. Check the handle.")
uploads = channel["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]

items = api("playlistItems", part="contentDetails",
            playlistId=uploads, maxResults=20)["items"]
ids = ",".join(item["contentDetails"]["videoId"] for item in items)

videos = api("videos", part="snippet,statistics", id=ids)["items"]
videos.sort(key=lambda v: int(v["statistics"].get("viewCount", 0)), reverse=True)

for v in videos:
    views = int(v["statistics"].get("viewCount", 0))
    date = v["snippet"]["publishedAt"][:10]
    print(f"{views:>10,} views | {date} | {v['snippet']['title']}")
    print(f"             https://youtu.be/{v['id']}\n")