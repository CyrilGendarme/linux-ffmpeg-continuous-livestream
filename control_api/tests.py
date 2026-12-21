import json

from django.test import TestCase, override_settings

STRONG_SECRET = "a-strong-test-secret-0123456789"


@override_settings(INSTANCE_API_KEY=STRONG_SECRET)
class ControlApiTests(TestCase):
    def setUp(self):
        from .auth import reset_failures

        reset_failures()

    def test_target_time_requires_api_key(self):
        response = self.client.post(
            "/api/target-time/",
            data=json.dumps({"hours": 3, "minutes": 15}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 401)

    def test_push_json_parses_and_returns_payload(self):
        payload = {"name": "demo", "enabled": True, "count": 4}
        response = self.client.post(
            "/api/push-json/",
            data=json.dumps(payload),
            content_type="application/json",
            HTTP_X_INSTANCE_KEY=STRONG_SECRET,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["payload"], payload)


import os
import tempfile
from pathlib import Path

from .auth import MAX_FAILURES, reset_failures

SECRET = STRONG_SECRET


@override_settings(INSTANCE_API_KEY=STRONG_SECRET)
class ConfigEditorTests(TestCase):
    def setUp(self):
        reset_failures()
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        (base / "music").mkdir()
        (base / "bg.mp4").write_bytes(b"x")
        self.config_path = base / "config.json"
        self.valid = {
            "music_dir": str(base / "music"),
            "background_video": str(base / "bg.mp4"),
            "rtmp_url": "rtmp://live.example/app/STREAMKEY123",
            "video_fps": 25,
            "profiles": {"mixcloud": {"video_size": "1280x720", "audio_bitrate": "320k"}},
        }
        self.config_path.write_text(json.dumps(self.valid))
        self.schedule_path = base / "startingSoonSchedule.js"
        self.schedule_path.write_text("export const TARGET_HOUR = 19;\nexport const TARGET_MINUTE = 45;\n")
        (base / "loops").mkdir()
        (base / "loops" / "a.mp4").write_bytes(b"x")
        (base / "loops" / "notes.txt").write_text("not a video")
        self.settings = override_settings(
            STREAM_CONFIG_PATH=self.config_path, STREAM_WORKDIR=base,
            STARTING_SOON_SCHEDULE_PATH=self.schedule_path, BACKGROUND_VIDEO_DIRS=[base / "loops"],
        )
        self.settings.enable()

    def tearDown(self):
        self.settings.disable()
        self.tmp.cleanup()

    def post(self, config, secret=SECRET, restart=False):
        headers = {"HTTP_X_INSTANCE_KEY": secret} if secret is not None else {}
        return self.client.post(
            "/api/config/", data=json.dumps({"config": config, "restart": restart}),
            content_type="application/json", **headers,
        )

    def test_page_and_schema_are_public_but_contain_no_config(self):
        page = self.client.get("/config/")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn(b"STREAMKEY123", page.content)
        schema = self.client.get("/api/config/schema/").json()
        self.assertIn("rtmp_url", [option["name"] for option in schema["options"]])
        self.assertNotIn(b"STREAMKEY123", self.client.get("/api/config/schema/").content)

    def test_loading_requires_the_secret(self):
        self.assertEqual(self.client.get("/api/config/").status_code, 401)
        self.assertEqual(self.client.get("/api/config/", HTTP_X_INSTANCE_KEY="wrong").status_code, 401)
        response = self.client.get("/api/config/", HTTP_X_INSTANCE_KEY=SECRET)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["config"]["rtmp_url"], self.valid["rtmp_url"])
        self.assertEqual(response["Cache-Control"].split(",")[0].strip(), "max-age=0")

    def test_saving_requires_the_secret_and_leaves_the_file_alone(self):
        changed = dict(self.valid, video_fps=30)
        for secret in (None, "", "wrong"):
            self.assertEqual(self.post(changed, secret=secret).status_code, 401)
        self.assertEqual(json.loads(self.config_path.read_text())["video_fps"], 25)

    def test_repeated_wrong_secrets_lock_the_client_out(self):
        for _ in range(MAX_FAILURES):
            self.assertEqual(self.client.get("/api/config/", HTTP_X_INSTANCE_KEY="wrong").status_code, 401)
        locked = self.client.get("/api/config/", HTTP_X_INSTANCE_KEY=SECRET)
        self.assertEqual(locked.status_code, 429)
        self.assertIn("Retry-After", locked)

    def test_invalid_values_are_rejected_per_field(self):
        bad = dict(self.valid, video_fps=500, video_size="1921x1080", video_preset="turbo",
                   music_dir="/does/not/exist", rtmp_url="http://nope", surprise=1,
                   profiles={"bad name!": {}, "ok": {"music_dir": "/x", "video_bitrate": "fast"}},
                   profile="missing")
        response = self.post(bad)
        self.assertEqual(response.status_code, 400)
        errors = response.json()["errors"]
        for key in ("video_fps", "video_size", "video_preset", "music_dir", "rtmp_url", "surprise",
                    "profiles.bad name!", "profiles.ok.music_dir", "profiles.ok.video_bitrate", "profile"):
            self.assertIn(key, errors)
        self.assertEqual(json.loads(self.config_path.read_text()), self.valid)

    def test_valid_save_writes_atomically_with_backup(self):
        changed = dict(self.valid, video_fps=30, profile="mixcloud")
        response = self.post(changed)
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(sorted(body["changed"]), ["profile", "video_fps"])
        saved = json.loads(self.config_path.read_text())
        self.assertEqual(saved["video_fps"], 30.0)
        self.assertEqual(saved["profile"], "mixcloud")
        backup = json.loads(self.config_path.with_name("config.json.bak").read_text())
        self.assertEqual(backup["video_fps"], 25)
        self.assertEqual(os.stat(self.config_path).st_mode & 0o777, 0o600)

    @override_settings(DEBUG=False, INSTANCE_API_KEY="short")
    def test_weak_server_secret_disables_the_api_in_production(self):
        response = self.client.get("/api/config/", HTTP_X_INSTANCE_KEY="short")
        self.assertEqual(response.status_code, 503)

    # -- show controls -------------------------------------------------------
    def show(self, changes, secret=SECRET):
        headers = {"HTTP_X_INSTANCE_KEY": secret} if secret is not None else {}
        return self.client.post("/api/show/", data=json.dumps(changes), content_type="application/json", **headers)

    def test_show_requires_the_secret(self):
        self.assertEqual(self.client.get("/api/show/").status_code, 401)
        self.assertEqual(self.show({"countdown_enabled": True}, secret="wrong").status_code, 401)
        self.assertNotIn("countdown_enabled", json.loads(self.config_path.read_text()))

    def test_show_lists_backgrounds_and_defaults(self):
        body = self.client.get("/api/show/", HTTP_X_INSTANCE_KEY=SECRET).json()
        self.assertEqual(sorted(body["backgrounds"]), ["bg.mp4", "loops/a.mp4"])
        self.assertEqual(body["show"]["background_video"], self.valid["background_video"])
        self.assertFalse(body["show"]["countdown_enabled"])
        self.assertEqual(body["show"]["menu_text"], "45 to 33 rpm\npopuri music")

    def test_show_update_saves_config_and_schedule(self):
        response = self.show({"background_video": "loops/a.mp4", "menu_text": " Disco night \n\n  vinyl only ",
                              "countdown_enabled": True, "countdown_hour": 21, "countdown_minute": 5})
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["show"]["menu_text"], "Disco night\nvinyl only")
        self.assertIn("background_video", body["changed"])
        saved = json.loads(self.config_path.read_text())
        self.assertEqual((saved["countdown_enabled"], saved["countdown_hour"], saved["countdown_minute"]), (True, 21, 5))
        self.assertEqual(saved["profiles"], self.valid["profiles"])  # untouched
        self.assertEqual(self.schedule_path.read_text(),
                         "export const TARGET_HOUR = 21;\nexport const TARGET_MINUTE = 5;\n")

    def test_show_update_writes_where_the_active_profile_overrides(self):
        config = dict(self.valid, profile="mixcloud",
                      profiles={"mixcloud": {"background_video": self.valid["background_video"]}})
        self.config_path.write_text(json.dumps(config))
        self.assertEqual(self.show({"background_video": "loops/a.mp4"}).status_code, 200)
        saved = json.loads(self.config_path.read_text())
        self.assertEqual(saved["profiles"]["mixcloud"]["background_video"], "loops/a.mp4")
        self.assertEqual(saved["background_video"], self.valid["background_video"])

    def test_show_rejects_invalid_values(self):
        errors = self.show({"countdown_hour": 24, "background_video": "loops/missing.mp4",
                            "menu_text": "1\n2\n3\n4\n5", "rtmp_url": "rtmp://x/y"}).json()["errors"]
        self.assertEqual(sorted(errors), ["rtmp_url"])  # unknown keys are refused first
        errors = self.show({"countdown_hour": 24, "background_video": "loops/missing.mp4",
                            "menu_text": "1\n2\n3\n4\n5"}).json()["errors"]
        self.assertEqual(sorted(errors), ["background_video", "countdown_hour", "menu_text"])
        self.assertEqual(json.loads(self.config_path.read_text()), self.valid)

    def test_target_time_is_the_countdown_time(self):
        response = self.client.post(
            "/api/target-time/",
            data=json.dumps({"hours": 2, "minutes": 45}),
            content_type="application/json",
            HTTP_X_INSTANCE_KEY=STRONG_SECRET,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"hours": 2, "minutes": 45})
        saved = json.loads(self.config_path.read_text())
        self.assertEqual((saved["countdown_hour"], saved["countdown_minute"]), (2, 45))
        self.assertIn("TARGET_HOUR = 2;", self.schedule_path.read_text())


