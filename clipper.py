"""NoSkip auto-clipper.

Every run: finds Twitch clips that are taking off for the streamers in config.json,
cuts the best 8-12 seconds, renders a captioned 9:16 Short and sends it to Discord (or Telegram).
Keys come from GitHub Secrets (never put them in this file).
"""
import datetime as dt
import json
import os
import re
import subprocess
import sys
import traceback

import numpy as np
import requests

CID = os.environ["TWITCH_CLIENT_ID"]
CSEC = os.environ["TWITCH_CLIENT_SECRET"]
TG = os.environ.get("TELEGRAM_TOKEN", "")
CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")
DISCORD = os.environ.get("DISCORD_WEBHOOK", "")
CFG = json.load(open("config.json"))
STATE_FILE = "state.json"
WORK = "/tmp/clipper"
FONTS = os.path.abspath("fonts")
W, H = 1080, 1920
os.makedirs(WORK, exist_ok=True)


def sh(cmd):
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


# ---------------- Twitch ----------------
def twitch_token():
    r = requests.post("https://id.twitch.tv/oauth2/token", timeout=30, params={
        "client_id": CID, "client_secret": CSEC, "grant_type": "client_credentials"})
    r.raise_for_status()
    return r.json()["access_token"]


def helix(tok, path, params):
    r = requests.get("https://api.twitch.tv/helix/" + path, params=params, timeout=30,
                     headers={"Client-Id": CID, "Authorization": f"Bearer {tok}"})
    r.raise_for_status()
    return r.json()["data"]


def chunks(xs, n=100):
    for i in range(0, len(xs), n):
        yield xs[i:i + n]


def watch_list():
    """login -> its tier settings from config.json."""
    out = {}
    for tier in CFG.get("tiers", {}).values():
        for login in tier["logins"]:
            out[login.lower()] = tier
    return out


def find_candidates(tok, seen):
    now = dt.datetime.now(dt.timezone.utc)
    since = (now - dt.timedelta(hours=CFG.get("lookback_hours", 3))).strftime("%Y-%m-%dT%H:%M:%SZ")
    wl = watch_list()
    users, live = [], {}
    for batch in chunks(list(wl)):
        users += helix(tok, "users", [("login", l) for l in batch])
        for s in helix(tok, "streams", [("user_login", l) for l in batch] + [("first", "100")]):
            live[s["user_login"].lower()] = s["viewer_count"]
    max_age = CFG.get("max_age_min", 60)

    def add(c, rule, login, name, cands):
        if c["id"] in seen or c["view_count"] < rule["min_views"]:
            return
        made = dt.datetime.fromisoformat(c["created_at"].replace("Z", "+00:00"))
        age_min = max(1.0, (now - made).total_seconds() / 60)
        vpm = c["view_count"] / age_min                    # views per minute since the clip was made
        if age_min > max_age or vpm < rule["min_views_per_min"]:
            return
        viewers = live.get(login) or c.get("_viewers") or 0
        # rank by speed, adjusted for audience size: a fast clip on a small stream can beat a slow one on a giant
        score = vpm / max(1.0, viewers / 10000) ** 0.5
        c.update(_age=age_min, _vpm=vpm, _score=score, _login=login, _name=name, _live=login in live)
        cands.append(c)

    cands = []
    # every streamer on the list: clips made in the lookback window
    for u in users:
        login = u["login"].lower()
        for c in helix(tok, "clips", {"broadcaster_id": u["id"], "started_at": since, "first": "20"}):
            add(c, wl[login], login, u["display_name"], cands)
    # whole categories (e.g. Fortnite): the biggest clips from anyone streaming it
    for cat in CFG.get("categories", []):
        games = helix(tok, "games", {"name": cat["name"]})
        if not games:
            continue
        for c in helix(tok, "clips", {"game_id": games[0]["id"], "started_at": since, "first": "50"}):
            login = c["broadcaster_name"].lower().replace(" ", "")
            add(c, cat, login, c["broadcaster_name"], cands)
    # de-duplicate (a clip can appear twice) and rank by how fast it's taking off
    uniq = {c["id"]: c for c in cands}
    return sorted(uniq.values(), key=lambda c: c["_score"], reverse=True)


