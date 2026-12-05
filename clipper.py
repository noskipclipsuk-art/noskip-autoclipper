"""NoSkip auto-clipper.

Every run: finds moments lots of Twitch viewers are clipping (and clips taking off) for the streamers in config.json,
cuts the best 8-12 seconds, renders a captioned 9:16 Short and sends it to Discord (or Telegram).
Keys come from GitHub Secrets (never put them in this file).
"""
import datetime as dt
import json
import math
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
try:                                                      # optional: one Discord chat per lane
    WEBHOOKS = json.loads(os.environ.get("DISCORD_WEBHOOKS") or "{}")
except ValueError:
    WEBHOOKS = {}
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
    for name, tier in CFG.get("tiers", {}).items():
        tier["_tier"] = name
        for login in tier["logins"]:
            out[login.lower()] = tier
    return out


def clip_end_key(c):
    """Where in the stream the Clip button was pressed. Clips of the same moment end at about the same point."""
    if c.get("video_id") and c.get("vod_offset") is not None:
        return ("vod", c["video_id"], float(c["vod_offset"]) + float(c.get("duration") or 30))
    made = dt.datetime.fromisoformat(c["created_at"].replace("Z", "+00:00"))
    return ("time", c["broadcaster_id"], made.timestamp())


def group_moments(clips, span=30.0):
    """One group = one moment: clips whose Clip press falls within `span` seconds of the group's FIRST press
    (no chaining, so a busy stream can't merge into one long 'moment')."""
    keyed = sorted(((clip_end_key(c), c) for c in clips), key=lambda kc: (kc[0][0], kc[0][1], kc[0][2]))
    groups, cur = [], []
    for k, c in keyed:
        if cur and (k[0], k[1]) == (cur[0][0][0], cur[0][0][1]) and k[2] - cur[0][0][2] <= span:
            cur.append((k, c))
        else:
            if cur:
                groups.append(cur)
            cur = [(k, c)]
    if cur:
        groups.append(cur)
    return groups


def clippers(group):
    """How many DIFFERENT people clipped this moment (one person clipping 4 times counts once)."""
    return len({c.get("creator_id") or c["id"] for _, c in group})


def moment_id(k):
    return f"{k[0]}:{k[1]}:{int(k[2] // 60)}"            # same stream + same minute = same moment


LIVE_NOW = {}


def find_candidates(tok, seen):
    now = dt.datetime.now(dt.timezone.utc)
    since = (now - dt.timedelta(hours=CFG.get("lookback_hours", 1.5))).strftime("%Y-%m-%dT%H:%M:%SZ")
    wl = watch_list()
    users, live = [], {}
    for batch in chunks(list(wl)):
        users += helix(tok, "users", [("login", l) for l in batch])
        for s in helix(tok, "streams", [("user_login", l) for l in batch] + [("first", "100")]):
            live[s["user_login"].lower()] = s["viewer_count"]
    max_age = CFG.get("max_age_min", 60)
    LIVE_NOW.clear()
    LIVE_NOW.update(live)

    def judge(group, rule, login, name, cands):
        clips = [c for _, c in group]
        k_end = max(k[2] for k, _ in group)
        mid = moment_id(group[-1][0])
        if mid in seen or any(c["id"] in seen for c in clips):
            return
        made = [dt.datetime.fromisoformat(c["created_at"].replace("Z", "+00:00")) for c in clips]
        age_min = max(1.0, (now - min(made)).total_seconds() / 60)
        if age_min > max_age:
            return
        n = clippers(group)
        views = sum(c["view_count"] for c in clips)
        vpm = views / age_min
        best = max(clips, key=lambda c: c["view_count"])
        clipped = n >= rule.get("min_clippers", 3)
        fast = best["view_count"] >= rule["min_views"] and vpm >= rule["min_views_per_min"]
        if not (clipped or fast):
            return
        viewers = live.get(login, 0)
        # main signal: how many people clipped it; backup: how fast the clips are being watched (audience-adjusted)
        score = n * 15 + 12 * math.log10(views + 1) + vpm / max(1.0, viewers / 10000) ** 0.5
        cands.append(dict(best, _age=age_min, _vpm=vpm, _views=views, _clippers=n, _score=score, _login=login,
                          _name=name, _live=login in live, _rule=rule, _moment=mid, _ids=[c["id"] for c in clips],
                          _vod_end=k_end if group[-1][0][0] == "vod" else None))

    cands = []
    for u in users:
        login = u["login"].lower()
        clips = helix_all(tok, "clips", {"broadcaster_id": u["id"], "started_at": since}, limit=CFG.get("clips_per_streamer", 300))
        for g in group_moments(clips):
            judge(g, wl[login], login, u["display_name"], cands)
    for cat in CFG.get("categories", []):
        cat["_tier"] = cat.get("chat", "events")
        games = helix(tok, "games", {"name": cat["name"]})
        if not games:
            continue
        clips = helix(tok, "clips", {"game_id": games[0]["id"], "started_at": since, "first": "100"})
        for g in group_moments(clips):
            c0 = g[0][1]
            login = c0["broadcaster_name"].lower().replace(" ", "")
            if login in wl:
                continue                                  # already judged with its own tier rules
            judge(g, cat, login, c0["broadcaster_name"], cands)
    uniq = {c["_moment"]: c for c in sorted(cands, key=lambda c: c["_score"])}
    return sorted(uniq.values(), key=lambda c: c["_score"], reverse=True)