from unittest import mock
from urllib.parse import parse_qs, urlsplit

from . import restream


@override_settings(INSTANCE_API_KEY=STRONG_SECRET)
class RestreamTests(TestCase):
    def setUp(self):
        reset_failures()
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.config_path = base / "config.json"
        self.config_path.write_text(json.dumps({"restream_client_id": "cid", "restream_client_secret": "csecret"}))
        self.state_path = base / "restream.json"
        self.settings = override_settings(STREAM_CONFIG_PATH=self.config_path, RESTREAM_STATE_PATH=self.state_path,
                                          RESTREAM_REDIRECT_URI="https://radio.example/restream/callback/")
        self.settings.enable()
        self.calls = []
        restream._platforms.update(names={}, expires=0.0)

    def tearDown(self):
        self.settings.disable()
        self.tmp.cleanup()

    def token_calls(self):
        return [call for call in self.calls if call[1] == restream.TOKEN_URL]

    def fake_restream(self, method, url, body=None, headers=None):
        self.calls.append((method, url, body, headers))
        if url == restream.TOKEN_URL:
            fields = parse_qs(body.decode())
            return {"access_token": f"access-{len(self.calls)}", "refresh_token": f"refresh-{len(self.calls)}",
                    "expires_in": 3600, "refreshTokenExpiresIn": 31536000, "_fields": fields}
        if url.endswith("/v2/platform/all"):
            return [{"id": 5, "name": "Youtube"}, {"id": 29, "name": "Custom RTMP"}]
        if url.endswith("/v2/user/channels"):
            return {"channels": [{"id": 1, "displayName": "DjGratuit", "platformId": 5},
                                 {"id": 2, "displayName": "Server", "platformId": 29}]}
        if url.endswith("/v2/user/channels/1"):
            return {"id": 1, "active": True}
        if url.endswith("/v2/user/channels/2"):
            return {"id": 2, "active": False}
        if "/channel-meta/2" in url:
            raise restream.RestreamError("Restream refused the request (400): Titles not supported for this platform")
        if "/channel-meta/1" in url and method == "GET":
            return {"title": "Current title", "description": "Current description"}
        return {}

    def connect(self):
        url = self.client.post("/api/restream/connect/", HTTP_X_INSTANCE_KEY=SECRET).json()["url"]
        query = parse_qs(urlsplit(url).query)
        self.assertEqual(query["client_id"], ["cid"])
        self.assertEqual(query["redirect_uri"], ["https://radio.example/restream/callback/"])
        with mock.patch.object(restream, "_request", side_effect=self.fake_restream):
            return self.client.get("/restream/callback/", {"code": "the-code", "state": query["state"][0]})

    def test_endpoints_require_the_secret(self):
        self.assertEqual(self.client.get("/api/restream/").status_code, 401)
        self.assertEqual(self.client.post("/api/restream/connect/").status_code, 401)

    def test_connect_stores_tokens_privately(self):
        response = self.connect()
        self.assertEqual(response.status_code, 302)
        method, url, body, headers = self.calls[0]
        self.assertEqual(parse_qs(body.decode())["grant_type"], ["authorization_code"])
        self.assertTrue(headers["Authorization"].startswith("Basic "))
        self.assertEqual(os.stat(self.state_path).st_mode & 0o777, 0o600)
        self.assertTrue(restream.is_connected())

    def test_callback_rejects_unknown_state(self):
        with mock.patch.object(restream, "_request", side_effect=self.fake_restream):
            response = self.client.get("/restream/callback/", {"code": "x", "state": "forged"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.calls, [])

    def test_set_title_on_every_channel_reports_failures(self):
        self.connect()
        with mock.patch.object(restream, "_request", side_effect=self.fake_restream):
            response = self.client.post("/api/restream/", data=json.dumps({"title": "  Disco   night  "}),
                                        content_type="application/json", HTTP_X_INSTANCE_KEY=SECRET)
        body = response.json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["title"], "Disco night")
        self.assertEqual([(item["name"], item["ok"], item["unsupported"] if not item["ok"] else None)
                          for item in body["results"]],
                         [("DjGratuit (Youtube)", True, None), ("Server (Custom RTMP)", False, True)])
        self.assertTrue(body["ok"])  # a platform without titles is skipped, not a failure
        self.assertIn("Skipped", body["message"])
        patch = [call for call in self.calls if call[0] == "PATCH"][0]
        self.assertTrue(patch[1].endswith("/v2/user/channel-meta/1"))
        self.assertEqual(json.loads(patch[2]), {"title": "Disco night"})
        self.assertEqual(patch[3]["Authorization"], "Bearer access-1")
        self.assertEqual(restream.last_title(), "Disco night")

    def test_expired_access_token_is_refreshed_and_rotated(self):
        self.connect()
        state = json.loads(self.state_path.read_text())
        state["expires_at"] = 0
        self.state_path.write_text(json.dumps(state))
        with mock.patch.object(restream, "_request", side_effect=self.fake_restream):
            self.client.get("/api/restream/", HTTP_X_INSTANCE_KEY=SECRET)
        refresh = self.token_calls()[1]
        self.assertEqual(parse_qs(refresh[2].decode())["grant_type"], ["refresh_token"])
        self.assertEqual(parse_qs(refresh[2].decode())["refresh_token"], ["refresh-1"])
        self.assertEqual(json.loads(self.state_path.read_text())["refresh_token"], f"refresh-{self.calls.index(refresh) + 1}")

    def test_title_is_validated(self):
        for title in ("", "   ", "x" * 141, 5):
            response = self.client.post("/api/restream/", data=json.dumps({"title": title}),
                                        content_type="application/json", HTTP_X_INSTANCE_KEY=SECRET)
            self.assertEqual(response.status_code, 400, title)

    def test_status_lists_channels_with_platform_and_title(self):
        self.connect()
        with mock.patch.object(restream, "_request", side_effect=self.fake_restream):
            channels = self.client.get("/api/restream/", HTTP_X_INSTANCE_KEY=SECRET).json()["channels"]
        self.assertEqual([(c["id"], c["platform"], c["title"], c["description"], c["active"])
                          for c in channels],
                         [(1, "Youtube", "Current title", "Current description", True),
                          (2, "Custom RTMP", None, None, False)])

    def test_title_on_one_channel_only(self):
        self.connect()
        with mock.patch.object(restream, "_request", side_effect=self.fake_restream):
            response = self.client.post("/api/restream/", data=json.dumps({"title": "Only YouTube", "channels": [1]}),
                                        content_type="application/json", HTTP_X_INSTANCE_KEY=SECRET)
        self.assertEqual(response.json()["ok"], True)
        patches = [call[1] for call in self.calls if call[0] == "PATCH"]
        self.assertEqual(len(patches), 1)
        self.assertTrue(patches[0].endswith("/channel-meta/1"))
        self.assertEqual(restream.last_title(), "")  # the "every channel" title is unchanged

    def test_set_channel_description(self):
        self.connect()
        with mock.patch.object(restream, "_request", side_effect=self.fake_restream):
            response = self.client.post(
                "/api/restream/", data=json.dumps({"description": "  First line\nSecond line  ", "channels": [1]}),
                content_type="application/json", HTTP_X_INSTANCE_KEY=SECRET,
            )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["description"], "First line\nSecond line")
        patch = [call for call in self.calls if call[0] == "PATCH" and "/channel-meta/" in call[1]][0]
        self.assertTrue(patch[1].endswith("/channel-meta/1"))
        self.assertEqual(json.loads(patch[2]), {"description": "First line\nSecond line"})

    def test_channel_can_be_activated_or_deactivated(self):
        self.connect()
        with mock.patch.object(restream, "_request", side_effect=self.fake_restream):
            response = self.client.post(
                "/api/restream/", data=json.dumps({"channel_id": 1, "active": False}),
                content_type="application/json", HTTP_X_INSTANCE_KEY=SECRET,
            )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {"ok": True, "channel_id": 1, "active": False})
        patch = [call for call in self.calls if call[0] == "PATCH" and "/user/channel/" in call[1]][0]
        self.assertTrue(patch[1].endswith("/user/channel/1"))
        self.assertEqual(json.loads(patch[2]), {"active": False})

    def test_channel_active_state_requires_boolean_and_id(self):
        for payload in ({"channel_id": 1, "active": "false"}, {"channel_id": True, "active": False}):
            response = self.client.post(
                "/api/restream/", data=json.dumps(payload), content_type="application/json",
                HTTP_X_INSTANCE_KEY=SECRET,
            )
            self.assertEqual(response.status_code, 400)