# ---------------- picking the best seconds ----------------
def loudest_moment(wav):
    import wave
    with wave.open(wav) as f:
        sr = f.getframerate()
        a = np.frombuffer(f.readframes(f.getnframes()), np.int16).astype(np.float32)
    hop = sr // 10
    rms = np.array([np.sqrt(np.mean(a[i:i + hop] ** 2) + 1e-9) for i in range(0, len(a) - hop, hop)])
    if len(rms) < 30:
        return len(a) / sr / 2
    sm = np.convolve(rms, np.ones(8) / 8, mode="same")
    sm[:20] = 0                                           # ignore the first 2 s
    return float(np.argmax(sm)) / 10


def transcribe(path):
    from faster_whisper import WhisperModel
    model = WhisperModel(CFG.get("whisper_model", "small.en"), device="cpu", compute_type="int8")
    segs, _ = model.transcribe(path, word_timestamps=True, vad_filter=True)
    return [{"w": w.word.strip(), "s": w.start, "e": w.end} for s in segs for w in (s.words or []) if w.word.strip()]


def pick_window(dur, peak, words):
    lo, hi = CFG.get("min_len", 8), CFG.get("max_len", 12)
    start, end = max(0.0, peak - 6.5), min(dur, peak + 4.0)
    if end - start < lo:
        start = max(0.0, end - lo)
    # snap to word edges so we never cut someone off mid-word
    before = [w for w in words if w["s"] <= start + 0.3]
    if before and start - before[-1]["s"] < 1.0:
        start = max(0.0, before[-1]["s"] - 0.1)
    inside = [w for w in words if start < w["e"] <= end + 1.0]
    if inside:
        end = min(dur, max(end, inside[-1]["e"] + 0.25))
    end = min(end, start + hi)
    return start, end


# ---------------- render ----------------
def clean_hook(title, name):
    t = re.sub(r"[^\w\s'!?.,&@#%-]", "", title).strip()
    t = re.sub(r"\s+", " ", t)
    if len(t) < 4:
        t = f"{name} can't believe this"
    if len(t) > 46:
        t = t[:44].rsplit(" ", 1)[0] + "..."
    return t


def ass_time(t):
    t = max(0.0, t)
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"


def write_ass(path, hook, words, start, end):
    lines = [f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Hook,Poppins,70,&H00000000,&H00000000,&H00FFFFFF,&H00FFFFFF,1,0,0,0,100,100,0,0,3,22,0,5,90,90,0,1
Style: Cap,Anton,104,&H00FFFFFF,&H00FFFFFF,&H00000000,&H96000000,0,0,0,0,100,100,1,0,1,7,3,5,60,60,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""]
    d = end - start
    hook_txt = hook.replace("\\", "")
    lines.append(f"Dialogue: 2,{ass_time(0)},{ass_time(d)},Hook,,0,0,0,,"
                 f"{{\\pos(540,360)\\fscx115\\fscy115\\t(0,180,\\fscx100\\fscy100)}}{hook_txt}")
    ws = [w for w in words if w["e"] > start and w["s"] < end]
    chunks, cur = [], []
    for w in ws:
        cur.append(w)
        if len(cur) >= 2 or re.search(r"[.!?,]$", w["w"]):
            chunks.append(cur)
            cur = []
    if cur:
        chunks.append(cur)
    for i, ch in enumerate(chunks):
        s = ch[0]["s"] - start
        e = (chunks[i + 1][0]["s"] - start) if i + 1 < len(chunks) else d
        txt = " ".join(re.sub(r"[^\w'?!%$-]", "", w["w"]) for w in ch).upper().strip()
        if not txt:
            continue
        col = "\\c&H0000E5FF&" if i % 3 == 1 else ""        # every third chunk in yellow
        lines.append(f"Dialogue: 1,{ass_time(s)},{ass_time(min(e, s + 2.5))},Cap,,0,0,0,,"
                     f"{{\\pos(540,1430){col}\\fscx80\\fscy80\\t(0,90,\\fscx105\\fscy105)\\t(90,160,\\fscx100\\fscy100)}}{txt}")
    open(path, "w", encoding="utf-8").write("\n".join(lines) + "\n")


