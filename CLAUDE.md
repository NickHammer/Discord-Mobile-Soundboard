# Discord Soundboard Remote

Play a Discord server's soundboard sounds without touching the Discord app. A bot runs on a Raspberry Pi 5 on the home network. It follows the owner into voice channels and plays soundboard sounds when asked. The Pi also serves a phone button page, and an AutoHotkey script on the Windows desktop sends hotkey presses to it.

## Working with Nick (the owner)

- **Before making code changes, describe them and wait for a go-ahead.** Small fixes are included.
- **Never commit, push or deploy to the Pi without his explicit OK.**
- He's an application developer. Keep explanations short and technical.

## Architecture

```
Phone browser ──┐
                ├─ HTTP (LAN) ─► Pi: soundboard.py ──► Discord REST + voice gateway
AHK on Windows ─┘                 (discord.py bot + aiohttp web server, one process)
```

- `soundboard.py` contains the whole backend in one asyncio process:
  - A `discord.Client` subclass, `SoundboardBot`.
  - An aiohttp web server, started in `setup_hook` on the bot's event loop.
- **Auto-follow.** `on_voice_state_update` watches `OWNER_ID`. When he joins, moves or leaves a voice channel in `GUILD_ID`, the bot joins, moves or leaves with him. `/api/leave` turns auto-follow off and `/api/join` turns it back on.
- **Playing a sound.** The bot calls Discord's REST endpoint directly with aiohttp and its bot token:
  - Endpoint: `POST /channels/{voice_channel_id}/send-soundboard-sound` with `{"sound_id": ..., "source_guild_id"?: ...}`.
  - It doesn't go through discord.py's wrappers. That's deliberate, so the code doesn't depend on discord.py's version-specific soundboard API.
- **Sound list.** It comes from `GET /guilds/{id}/soundboard-sounds` (the response wraps the list in `items`) plus `GET /soundboard-default-sounds`. It's cached in memory and re-fetched with `?refresh=1`.
- **Finding sounds.** `find_sound` takes a sound ID or a name (case-insensitive). Server sounds come first, so they win name clashes with Discord's defaults.

### HTTP API (LAN only, no auth by design)

| Route | Purpose |
|---|---|
| `GET /` | Phone page (`static/index.html`) |
| `GET /api/status` | `{ready, auto_follow, channel, blocked, sounds_version}` (`blocked`: name of your channel if the bot lacks permission to join it; `sounds_version` bumps when the sound list changes, and the page reloads its buttons when it does) |
| `GET /api/sounds[?refresh=1]` | `{sounds: [{id, name, emoji, emoji_url, source, guild_id}]}` |
| `POST /api/play?id=` / `?name=` / plain-text body | Play a sound. Errors: 404 unknown sound, 409 owner not in voice or bot has no access, 502 Discord error or unreachable |
| `POST /api/join` / `POST /api/leave` | Turn auto-follow on or off |

## Files

- `soundboard.py`: the bot and web server.
- `static/index.html`: the phone page. Plain HTML, CSS and JS in one file, with no build step and no framework. Keep it that way.
  - Meant to be added to the iPhone home screen.
  - Polls `/api/status` every 5 seconds.
- `soundboard-hotkeys.ahk`: AutoHotkey **v2** script for the Windows desktop.
  - Uses `WinHttp.WinHttpRequest.5.1` for synchronous POSTs with short timeouts.
  - Shows errors as a tooltip.
