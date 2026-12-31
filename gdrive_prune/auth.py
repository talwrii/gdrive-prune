"""Sign in to Google for the Drive scope (full access: it is what deleting needs), with no browser or open port
needed inside a jail.

The program prints a link; you open it in your own browser and Google redirects it to http://127.0.0.1:PORT/. In a
pip-vm jail (a policy with `hostserve` and `bind allow 127.0.0.1:*`) the host opens that port and hands over the socket,
so the jail's listener really is reachable from your browser. Anywhere else it is an ordinary local listener.
"""
import json
import secrets
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from gdrive_prune.config import DEFAULT_DIRECTORY as DEFAULT_AUTH_DIRECTORY
from gdrive_prune.config import write_private
from gdrive_prune.drive import SCOPE

CLIENT_FILE = "oauth-client.json"
TOKEN_FILE = "google-token.json"


def client_config(directory, credentials=None):
    """The OAuth client as Google's "installed" JSON: from --credentials, else oauth-client.json in the auth
    directory, else the client the previous login used (it is kept in the token file)."""
    sources = [Path(credentials)] if credentials else [Path(directory) / CLIENT_FILE]
    for path in sources:
        if path.is_file():
            config = json.loads(path.read_text())
            if not isinstance(config.get("installed"), dict):
                raise SystemExit(f"{path}: use the JSON of a Google Desktop app OAuth client")
            return config
    if credentials:
        raise SystemExit(f"{credentials}: no such file")
    token = Path(directory) / TOKEN_FILE
    if token.is_file():
        saved = json.loads(token.read_text())
        if saved.get("client_id") and saved.get("client_secret"):
            return {"installed": {
                "client_id": saved["client_id"], "client_secret": saved["client_secret"],
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": saved.get("token_uri") or "https://oauth2.googleapis.com/token",
                "redirect_uris": ["http://localhost"]}}
    raise SystemExit(f"no OAuth client: put the Desktop app JSON from Google Cloud Console at "
                     f"{Path(directory) / CLIENT_FILE}, or pass --credentials FILE")


def callback_parameters(path, state):
    """("code" | "error", value) if PATH is Google's genuine callback for this login, else None (a probe)."""
    parsed = urlsplit(path)
    if parsed.path != "/" or len(path) > 8192:
        return None
    query = parse_qs(parsed.query)
    received = query.get("state", [])
    if len(received) != 1 or not secrets.compare_digest(received[0], state):
        return None
    for field, other in (("code", "error"), ("error", "code")):
        if len(query.get(field, [])) == 1 and not query.get(other):
            return field, query[field][0]
    return None


def listener(address, handler):
    """The callback server. In a jail with hostserve its socket is opened by the host, so a browser can reach it."""
    try:
        from pip_vm_hostserve import bind, jailed
    except ImportError:
        return ThreadingHTTPServer(address, handler)
    if not jailed():
        return ThreadingHTTPServer(address, handler)
    server = ThreadingHTTPServer(address, handler, bind_and_activate=False)
    server.socket.close()
    server.socket = bind(*address)           # already listening
    server.server_address = server.socket.getsockname()
    server.server_port = server.server_address[1]
    return server


def wait_for_callback(flow, *, timeout=300, server_factory=listener, show=print, open_browser=webbrowser.open):
    """Run the callback server, print the sign-in link, and return the credentials once Google calls back."""
    done = threading.Event()
    result = []

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(2)
            super().setup()

        def log_message(self, *args):
            pass  # callback URLs carry the authorization code: never log them

        def do_GET(self):
            if self.headers.get("Host") != f"127.0.0.1:{server.server_port}":
                self.send_error(400, "Invalid host")
                return
            found = callback_parameters(self.path, state)
            if found is None:
                self.send_error(400, "Waiting for the Google login callback")
                return
            if not result:
                result.append(found)
                done.set()
            body = b"Login response received. You may return to the terminal."
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

    with server_factory(("127.0.0.1", 0), Handler) as server:
        server.daemon_threads = True
        flow.redirect_uri = f"http://127.0.0.1:{server.server_port}/"
        url, state = flow.authorization_url(access_type="offline", prompt="consent")
        show(f"Open this link to sign in (FULL access to your Google Drive: this tool deletes files, only after its checks):\n\n{url}\n")
        open_browser(url, new=1, autoraise=True)
        deadline = time.monotonic() + timeout
        while not done.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SystemExit("timed out waiting for the Google login: run auth again")
            server.timeout = min(0.2, remaining)
            server.handle_request()
    field, value = result[0]
    if field == "error":
        raise SystemExit(f"Google login was declined or failed ({value}); nothing was saved")
    flow.fetch_token(code=value)
    return flow.credentials


def login(directory=None, credentials=None, *, show=print, **options):
    """Sign in and save google-token.json in DIRECTORY. Refuses anything but exactly the Drive scope."""
    from google_auth_oauthlib.flow import InstalledAppFlow
    directory = Path(directory or DEFAULT_AUTH_DIRECTORY)
    flow = InstalledAppFlow.from_client_config(client_config(directory, credentials), [SCOPE],
                                               autogenerate_code_verifier=True)
    found = wait_for_callback(flow, show=show, **options)
    if set(found.granted_scopes or found.scopes or []) != {SCOPE}:
        raise SystemExit("Google returned scopes other than the Drive scope; nothing was saved")
    if not found.refresh_token:
        raise SystemExit("Google did not issue a refresh token; nothing was saved")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    token = directory / TOKEN_FILE
    if token.exists():
        backup = directory / (TOKEN_FILE + ".old")
        backup.write_bytes(token.read_bytes())
        backup.chmod(0o600)
    write_private(token, found.to_json())
    return token


def default_session(directory=None):
    """An authorised requests session from google-token.json in the config directory (`gdrive-prune auth` makes it)."""
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import AuthorizedSession, Request
    from google.oauth2.credentials import Credentials

    path = Path(directory or DEFAULT_AUTH_DIRECTORY) / TOKEN_FILE
    if not path.is_file():
        raise SystemExit(f"no saved Google login at {path}\nsign in with: gdrive-prune auth")
    saved = json.loads(path.read_text())
    if set(saved.get("scopes", [])) != {SCOPE}:
        raise SystemExit("refusing credentials with scopes other than the Drive scope")
    credentials = Credentials.from_authorized_user_info(saved, [SCOPE])
    if not credentials.valid:
        try:
            credentials.refresh(Request())
        except RefreshError as error:
            raise SystemExit(f"Google refused the saved login ({error}): sign in again with `gdrive-prune auth`") from None
        if set(credentials.granted_scopes or credentials.scopes or []) != {SCOPE}:
            raise SystemExit("unexpected scopes after token refresh")
        write_private(path, credentials.to_json())
    return AuthorizedSession(credentials)