def download_moment(c, raw):
    """Grab the stream recording around the moment: before_press seconds before the Clip press and after_press after.
    Falls back to the clip itself if the recording isn't available."""
    if c.get("_vod_end") and c.get("video_id"):
        before, after = CFG.get("before_press", 35), CFG.get("after_press", 10)
        a, b = max(0.0, c["_vod_end"] - before), c["_vod_end"] + after
        r = subprocess.run(["yt-dlp", "-q", "--no-warnings", "-f", "best[height<=1080]/best",
                            "--download-sections", f"*{a:.0f}-{b:.0f}", "-o", raw,
                            f"https://www.twitch.tv/videos/{c['video_id']}"], capture_output=True, text=True)
        if r.returncode == 0 and os.path.exists(raw) and os.path.getsize(raw) > 100_000:
            return "recording"
        if os.path.exists(raw):
            os.remove(raw)
    sh(["yt-dlp", "-q", "--no-warnings", "-f", "best[height<=1080]/best", "-o", raw, c["url"]])
    return "clip"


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
    import wave
    with wave.open(path) as f:                            # 16 kHz mono wav we made with ffmpeg
        audio = np.frombuffer(f.readframes(f.getnframes()), np.int16).astype(np.float32) / 32768.0
    segs, _ = model.transcribe(audio, word_timestamps=True, vad_filter=True)
    return [{"w": w.word.strip(), "s": w.start, "e": w.end} for s in segs for w in (s.words or []) if w.word.strip()]


def pick_window(dur, peak, words, rule=None):
    rule = rule or {}
    lo, hi = rule.get("min_len", CFG.get("min_len", 8)), rule.get("max_len", CFG.get("max_len", 12))
    before_peak = hi * 0.6                                # most of the clip is the build-up, the rest the reaction
    start, end = max(0.0, peak - before_peak), min(dur, peak + (hi - before_peak))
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
LAUGH = re.compile(r"^(l+o+l+|lm+f?a+o+|w+|o+m+g+|bro+|ha(ha)+h?|he(he)+|kek|xd+|wtf|nah+|yo+|what+|bruh+|dead|crying|insane|wild)$")


def weak_title(title):
    words = re.findall(r"[a-zA-Z']+", title)
    letters = sum(len(w) for w in words)
    return letters < 5 or len(words) == 0 or (len(words) <= 2 and all(LAUGH.match(w.lower()) for w in words))


def best_line(words, start, end, peak):
    """The line actually said around the big moment: a sentence of 3-9 words, closest to the peak."""
    ws = [w for w in words if start - 0.2 <= w["s"] <= end]
    sents, cur = [], []
    for i, w in enumerate(ws):
        if cur and (w["s"] - cur[-1]["e"] > 0.6):
            sents.append(cur)
            cur = []
        cur.append(w)
        if re.search(r"[.!?]$", w["w"]):
            sents.append(cur)
            cur = []
    if cur:
        sents.append(cur)
    good = [s for s in sents if 3 <= len(s) <= 9] or [s[:9] for s in sents if len(s) > 9]
    if not good:
        return ""
    s = min(good, key=lambda s: abs((s[0]["s"] + s[-1]["e"]) / 2 - peak))
    txt = " ".join(re.sub(r"[^\w'?!,-]", "", w["w"]) for w in s).strip(" ,")
    return txt[:1].upper() + txt[1:]


