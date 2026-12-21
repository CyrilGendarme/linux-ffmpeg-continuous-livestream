"""Show page, without Restream: title/description/thumbnail on each platform, and destinations on or off.

    GET    /api/channels/                      every platform: set up, connected, current title...
    POST   /api/channels/                      {"title"?, "description"?, "platforms"?: ["youtube", ...]}
    POST   /api/channels/thumbnail/            multipart: thumbnail=<JPEG/PNG file>, platforms?=youtube,...
    POST   /api/channels/<platform>/connect/   the URL to open to connect the account
    DELETE /api/channels/<platform>/           forget the connection
    GET    /channels/<platform>/callback/      where the platform sends the browser back
    GET    /api/destinations/                  the switcher's destinations (keys hidden), on or off
    POST   /api/destinations/                  {"id": "...", "on": true|false}: applied by the running switcher
"""

import hashlib
import json

from django.conf import settings
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.utils.html import escape
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from livestream.config import parse_list
from livestream.manage import mask, platform_of

from . import channels
from .auth import check_secret
from .config_views import _read_config, _show_target, _write_config, _write_lock

MAX_TITLE_LENGTH = 140  # Twitch's and Kick's limit; YouTube's is 100 and is checked there
MAX_DESCRIPTION_LENGTH = 5000


def _config():
    try:
        return _read_config(), None
    except (OSError, ValueError) as exc:
        return None, JsonResponse({"detail": f"Could not read the config: {exc}"}, status=500)


def _redirect_uri(request, name: str) -> str:
    base = settings.CHANNELS_REDIRECT_BASE.rstrip("/") or request.build_absolute_uri("/").rstrip("/")
    return f"{base}/channels/{name}/callback/"


def _platforms_arg(value):
    """None (all) or a list of known platform names; raises ValueError otherwise."""
    if value is None or value == "":
        return None
    if isinstance(value, str):
        value = [item.strip() for item in value.split(",") if item.strip()]
    if not isinstance(value, list) or not all(isinstance(item, str) and item in channels.PLATFORMS for item in value):
        raise ValueError(f"'platforms' must be a list of: {', '.join(channels.PLATFORMS)}")
    return value


def _summary(results, what: str) -> dict:
    updated = [result for result in results if result["ok"]]
    skipped = [result for result in results if result.get("unsupported")]
    failed = [result for result in results if not result["ok"] and not result.get("unsupported")]
    if not results:
        message = "No platform is connected."
    elif not updated and not failed:
        message = f"No connected platform takes a {what}."
    else:
        message = f"{what.capitalize()} set on {len(updated)} of {len(updated) + len(failed)} platform(s)."
    if skipped:
        message += f" Not available on: {', '.join(result['name'] for result in skipped)}."
    return {"ok": bool(updated) and not failed, "results": results, "message": message}


