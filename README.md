# SeSeBot

Telegram bot for ~~downloading Setu~~ and chatting with LLM.

---

## Installation
```Shell
git clone https://github.com/foolmuyi/SeSeBot.git
cd SeSeBot
bash install.sh
```

This script is intended for a fresh Ubuntu/Debian installation. It installs `python3`, `python3-venv`, FFmpeg and gifsicle through `apt-get`, creates the project's `venv`, and installs the Python requirements into it. Run the script as the account that owns the checkout; it uses `sudo` for system package installation when needed. Existing deployments can continue using their current environment. Configure the bot below before starting it.

## Configuration
- Create `.env` and set the following environment variables:
  -  `BOT_TOKEN`: your Telegram bot token
  -  `GROUP_CHAT_ID`: the `chat_id` of your Telegram group
  -  `BOT_TIMEZONE` (optional): timezone for reminders, default `Asia/Shanghai`
  -  `LOG_LEVEL` (optional): logging level, default `INFO`
  -  `JAVDB_COOKIE` (optional): browser login cookies for JavDB reviews; see below
  -  LLM API key from Grok, OpenAI or any other provider
- To enable image generation/editing, set these code-level constants:
  - `IMAGE_GENEDIT_MODEL` for image generation/editing (text -> image, or image+text -> image; empty string means disabled)
  - Optional: `IMAGE_GENEDIT_SIZE`, `IMAGE_GENEDIT_QUALITY`, `IMAGE_GENEDIT_STYLE`, `IMAGE_GENEDIT_RESPONSE_FORMAT`
- Create `whitelist.json` and fill it with the Telegram `chat_id` of yourself and your friends.

Configure `API_KEY`, `API_BASE_URL` and `DEFAULT_MODEL` in `aichat.py` for your provider's Chat Completions API. For Gemini, use `https://generativelanguage.googleapis.com/v1beta/openai/` as `API_BASE_URL`, read your Gemini key in `API_KEY`, and set `DEFAULT_MODEL` to your Gemini model ID.

### JavDB reviews
JavDB requires login to read reviews. Sign in at `https://javdb.com`, open the browser's developer tools **Network** tab, and copy the **Cookie** request header from a JavDB request that successfully loads reviews. Put its value in the server's `.env`, then restart the bot:
```dotenv
JAVDB_COOKIE='name=value; another_name=value'
```
Use the actual header value in place of the example. Keep it private; it grants access to your logged-in session. The bot sends these cookies with JavDB review and movie-preview requests. After a successful review or authenticated preview response, any new `_jdb_session` cookie issued by JavDB is used immediately and saved back to `.env` with owner-only permissions; the bot's service user therefore needs write access to that file. Other cookies and environment settings are preserved.

With `JAVDB_COOKIE` configured, a background keepalive reads reviews once an hour, starting one minute after startup. It uses the last successfully requested movie, or `/v/8w7Da` until the first successful request. This can extend the session only if JavDB renews it during requests; it cannot restore a revoked or expired login. A redirect to the login page means the current cookie was not accepted, which does not establish whether it expired or was invalidated for another reason. If this happens, update `JAVDB_COOKIE` from a working browser session and restart. The bot still sends the cover, movie information, and buttons when reviews are unavailable. The detail button also sends the logged-in preview video after the preview images. The video is an encrypted HLS playlist, so the server needs FFmpeg (`sudo apt install ffmpeg`) and the `cryptography` Python package; `install.sh` installs both.

Images and video normally share one movie-page request. If the login is rejected, the bot retries the public page without cookies to keep preview images available. Image and video-segment downloads share a limit of three concurrent requests. Video segments are decrypted and written in playback order to a temporary file before FFmpeg prepares the MP4. Images and video can still be sent when the other is unavailable. The video download checks for FFmpeg before fetching the playlist or segments.

When a master playlist offers multiple video variants, the bot selects the highest advertised `BANDWIDTH` (peak bitrate). A single media playlist uses the original stream directly. A separate audio group uses its default track, then an automatically selectable track, then its first track. FFmpeg combines the selected streams without re-encoding or compression. The selected bitrate is recorded in the logs.

The bot downloads the chosen preview without estimating or limiting its file size, and submits the completed MP4 directly to Telegram. If Telegram rejects the upload (for example, `Request entity too large`), the error is logged and a notice is sent to the chat. Failure to send that notice is also caught and logged. Preview images already sent remain available, and later commands can continue. No local video encoding or `ffprobe` is needed.