def render(raw, start, end, ass, out):
    d = end - start
    vf = (f"[0:v]split=2[a][b];"
          f"[a]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=24:2,eq=brightness=-0.12[bg];"
          f"[b]scale={W}:-2[fg];"
          f"[bg][fg]overlay=(W-w)/2:(H-h)/2-40,ass={ass}:fontsdir={FONTS},format=yuv420p[v]")
    sh(["ffmpeg", "-y", "-ss", f"{start:.2f}", "-t", f"{d:.2f}", "-i", raw,
        "-filter_complex", vf, "-map", "[v]", "-map", "0:a?",
        "-af", "loudnorm=I=-14:TP=-1.5:LRA=11", "-r", "30",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-maxrate", "4500k", "-bufsize", "9000k", "-c:a", "aac", "-b:a", "160k",
        "-movflags", "+faststart", out])


# ---------------- sending (Discord webhook, or Telegram) ----------------
def send(video, c):
    tags = " ".join(f"#{t}" for t in [c["_login"], "streamer", "twitch"])
    cap = (f"🔥 {c['_name']}: {c['title']}\n"
           f"{c['view_count']:,} clip views in {c['_age']:.0f} min ({c['_vpm']:.0f}/min)" + (" · LIVE NOW" if c["_live"] else "") + "\n"
           f"{c['url']}\n\n"
           f"Caption idea:\n{c['title']} 😭 {tags}\n"
           f"(Campaign clip? add the campaign tags and #ad at the end.)")
    with open(video, "rb") as f:
        if DISCORD:
            r = requests.post(DISCORD, timeout=120, data={"content": cap[:1900]},
                              files={"file": (os.path.basename(video), f, "video/mp4")})
        else:
            r = requests.post(f"https://api.telegram.org/bot{TG}/sendVideo", timeout=120,
                              data={"chat_id": CHAT, "caption": cap[:1024], "supports_streaming": "true"},
                              files={"video": f})
    r.raise_for_status()


def tg_text(msg):
    if DISCORD:
        requests.post(DISCORD, timeout=30, json={"content": msg[:1900]})
    else:
        requests.post(f"https://api.telegram.org/bot{TG}/sendMessage", timeout=30, data={"chat_id": CHAT, "text": msg[:4000]})


# ---------------- main ----------------
def main():
    state = json.load(open(STATE_FILE)) if os.path.exists(STATE_FILE) else {"seen": []}
    seen = set(state["seen"])
    tok = twitch_token()
    cands = find_candidates(tok, seen)
    print(f"{len(cands)} clips over threshold")
    sent = 0
    for c in cands:
        if sent >= CFG.get("max_per_run", 2):
            break
        seen.add(c["id"])
        try:
            raw = f"{WORK}/{c['id']}.mp4"
            sh(["yt-dlp", "-q", "--no-warnings", "-f", "best[height<=1080]/best", "-o", raw, c["url"]])
            wav = f"{WORK}/{c['id']}.wav"
            sh(["ffmpeg", "-y", "-i", raw, "-ac", "1", "-ar", "16000", wav])
            dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                        "-of", "csv=p=0", raw], capture_output=True, text=True).stdout.strip())
            words = transcribe(wav)
            start, end = pick_window(dur, loudest_moment(wav), words)
            ass = f"{WORK}/{c['id']}.ass"
            write_ass(ass, clean_hook(c["title"], c["_name"]), words, start, end)
            out = f"{WORK}/{c['_login']}_{c['id'][:20]}.mp4"
            render(raw, start, end, ass, out)
            send(out, c)
            sent += 1
            print(f"sent: {c['_name']} | {c['title']} | {c['view_count']} views")
        except Exception as e:
            print("failed:", c.get("url"), e)
            traceback.print_exc()
    state["seen"] = list(seen)[-3000:]
    json.dump(state, open(STATE_FILE, "w"))
    if "--hello" in sys.argv:
        tg_text(f"Auto-clipper is running ✅ Watching {len(watch_list())} streamers + {len(CFG.get('categories', []))} category. {len(cands)} clips over threshold right now.")


if __name__ == "__main__":
    main()
