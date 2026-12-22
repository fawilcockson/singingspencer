import asyncio, hashlib, logging, os, random, re, sqlite3, time
from pathlib import Path
from urllib.parse import unquote, urlparse

import aiohttp, discord, yt_dlp
from discord import app_commands
from dotenv import load_dotenv

load_dotenv()
log = logging.getLogger("musicbot")
PREFETCH = 3
DATA = Path(os.getenv("DATA_DIR", "data"))
CACHE = DATA / "cache"
CACHE.mkdir(parents=True, exist_ok=True)
MAX_FILE_BYTES = 100 * 1024 * 1024
MAX_CACHE_BYTES = max(int(float(os.getenv("CACHE_MAX_GB") or 5) * 1024**3), 1024**3)
MAX_SECONDS = 15 * 60
ALLOWED = ("youtube.com", "youtu.be", "soundcloud.com")
DISCORD_HOSTS = ("cdn.discordapp.com", "media.discordapp.net")
MAX_MP3_BYTES = 50 * 1024 * 1024
SPOTIFY_TOKEN = DATA / "spotify_token.txt"

db = sqlite3.connect(DATA / "bot.db")
db.row_factory = sqlite3.Row
db.executescript("""
DROP TABLE IF EXISTS queue;
CREATE TABLE queue(id INTEGER PRIMARY KEY, url TEXT, title TEXT, channel_id INTEGER, guild_id INTEGER);
CREATE TABLE IF NOT EXISTS cache(url TEXT PRIMARY KEY, path TEXT);
""")

def queued(guild_id, limit=-1):
    return db.execute("SELECT * FROM queue WHERE guild_id=? ORDER BY id LIMIT ?",
                      (guild_id, limit)).fetchall()

def head(guild_id):
    return next(iter(queued(guild_id, 1)), None)

def remove(*row_ids):
    with db:
        db.executemany("DELETE FROM queue WHERE id=?", [(i,) for i in row_ids])

def clear_all(guild_id):
    with db:
        db.execute("DELETE FROM queue WHERE guild_id=?", (guild_id,))

def active_guilds():
    return [r[0] for r in db.execute("SELECT DISTINCT guild_id FROM queue")]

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
        "max_filesize": MAX_FILE_BYTES,
        "quiet": True,
        "match_filter": yt_dlp.utils.match_filter_func(f"!is_live & duration <=? {MAX_SECONDS}"),
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    if "entries" in info:
        info = next(iter(info["entries"]), {})
    files = info.get("requested_downloads")
    if not files or not Path(files[0]["filepath"]).exists():
        raise ValueError("Nothing downloaded (no result, live stream, too long or too big).")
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

def prune_cache(room=0):
    """Delete least recently used files until there is space for `room` bytes."""
    keep = {lookup(r["url"]) for g in active_guilds() for r in queued(g, PREFETCH + 1)}
    files = sorted((f for f in CACHE.iterdir() if f.is_file()), key=lambda f: f.stat().st_mtime)
    total = sum(f.stat().st_size for f in files)
    for f in files:
        if total + room <= MAX_CACHE_BYTES:
            break
        if str(f) in keep:
            continue
        size = f.stat().st_size
        try:
            f.unlink()
        except OSError as e:
            log.warning("Couldn't remove %s: %s", f.name, e)
            continue
        total -= size
        log.info("Cache full, removed %s", f.name)

async def cached_file(url, title):
    async with download_lock:  # one download at a time, never the same file twice
        if path := lookup(url):
            log.info("Cache hit: %s", title)
            os.utime(path)  # mark as recently used
            return path
        prune_cache(room=2 * MAX_FILE_BYTES)  # leave room before writing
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
        per_guild = [queued(g, PREFETCH + 1)[1:] for g in active_guilds()]
        # every server's next track first, then the ones after
        rows = [r for i in range(PREFETCH) for q in per_guild for r in q[i:i + 1]]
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
        self.players = {}
        self.prefetcher = None

    async def setup_hook(self):
        await self.tree.sync()

    async def on_voice_state_update(self, member, before, after):
        if member.id != self.user.id or not before.channel or after.channel:
            return
        await asyncio.sleep(10)  # allow for a brief reconnect
        vc = member.guild.voice_client
        if not vc or not vc.is_connected():
            stop_player(member.guild.id)
            clear_all(member.guild.id)

bot = Bot()

