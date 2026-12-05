# NoSkip auto-clipper

Every 30 minutes GitHub checks Twitch for clips that are taking off, cuts the best 8–12 seconds,
adds a hook and word-by-word captions, renders a 9:16 Short and sends it to your Discord (or Telegram).
You check it and post it yourself.

## Setup (once)

1. Create a **public** GitHub repo called `noskip-autoclipper`.
2. Upload these files, keeping the folders: `clipper.py`, `config.json`, `README.md`,
   and `.github/workflows/clipper.yml`.
   (Upload page: "Add file" > "Upload files". For the workflow, use "Add file" > "Create new file",
   type `.github/workflows/clipper.yml` as the name, and paste its contents.)
3. Settings > Secrets and variables > Actions > New repository secret. Add:
   `TWITCH_CLIENT_ID`, `TWITCH_CLIENT_SECRET`, and `DISCORD_WEBHOOK`
   (or `TELEGRAM_TOKEN` + `TELEGRAM_CHAT_ID` instead of Discord).
4. Actions tab > enable workflows if asked > "autoclipper" > "Run workflow".
   You should get a "running ✅" message in Discord within ~5 minutes.

After that it runs on its own every 30 minutes.

## Changing who it watches

Edit `config.json`. Each streamer has `min_views`: how many views a clip needs before it's sent.
Bigger streamers need a higher number, or you'll get spammed. `max_per_run` caps clips per run.

## Notes

- Only post clips from streamers or campaigns that allow clipping.
- Campaign clips still need the campaign tags and `#ad` at the end of the caption.
- YouTube-only streamers (like IShowSpeed) aren't covered; this watches Twitch.
- GitHub's timer can run a few minutes late.
