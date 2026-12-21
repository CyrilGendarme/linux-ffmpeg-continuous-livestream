"""Stream title, description and thumbnail, set directly on each platform (no Restream).

Each platform needs an OAuth app of your own: its client id and secret are
config options (youtube_client_id, twitch_client_id, kick_client_id and their
*_client_secret). After a one-time "Connect" on the show page, the tokens
live in settings.CHANNELS_STATE_PATH (mode 0600) and are refreshed as needed.

What each platform's API can change:

    YouTube  title, description, thumbnail   on the live broadcast (the active one, else the next upcoming one)
    Twitch   title                           the channel's stream title (Twitch makes its own thumbnails)
    Kick     title                           public API at api.kick.com

Facebook and Rumble have no such API for a stream key setup: set those on their sites.
"""

import base64
import hashlib
import json
import os
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from django.conf import settings

STATE_TTL_SECONDS = 600  # an authorization must come back within 10 minutes
REFRESH_MARGIN_SECONDS = 60
MAX_THUMBNAIL_BYTES = 2 * 1024 * 1024  # YouTube's limit
YOUTUBE_API = "https://www.googleapis.com/youtube/v3"
YOUTUBE_UPLOAD = "https://www.googleapis.com/upload/youtube/v3"
YOUTUBE_MAX_TITLE = 100
YOUTUBE_SNIPPET_KEYS = ("title", "description", "categoryId", "tags", "defaultLanguage", "defaultAudioLanguage")
TWITCH_API = "https://api.twitch.tv/helix"
KICK_API = "https://api.kick.com/public/v1"


@dataclass(frozen=True)
class Platform:
    name: str
    label: str
    authorize_url: str
    token_url: str
    scope: str
    fields: Tuple[str, ...]  # what can be changed: title, description, thumbnail
    console: str  # where to create the OAuth app
    pkce: bool = False
    extra_authorize: Tuple[Tuple[str, str], ...] = ()


PLATFORMS: Dict[str, Platform] = {
    "youtube": Platform(
        "youtube", "YouTube", "https://accounts.google.com/o/oauth2/v2/auth", "https://oauth2.googleapis.com/token",
        "https://www.googleapis.com/auth/youtube", ("title", "description", "thumbnail"),
        "https://console.cloud.google.com/apis/credentials",
        # offline + consent: Google returns a refresh token every time the account is connected.
        extra_authorize=(("access_type", "offline"), ("prompt", "consent")),
    ),
    "twitch": Platform(
        "twitch", "Twitch", "https://id.twitch.tv/oauth2/authorize", "https://id.twitch.tv/oauth2/token",
        "channel:manage:broadcast", ("title",), "https://dev.twitch.tv/console/apps",
    ),
    "kick": Platform(
        "kick", "Kick", "https://id.kick.com/oauth/authorize", "https://id.kick.com/oauth/token",
        "user:read channel:read channel:write", ("title",), "https://kick.com/settings/developer", pkce=True,
    ),
}

_lock = threading.Lock()
_pending: Dict[str, Tuple[str, float, str]] = {}  # OAuth state -> (platform, expiry (monotonic), PKCE verifier)