async def play_queue(vc):
    guild_id = vc.guild.id
    while vc.is_connected() and (row := head(guild_id)):
        try:
            path = await cached_file(row["url"], row["title"])
            source = await discord.FFmpegOpusAudio.from_probe(path)
            # skipped or stopped while we were getting it ready?
            current = head(guild_id)
            if not current or current["id"] != row["id"]:
                source.cleanup()
                continue
            done = asyncio.Event()
            loop = asyncio.get_running_loop()
            vc.play(source, after=lambda err: loop.call_soon_threadsafe(done.set))
            log.info("[%s] Now playing: %s", vc.guild.name, row["title"])
            prefetch()
            await announce(row)
            await done.wait()
            if not vc.is_connected():
                break
        except Exception:
            log.exception("Playback failed: %s", row["title"])
        remove(row["id"])

def start_player(vc):
    task = bot.players.get(vc.guild.id)
    if task is None or task.done():
        bot.players[vc.guild.id] = asyncio.create_task(play_queue(vc))

def stop_player(guild_id):
    if task := bot.players.pop(guild_id, None):
        task.cancel()

async def join(interaction):
    voice = interaction.user.voice
    vc = interaction.guild.voice_client
    if not voice or (vc and vc.channel != voice.channel):
        await interaction.followup.send("Join my voice channel first.")
        return None
    return vc or await voice.channel.connect(self_deaf=True)

def command(name, description):
    def register(func):
        cmd = bot.tree.command(name=name, description=description)(func)
        return app_commands.guild_only(cmd)
    return register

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
        db.executemany("INSERT INTO queue(url,title,channel_id,guild_id) VALUES(?,?,?,?)",
                       [(url, title, interaction.channel_id, interaction.guild_id)
                        for url, title in tracks])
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

def advance(vc, count):
    """Drop the first `count` tracks, including the current one."""
    rows = queued(vc.guild.id, count)
    if vc.is_playing() or vc.is_paused():
        remove(*[r["id"] for r in rows[1:]])
        vc.stop()  # the player removes the current track
    else:
        remove(*[r["id"] for r in rows])
    prefetch()

@command("skip", "Skip")
@app_commands.describe(count="How many")
async def skip(interaction: discord.Interaction, count: app_commands.Range[int, 1] = 1):
    async def action(vc):
        advance(vc, count)
    await control(interaction, action, f"Skipped {min(count, len(queued(interaction.guild_id)))}.")

@command("jump", "Jump")
@app_commands.describe(track="Queue number")
async def jump(interaction: discord.Interaction, track: int):
    total = len(queued(interaction.guild_id))
    if not 2 <= track <= total:
        return await interaction.response.send_message(
            f"Pick a number from 2 to {total}." if total > 1 else "Nothing to jump to.",
            ephemeral=True)
    async def action(vc):
        advance(vc, track - 1)
    await control(interaction, action, f"Jumped to {track}.")

@command("stop", "Stop")
async def stop(interaction: discord.Interaction):
    async def action(vc):
        clear_all(vc.guild.id)
        vc.stop()
    await control(interaction, action, "Stopped.")

@command("leave", "Leave")
async def leave(interaction: discord.Interaction):
    async def action(vc):
        stop_player(vc.guild.id)
        clear_all(vc.guild.id)
        await vc.disconnect()
    await control(interaction, action, "Bye. Queue cleared.")

@command("clear", "Clear queue")
async def clear(interaction: discord.Interaction):
    async def action(vc):
        remove(*[r["id"] for r in queued(vc.guild.id)[1:]])
    await control(interaction, action, "Cleared upcoming tracks.")

@command("shuffle", "Shuffle queue")
async def shuffle(interaction: discord.Interaction):
    async def action(vc):
        upcoming = queued(vc.guild.id)[1:]
        reorder(upcoming, random.sample(upcoming, len(upcoming)))
    await control(interaction, action, "Shuffled.")

@command("move", "Move track")
@app_commands.describe(track="Queue number", to="New number")
async def move(interaction: discord.Interaction, track: int, to: int):
    rows = queued(interaction.guild_id)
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
    rows = queued(interaction.guild_id, 15)
    text = "\n".join(f"{i}. {r['title'][:100]}" for i, r in enumerate(rows, 1))
    await interaction.response.send_message(text[:1900] or "Queue is empty.")

@bot.event
async def on_ready():
    log.info("Cache limit: %.1f GB", MAX_CACHE_BYTES / 1024**3)
    log.info("Logged in as %s", bot.user)
    # remove the old single-server commands so they don't show up twice
    for guild in bot.guilds:
        await bot.tree.sync(guild=guild)

@bot.event
async def on_app_command_completion(interaction, cmd):
    log.info("/%s used by %s", cmd.name, interaction.user)

@bot.tree.error
async def on_command_error(interaction, error):
    log.error("Command failed", exc_info=error)

for leftover in (*CACHE.glob("*.part"), *CACHE.glob("*.ytdl")):
    leftover.unlink()
prune_cache()
bot.run(os.environ["DISCORD_TOKEN"], root_logger=True)