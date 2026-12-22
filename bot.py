import asyncio, os, re, sqlite3
from pathlib import Path
from urllib.parse import urlparse

import aiohttp, discord, yt_dlp
from discord import app_commands
from dotenv import load_dotenv

load_dotenv()
GUILD = discord.Object(id=int(os.environ["GUILD_ID"]))
CACHE = Path("cache")
CACHE.mkdir(exist_ok=True)
MAX_SECONDS = 15 * 60
ALLOWED = ("youtube.com", "youtu.be", "soundcloud.com")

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
        print(f"Couldn't announce track: {e}")

# ---------- Resolving links into (url, title) ----------
async def spotify_tracks(url):
    match = re.search(r"/(track|album)/([A-Za-z0-9]+)", url)
    if not match:
        raise ValueError("Only Spotify track and album links are supported.")
    kind, item = match.groups()
    auth = aiohttp.BasicAuth(os.environ["SPOTIFY_CLIENT_ID"], os.environ["SPOTIFY_CLIENT_SECRET"])
    async with aiohttp.ClientSession(raise_for_status=True) as s:
        async with s.post("https://accounts.spotify.com/api/token",
                          data={"grant_type": "client_credentials"}, auth=auth) as r:
            token = (await r.json())["access_token"]
        path = f"tracks/{item}" if kind == "track" else f"albums/{item}/tracks?limit=50"
        async with s.get(f"https://api.spotify.com/v1/{path}",
                         headers={"Authorization": f"Bearer {token}"}) as r:
            data = await r.json()
    tracks = [data] if kind == "track" else data["items"]
    names = [f"{t['artists'][0]['name']} - {t['name']}" for t in tracks]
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
    if not any(host == d or host.endswith("." + d) for d in ALLOWED):
        raise ValueError("Use a YouTube, SoundCloud or Spotify link.")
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

async def cached_file(url):
    row = db.execute("SELECT path FROM cache WHERE url=?", (url,)).fetchone()
    if row and Path(row["path"]).exists():
        return row["path"]
    path = await asyncio.to_thread(download, url)
    with db:
        db.execute("INSERT OR REPLACE INTO cache VALUES(?,?)", (url, path))
    return path

# ---------- Bot ----------
class Bot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default(),
                         allowed_mentions=discord.AllowedMentions.none())
        self.tree = app_commands.CommandTree(self)
        self.player = None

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
            path = await cached_file(row["url"])
            # skipped or stopped while downloading?
            if not head() or head()["id"] != row["id"]:
                continue
            done = asyncio.Event()
            loop = asyncio.get_running_loop()
            source = await discord.FFmpegOpusAudio.from_probe(path)
            vc.play(source, after=lambda err: loop.call_soon_threadsafe(done.set))
            await announce(row)
            await done.wait()
            if not vc.is_connected():
                break
        except Exception as e:
            print(f"Failed on {row['title']}: {e}")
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

@command("play", "Play a link or search YouTube")
async def play(interaction: discord.Interaction, query: str):
    await interaction.response.defer()
    if not (vc := await join(interaction)):
        return
    try:
        tracks = await resolve(query)
    except Exception as e:
        return await interaction.followup.send(f"Couldn't load that: {e}"[:1900])
    with db:
        db.executemany("INSERT INTO queue(url,title,channel_id) VALUES(?,?,?)",
                       [(url, title, interaction.channel_id) for url, title in tracks])
    start_player(vc)
    name = tracks[0][1] if len(tracks) == 1 else f"{len(tracks)} tracks"
    await interaction.followup.send(f"Queued {name}"[:1900])

@command("resume", "Resume paused playback")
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

@command("skip", "Skip the current track")
async def skip(interaction: discord.Interaction):
    async def action(vc):
        if vc.is_playing() or vc.is_paused():
            vc.stop()
        elif row := head():
            remove(row["id"])
    await control(interaction, action, "Skipped.")

@command("stop", "Stop and clear the queue")
async def stop(interaction: discord.Interaction):
    async def action(vc):
        clear_all()
        vc.stop()
    await control(interaction, action, "Stopped.")

@command("leave", "Leave and clear the queue")
async def leave(interaction: discord.Interaction):
    async def action(vc):
        if bot.player:
            bot.player.cancel()
        clear_all()
        await vc.disconnect()
    await control(interaction, action, "Bye. Queue cleared.")

@command("clear", "Clear upcoming tracks, keeping the current one")
async def clear(interaction: discord.Interaction):
    async def action(vc):
        if row := head():
            with db:
                db.execute("DELETE FROM queue WHERE id>?", (row["id"],))
    await control(interaction, action, "Cleared upcoming tracks.")

@command("queue", "Show the queue")
async def show_queue(interaction: discord.Interaction):
    rows = db.execute("SELECT title FROM queue ORDER BY id LIMIT 15").fetchall()
    text = "\n".join(f"{i}. {r['title'][:100]}" for i, r in enumerate(rows, 1))
    await interaction.response.send_message(text[:1900] or "Queue is empty.")

bot.run(os.environ["DISCORD_TOKEN"])