class ChannelError(Exception):
    def __init__(self, message: str, status: Optional[int] = None, oauth_error: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.oauth_error = oauth_error


def platform(name: str) -> Platform:
    try:
        return PLATFORMS[name]
    except KeyError:
        raise ChannelError(f"Unknown platform: {name}") from None


def credentials(config: dict, name: str) -> Optional[Tuple[str, str]]:
    """(client id, client secret) of a platform's OAuth app from the config, or None when not set."""
    client_id, client_secret = config.get(f"{name}_client_id"), config.get(f"{name}_client_secret")
    return (client_id, client_secret) if client_id and client_secret else None


# ------------------------------------------------------------------ storage


def _state_path() -> Path:
    return Path(settings.CHANNELS_STATE_PATH)


def _load() -> dict:
    try:
        data = json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _store(data: dict) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.chmod(temporary, 0o600)  # holds the platforms' tokens
    os.replace(temporary, path)


def _account(name: str) -> dict:
    account = _load().get(name)
    return account if isinstance(account, dict) else {}


def is_connected(name: str) -> bool:
    return bool(_account(name).get("refresh_token"))


def disconnect(name: str) -> None:
    with _lock:
        data = _load()
        data.pop(name, None)
        _store(data)


# ------------------------------------------------------------------ HTTP


def _error_message(raw: bytes, fallback: str) -> Tuple[str, str]:
    """(readable message, OAuth error code) from an error body of any of the platforms."""
    try:
        data = json.loads(raw)
    except ValueError:
        return fallback, ""
    if not isinstance(data, dict):
        return fallback, ""
    error = data.get("error")
    if isinstance(error, dict):  # Google
        return str(error.get("message") or fallback), ""
    oauth_error = error if isinstance(error, str) else ""
    message = data.get("error_description") or data.get("message") or oauth_error or fallback
    return str(message), oauth_error


def _request(label: str, method: str, url: str, body: Optional[bytes] = None, headers: Optional[dict] = None) -> dict:
    request = Request(url, data=body, method=method, headers=headers or {})
    try:
        with urlopen(request, timeout=20) as response:
            raw = response.read()
    except HTTPError as exc:
        message, oauth_error = _error_message(exc.read(), str(exc.reason))
        raise ChannelError(f"{label} refused the request ({exc.code}): {message}", exc.code, oauth_error) from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise ChannelError(f"{label} is unreachable: {exc}") from exc
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise ChannelError(f"{label} sent an unreadable response.") from exc


def _token_request(spec: Platform, creds: Tuple[str, str], fields: dict) -> None:
    """Exchange a code or a refresh token; stores the new tokens (keeping the refresh token if none comes back)."""
    body = urlencode({**fields, "client_id": creds[0], "client_secret": creds[1]}).encode()
    data = _request(spec.label, "POST", spec.token_url, body, {"Content-Type": "application/x-www-form-urlencoded"})
    if not data.get("access_token"):
        raise ChannelError(f"{spec.label} did not return an access token.")
    stored = _load()
    account = stored.get(spec.name) if isinstance(stored.get(spec.name), dict) else {}
    refresh_token = data.get("refresh_token") or account.get("refresh_token")
    if not refresh_token:
        raise ChannelError(f"{spec.label} did not return a refresh token: connect again.")
    account.update(access_token=data["access_token"], refresh_token=refresh_token,
                   expires_at=time.time() + float(data.get("expires_in") or 3600))
    stored[spec.name] = account
    _store(stored)


# ------------------------------------------------------------------ OAuth


def _pkce_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def authorize_url(name: str, creds: Tuple[str, str], redirect_uri: str) -> str:
    """Where to send the browser to connect a platform; remembers a single-use state."""
    spec = platform(name)
    state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    now = time.monotonic()
    with _lock:
        for key in [key for key, (_name, expiry, _verifier) in _pending.items() if expiry < now]:
            del _pending[key]
        _pending[state] = (name, now + STATE_TTL_SECONDS, verifier)
    query = {"response_type": "code", "client_id": creds[0], "redirect_uri": redirect_uri, "scope": spec.scope,
             "state": state, **dict(spec.extra_authorize)}
    if spec.pkce:
        query.update(code_challenge=_pkce_challenge(verifier), code_challenge_method="S256")
    return f"{spec.authorize_url}?{urlencode(query)}"


def complete_authorization(name: str, creds: Tuple[str, str], redirect_uri: str, code: str, state: str) -> None:
    spec = platform(name)
    with _lock:
        pending = _pending.pop(state, None)
    if pending is None or pending[0] != name or pending[1] < time.monotonic():
        raise ChannelError("This authorization link is unknown or expired. Start again from the show page.")
    fields = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri}
    if spec.pkce:
        fields["code_verifier"] = pending[2]
    with _lock:
        _token_request(spec, creds, fields)
    try:
        label = _ACCOUNT_NAMES[name](creds)
    except ChannelError:
        label = ""  # only shown on the page; the connection itself worked
    with _lock:
        stored = _load()
        stored.setdefault(name, {})["account"] = label
        _store(stored)


def _access_token(name: str, creds: Tuple[str, str]) -> str:
    spec = platform(name)
    with _lock:
        account = _account(name)
        if not account.get("refresh_token"):
            raise ChannelError(f"{spec.label} is not connected.")
        if account.get("expires_at", 0) - REFRESH_MARGIN_SECONDS > time.time():
            return account["access_token"]
        try:
            _token_request(spec, creds, {"grant_type": "refresh_token", "refresh_token": account["refresh_token"]})
        except ChannelError as exc:
            if exc.oauth_error == "invalid_grant" or exc.status in (400, 401):
                data = _load()
                data.pop(name, None)
                _store(data)
                raise ChannelError(f"The {spec.label} connection expired or was revoked: connect it again.") from exc
            raise
        return _account(name)["access_token"]


