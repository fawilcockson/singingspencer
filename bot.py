import asyncio, hashlib, logging, os, random, re, sqlite3, time
from pathlib import Path
from urllib.parse import unquote, urlparse

import aiohttp, discord, yt_dlp
from discord import app_commands
from dotenv import load_dotenv

load_dotenv()
log = logging.getLogger("musicbot")
PREFETCH = 3
GUILD = discord.Object(id=int(os.environ["GUILD_ID"]))
CACHE = Path("cache")
CACHE.mkdir(exist_ok=True)
MAX_SECONDS = 15 * 60
ALLOWED = ("youtube.com", "youtu.be", "soundcloud.com")
DISCORD_HOSTS = ("cdn.discordapp.com", "media.discordapp.net")
MAX_MP3_BYTES = 50 * 1024 * 1024
SPOTIFY_TOKEN = Path("spotify_token.txt")

db = sqlite3.connect("bot.db")
db.row_factory = sqlite3.Row
db.executescript("""
DROP TABLE IF EXISTS queue;
CREATE TABLE queue(id INTEGER PRIMARY KEY, url TEXT, title TEXT, channel_id INTEGER);
CREATE TABLE IF NOT EXISTS cache(url TEXT PRIMARY KEY, path TEXT);
""")

def head():
    return db.execute("SELECT * FROM queue ORDER BY id LIMIT 1").fetchone()

def remove(row_id):
    with db:
        db.execute("DELETE FROM queue WHERE id=?", (row_id,))

def clear_all():
    with db:
        db.execute("DELETE FROM queue")

async def announce(row):
    try:
        channel = bot.get_partial_messageable(row["channel_id"])
        title = discord.utils.escape_markdown(row["title"])
        await channel.send(f"Now playing: {title}"[:1900])
    except discord.HTTPException as e:
        log.warning("Couldn't announce track: %s", e)

# ---------- Resolving links into (url, title) ----------
async def spotify_tracks(url):
    match = re.search(r"/(track|album|playlist)/([A-Za-z0-9]+)", url)
    if not match:
        raise ValueError("Use a track, album or playlist link.")
    kind, item = match.groups()
    auth = aiohttp.BasicAuth(os.environ["SPOTIFY_CLIENT_ID"], os.environ["SPOTIFY_CLIENT_SECRET"])
    grant = {"grant_type": "client_credentials"}
    if kind == "playlist":  # needs your own login
        if not SPOTIFY_TOKEN.exists():
            raise ValueError("Run spotify_login.py first.")
        grant = {"grant_type": "refresh_token", "refresh_token": SPOTIFY_TOKEN.read_text().strip()}
    async with aiohttp.ClientSession(raise_for_status=True) as s:
        async with s.post("https://accounts.spotify.com/api/token", data=grant, auth=auth) as r:
            token = await r.json()
        if kind == "playlist" and token.get("refresh_token"):
            SPOTIFY_TOKEN.write_text(token["refresh_token"])
        path = {"track": f"tracks/{item}",
                "album": f"albums/{item}/tracks?limit=50",
                "playlist": f"playlists/{item}/items?limit=50"}[kind]
        next_url, tracks = f"https://api.spotify.com/v1/{path}", []
        headers = {"Authorization": f"Bearer {token['access_token']}"}
        while next_url and len(tracks) < 200:
            async with s.get(next_url, headers=headers) as r:
                data = await r.json()
            if kind == "track":
                tracks, next_url = [data], None
                continue
            entries = data["items"]
            if kind == "playlist":
                entries = [e.get("item") or e.get("track") for e in entries]
            tracks += [t for t in entries if t and t.get("artists")]
            next_url = data.get("next")
    names = [f"{t['artists'][0]['name']} - {t['name']}" for t in tracks[:200]]
    # Spotify gives us names only; the audio comes from a YouTube search
    return [(f"ytsearch1:{n}", n) for n in names]

def yt_lookup(query):
    opts = {"extract_flat": "in_playlist", "quiet": True, "playlistend": 50}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(query, download=False)
    entries = info["entries"] if "entries" in info else [info]
    result = []
    for e in entries:
        url = e.get("webpage_url") or e["url"]
        result.append((url, e.get("title") or url))
    return result

async def resolve(query):
    if not query.startswith(("http://", "https://")):
        return await asyncio.to_thread(yt_lookup, f"ytsearch1:{query}")
    host = urlparse(query).hostname or ""
    if host == "open.spotify.com":
        return await spotify_tracks(query)
    if host in DISCORD_HOSTS:
        name = unquote(Path(urlparse(query).path).name)
        if not name.lower().endswith(".mp3"):
            raise ValueError("Only MP3 files are supported from Discord.")
        return [(query, name)]
    if not any(host == d or host.endswith("." + d) for d in ALLOWED):
        raise ValueError("Use a YouTube, SoundCloud, Spotify or Discord MP3 link.")
    return await asyncio.to_thread(yt_lookup, query)