At startup, the bot checks for FFmpeg and `gifsicle` in `PATH` and logs their executable paths or warnings with installation instructions. These checks only write to the logs and allow startup to continue when either tool is missing. On Ubuntu/Debian, run `bash install.sh` to install all dependencies together. JavDB preview videos and WebM sticker-to-GIF conversion require FFmpeg; `gifsicle` enables additional lossless GIF compression.

### YouTube channel monitoring
Add channel IDs to `CHANNEL_IDS` in `youtube.py` (one ID per line; an empty list disables monitoring).
The bot uses `yt-dlp` to check the latest 5 entries in each channel's `/videos` tab shortly after startup, then every hour. Entries marked `subscriber_only` (members-only) or `premium_only` are excluded; entries without an availability label are retained. Shorts and Streams tabs are not checked. It only reads metadata, without downloading videos, and sends new videos to `GROUP_CHAT_ID`:
```text
<频道名称>更新啦！
<视频链接>
```
The first successful check for each channel records existing videos without sending them.
Tracking is kept in memory and resets on restart, so videos published while the bot is offline are not backfilled.
Keep the extractor up to date with `pip install -U yt-dlp` when YouTube changes cause extraction failures.

## Usage
#### Run in Terminal
`./venv/bin/python sesebot.py`

#### Reminder command
`/remind <natural language>`
Example: `/remind 明天早上8点提醒我开会`

#### Image generation command
`/draw <prompt>`
Examples:
- `/draw 傍晚海边的赛博朋克城市，电影感构图`
- reply to an image and send `/draw 改成水彩插画风格`

#### Poetry command
`/shici`

#### Comment display
JavDB and Jandan comments use MarkdownV2 with numbered comments, bold author names when available, and regular body text separated by blank lines. JavDB shows the movie code before its title, followed by the score and a visible source URL before the comments. Jandan shows comments without a card title or comment-count heading, keeps its OO/XX vote labels, and places the visible source URL last. Every displayed comment is fully expanded, including long comments. Content exceeding Telegram's message limit is excerpted with a notice. Webpage previews remain enabled.

#### Sticker to GIF
Send a sticker directly to the bot in a private chat (whitelisted users only).
Static WebP, animated TGS, and video WebM stickers are converted to a `sticker.gif` file.
Static stickers produce a single-frame GIF; animations loop at the lower of their source frame rate and 25 FPS, with a maximum size of 512 pixels. Lower-rate stickers keep their timing without being padded to 25 FPS. TGS sampling follows this limit; WebM uses `ffprobe` (included in the FFmpeg system package) to detect the source rate and resamples only rates above the limit.
GIF frame delays have 10 ms precision, so rates such as 24 FPS use alternating delays to approximate the original timing without accumulating rounding errors. The 25 FPS limit uses exact 40 ms delays for better compatibility and smaller files.
When FFmpeg is available, TGS and WebM animations use a shared 256-color palette and frame differences to reduce file size while keeping the existing resolution and the frame-rate policy above. Error-diffusion dithering is limited to the changed region to avoid unnecessary changes in static areas. TGS conversion still works without FFmpeg, using the original Pillow encoder.
The installation script installs `gifsicle`. The bot first applies lossless optimization, then tries light color-loss compression (`--lossy=20`) for GIFs that are still at least 512 KiB. It keeps the lossy candidate only if it is at least 10% smaller than the lossless result. The setting is an encoder parameter, not a percentage of quality loss. Set `GIF_LOSSY = 0` in `sticker_gif.py` to use only lossless optimization.
These passes keep the dimensions, playback timing and transparency. They do not further resize the image or drop frames. If an optimization fails, times out or does not help enough, the bot keeps the previous result. Logs distinguish lossless and lossy savings and report the total reduction after GIF generation. Compression depends on the animation; a small lossless saving is normal once redundant frame data has already been removed.
The GIF is sent as a document to preserve the actual GIF file rather than Telegram's MP4 animation conversion.
Install the Python requirements for TGS support and the FFmpeg and gifsicle system packages together:
```Shell
bash install.sh
```

#### Run as systemd service
```INI
[Unit]
Description=Telegram SeSe Bot
After=network.target

[Service]
Type=simple
User=ubuntu
WorkingDirectory=/home/ubuntu/SeSeBot
ExecStart=/home/ubuntu/SeSeBot/venv/bin/python3 -u /home/ubuntu/SeSeBot/sesebot.py
Restart=always
RestartSec=30

[Install]
WantedBy=multi-user.target
```

#### Prevent unattended upgrades from restarting this service (Ubuntu)
Replace `sesebot.service` if your unit name is different.
```Shell
echo '$nrconf{override_rc}{qr(^sesebot\.service$)} = 0;' | sudo tee /etc/needrestart/conf.d/99-sesebot.conf
```