def clean_hook(title, name, words=None, start=0, end=0, peak=0):
    t = re.sub(r"[^\w\s'!?.,&@#%-]", "", title).strip()
    t = re.sub(r"\s+", " ", t)
    if weak_title(t):
        line = best_line(words or [], start, end, peak)
        t = f'"{line}"' if line else f"{name} lost it"
    if len(t) > 46:
        t = t[:44].rsplit(" ", 1)[0] + "..."
    return t


def ass_time(t):
    t = max(0.0, t)
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"


def write_ass(path, hook, words, start, end, hook_y=360, cap_y=1430, tag=""):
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
Style: Tag,Anton,46,&H00FFFFFF,&H00FFFFFF,&H00000000,&H96000000,0,0,0,0,100,100,2,0,1,5,0,5,40,40,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""]
    d = end - start
    hook_txt = hook.replace("\\", "")
    lines.append(f"Dialogue: 2,{ass_time(0)},{ass_time(d)},Hook,,0,0,0,,"
                 f"{{\\pos(540,{hook_y})\\fscx115\\fscy115\\t(0,180,\\fscx100\\fscy100)}}{hook_txt}")
    if tag:
        lines.append(f"Dialogue: 2,{ass_time(0)},{ass_time(d)},Tag,,0,0,0,,{{\\pos(540,1222)}}{tag}")
    ws = [w for w in words if w["e"] > start and w["s"] < end]
    chunks, cur = [], []
    for w in ws:
        if cur and (w["s"] - cur[-1]["e"] > 0.3):          # natural pause: start a new caption
            chunks.append(cur)
            cur = []
        cur.append(w)
        if len(cur) >= 3 or re.search(r"[.!?,]$", w["w"]):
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
        last = ch[-1]["e"] - start + 0.35                  # hold until just after the last word is said
        lines.append(f"Dialogue: 1,{ass_time(s)},{ass_time(min(e, last, s + 2.0))},Cap,,0,0,0,,"
                     f"{{\\pos(540,{cap_y}){col}\\fscx80\\fscy80\\t(0,90,\\fscx105\\fscy105)\\t(90,160,\\fscx100\\fscy100)}}{txt}")
    open(path, "w", encoding="utf-8").write("\n".join(lines) + "\n")


