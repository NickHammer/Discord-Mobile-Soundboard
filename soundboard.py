#!/usr/bin/env python3
"""
Discord soundboard remote.

Runs a Discord bot that follows you into voice channels on one server and
plays that server's soundboard sounds (plus Discord's default sounds) on
request. A small web server on your home network serves a phone-friendly
button page and a tiny HTTP API that the AutoHotkey script calls.

Routes:
    GET  /                 phone page
    GET  /api/sounds       list of playable sounds (?refresh=1 to re-fetch)
    GET  /api/status       is the bot in voice, and where
    POST /api/play         play a sound: ?id=<sound id> or ?name=<sound name>,
                           or the id/name as a plain-text request body
    POST /api/join         follow you into voice again (turns auto-follow on)
    POST /api/leave        leave voice and stop following until /api/join
"""

import asyncio
import json
import logging
import os
import pathlib

import aiohttp
import discord
from aiohttp import web

BASE_DIR = pathlib.Path(__file__).resolve().parent
DISCORD_API = "https://discord.com/api/v10"

log = logging.getLogger("soundboard")


# --------------------------------------------------------------------------
# Config (.env next to this file, or real environment variables)
# --------------------------------------------------------------------------

def load_env_file(path: pathlib.Path) -> None:
    """Minimal .env reader so no extra dependency is needed."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_env_file(BASE_DIR / ".env")

TOKEN = os.environ["DISCORD_TOKEN"]
GUILD_ID = int(os.environ["GUILD_ID"])
OWNER_ID = int(os.environ["OWNER_ID"])
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8000"))
INCLUDE_DEFAULT_SOUNDS = os.environ.get("INCLUDE_DEFAULT_SOUNDS", "true").lower() in ("1", "true", "yes")


class DiscordAPIError(Exception):
    def __init__(self, status: int, payload):
        self.status = status
        self.payload = payload
        message = payload.get("message") if isinstance(payload, dict) else str(payload)
        # status 0 means the request never got an HTTP answer (network error/timeout)
        prefix = f"Discord API {status}" if status else "Can't reach Discord"
        super().__init__(f"{prefix}: {message}")


class NotInVoice(Exception):
    pass


# --------------------------------------------------------------------------
# Bot
# --------------------------------------------------------------------------

class SoundboardBot(discord.Client):
    def __init__(self) -> None:
        # No privileged intents needed: voice_states lets discord.py cache
        # members who are in voice, which is all we need to find you.
        intents = discord.Intents.none()
        intents.guilds = True
        intents.voice_states = True
        # Soundboard create/update/delete events, so new uploads show up
        # without a manual refresh. Not privileged either.
        intents.expressions = True
        super().__init__(intents=intents)

        self.rest: aiohttp.ClientSession | None = None
        self.sounds: list[dict] = []
        # Bumped whenever the sound list changes; the page polls it via
        # /api/status and reloads its buttons when it moves.
        self.sounds_version = 0
        self.auto_follow = True
        # Name of the owner's channel when the bot lacks permission to join it
        self.blocked_channel: str | None = None
        self._voice_lock = asyncio.Lock()
        self._web_runner: web.AppRunner | None = None

    # ---- lifecycle -------------------------------------------------------

    async def setup_hook(self) -> None:
        # Short timeout: the AHK script gives up after ~3 s, so fail fast.
        self.rest = aiohttp.ClientSession(
            headers={"Authorization": f"Bot {TOKEN}"},
            timeout=aiohttp.ClientTimeout(total=5),
        )
        self._web_runner = await start_web_server(self)

    async def close(self) -> None:
        if self._web_runner:
            await self._web_runner.cleanup()
        if self.rest:
            await self.rest.close()
        await super().close()

    async def on_ready(self) -> None:
        log.info("Logged in as %s (%s)", self.user, self.user.id if self.user else "?")
        if self.get_guild(GUILD_ID) is None:
            log.error("Bot is not in server %s. Invite it first (see README).", GUILD_ID)
            return
        try:
            await self.refresh_sounds()
        except Exception:
            log.exception("Could not load soundboard sounds")
        await self.follow_owner()

    # ---- soundboard changes ----------------------------------------------

    async def _sounds_changed(self, sound) -> None:
        if sound.guild is None or sound.guild.id != GUILD_ID:
            return
        log.info("Soundboard changed (%s), reloading sounds", sound.name)
        try:
            await self.refresh_sounds()
        except Exception:
            log.exception("Could not reload soundboard sounds")

    async def on_soundboard_sound_create(self, sound) -> None:
        await self._sounds_changed(sound)

    async def on_soundboard_sound_update(self, _before, after) -> None:
        await self._sounds_changed(after)

    async def on_soundboard_sound_delete(self, sound) -> None:
        await self._sounds_changed(sound)

    async def on_voice_state_update(self, member, before, after) -> None:
        if before.channel == after.channel:
            return
        if member.id == OWNER_ID:
            await self.follow_owner()
        elif self.user and member.id == self.user.id and self.auto_follow:
            # Someone else disconnected or moved the bot: go back to the owner.
            # Our own joins/moves/leaves also land here, but follow_owner is a
            # no-op once the bot is already where it should be. The short wait
            # lets discord.py finish tearing down a dropped voice client.
            await asyncio.sleep(1)
            await self.follow_owner()

    # ---- voice -----------------------------------------------------------

    @property
    def guild(self) -> discord.Guild | None:
        return self.get_guild(GUILD_ID)

    def owner_channel(self):
        guild = self.guild
        member = guild.get_member(OWNER_ID) if guild else None
        return member.voice.channel if member and member.voice else None

    async def follow_owner(self) -> None:
        """Join, move to, or leave voice so the bot sits wherever you are."""
        async with self._voice_lock:
            guild = self.guild
            if guild is None:
                return
            vc = guild.voice_client
            if vc and not vc.is_connected():
                # Stale client left behind by a forced disconnect: drop it.
                await vc.disconnect(force=True)
                vc = None
            target = self.owner_channel() if self.auto_follow else None

            missing = missing_permissions(target, guild.me) if target else []
            if missing:
                # Joining would just hang until discord.py's 30 s timeout, holding
                # the lock. Skip it, and leave any channel we're in so sounds
                # don't play somewhere the owner isn't.
                if self.blocked_channel != target.name:
                    log.warning("No access to #%s (missing: %s)", target.name, ", ".join(missing))
                self.blocked_channel = target.name
                target = None
            else:
                self.blocked_channel = None

            if target is None:
                if vc:
                    log.info("Leaving voice")
                    await vc.disconnect(force=False)
                return
            if vc and vc.channel and vc.channel.id == target.id:
                return
            try:
                if vc:
                    log.info("Moving to #%s", target.name)
                    await vc.move_to(target)
                else:
                    log.info("Joining #%s", target.name)
                    # The soundboard endpoint refuses users who are muted or
                    # deafened, so the bot joins un-muted and un-deafened.
                    await target.connect(self_mute=False, self_deaf=False, reconnect=True)
            except Exception:
                log.exception("Could not join #%s", target.name)

    def current_voice_channel(self):
        guild = self.guild
        vc = guild.voice_client if guild else None
        if vc and vc.is_connected() and vc.channel:
            return vc.channel
        return None

    # ---- Discord REST ----------------------------------------------------

    async def api(self, method: str, path: str, **kwargs):
        assert self.rest is not None
        try:
            async with self.rest.request(method, DISCORD_API + path, **kwargs) as resp:
                text = await resp.text()
                status = resp.status
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise DiscordAPIError(0, str(e) or type(e).__name__) from e
        try:
            payload = json.loads(text) if text else None
        except ValueError:
            # e.g. an HTML error page from Cloudflare on a 429/5xx
            payload = text[:200]
        if status >= 400:
            raise DiscordAPIError(status, payload)
        return payload

    async def refresh_sounds(self) -> None:
        sounds: list[dict] = []

        server = await self.api("GET", f"/guilds/{GUILD_ID}/soundboard-sounds")
        for s in (server or {}).get("items", []):
            if s.get("available", True):
                sounds.append(format_sound(s, "server"))

        if INCLUDE_DEFAULT_SOUNDS:
            for s in await self.api("GET", "/soundboard-default-sounds") or []:
                sounds.append(format_sound(s, "default"))

        if sounds != self.sounds:
            self.sounds_version += 1
        self.sounds = sounds
        log.info("Loaded %d sounds", len(sounds))

    def find_sound(self, key: str) -> dict | None:
        key = key.strip()
        for s in self.sounds:
            if s["id"] == key:
                return s
        lowered = key.lower()
        for s in self.sounds:  # server sounds come first, so they win name clashes
            if s["name"].lower() == lowered:
                return s
        return None

    async def play(self, sound: dict) -> None:
        channel = self.current_voice_channel()
        if channel is None and self.auto_follow:
            await self.follow_owner()
            channel = self.current_voice_channel()
        if channel is None:
            raise NotInVoice()

        body = {"sound_id": sound["id"]}
        if sound["guild_id"] and int(sound["guild_id"]) != channel.guild.id:
            body["source_guild_id"] = sound["guild_id"]
        await self.api("POST", f"/channels/{channel.id}/send-soundboard-sound", json=body)
        log.info("Played %s in #%s", sound["name"], channel.name)


REQUIRED_PERMISSIONS = ("view_channel", "connect", "speak", "use_soundboard")


def missing_permissions(channel, member) -> list[str]:
    """Voice permissions the bot lacks in channel (empty list = good to go)."""
    if member is None:
        return []  # can't tell; let the connect attempt decide
    perms = channel.permissions_for(member)
    return [p for p in REQUIRED_PERMISSIONS if not getattr(perms, p)]


def format_sound(s: dict, source: str) -> dict:
    emoji_id = s.get("emoji_id")
    return {
        "id": str(s["sound_id"]),
        "name": s.get("name") or "sound",
        "emoji": s.get("emoji_name"),
        "emoji_url": f"https://cdn.discordapp.com/emojis/{emoji_id}.webp?size=64" if emoji_id else None,
        "source": source,
        "guild_id": str(s["guild_id"]) if s.get("guild_id") else None,
    }


# --------------------------------------------------------------------------
# Web server (home network only)
# --------------------------------------------------------------------------

async def start_web_server(bot: SoundboardBot) -> web.AppRunner:
    routes = web.RouteTableDef()

    @routes.get("/")
    async def index(_request):
        return web.FileResponse(BASE_DIR / "static" / "index.html")

    @routes.get("/api/status")
    async def status(_request):
        channel = bot.current_voice_channel()
        return web.json_response({
            "ready": bot.is_ready(),
            "auto_follow": bot.auto_follow,
            "blocked": bot.blocked_channel,
            "sounds_version": bot.sounds_version,
            "channel": channel.name if channel else None,
        })

    @routes.get("/api/sounds")
    async def sounds(request):
        if request.query.get("refresh") or not bot.sounds:
            try:
                await bot.refresh_sounds()
            except DiscordAPIError as e:
                return web.json_response({"error": str(e)}, status=502)
        return web.json_response({"sounds": bot.sounds})

    @routes.post("/api/play")
    async def play(request):
        key = request.query.get("id") or request.query.get("name") or (await request.text())
        if not key or not key.strip():
            return web.json_response({"error": "Say which sound: ?id=... or ?name=..."}, status=400)
        sound = bot.find_sound(key)
        if sound is None:
            return web.json_response({"error": f"No sound called '{key.strip()}'"}, status=404)
        try:
            await bot.play(sound)
        except NotInVoice:
            if bot.blocked_channel:
                return web.json_response(
                    {"error": f"Bot has no access to #{bot.blocked_channel}"}, status=409)
            return web.json_response({"error": "You're not in a voice channel on the server"}, status=409)
        except DiscordAPIError as e:
            return web.json_response({"error": str(e)}, status=502)
        return web.json_response({"played": sound["name"]})

    @routes.post("/api/join")
    async def join(_request):
        bot.auto_follow = True
        await bot.follow_owner()
        channel = bot.current_voice_channel()
        return web.json_response({"channel": channel.name if channel else None})

    @routes.post("/api/leave")
    async def leave(_request):
        bot.auto_follow = False
        await bot.follow_owner()
        return web.json_response({"channel": None})

    app = web.Application()
    app.add_routes(routes)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, HOST, PORT).start()
    log.info("Web page on http://%s:%d", HOST, PORT)
    return runner


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    SoundboardBot().run(TOKEN, log_handler=None)


if __name__ == "__main__":
    main()