def _api(name: str, creds: Tuple[str, str], method: str, url: str, payload: Optional[dict] = None,
         body: Optional[bytes] = None, content_type: str = "") -> dict:
    headers = {"Authorization": f"Bearer {_access_token(name, creds)}"}
    if name == "twitch":
        headers["Client-Id"] = creds[0]
    if payload is not None:
        body = json.dumps(payload).encode()
        content_type = "application/json"
    if content_type:
        headers["Content-Type"] = content_type
    return _request(PLATFORMS[name].label, method, url, body, headers)


def _first(data: dict, what: str, label: str) -> dict:
    items = data.get("items") if "items" in data else data.get("data")
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        raise ChannelError(f"{label}: {what} not found.")
    return items[0]


# ------------------------------------------------------------------ YouTube


def _youtube_broadcast(creds) -> str:
    """The id of the live broadcast: the active one, else the next upcoming one."""
    for status in ("active", "upcoming"):
        query = urlencode({"part": "id", "broadcastStatus": status, "broadcastType": "all", "maxResults": 5})
        items = _api("youtube", creds, "GET", f"{YOUTUBE_API}/liveBroadcasts?{query}").get("items") or []
        if items:
            return items[0]["id"]
    raise ChannelError("YouTube: no live or upcoming broadcast on this channel (is the stream reaching YouTube?).")


def _youtube_snippet(creds, video_id: str) -> dict:
    data = _api("youtube", creds, "GET", f"{YOUTUBE_API}/videos?{urlencode({'part': 'snippet', 'id': video_id})}")
    return _first(data, "the broadcast's video", "YouTube").get("snippet") or {}


def _youtube_read(creds) -> dict:
    video_id = _youtube_broadcast(creds)
    snippet = _youtube_snippet(creds, video_id)
    thumbnails = snippet.get("thumbnails") or {}
    thumbnail = next((thumbnails[size]["url"] for size in ("maxres", "standard", "high", "medium", "default")
                      if isinstance(thumbnails.get(size), dict) and thumbnails[size].get("url")), "")
    return {"title": snippet.get("title", ""), "description": snippet.get("description", ""),
            "thumbnail_url": thumbnail, "url": f"https://www.youtube.com/watch?v={video_id}"}


def _youtube_write(creds, metadata: dict) -> None:
    title, description = metadata.get("title"), metadata.get("description")
    for text in (title, description):
        if text is not None and ("<" in text or ">" in text):
            raise ChannelError("YouTube does not accept < or > in titles and descriptions.")
    if title is not None and len(title) > YOUTUBE_MAX_TITLE:
        raise ChannelError(f"YouTube titles are at most {YOUTUBE_MAX_TITLE} characters.")
    video_id = _youtube_broadcast(creds)
    # videos.update replaces the whole snippet: send back what is there, with the changes.
    current = _youtube_snippet(creds, video_id)
    snippet = {key: current[key] for key in YOUTUBE_SNIPPET_KEYS if key in current}
    snippet.update({key: value for key, value in metadata.items() if key in ("title", "description")})
    _api("youtube", creds, "PUT", f"{YOUTUBE_API}/videos?part=snippet", {"id": video_id, "snippet": snippet})


def _youtube_thumbnail(creds, image: bytes, content_type: str) -> None:
    video_id = _youtube_broadcast(creds)
    query = urlencode({"videoId": video_id, "uploadType": "media"})
    _api("youtube", creds, "POST", f"{YOUTUBE_UPLOAD}/thumbnails/set?{query}", body=image, content_type=content_type)


def _youtube_account(creds) -> str:
    data = _api("youtube", creds, "GET", f"{YOUTUBE_API}/channels?part=snippet&mine=true")
    return _first(data, "channel", "YouTube").get("snippet", {}).get("title", "")


# ------------------------------------------------------------------ Twitch


def _twitch_user(creds) -> dict:
    account = _account("twitch")
    if account.get("user_id"):
        return {"id": account["user_id"], "display_name": account.get("account", "")}
    user = _first(_api("twitch", creds, "GET", f"{TWITCH_API}/users"), "user", "Twitch")
    with _lock:
        data = _load()
        if isinstance(data.get("twitch"), dict):
            data["twitch"]["user_id"] = user["id"]
            _store(data)
    return user