# ---------- Downloading with a local cache ----------
def download(url):
    opts = {
        "format": "bestaudio/best",
        "outtmpl": str(CACHE / "%(extractor)s-%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "match_filter": yt_dlp.utils.match_filter_func(f"!is_live & duration <=? {MAX_SECONDS}"),
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    if "entries" in info:
        info = next(iter(info["entries"]), {})
    files = info.get("requested_downloads")
    if not files:
        raise ValueError("Nothing downloaded (no result, live stream or too long).")
    return files[0]["filepath"]

async def download_mp3(url):
    key = hashlib.sha256(urlparse(url).path.encode()).hexdigest()[:24]
    path = CACHE / f"discord-{key}.mp3"
    if path.exists():
        return str(path)
    async with aiohttp.ClientSession(raise_for_status=True) as s:
        async with s.get(url, allow_redirects=False) as r:
            if r.status != 200:
                raise ValueError("Couldn't download that file.")
            data = bytearray()
            async for chunk in r.content.iter_chunked(65536):
                data += chunk
                if len(data) > MAX_MP3_BYTES:
                    raise ValueError("MP3 is over 50 MB.")
    path.write_bytes(data)
    return str(path)

download_lock = asyncio.Lock()
failed = set()

def lookup(url):
    row = db.execute("SELECT path FROM cache WHERE url=?", (url,)).fetchone()
    return row["path"] if row and Path(row["path"]).exists() else None

async def cached_file(url, title):
    async with download_lock:  # one download at a time, never the same file twice
        if path := lookup(url):
            log.info("Cache hit: %s", title)
            return path
        log.info("Downloading: %s", title)
        started = time.monotonic()
        if urlparse(url).hostname in DISCORD_HOSTS:
            path = await download_mp3(url)
        else:
            path = await asyncio.to_thread(download, url)
        with db:
            db.execute("INSERT OR REPLACE INTO cache VALUES(?,?)", (url, path))
        log.info("Downloaded: %s (%.1f MB in %.1fs)", title,
                 Path(path).stat().st_size / 1e6, time.monotonic() - started)
        return path

async def prefetch_upcoming():
    while True:
        rows = db.execute("SELECT * FROM queue ORDER BY id LIMIT ? OFFSET 1", (PREFETCH,)).fetchall()
        row = next((r for r in rows if r["url"] not in failed and not lookup(r["url"])), None)
        if not row:
            return
        try:
            await cached_file(row["url"], row["title"])
        except Exception:
            failed.add(row["url"])
            log.exception("Pre-download failed: %s", row["title"])

def prefetch():
    if bot.prefetcher is None or bot.prefetcher.done():
        bot.prefetcher = asyncio.create_task(prefetch_upcoming())

def reorder(old_rows, new_rows):
    with db:
        db.executemany("UPDATE queue SET url=?, title=?, channel_id=? WHERE id=?",
                       [(n["url"], n["title"], n["channel_id"], o["id"])
                        for o, n in zip(old_rows, new_rows)])
    prefetch()

# ---------- Bot ----------
class Bot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default(),
                         allowed_mentions=discord.AllowedMentions.none())
        self.tree = app_commands.CommandTree(self)
        self.player = None
        self.prefetcher = None

    async def setup_hook(self):
        await self.tree.sync(guild=GUILD)

    async def on_voice_state_update(self, member, before, after):
        if member.id != self.user.id or not before.channel or after.channel:
            return
        await asyncio.sleep(10)  # allow for a brief reconnect
        vc = member.guild.voice_client
        if not vc or not vc.is_connected():
            if self.player:
                self.player.cancel()
            clear_all()

bot = Bot()

async def play_queue(vc):
    while vc.is_connected() and (row := head()):
        try:
            path = await cached_file(row["url"], row["title"])
            # skipped or stopped while downloading?
            if not head() or head()["id"] != row["id"]:
                continue
            done = asyncio.Event()
            loop = asyncio.get_running_loop()
            source = await discord.FFmpegOpusAudio.from_probe(path)
            vc.play(source, after=lambda err: loop.call_soon_threadsafe(done.set))
            log.info("Now playing: %s", row["title"])
            prefetch()
            await announce(row)
            await done.wait()
            if not vc.is_connected():
                break
        except Exception:
            log.exception("Playback failed: %s", row["title"])
        remove(row["id"])

def start_player(vc):
    if bot.player is None or bot.player.done():
        bot.player = asyncio.create_task(play_queue(vc))

async def join(interaction):
    voice = interaction.user.voice
    vc = interaction.guild.voice_client
    if not voice or (vc and vc.channel != voice.channel):
        await interaction.followup.send("Join my voice channel first.")
        return None
    return vc or await voice.channel.connect(self_deaf=True)

def command(name, description):
    return bot.tree.command(name=name, description=description, guild=GUILD)

@command("play", "Play something")
@app_commands.describe(query="Link or query")
async def play(interaction: discord.Interaction, query: str):
    await interaction.response.defer()
    if not (vc := await join(interaction)):
        return
    try:
        tracks = await resolve(query)
        if not tracks:
            raise ValueError("Nothing found.")
    except Exception as e:
        log.warning("Couldn't load %r: %s", query, e)
        return await interaction.followup.send(f"Couldn't load that: {e}"[:1900])
    with db:
        db.executemany("INSERT INTO queue(url,title,channel_id) VALUES(?,?,?)",
                       [(url, title, interaction.channel_id) for url, title in tracks])
    log.info("Queued %d track(s) for %s", len(tracks), interaction.user)
    start_player(vc)
    prefetch()
    name = tracks[0][1] if len(tracks) == 1 else f"{len(tracks)} tracks"
    await interaction.followup.send(f"Queued {name}"[:1900])

@command("resume", "Resume")
async def resume(interaction: discord.Interaction):
    await interaction.response.defer()
    if vc := await join(interaction):
        vc.resume() if vc.is_paused() else start_player(vc)
        await interaction.followup.send("Resumed.")

async def control(interaction, action, reply):
    vc = interaction.guild.voice_client
    voice = interaction.user.voice
    if not vc or not voice or voice.channel != vc.channel:
        return await interaction.response.send_message("Join my voice channel first.", ephemeral=True)
    await action(vc)
    await interaction.response.send_message(reply)

@command("pause", "Pause")
async def pause(interaction: discord.Interaction):
    async def action(vc): vc.pause()
    await control(interaction, action, "Paused.")

@command("skip", "Skip")
async def skip(interaction: discord.Interaction):
    async def action(vc):
        if vc.is_playing() or vc.is_paused():
            vc.stop()
        elif row := head():
            remove(row["id"])
    await control(interaction, action, "Skipped.")

@command("stop", "Stop")
async def stop(interaction: discord.Interaction):
    async def action(vc):
        clear_all()
        vc.stop()
    await control(interaction, action, "Stopped.")

@command("leave", "Leave")
async def leave(interaction: discord.Interaction):
    async def action(vc):
        if bot.player:
            bot.player.cancel()
        clear_all()
        await vc.disconnect()
    await control(interaction, action, "Bye. Queue cleared.")

@command("clear", "Clear queue")
async def clear(interaction: discord.Interaction):
    async def action(vc):
        if row := head():
            with db:
                db.execute("DELETE FROM queue WHERE id>?", (row["id"],))
    await control(interaction, action, "Cleared upcoming tracks.")

@command("shuffle", "Shuffle queue")
async def shuffle(interaction: discord.Interaction):
    async def action(vc):
        upcoming = db.execute("SELECT * FROM queue ORDER BY id LIMIT -1 OFFSET 1").fetchall()
        reorder(upcoming, random.sample(upcoming, len(upcoming)))
    await control(interaction, action, "Shuffled.")

@command("move", "Move track")
@app_commands.describe(track="Queue number", to="New number")
async def move(interaction: discord.Interaction, track: int, to: int):
    rows = db.execute("SELECT * FROM queue ORDER BY id").fetchall()
    # number 1 is the current track, so it stays put
    if not (2 <= track <= len(rows) and 2 <= to <= len(rows)):
        return await interaction.response.send_message(
            f"Pick numbers from 2 to {len(rows)}." if len(rows) > 1 else "Nothing to move.",
            ephemeral=True)
    async def action(vc):
        new = list(rows)
        new.insert(to - 1, new.pop(track - 1))
        reorder(rows, new)
    await control(interaction, action, f"Moved {track} to {to}.")

@command("queue", "Show queue")
async def show_queue(interaction: discord.Interaction):
    rows = db.execute("SELECT title FROM queue ORDER BY id LIMIT 15").fetchall()
    text = "\n".join(f"{i}. {r['title'][:100]}" for i, r in enumerate(rows, 1))
    await interaction.response.send_message(text[:1900] or "Queue is empty.")

@bot.event
async def on_ready():
    log.info("Logged in as %s", bot.user)

@bot.event
async def on_app_command_completion(interaction, cmd):
    log.info("/%s used by %s", cmd.name, interaction.user)

@bot.tree.error
async def on_command_error(interaction, error):
    log.error("Command failed", exc_info=error)

bot.run(os.environ["DISCORD_TOKEN"], root_logger=True)