- `soundboard.service`: systemd unit. `YOUR_USER` is a placeholder to replace.
- `.env.example`: copy it to `.env`. The keys are `DISCORD_TOKEN`, `GUILD_ID`, `OWNER_ID`, `PORT`, `INCLUDE_DEFAULT_SOUNDS`. `.env` is read by a small built-in parser, so there's no python-dotenv dependency.
- `requirements.txt`: `discord.py[voice]>=2.7.1` (2.7.0 added DAVE via `davey`; 2.6.x can't join voice) and `aiohttp`.

## Environment

- **Pi:** Raspberry Pi 5 (8GB), aarch64, Raspberry Pi OS. Reached by SSH. It already hosts other game servers, so don't touch other services.
- **Python on the Pi:** must run in a venv (`python3 -m venv .venv`). Bookworm's system Python is externally managed.
- **Desktop:** Windows with AutoHotkey v2.
- **Access:** LAN only. Nothing is exposed to the internet. If remote access is ever wanted, use Tailscale, not router port forwarding.
- **Users:** Nick only, so there's no auth on the API.

## Discord constraints and gotchas

- **The bot must be in the voice channel and not muted or deafened** (no `mute`, `self_deaf`, `deaf` or `suppress`), or the play endpoint fails. That's why it connects with `self_mute=False, self_deaf=False`.
- **Required permissions:** View Channel, Connect, Speak, Use Soundboard. The invite permission integer is `4398049657856`. Sounds from other servers would also need Use External Sounds plus `source_guild_id`, and the bot would have to be in the source server. That's currently out of scope.
- **The bot doesn't have Nitro.** It can use this server's sounds and Discord's default sounds only.
- **DAVE end-to-end encryption has been required for every voice connection since March 2026.** If `channel.connect()` fails or hangs, suspect discord.py's voice extras or version first.
- **Sounds play under the bot's name, not Nick's.** That's expected.
- **Never use a user account token (self-botting).** It's against Discord's terms and puts Nick's account at risk.
- **Intents:** `guilds`, `voice_states` and `expressions`, with no privileged intents. discord.py caches members who are in voice when the voice_states intent is on, and that's enough to find the owner. `expressions` delivers soundboard create/update/delete events, which trigger a sound-list reload.
- **Soundboard cooldowns or rate limits** come back as Discord 429s. They show up as 502 errors from `/api/play`, and the page shows them as a toast.

## Status

- **Windows smoke test passed (2026-12-14)** against the real server, with discord.py 2.7.1 on Python 3.12:
  - Voice connect with DAVE works.
  - Default and server sounds play.
  - Auto-follow works on join, move and leave.
  - The phone page works in a desktop browser.
- **Not deployed to the Pi yet.** Still to verify there:
  1. The phone page on iPhone Safari and from the home screen.
  2. The AHK script reaches `raspberrypi.local`. If mDNS doesn't resolve on Windows, fall back to the Pi's IP.
- The sound names in the AHK script are placeholders and need replacing with real names from the server.
- **Nick's voice channels are mostly private.** The bot needs View Channel, Connect, Speak and Use Soundboard on each one, ideally granted at category level.
  - Without them, the voice handshake hangs until discord.py's 30 s timeout. `follow_owner` therefore checks `permissions_for(guild.me)` first, skips the channel, and reports it as `blocked` in `/api/status`.
  - Inaccessible channels show up in logs as `#___hidden___`.

## Setup (for reference)

1. Developer Portal: create the app, open Bot, copy the token. Privileged intents aren't needed.
2. Invite the bot: `https://discord.com/oauth2/authorize?client_id=<APP_ID>&scope=bot&permissions=4398049657856`
3. On the Pi, run:
   ```
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   cp .env.example .env
   ```
   Then fill in `.env` and test with `.venv/bin/python soundboard.py`.
4. Run it as a service:
   ```
   sudo cp soundboard.service /etc/systemd/system/
   sudo systemctl enable --now soundboard
   journalctl -u soundboard -f
   ```
   Edit `YOUR_USER` in the service file first.
5. Desktop: set `PI_URL` and the sound names in `soundboard-hotkeys.ahk`, then run it. To start it with Windows, put a shortcut in `shell:startup`.

## Testing without Discord

To work on the web layer, stub `SoundboardBot` or monkeypatch `bot.api`, so the routes and page can be run locally without a token. Don't commit a real `.env`. Add `.env` and `.venv/` to `.gitignore`.