def face_crop_x(raw, start, end):
    """If a clear face is on screen (IRL stream / big facecam), return the source x to centre a 9:16 crop on it.
    Returns None for gameplay with a small facecam, so the whole frame is shown instead."""
    try:
        import cv2
    except ImportError:
        return None
    path = os.path.join(cv2.data.haarcascades, "haarcascade_frontalface_default.xml")
    cascade = cv2.CascadeClassifier(path)
    if cascade.empty():
        return None
    cap = cv2.VideoCapture(raw)
    fps = cap.get(cv2.CAP_PROP_FPS) or 30
    sw = cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 1920
    hits = []
    for k in range(6):
        t = start + (end - start) * (k + 0.5) / 6
        cap.set(cv2.CAP_PROP_POS_FRAMES, int(t * fps))
        ok, fr = cap.read()
        if not ok:
            continue
        small = cv2.resize(fr, (640, 360))
        faces = cascade.detectMultiScale(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), 1.1, 6, minSize=(36, 36))
        big = [(x + w / 2) / 640 for (x, y, w, h) in faces if (w * h) / (640 * 360) >= 0.015]
        if big:
            hits.append(sorted(big)[len(big) // 2])
    cap.release()
    if len(hits) < 3:                                     # face not clear in most of the clip: keep the full frame
        return None
    cx = sorted(hits)[len(hits) // 2] * sw
    return cx


def motion_crop_x(raw, start, end):
    """Where the action is. If most movement sits in one 9:16-wide band (a person moving in an IRL stream),
    return the source x to centre a full-screen crop there. Spread-out movement (gameplay) returns None."""
    try:
        import cv2
    except ImportError:
        return None
    cap = cv2.VideoCapture(raw)
    fps = cap.get(cv2.CAP_PROP_FPS) or 30
    sw = cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 1920
    prof, prev = None, None
    t = start
    while t < end:
        cap.set(cv2.CAP_PROP_POS_FRAMES, int(t * fps))
        ok, fr = cap.read()
        if not ok:
            break
        g = cv2.GaussianBlur(cv2.cvtColor(cv2.resize(fr, (320, 180)), cv2.COLOR_BGR2GRAY), (5, 5), 0)
        g[:30, 230:] = 0                                  # ignore the chat/alerts corner
        if prev is not None:
            col = (cv2.absdiff(g, prev) > 18).sum(axis=0).astype(float)
            prof = col if prof is None else prof + col
        prev = g
        t += 0.25
    cap.release()
    if prof is None or prof.sum() < 50:
        return None
    bw = int(180 * 9 / 16)                                # 9:16 band width at 320x180
    sums = [prof[i:i + bw].sum() for i in range(0, 320 - bw + 1)]
    i = int(max(range(len(sums)), key=lambda k: sums[k]))
    if sums[i] / prof.sum() < 0.55:                       # action spread across the screen: show it all
        return None
    return (i + bw / 2) / 320 * sw


def render(raw, start, end, ass, out):
    d = end - start
    cx = face_crop_x(raw, start, end)
    if cx is None:
        cx = motion_crop_x(raw, start, end)
    if cx is not None:
        # full-screen 9:16 crop centred on the person / the action
        vf = (f"[0:v]crop='min(iw,ih*9/16)':ih:'max(0,min(iw-ih*9/16,{cx:.0f}-ih*9/32))':0,"
              f"scale={W}:{H},ass={ass}:fontsdir={FONTS},format=yuv420p[v]")
    else:
        vf = (f"[0:v]split=2[a][b];"
              f"[a]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=24:2,eq=brightness=-0.12[bg];"
              f"[b]scale={W}:-2[fg];"
              f"[bg][fg]overlay=(W-w)/2:(H-h)/2-40,ass={ass}:fontsdir={FONTS},format=yuv420p[v]")
    sh(["ffmpeg", "-y", "-ss", f"{start:.2f}", "-t", f"{d:.2f}", "-i", raw,
        "-filter_complex", vf, "-map", "[v]", "-map", "0:a?",
        "-af", "loudnorm=I=-14:TP=-1.5:LRA=11", "-r", "30",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-maxrate", "6000k", "-bufsize", "12000k", "-c:a", "aac", "-b:a", "160k",
        "-movflags", "+faststart", out])
    return "crop" if cx is not None else "fit"


def find_facecam(raw, start, end):
    """A small face near a corner = the streamer's facecam. Returns (x, y, w, h, face_x) in source pixels, or None."""
    try:
        import cv2
    except ImportError:
        return None
    cascade = cv2.CascadeClassifier(os.path.join(cv2.data.haarcascades, "haarcascade_frontalface_default.xml"))
    if cascade.empty():
        return None
    cap = cv2.VideoCapture(raw)
    fps = cap.get(cv2.CAP_PROP_FPS) or 30
    sw, sh_ = cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 1920, cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 1080
    hits = []
    for k in range(8):
        t = start + (end - start) * (k + 0.5) / 8
        cap.set(cv2.CAP_PROP_POS_FRAMES, int(t * fps))
        ok, fr = cap.read()
        if not ok:
            continue
        g = cv2.cvtColor(cv2.resize(fr, (960, 540)), cv2.COLOR_BGR2GRAY)
        for (x, y, w, h) in cascade.detectMultiScale(g, 1.08, 5, minSize=(18, 18)):
            cx, cy, a = (x + w / 2) / 960, (y + h / 2) / 540, (w * h) / (960 * 540)
            corner = (cx < 0.33 or cx > 0.67) and (cy < 0.4 or cy > 0.6)
            if 0.0006 <= a <= 0.02 and corner:
                hits.append((cx, cy, w / 960))
    cap.release()
    if len(hits) < 3:
        return None
    hits.sort()
    cx, cy, fw = hits[len(hits) // 2]
    cw = min(0.42, max(0.14, fw * 5.8))                     # facecam ~6 face-widths wide, 16:9
    chh = cw * 9 / 16 * sw / sh_
    x0 = min(max(0.0, cx - cw / 2), 1 - cw)
    y0 = min(max(0.0, cy - chh * 0.55), 1 - chh)
    if x0 < 0.05:
        x0 = 0.0
    if x0 + cw > 0.95:
        x0 = 1 - cw
    if y0 < 0.05:
        y0 = 0.0
    if y0 + chh > 0.95:
        y0 = 1 - chh
    return (int(x0 * sw), int(y0 * sh_), int(cw * sw) // 2 * 2, int(chh * sh_) // 2 * 2, cx)


def _render_vf(raw, start, end, vf, out):
    sh(["ffmpeg", "-y", "-ss", f"{start:.2f}", "-t", f"{end - start:.2f}", "-i", raw,
        "-filter_complex", vf, "-map", "[v]", "-map", "0:a?",
        "-af", "loudnorm=I=-14:TP=-1.5:LRA=11", "-r", "30",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-maxrate", "6000k", "-bufsize", "12000k",
        "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", out])


def make_video(raw, start, end, hook, words, name, out, ass):
    """Pick the layout, write captions to fit it, render. Split = game on top, streamer's facecam big below."""
    cam = find_facecam(raw, start, end) if CFG.get("split_layout", True) else None
    if cam:
        x, y, w, h, cx = cam
        frac = 0.72 if cx < 0.5 else 0.28                   # crop the game away from the facecam side
        write_ass(ass, hook, words, start, end, hook_y=150, cap_y=1110, tag=f"{name.upper()}'S REACTION")
        vf = (f"[0:v]split=3[a][b][c];"
              f"[a]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=26:2,eq=brightness=-0.3[bg];"
              f"[b]scale=1600:-2,crop=1080:760:(iw-ow)*{frac}:(ih-oh)/2[game];"
              f"[c]crop={w}:{h}:{x}:{y},scale=900:-2,pad=iw+12:ih+12:6:6:color=white[cam];"
              f"[bg][game]overlay=0:240[t1];[t1][cam]overlay=(W-w)/2:1270,ass={ass}:fontsdir={FONTS},format=yuv420p[v]")
        _render_vf(raw, start, end, vf, out)
        return "split"
    write_ass(ass, hook, words, start, end)
    return render(raw, start, end, ass, out)


# ---------------- sending (Discord webhook, or Telegram) ----------------
def publish(video):
    """Upload to the repo's 'clips' release (full quality) and return the download link. Keeps the newest 60."""
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not repo or not os.environ.get("GH_TOKEN"):
        return None
    run = lambda *a: subprocess.run(["gh", "release", *a, "-R", repo], capture_output=True, text=True)
    if run("view", "clips").returncode:
        run("create", "clips", "--title", "Auto-clipper clips", "--notes", "Clips made by the auto-clipper.")
    r = run("upload", "clips", video, "--clobber")
    if r.returncode:
        print("release upload failed:", r.stderr[-300:])
        return None
    try:
        assets = json.loads(run("view", "clips", "--json", "assets").stdout)["assets"]
        for a in sorted(assets, key=lambda a: a["createdAt"])[:-60]:
            run("delete-asset", "clips", a["name"], "-y")
    except Exception:
        pass
    return f"https://github.com/{repo}/releases/download/clips/{os.path.basename(video)}"


def send(video, c):
    tags = " ".join(f"#{t}" for t in [c["_login"], "streamer", "twitch"])
    cap = (f"🔥 {c['_name']}: {c['title']}\n"
           f"✂️ {c['_clippers']} people clipped this · {c['_views']:,} views in {c['_age']:.0f} min ({c['_vpm']:.0f}/min)"
           + (" · LIVE NOW" if c["_live"] else "") + "\n"
           f"Twitch clip: {c['url']}\n\n"
           f"Caption idea:\n{c.get('_hook', c['title']).strip(chr(34))} 😭 {tags}\n"
           f"(Campaign clip? add the campaign tags and #ad at the end.)")
    small = os.path.getsize(video) < 9.5 * 1024 * 1024
    link = None if small else publish(video)
    if link:
        cap = f"🎬 Full-quality video ({os.path.getsize(video) / 1e6:.0f} MB): {link}\n" + cap
    hook = WEBHOOKS.get((c.get("_rule") or {}).get("_tier", ""), "") or WEBHOOKS.get("default", "") or DISCORD
    with open(video, "rb") as f:
        if hook:
            if small:
                r = requests.post(hook, timeout=120, data={"content": cap[:1900]},
                                  files={"file": (os.path.basename(video), f, "video/mp4")})
            else:
                r = requests.post(hook, timeout=60, json={"content": cap[:1900]})
        else:
            if small:
                r = requests.post(f"https://api.telegram.org/bot{TG}/sendVideo", timeout=120,
                                  data={"chat_id": CHAT, "caption": cap[:1024], "supports_streaming": "true"},
                                  files={"video": f})
            else:
                r = requests.post(f"https://api.telegram.org/bot{TG}/sendMessage", timeout=60,
                                  data={"chat_id": CHAT, "text": cap[:4000]})
    r.raise_for_status()


def tg_text(msg):
    hook = WEBHOOKS.get("default", "") or DISCORD
    if hook:
        requests.post(hook, timeout=30, json={"content": msg[:1900]})
    else:
        requests.post(f"https://api.telegram.org/bot{TG}/sendMessage", timeout=30, data={"chat_id": CHAT, "text": msg[:4000]})


# ---------------- main ----------------
def hourly_status(state):
    """Once an hour: how many watched streamers are live, with the main lane named."""
    if not CFG.get("hourly_status", True):
        return
    hour = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H")
    if state.get("last_status_hour") == hour:
        return
    state["last_status_hour"] = hour
    wl = watch_list()
    tiers = {}
    for login, viewers in sorted(LIVE_NOW.items(), key=lambda x: -x[1]):
        tier = wl.get(login, {}).get("_tier", "other")
        tiers.setdefault(tier, []).append(f"{login} ({viewers / 1000:.0f}k)" if viewers >= 1000 else login)
    main = tiers.get("mega", [])
    others = ", ".join(f"{t} {len(v)}" for t, v in tiers.items() if t != "mega")
    tg_text(f"🟢 {len(LIVE_NOW)}/{len(wl)} watched streamers live"
            + (f"\nMain lane: {', '.join(main)}" if main else "\nMain lane: nobody live")
            + (f"\nOthers: {others}" if others else ""))


def make_one(url, hook="", short=True):
    """Process one Twitch clip link you choose (Run workflow > clip_url). Short = 8-15 s headline cut."""
    tok = twitch_token()
    slug = url.rstrip("/").split("/")[-1].split("?")[0]
    data = helix(tok, "clips", {"id": slug})
    if not data:
        tg_text(f"❌ Couldn't find that clip: {url}")
        return
    c = data[0]
    k = clip_end_key(c)
    login = c["broadcaster_name"].lower().replace(" ", "")
    c.update(_age=1.0, _vpm=0.0, _views=c["view_count"], _clippers=1, _score=0, _login=login,
             _name=c["broadcaster_name"], _live=False, _rule={"_tier": "mega", "min_len": 10, "max_len": 15},
             _moment=moment_id(k), _ids=[c["id"]], _vod_end=k[2] if k[0] == "vod" else None)
    raw = f"{WORK}/{c['id']}.mp4"
    c["_source"] = download_moment(c, raw)
    wav = f"{WORK}/{c['id']}.wav"
    sh(["ffmpeg", "-y", "-i", raw, "-ac", "1", "-ar", "16000", wav])
    dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                "-of", "csv=p=0", raw], capture_output=True, text=True).stdout.strip())
    words = transcribe(wav)
    peak = loudest_moment(wav)
    if short:
        if c["_source"] == "recording":
            press = CFG.get("before_press", 35)
            peak = min(max(peak, press - 12), press + 6)
        start, end = pick_window(dur, peak, words, c["_rule"])
    else:
        start, end = 0.0, dur
    c["_hook"] = hook.strip() or clean_hook(c["title"], c["_name"], words, start, end, peak)
    ass = f"{WORK}/{c['id']}.ass"
    out = f"{WORK}/{login}_{c['id'][:20]}_{'short' if short else 'full'}.mp4"
    c["_layout"] = make_video(raw, start, end, c["_hook"], words, c["_name"], out, ass)
    send(out, c)


def heartbeat(state):
    """Once a day (first run after HEARTBEAT_HOUR UTC): a short 'still running' message with yesterday's numbers."""
    now = dt.datetime.now(dt.timezone.utc)
    today = now.date().isoformat()
    if now.hour < CFG.get("heartbeat_hour_utc", 9) or state.get("last_heartbeat") == today:
        return
    day_ago = now - dt.timedelta(hours=24)
    recent = lambda xs: [x for x in xs if dt.datetime.fromisoformat(x[0] if isinstance(x, list) else x) > day_ago]
    sent = recent(state.get("sent_log", []))
    fails = recent(state.get("fail_log", []))
    who = {}
    for _, name in sent:
        who[name] = who.get(name, 0) + 1
    top = ", ".join(f"{n} ({k})" for n, k in sorted(who.items(), key=lambda x: -x[1])[:5])
    tg_text(f"✅ Auto-clipper still running · {len(sent)} moments sent in the last 24h"
            + (f" · {top}" if top else "") + (f" · ⚠️ {len(fails)} failed" if fails else ""))
    state["last_heartbeat"] = today
    week = now - dt.timedelta(days=7)
    state["sent_log"] = [x for x in state.get("sent_log", []) if dt.datetime.fromisoformat(x[0]) > week]
    state["fail_log"] = [x for x in state.get("fail_log", []) if dt.datetime.fromisoformat(x) > week]


def main():
    state = json.load(open(STATE_FILE)) if os.path.exists(STATE_FILE) else {"seen": []}
    seen = set(state["seen"])
    if "--test" in sys.argv:
        # end-to-end test: best moment of the last 24 h from the main lane, thresholds ignored, nothing remembered
        CFG["lookback_hours"], CFG["max_age_min"], CFG["max_per_run"] = 24, 24 * 60, 1
        CFG["tiers"] = {"mega": dict(CFG["tiers"]["mega"], min_clippers=2, min_views=1, min_views_per_min=0)}
        CFG["categories"] = []
        seen = set()
        tg_text("🧪 Test run: making a Short from the most-clipped main-lane moment of the last 24 hours...")
    tok = twitch_token()
    cands = find_candidates(tok, seen)
    print(f"{len(cands)} clips over threshold")
    if "--test" in sys.argv:
        lines = ["🏆 Top moments, last 24 hours (main lane):"]
        for i, c in enumerate(cands[:10], 1):
            lines.append(f"{i}. {c['_name']}: {c['_clippers']} clippers · {c['_views']:,} views · "
                         f"{c['_age'] / 60:.1f}h ago · \"{c['title'][:40]}\"\n   {c['url']}")
        tg_text("\n".join(lines) if cands else "🏆 No moments found in the last 24 hours.")
    sent = 0
    for c in cands:
        if sent >= CFG.get("max_per_run", 2):
            break
        seen.add(c["_moment"])
        seen.update(c["_ids"])
        try:
            raw = f"{WORK}/{c['id']}.mp4"
            c["_source"] = download_moment(c, raw)
            wav = f"{WORK}/{c['id']}.wav"
            sh(["ffmpeg", "-y", "-i", raw, "-ac", "1", "-ar", "16000", wav])
            dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                        "-of", "csv=p=0", raw], capture_output=True, text=True).stdout.strip())
            words = transcribe(wav)
            peak = loudest_moment(wav)
            if CFG.get("full_length", True):
                start, end = 0.0, dur                     # you choose the cut yourself in CapCut
            else:
                if c.get("_source") == "recording":
                    press = CFG.get("before_press", 35)
                    peak = min(max(peak, press - 10), press + 5)
                start, end = pick_window(dur, peak, words, c.get("_rule"))
            ass = f"{WORK}/{c['id']}.ass"
            c["_hook"] = clean_hook(c["title"], c["_name"], words, start, end, peak)
            out = f"{WORK}/{c['_login']}_{c['id'][:20]}.mp4"
            c["_layout"] = make_video(raw, start, end, c["_hook"], words, c["_name"], out, ass)
            send(out, c)
            sent += 1
            state.setdefault("sent_log", []).append([dt.datetime.now(dt.timezone.utc).isoformat(), c["_name"]])
            print(f"sent: {c['_name']} | {c['title']} | {c['_clippers']} clippers | {c['_views']} views | from {c['_source']}")
        except Exception as e:
            state.setdefault("fail_log", []).append(dt.datetime.now(dt.timezone.utc).isoformat())
            print("failed:", c.get("url"), e)
            traceback.print_exc()
    if "--test" not in sys.argv:
        heartbeat(state)
        hourly_status(state)
        state["seen"] = list(seen)[-3000:]
        json.dump(state, open(STATE_FILE, "w"))
    elif not sent:
        tg_text("🧪 Test run found nothing to make, or it failed. Check the Actions log.")
    if "--hello" in sys.argv:
        tg_text(f"Auto-clipper is running ✅ Watching {len(watch_list())} streamers + {len(CFG.get('categories', []))} category. {len(cands)} clips over threshold right now.")

