# Hiero Memories

Makes video memories from the photos and videos of one person, or a group of people, in your Immich library. It picks a random, time-spread selection, avoids duplicates and low-quality shots, and renders an MP4 with title card, chapter captions, optional name labels and music. It runs as a small web page (default) or as a one-shot job.

## Files

| File | What it is |
| --- | --- |
| `docker-compose.yml` | Self-contained stack for Dockhand or Docker Compose. It builds its own image, so there is nothing else to copy. |
| `Dockerfile` + `memory.py` | The same build as separate files, if your tool cannot build from an inline Dockerfile. |
| `.env.example` | Every setting with its default and a one-line explanation. |
| `publish/` and `hiero-memories-publish-bundle.zip` | Everything needed to publish a ready-made image to a registry (GitHub), so others can just pull it. See `publish/PUBLISHING.md`. |

## Install (Dockhand)

1. In Immich, create an API key (Account Settings, API Keys). It needs read access to assets and people. Add upload access only if you will use `UPLOAD_TO_IMMICH`.
2. Create a new stack from `docker-compose.yml`. Make sure the stack folder has `output` and `music` folders.
3. Set these variables in Dockhand: `IMMICH_URL` (for example `http://192.168.0.20:2283`), `IMMICH_API_KEY` and `WEB_PASSWORD`. Everything else is optional.
4. Deploy. The first build takes a few minutes. When the log says `Web page on port 8099`, open `http://<host>:8099` and log in with any username and your password. To use a different port, set `WEB_PORT` (see below) before deploying.

Needs Docker Compose 2.17 or newer with BuildKit. If the inline build is rejected, place `Dockerfile` and `memory.py` in the stack folder and point `build:` at them.

## First run

1. Open **Settings**, press **Test Immich connection**.
2. In **Make a film**, tick a person, tick **log the selection only** and press **Generate**. Read the log: pool size, rejections, `sharp=` and `face=` values and the dates.
3. Try **Preview selection** to see the clips, then generate from your selection, or untick the log-only box and generate directly. The Phone reel format is quickest.
4. Upload some music in **Music library** first if you want sound.

## Using it

- **People and groups.** Tick up to 12 people. With two or more, a slider sets how many of them must appear together: at 50% of 6 people a clip needs at least 3 of them. **Show how many clips match** draws a bar chart of what each threshold gives you, and clicking a bar selects it. Clips with more of the group are preferred.
- **Choose clips yourself.** Pick "offer N% more candidates than the film needs" and press **Preview selection**. The app picks the clips the film would use, plus the extra percentage as spares (100% more means double, so a 40-clip film shows 80 to choose from). A review grid appears: the suggested clips are ticked, the spares are not. Tick or untick anything, play videos, press *Never use* on a photo you never want, and watch the running length. **Generate film from my selection** then renders exactly the ticked clips, nothing else. **Add more candidates** offers another batch of spares without losing your ticks, and the grid stays in date order. The running length uses the clip lengths of the format you had when you previewed. Previews change nothing until you generate, and the last five are kept.
- **Timeframe.** A year, a date range, the last N days, or **On this day** (this week in every past year).
- **Random sample.** *Spread* is random but evenly spread over time, *random* is pure random, *even* has no randomness. A seed repeats a selection. Photos used in earlier films are not reused until the pool runs out.
- **Names on screen.** Title card, under each clip, both, or none.
- **Music.** Choose a track or none, start it at the beginning, after the title card or at a random point, skip an intro, delay it, set the volume and fades, and choose whether a short song loops.
- **Films.** Each film can be played, downloaded or deleted on the page. **Review clips** lets you press *Never use* on any photo; the **Excluded clips** card lists them and can restore them. An Immich album named in `REJECT_ALBUM_NAME` does the same from your phone.
- **Schedules.** Set `RUN_AT` (for example `07:30`) or `INTERVAL_HOURS` in Settings. A daily On this day film is a good use. `KEEP_LAST_FILMS` removes old ones.
- **Notifications.** ntfy, Telegram or a webhook (Home Assistant works). **Send a test notification** checks them.

## Settings

Every environment variable is also on the page (Settings card). Values saved there live in the data volume and **win over Dockhand's variables** until you press *Reset to environment*. Per-film choices on the form win over both.

**Changing the port.** The page listens on port 8099 by default. Set `WEB_PORT=9000` (or any free port) in `.env` or Dockhand's variables and redeploy. The compose file publishes the same number on the host, so nothing else needs editing. With plain `docker run`, use `-e WEB_PORT=9000 -p 9000:9000`. Remember to update `PUBLIC_URL` and any reverse-proxy rule to match.

A few settings cannot be edited on the page: the run mode, port, page password, time zone and folder paths. Change those in Dockhand and restart. If a bad saved setting ever locks you out, start the container once with `RESET_SAVED_SETTINGS=true`.

You can also use the app without the page: `docker run --env-file .env -e RUN_MODE=once ...`. Use `RESTART_POLICY=no` in the compose file for one-shot use, otherwise the container re-runs itself.

## Security notes

- The page sends its password in clear text over HTTP. Keep it on your LAN or put it behind an HTTPS reverse proxy. Behind Nginx Proxy Manager, raise the upload limit (`client_max_body_size 200m;`) for music uploads.
- Without `WEB_PASSWORD`, anyone who can reach the page can make and delete films. Connection and token settings are locked in that mode.
- Tokens and the Immich key are stored in `settings.json` in the data volume (permissions 600) only if you save them on the page, and they are never sent back to the browser.
- The container runs as root. Set `OUTPUT_UID` and `OUTPUT_GID` so finished files belong to your user.

## Troubleshooting

| Problem | What to do |
| --- | --- |
| Person list is empty or shows an error | Check `IMMICH_URL` is reachable from inside the container (use the host's LAN address, not `localhost`) and the API key is right. |
| `Nothing to render` | The filters removed everything. Run a preview with `VERBOSE=true` and look at the rejection counts. Lower `MIN_SHARPNESS`, `MIN_FACE_FRACTION` or `MIN_MEGAPIXELS`, or widen the timeframe. |
| Good photos are rejected as blurry | Lower `MIN_SHARPNESS`. The preview shows each clip's score. |
| Group film is very short | The threshold is strict for the number of matching clips. Use the bar chart to pick a lower percentage. |
| No face-aware zoom | Immich returned no face boxes. The log says so, and the zoom falls back to centered. |
| Upload to Immich fails | The film is still saved. Check the API key allows upload. |
| Container stops on its own | It is in one-shot mode. Set `RUN_MODE=web`, or leave `RESTART_POLICY=no` if that is intended. |

## Known limits

- Tested against a simulated Immich server, not against every Immich version. The first preview on your server is the real test.
- The blur cutoff and the experimental closed-eye check (`SKIP_CLOSED_EYES`) are heuristics and may need tuning. The eye check can also drop profile shots and sunglasses.
- Photos come from Immich's previews unless the film is 1600 px or wider (or `PHOTO_QUALITY=fullsize`), so 720p films are sharp and 1080p films need full-size photos.
- Original video sound is not kept, and clips are joined with fades or cuts rather than crossfades.
- Names in Chinese, Japanese or Korean are drawn with a plain fallback font (Unifont), so they show but look basic. Arabic and Hebrew names are not joined or set right to left.
- Very large libraries: each search reads at most `MAX_CANDIDATES` matching items (30,000 by default) and the log warns if there are more. A test with 25,000 photos of one person took about 10 seconds and under 100 MB of memory for a normal film.
- HDR phone videos are not tone-mapped, so colors can look flat if Immich has not already converted them.