@csrf_exempt  # authenticated by a header secret, not by cookies
@never_cache
@require_http_methods(["GET", "POST"])
def channels_api(request):
    denied = check_secret(request)
    if denied is not None:
        return denied
    config, problem = _config()
    if problem:
        return problem

    if request.method == "GET":
        return JsonResponse({"platforms": channels.status(config, lambda name: _redirect_uri(request, name))})

    try:
        payload = json.loads(request.body.decode("utf-8"))
    except (TypeError, ValueError, UnicodeDecodeError):
        return JsonResponse({"detail": "Request body must be valid JSON."}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({"detail": "Expected {\"title\": \"...\", \"description\": \"...\"}."}, status=400)
    metadata = {}
    if "title" in payload:
        title = payload["title"]
        if not isinstance(title, str) or not title.strip():
            return JsonResponse({"detail": "The title must be a non-empty string.",
                                 "errors": {"title": "is required"}}, status=400)
        title = " ".join(title.split())
        if len(title) > MAX_TITLE_LENGTH:
            return JsonResponse({"detail": f"The title must be at most {MAX_TITLE_LENGTH} characters.",
                                 "errors": {"title": f"must be at most {MAX_TITLE_LENGTH} characters"}}, status=400)
        metadata["title"] = title
    if "description" in payload:
        description = payload["description"]
        if not isinstance(description, str):
            return JsonResponse({"detail": "The description must be a string.",
                                 "errors": {"description": "must be a string"}}, status=400)
        description = description.strip()
        if len(description) > MAX_DESCRIPTION_LENGTH:
            return JsonResponse({"detail": f"The description must be at most {MAX_DESCRIPTION_LENGTH} characters.",
                                 "errors": {"description": f"must be at most {MAX_DESCRIPTION_LENGTH} characters"}},
                                status=400)
        metadata["description"] = description
    if not metadata:
        return JsonResponse({"detail": "Provide a title or a description."}, status=400)
    try:
        platforms = _platforms_arg(payload.get("platforms"))
    except ValueError as exc:
        return JsonResponse({"detail": str(exc)}, status=400)
    response = _summary(channels.set_metadata(config, metadata, platforms), " and ".join(metadata))
    response.update(metadata)
    return JsonResponse(response)


@csrf_exempt  # authenticated by a header secret, not by cookies
@never_cache
@require_http_methods(["POST"])
def channels_thumbnail(request):
    denied = check_secret(request)
    if denied is not None:
        return denied
    config, problem = _config()
    if problem:
        return problem
    upload = request.FILES.get("thumbnail")
    if upload is None:
        return JsonResponse({"detail": "Choose an image (field 'thumbnail')."}, status=400)
    if upload.size > channels.MAX_THUMBNAIL_BYTES:
        return JsonResponse({"detail": "The thumbnail must be at most 2 MB."}, status=400)
    image = upload.read()
    if not channels.image_type(image):
        return JsonResponse({"detail": "The thumbnail must be a JPEG or PNG image."}, status=400)
    try:
        platforms = _platforms_arg(request.POST.get("platforms"))
    except ValueError as exc:
        return JsonResponse({"detail": str(exc)}, status=400)
    return JsonResponse(_summary(channels.set_thumbnail(config, image, platforms), "thumbnail"))


@csrf_exempt  # authenticated by a header secret, not by cookies
@never_cache
@require_http_methods(["POST"])
def channels_connect(request, name):
    denied = check_secret(request)
    if denied is not None:
        return denied
    if name not in channels.PLATFORMS:
        return JsonResponse({"detail": "Unknown platform."}, status=404)
    config, problem = _config()
    if problem:
        return problem
    creds = channels.credentials(config, name)
    label = channels.PLATFORMS[name].label
    if creds is None:
        return JsonResponse({"detail": f"Set the {label} client ID and secret in the stream settings first."},
                            status=409)
    return JsonResponse({"url": channels.authorize_url(name, creds, _redirect_uri(request, name))})


@csrf_exempt  # authenticated by a header secret, not by cookies
@never_cache
@require_http_methods(["DELETE"])
def channels_disconnect(request, name):
    denied = check_secret(request)
    if denied is not None:
        return denied
    if name not in channels.PLATFORMS:
        return JsonResponse({"detail": "Unknown platform."}, status=404)
    channels.disconnect(name)
    return JsonResponse({"ok": True, "platform": name})


@never_cache
@require_http_methods(["GET"])
def channels_callback(request, name):
    """The platform sends the browser back here; the single-use `state` proves we started it."""
    label = channels.PLATFORMS[name].label if name in channels.PLATFORMS else "This platform"
    code, state = request.GET.get("code"), request.GET.get("state")
    config, problem = _config()
    creds = channels.credentials(config, name) if config is not None and name in channels.PLATFORMS else None
    if name not in channels.PLATFORMS:
        message = "Unknown platform."
    elif not code or not state:
        message = f"{label} access was not granted."
    elif creds is None:
        message = f"The {label} client ID and secret are not set."
    else:
        try:
            channels.complete_authorization(name, creds, _redirect_uri(request, name), code, state)
        except channels.ChannelError as exc:
            message = str(exc)
        else:
            return HttpResponseRedirect(f"/show/#channels-connected-{name}")
    return HttpResponse(
        f"<!doctype html><meta charset=utf-8><title>{escape(label)}</title><p>{escape(message)}</p>"
        '<p><a href="/show/">Back to the show controls</a></p>',
        status=400,
    )


# ------------------------------------------------------------- destinations on/off


def _destination_id(url: str) -> str:
    """A stable id for a destination that does not reveal its stream key."""
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:12]


def _destinations(config: dict):
    targets = []
    for url in parse_list(_show_target(config, "output_url").get("output_url")):
        if url not in targets:
            targets.append(url)
    off = set(parse_list(config.get("output_off")))
    entries = [{"id": _destination_id(url), "platform": platform_of(url), "target": mask(url), "on": url not in off}
               for url in targets]
    return targets, entries


def _destinations_response(config: dict, **extra) -> JsonResponse:
    targets, entries = _destinations(config)
    switchable = len(targets) > 1
    note = "" if switchable else ("With a single destination the stream goes to it directly: add a second one "
                                  "(./streams.sh add) to turn destinations on and off here.")
    return JsonResponse({"destinations": entries, "switchable": switchable, "note": note, **extra})


@csrf_exempt  # authenticated by a header secret, not by cookies
@never_cache
@require_http_methods(["GET", "POST"])
def destinations_api(request):
    denied = check_secret(request)
    if denied is not None:
        return denied
    if request.method == "GET":
        config, problem = _config()
        return problem or _destinations_response(config)

    try:
        payload = json.loads(request.body.decode("utf-8"))
    except (TypeError, ValueError, UnicodeDecodeError):
        return JsonResponse({"detail": "Request body must be valid JSON."}, status=400)
    if not isinstance(payload, dict) or not isinstance(payload.get("id"), str) or not isinstance(payload.get("on"), bool):
        return JsonResponse({"detail": "Expected {\"id\": \"...\", \"on\": true|false}."}, status=400)
    with _write_lock:
        config, problem = _config()
        if problem:
            return problem
        targets, _entries = _destinations(config)
        url = next((url for url in targets if _destination_id(url) == payload["id"]), None)
        if url is None:
            return JsonResponse({"detail": "This destination is no longer in the config: reload."}, status=404)
        if len(targets) < 2:
            return JsonResponse({"detail": "With a single destination it cannot be turned off here."}, status=409)
        off = [item for item in parse_list(config.get("output_off")) if item in targets and item != url]
        if not payload["on"]:
            off.append(url)
        if off:
            config["output_off"] = off
        else:
            config.pop("output_off", None)
        _write_config(config)
    name = f"{platform_of(url)} ({mask(url)})"
    message = f"{name} turned {'on' if payload['on'] else 'off'}; the running stream applies it within a second."
    return _destinations_response(config, ok=True, message=message)