def _twitch_read(creds) -> dict:
    user = _twitch_user(creds)
    channel = _first(_api("twitch", creds, "GET", f"{TWITCH_API}/channels?broadcaster_id={user['id']}"),
                     "channel", "Twitch")
    return {"title": channel.get("title", ""), "url": f"https://www.twitch.tv/{channel.get('broadcaster_login', '')}"}


def _twitch_write(creds, metadata: dict) -> None:
    user = _twitch_user(creds)
    _api("twitch", creds, "PATCH", f"{TWITCH_API}/channels?broadcaster_id={user['id']}", {"title": metadata["title"]})


def _twitch_account(creds) -> str:
    return _twitch_user(creds).get("display_name", "")


# ------------------------------------------------------------------ Kick


def _kick_channel(creds) -> dict:
    return _first(_api("kick", creds, "GET", f"{KICK_API}/channels"), "channel", "Kick")


def _kick_read(creds) -> dict:
    channel = _kick_channel(creds)
    return {"title": channel.get("stream_title", ""), "url": f"https://kick.com/{channel.get('slug', '')}"}


def _kick_write(creds, metadata: dict) -> None:
    _api("kick", creds, "PATCH", f"{KICK_API}/channels", {"stream_title": metadata["title"]})


def _kick_account(creds) -> str:
    return _kick_channel(creds).get("slug", "")


_READERS = {"youtube": _youtube_read, "twitch": _twitch_read, "kick": _kick_read}
_WRITERS = {"youtube": _youtube_write, "twitch": _twitch_write, "kick": _kick_write}
_ACCOUNT_NAMES = {"youtube": _youtube_account, "twitch": _twitch_account, "kick": _kick_account}


# ------------------------------------------------------------------ public


def status(config: dict, redirect_uri) -> List[dict]:
    """Every platform: set up, connected, what it supports, and its current values when connected."""

    def one(name: str) -> dict:
        spec = PLATFORMS[name]
        creds = credentials(config, name)
        entry = {"platform": name, "label": spec.label, "fields": list(spec.fields), "console": spec.console,
                 "redirect_uri": redirect_uri(name), "configured": creds is not None,
                 "connected": creds is not None and is_connected(name), "account": _account(name).get("account", "")}
        if entry["connected"]:
            try:
                entry["current"] = _READERS[name](creds)
            except ChannelError as exc:
                entry["error"] = str(exc)
                entry["connected"] = is_connected(name)  # a revoked connection was just forgotten
        return entry

    with ThreadPoolExecutor(max_workers=len(PLATFORMS)) as pool:
        return list(pool.map(one, PLATFORMS))


def _targets(config: dict, platforms: Optional[Sequence[str]]) -> List[str]:
    names = list(PLATFORMS) if platforms is None else [name for name in PLATFORMS if name in platforms]
    return [name for name in names if credentials(config, name) and is_connected(name)]


def set_metadata(config: dict, metadata: dict, platforms: Optional[Sequence[str]] = None) -> List[dict]:
    """Set title and/or description on the selected connected platforms (default: all connected)."""

    def one(name: str) -> dict:
        spec = PLATFORMS[name]
        supported = {key: value for key, value in metadata.items() if key in spec.fields}
        skipped = [key for key in metadata if key not in spec.fields]
        result = {"platform": name, "name": spec.label, "ok": True, "skipped": skipped}
        if not supported:
            result.update(ok=False, unsupported=True, error=f"{spec.label} has no {' or '.join(skipped)}")
            return result
        try:
            _WRITERS[name](credentials(config, name), supported)
        except ChannelError as exc:
            result.update(ok=False, error=str(exc))
        return result

    with ThreadPoolExecutor(max_workers=len(PLATFORMS)) as pool:
        return list(pool.map(one, _targets(config, platforms)))


def image_type(image: bytes) -> str:
    """The content type of a JPEG or PNG image, '' for anything else."""
    if image.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if image.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    return ""


def set_thumbnail(config: dict, image: bytes, platforms: Optional[Sequence[str]] = None) -> List[dict]:
    """Upload a thumbnail (JPEG or PNG, at most 2 MB) to the selected connected platforms that take one."""
    content_type = image_type(image)
    results = []
    for name in _targets(config, platforms):
        spec = PLATFORMS[name]
        result = {"platform": name, "name": spec.label, "ok": True}
        if "thumbnail" not in spec.fields:
            result.update(ok=False, unsupported=True, error=f"{spec.label} makes its own thumbnails")
        else:
            try:
                _youtube_thumbnail(credentials(config, name), image, content_type)
            except ChannelError as exc:
                result.update(ok=False, error=str(exc))
        results.append(result)
    return results