# ---------------- calibrate: measure real clipping patterns to set thresholds ----------------
def helix_all(tok, path, params, limit=500):
    out, cursor = [], None
    while len(out) < limit:
        p = dict(params, first="100")
        if cursor:
            p["after"] = cursor
        r = requests.get("https://api.twitch.tv/helix/" + path, params=p, timeout=30,
                         headers={"Client-Id": CID, "Authorization": f"Bearer {tok}"})
        r.raise_for_status()
        j = r.json()
        out += j["data"]
        cursor = (j.get("pagination") or {}).get("cursor")
        if not cursor or not j["data"]:
            break
    return out


def calibrate(days=7, target_per_day=(3, 6)):
    tok = twitch_token()
    now = dt.datetime.now(dt.timezone.utc)
    since = (now - dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ks = list(range(2, 13))
    report = [f"📊 Clipping patterns, last {days} days (moments per day with at least N people clipping)"]
    groups = {name: t["logins"] for name, t in CFG.get("tiers", {}).items()}
    for name, logins in groups.items():
        counts = {k: 0 for k in ks}
        for batch in chunks([l.lower() for l in logins]):
            for u in helix(tok, "users", [("login", l) for l in batch]):
                clips = helix_all(tok, "clips", {"broadcaster_id": u["id"], "started_at": since})
                for g in group_moments(clips):
                    for k in ks:
                        counts[k] += clippers(g) >= k
        per_day = {k: counts[k] / days for k in ks}
        lo, hi = target_per_day
        pick = next((k for k in ks if per_day[k] <= hi), ks[-1])
        line = " ".join(f"{k}:{per_day[k]:.1f}" for k in ks)
        report.append(f"\n{name.upper()} ({len(logins)} streamers)\n{line}\n→ suggested min_clippers: {pick} "
                      f"(about {per_day[pick]:.1f} moments/day; now set to {CFG['tiers'][name].get('min_clippers')})")
    for cat in CFG.get("categories", []):
        cat["_tier"] = cat.get("chat", "events")
        games = helix(tok, "games", {"name": cat["name"]})
        if not games:
            continue
        clips = helix_all(tok, "clips", {"game_id": games[0]["id"], "started_at": since}, limit=1000)
        counts = {k: sum(clippers(g) >= k for g in group_moments(clips)) / days for k in ks}
        pick = next((k for k in ks if counts[k] <= target_per_day[1]), ks[-1])
        report.append(f"\n{cat['name'].upper()} CATEGORY (top 1,000 clips)\n" + " ".join(f"{k}:{counts[k]:.1f}" for k in ks)
                      + f"\n→ suggested min_clippers: {pick} (now set to {cat.get('min_clippers')})")
    msg = "\n".join(report)
    print(msg)
    for i in range(0, len(msg), 1900):
        tg_text(msg[i:i + 1900])


# ---------------- niche finder: big demand, few clippers ----------------
def niche(days=7):
    """Rank every watched streamer by clip demand vs how many people clip them. High = underserved lane."""
    tok = twitch_token()
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    wl = watch_list()
    rows = []
    for batch in chunks(list(wl)):
        for u in helix(tok, "users", [("login", l) for l in batch]):
            clips = helix_all(tok, "clips", {"broadcaster_id": u["id"], "started_at": since}, limit=300)
            if len(clips) < 5:
                continue
            views = sorted((c["view_count"] for c in clips), reverse=True)
            top = views[:20]
            demand = sum(top) / len(top)                     # how much people watch their best clips
            n_clip = len({c.get("creator_id") or c["id"] for c in clips})
            big = sum(1 for g in group_moments(clips) if clippers(g) >= 3)
            score = demand / (n_clip + 5)                   # views per clipper: high = underserved
            rows.append((score, u["display_name"], wl[u["login"].lower()].get("_tier", "?"), int(demand), n_clip, big))
    rows.sort(reverse=True)
    msg = [f"🧭 Niche finder, last {days} days: big clip demand with few clippers = underserved",
           "rank. streamer (lane): avg top-clip views · different clippers · big moments"]
    for i, (sc, name, tier, demand, ncl, big) in enumerate(rows[:15], 1):
        msg.append(f"{i}. {name} ({tier}): {demand:,} · {ncl} clippers · {big} big moments")
    msg.append("\nMost crowded (skip unless you're fastest):")
    for sc, name, tier, demand, ncl, big in sorted(rows, key=lambda r: -r[4])[:5]:
        msg.append(f"• {name}: {ncl} clippers")
    text = "\n".join(msg)
    print(text)
    for i in range(0, len(text), 1900):
        tg_text(text[i:i + 1900])



if __name__ == "__main__":
    if "--calibrate" in sys.argv:
        calibrate()
    elif "--niche" in sys.argv:
        niche()
    elif os.environ.get("CLIP_URL", "").strip():
        make_one(os.environ["CLIP_URL"].strip(), os.environ.get("CLIP_HOOK", ""), os.environ.get("CLIP_SHORT", "true") == "true")
    else:
        main()
