"""Run once so the bot can read Spotify playlists."""
import base64, json, os, secrets, urllib.parse, urllib.request, webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()
client, secret = os.environ["SPOTIFY_CLIENT_ID"], os.environ["SPOTIFY_CLIENT_SECRET"]
REDIRECT = "http://127.0.0.1:8888/callback"
state = secrets.token_urlsafe(16)
result = {}

class Callback(BaseHTTPRequestHandler):
    def do_GET(self):
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query))
        if q.get("state") == state:
            result.update(q)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Done, you can close this tab.")

    def log_message(self, *args):
        pass

server = HTTPServer(("127.0.0.1", 8888), Callback)
webbrowser.open("https://accounts.spotify.com/authorize?" + urllib.parse.urlencode({
    "client_id": client, "response_type": "code", "redirect_uri": REDIRECT,
    "scope": "playlist-read-private playlist-read-collaborative", "state": state}))
while not result:
    server.handle_request()
if "code" not in result:
    raise SystemExit(f"Login failed: {result.get('error')}")

request = urllib.request.Request(
    "https://accounts.spotify.com/api/token",
    data=urllib.parse.urlencode({"grant_type": "authorization_code",
                                 "code": result["code"], "redirect_uri": REDIRECT}).encode(),
    headers={"Authorization": "Basic " + base64.b64encode(f"{client}:{secret}".encode()).decode()})
data = Path(os.getenv("DATA_DIR", "data"))
data.mkdir(exist_ok=True)
with urllib.request.urlopen(request) as response:
    (data / "spotify_token.txt").write_text(json.load(response)["refresh_token"])
print("Saved data/spotify_token.txt")