from django.core.files.uploadedfile import SimpleUploadedFile

from . import channels

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
YT_SNIPPET = {"title": "Old title", "description": "Old description", "categoryId": "10", "tags": ["radio"],
              "thumbnails": {"high": {"url": "https://i.ytimg.com/vi/vid1/hqdefault.jpg"}}}


@override_settings(INSTANCE_API_KEY=STRONG_SECRET)
class ChannelsTests(TestCase):
    def setUp(self):
        reset_failures()
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.config_path = base / "config.json"
        self.config = {
            "youtube_client_id": "ytid", "youtube_client_secret": "ytsecret",
            "twitch_client_id": "twid", "twitch_client_secret": "twsecret",
            "kick_client_id": "kid", "kick_client_secret": "ksecret",
            "output_url": ["rtmp://a.rtmp.youtube.com/live2/YTKEY", "rtmp://live.twitch.tv/app/TWKEY"],
        }
        self.config_path.write_text(json.dumps(self.config))
        self.settings = override_settings(STREAM_CONFIG_PATH=self.config_path,
                                          CHANNELS_STATE_PATH=base / "channels.json",
                                          CHANNELS_REDIRECT_BASE="https://radio.example")
        self.settings.enable()
        self.calls = []
        self.broadcasts = {"active": [{"id": "vid1"}], "upcoming": []}

    def tearDown(self):
        self.settings.disable()
        self.tmp.cleanup()

    def fake(self, label, method, url, body=None, headers=None):
        self.calls.append((method, url, body, headers or {}))
        if url in (spec.token_url for spec in channels.PLATFORMS.values()):
            fields = parse_qs(body.decode())
            if fields.get("refresh_token") == ["revoked"]:
                raise channels.ChannelError("refused (400): Token has been expired or revoked.", 400, "invalid_grant")
            return {"access_token": f"access-{len(self.calls)}", "refresh_token": "refresh-new", "expires_in": 3600}
        if "/liveBroadcasts?" in url:
            status = parse_qs(urlsplit(url).query)["broadcastStatus"][0]
            return {"items": self.broadcasts[status]}
        if "/videos?" in url and method == "GET":
            return {"items": [{"id": "vid1", "snippet": YT_SNIPPET}]}
        if "/channels?part=snippet&mine=true" in url:
            return {"items": [{"snippet": {"title": "DJ Channel"}}]}
        if url.endswith("/helix/users"):
            return {"data": [{"id": "42", "login": "dj", "display_name": "DJ"}]}
        if "/helix/channels?" in url and method == "GET":
            return {"data": [{"title": "Twitch title", "broadcaster_login": "dj"}]}
        if url.endswith("/public/v1/channels") and method == "GET":
            return {"data": [{"slug": "djkick", "stream_title": "Kick title"}]}
        return {}

    def connect(self, name):
        response = self.client.post(f"/api/channels/{name}/connect/", HTTP_X_INSTANCE_KEY=STRONG_SECRET)
        self.assertEqual(response.status_code, 200)
        query = parse_qs(urlsplit(response.json()["url"]).query)
        self.assertEqual(query["redirect_uri"], [f"https://radio.example/channels/{name}/callback/"])
        with mock.patch.object(channels, "_request", side_effect=self.fake):
            response = self.client.get(f"/channels/{name}/callback/", {"code": "the-code", "state": query["state"][0]})
        self.assertEqual(response.status_code, 302)
        return query

    def post(self, payload):
        with mock.patch.object(channels, "_request", side_effect=self.fake):
            return self.client.post("/api/channels/", data=json.dumps(payload), content_type="application/json",
                                    HTTP_X_INSTANCE_KEY=STRONG_SECRET)

    def test_requires_secret(self):
        self.assertEqual(self.client.get("/api/channels/").status_code, 401)
        self.assertEqual(self.client.get("/api/destinations/").status_code, 401)
        self.assertEqual(self.client.post("/api/channels/youtube/connect/").status_code, 401)

    def test_connect_flows(self):
        youtube = self.connect("youtube")
        self.assertEqual((youtube["access_type"], youtube["prompt"]), (["offline"], ["consent"]))
        self.assertNotIn("code_challenge", youtube)
        kick = self.connect("kick")
        self.assertEqual(kick["code_challenge_method"], ["S256"])
        verifier = [parse_qs(call[2].decode()) for call in self.calls if call[1] == channels.PLATFORMS["kick"].token_url]
        self.assertEqual(channels._pkce_challenge(verifier[0]["code_verifier"][0]), kick["code_challenge"][0])
        self.connect("twitch")
        state = json.loads((Path(self.tmp.name) / "channels.json").read_text())
        self.assertEqual(state["youtube"]["account"], "DJ Channel")
        self.assertEqual(state["twitch"]["user_id"], "42")
        self.assertEqual(oct((Path(self.tmp.name) / "channels.json").stat().st_mode & 0o777), "0o600")
        with mock.patch.object(channels, "_request", side_effect=self.fake):
            listing = self.client.get("/api/channels/", HTTP_X_INSTANCE_KEY=STRONG_SECRET).json()["platforms"]
        by_name = {item["platform"]: item for item in listing}
        self.assertEqual(by_name["youtube"]["current"]["title"], "Old title")
        self.assertEqual(by_name["youtube"]["current"]["thumbnail_url"], "https://i.ytimg.com/vi/vid1/hqdefault.jpg")
        self.assertEqual(by_name["twitch"]["current"]["title"], "Twitch title")
        self.assertEqual(by_name["kick"]["current"]["url"], "https://kick.com/djkick")

    def test_forged_state_is_refused(self):
        with mock.patch.object(channels, "_request", side_effect=self.fake):
            response = self.client.get("/channels/youtube/callback/", {"code": "x", "state": "forged"})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(channels.is_connected("youtube"))
        # A state issued for one platform does not complete another.
        query = parse_qs(urlsplit(self.client.post("/api/channels/kick/connect/",
                                                   HTTP_X_INSTANCE_KEY=STRONG_SECRET).json()["url"]).query)
        with mock.patch.object(channels, "_request", side_effect=self.fake):
            response = self.client.get("/channels/twitch/callback/", {"code": "x", "state": query["state"][0]})
        self.assertEqual(response.status_code, 400)

    def test_title_on_every_platform(self):
        for name in channels.PLATFORMS:
            self.connect(name)
        self.calls.clear()
        response = self.post({"title": "  Disco   night  "})
        data = response.json()
        self.assertTrue(data["ok"], data)
        self.assertEqual(data["title"], "Disco night")
        youtube = [call for call in self.calls if call[0] == "PUT"][0]
        snippet = json.loads(youtube[2])["snippet"]
        self.assertEqual(json.loads(youtube[2])["id"], "vid1")
        # The rest of the snippet is sent back unchanged (videos.update replaces it whole).
        self.assertEqual(snippet, {"title": "Disco night", "description": "Old description", "categoryId": "10",
                                   "tags": ["radio"]})
        twitch = [call for call in self.calls if call[0] == "PATCH" and "/helix/channels" in call[1]][0]
        self.assertIn("broadcaster_id=42", twitch[1])
        self.assertEqual(twitch[3]["Client-Id"], "twid")
        kick = [call for call in self.calls if call[0] == "PATCH" and "/public/v1/channels" in call[1]][0]
        self.assertEqual(json.loads(kick[2]), {"stream_title": "Disco night"})

    def test_description_only_where_supported(self):
        for name in channels.PLATFORMS:
            self.connect(name)
        data = self.post({"description": "Line 1\nLine 2", "platforms": ["youtube", "twitch"]}).json()
        results = {item["platform"]: item for item in data["results"]}
        self.assertEqual(set(results), {"youtube", "twitch"})
        self.assertTrue(results["youtube"]["ok"])
        self.assertTrue(results["twitch"]["unsupported"])
        self.assertTrue(data["ok"])
        self.assertIn("Not available on: Twitch", data["message"])

    def test_youtube_rules_and_missing_broadcast(self):
        self.connect("youtube")
        data = self.post({"title": "x" * 120}).json()
        self.assertIn("at most 100", data["results"][0]["error"])
        data = self.post({"title": "a <b> title"}).json()
        self.assertIn("< or >", data["results"][0]["error"])
        self.broadcasts["active"] = []
        data = self.post({"title": "Fine"}).json()
        self.assertFalse(data["ok"])
        self.assertIn("no live or upcoming broadcast", data["results"][0]["error"])
        self.broadcasts["upcoming"] = [{"id": "next1"}]
        self.calls.clear()
        self.assertTrue(self.post({"title": "Fine"}).json()["ok"])
        self.assertEqual(json.loads([call for call in self.calls if call[0] == "PUT"][0][2])["id"], "next1")

    def test_validation(self):
        for payload in ({"title": "  "}, {"title": "x" * 141}, {"description": 5}, {}, {"title": "t", "platforms": ["myspace"]}):
            self.assertEqual(self.post(payload).status_code, 400, payload)

    def test_thumbnail(self):
        self.connect("youtube")
        self.connect("twitch")
        self.calls.clear()
        with mock.patch.object(channels, "_request", side_effect=self.fake):
            upload = SimpleUploadedFile("thumb.png", PNG, content_type="image/png")
            data = self.client.post("/api/channels/thumbnail/", {"thumbnail": upload},
                                    HTTP_X_INSTANCE_KEY=STRONG_SECRET).json()
        self.assertTrue(data["ok"], data)
        upload_call = [call for call in self.calls if "/thumbnails/set" in call[1]][0]
        self.assertIn("videoId=vid1", upload_call[1])
        self.assertEqual(upload_call[2], PNG)
        self.assertEqual(upload_call[3]["Content-Type"], "image/png")
        self.assertTrue({item["platform"]: item for item in data["results"]}["twitch"]["unsupported"])
        for content in (b"GIF89a....", b"\xff\xd8\xff" + b"0" * (channels.MAX_THUMBNAIL_BYTES + 1)):
            response = self.client.post("/api/channels/thumbnail/",
                                        {"thumbnail": SimpleUploadedFile("t", content)},
                                        HTTP_X_INSTANCE_KEY=STRONG_SECRET)
            self.assertEqual(response.status_code, 400)

    def test_refresh_and_revoked_token(self):
        self.connect("twitch")
        state_path = Path(self.tmp.name) / "channels.json"
        state = json.loads(state_path.read_text())
        state["twitch"]["expires_at"] = 0
        state_path.write_text(json.dumps(state))
        self.assertTrue(self.post({"title": "After refresh"}).json()["ok"])
        state = json.loads(state_path.read_text())
        state["twitch"].update(expires_at=0, refresh_token="revoked")
        state_path.write_text(json.dumps(state))
        data = self.post({"title": "Again"}).json()
        self.assertIn("connect it again", data["results"][0]["error"])
        self.assertFalse(channels.is_connected("twitch"))

    def test_destinations_on_off(self):
        listing = self.client.get("/api/destinations/", HTTP_X_INSTANCE_KEY=STRONG_SECRET).json()
        self.assertTrue(listing["switchable"])
        self.assertNotIn("YTKEY", json.dumps(listing))
        self.assertEqual([item["platform"] for item in listing["destinations"]], ["YouTube", "Twitch"])
        twitch = listing["destinations"][1]["id"]
        response = self.client.post("/api/destinations/", data=json.dumps({"id": twitch, "on": False}),
                                    content_type="application/json", HTTP_X_INSTANCE_KEY=STRONG_SECRET)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["destinations"][1]["on"])
        self.assertEqual(json.loads(self.config_path.read_text())["output_off"], ["rtmp://live.twitch.tv/app/TWKEY"])
        self.client.post("/api/destinations/", data=json.dumps({"id": twitch, "on": True}),
                         content_type="application/json", HTTP_X_INSTANCE_KEY=STRONG_SECRET)
        self.assertNotIn("output_off", json.loads(self.config_path.read_text()))
        for payload, status in (({"id": "unknown", "on": False}, 404), ({"id": twitch, "on": "no"}, 400)):
            response = self.client.post("/api/destinations/", data=json.dumps(payload),
                                        content_type="application/json", HTTP_X_INSTANCE_KEY=STRONG_SECRET)
            self.assertEqual(response.status_code, status)

    def test_single_destination_cannot_be_turned_off(self):
        self.config_path.write_text(json.dumps({**self.config, "output_url": ["rtmp://live.twitch.tv/app/TWKEY"]}))
        listing = self.client.get("/api/destinations/", HTTP_X_INSTANCE_KEY=STRONG_SECRET).json()
        self.assertFalse(listing["switchable"])
        response = self.client.post("/api/destinations/", data=json.dumps({"id": listing["destinations"][0]["id"],
                                                                           "on": False}),
                                    content_type="application/json", HTTP_X_INSTANCE_KEY=STRONG_SECRET)
        self.assertEqual(response.status_code, 409)
