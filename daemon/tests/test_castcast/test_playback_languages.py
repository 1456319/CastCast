"""Exercise the sender, proxy and FFmpeg path without a live account or receiver."""
import base64
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch
import urllib.error
import urllib.parse
import urllib.request

from castcast import CastService, State, Supervisor, probe
from castcast.api import ApiServer
from castcast.languages import Languages, TAGS, select_dash_audio
from castcast.mediaserver import _Handler, transform_dash_manifest
from castcast.opensubtitles import language3


VIDEO = ('<AdaptationSet contentType="video" id="1"><Representation id="UHD" '
         'width="3840" height="2160" codecs="hvc1.2.4.L153.B0" bandwidth="20000000"/></AdaptationSet>')
TEXT = ('<AdaptationSet id="5" contentType="text" lang="en-US" mimeType="text/vtt"></AdaptationSet>'
        '<AdaptationSet id="6" contentType="text" lang="fr" mimeType="text/vtt"></AdaptationSet>')
EN = '<AdaptationSet contentType="audio" lang="en-US"><Representation id="English"/></AdaptationSet>'
JA = '<AdaptationSet mimeType="audio/mp4" lang="ja-JP"><Representation id="Japanese"/></AdaptationSet>'
MPD = f"<MPD><Period>{VIDEO}{EN}{JA}{TEXT}</Period></MPD>"
CDN = "https://example.org/~.mpd"
TITLE = "https://www.primevideo.com/detail?gti=amzn1.dv.gti.00000000-0000-0000-0000-000000000001"


class DashLanguages(unittest.TestCase):
    def test_each_ui_choice_round_trips(self):
        for key, tag in TAGS.items():
            self.assertEqual(language3(tag), key)

    def test_english_default_and_japanese_override_preserve_uhd_and_text(self):
        for language, keep, drop in [("eng", EN, JA), ("jpn", JA, EN), ("spa", EN, JA)]:
            result = transform_dash_manifest(MPD, CDN, language)
            for expected in (VIDEO, TEXT, keep):
                self.assertIn(expected, result)
            self.assertNotIn(drop, result)

    def test_period_fallback_and_unknown_audio(self):
        unlabelled = '<AdaptationSet contentType="audio"><Representation/></AdaptationSet>'
        xml = f"<MPD><Period>{EN}{JA}</Period><Period>{JA}{unlabelled}</Period></MPD>"
        result, _ = select_dash_audio(xml, "eng")
        self.assertEqual(result, f"<MPD><Period>{EN}</Period><Period>{JA}{unlabelled}</Period></MPD>")
        self.assertEqual(select_dash_audio(f"<Period>{JA}</Period>", "eng")[1], "jpn")

    def test_namespace_variants_roles_and_representation_language(self):
        alt = "<d:AdaptationSet contentType='audio' lang='jpn'><Role value='main'/></d:AdaptationSet>"
        rep = "<d:AdaptationSet><d:Representation mimeType='audio/mp4' lang='ja'/></d:AdaptationSet>"
        other = "<d:AdaptationSet contentType='audio' lang='fr'/>"
        result, _ = select_dash_audio(f"<d:Period>{alt}{other}{rep}</d:Period>", "jpn")
        self.assertEqual(result, f"<d:Period>{alt}{rep}</d:Period>")


class PlaybackLanguages(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        env = patch.dict(os.environ, CASTCAST_CONFIG_DIR=tmp.name)
        env.start()
        self.addCleanup(env.stop)
        self.config = {"media_roots": [tmp.name], "work_dir": str(self.work)}
        self.app = CastService(self.config)
        self.sup = self.app.supervisor = Supervisor("127.0.0.1")
        self.sup._state = State.READY
        self.sup._app_transport_id = "demo"
        self.sup._channel = self.channel = Mock(connected=True)

    def test_settings_api_persists_and_rejects_invalid_pair_without_cast_commands(self):
        server = ApiServer(self.app, host="127.0.0.1", port=0)
        server.start()
        self.addCleanup(server.stop)
        url = f"http://127.0.0.1:{server.port}/languages"
        with urllib.request.urlopen(url, data=b'{"audio":"jpn","subtitles":"fre"}', timeout=3) as resp:
            self.assertEqual(json.load(resp)["audio"], "jpn")
        with self.assertRaises(urllib.error.HTTPError) as failed:
            urllib.request.urlopen(url, data=b'{"audio":"invalid","subtitles":"eng"}', timeout=3)
        self.assertEqual(failed.exception.code, 400)
        self.assertEqual(CastService(self.config).languages, Languages("jpn", "fre"))
        self.channel.send_json.assert_not_called()

    def test_prime_load_and_later_proxy_request_share_a_frozen_choice(self):
        self.app.set_languages({"audio": "jpn", "subtitles": "fre"})
        self.app.media_server.public_url = "https://example.invalid"
        stub = {"mpd_url": CDN, "manifest_text": MPD, "actor_token": "", "playback_envelope": ""}
        with patch("castcast.amazon_drm.fetch_amazon_4k_manifest", return_value=stub):
            self.app.cast(TITLE, title="Example")
        payload = self.channel.send_json.call_args.args[2]
        self.assertEqual(payload["type"], "LOAD")
        asset = payload["media"]["customData"]["asset"]
        config = asset["extraConfig"]
        self.assertEqual(config["preferredAudioLanguage"], "ja")
        self.assertEqual(config["preferredTextLanguage"], "fr")
        self.assertEqual(config["streaming"], {"alwaysStreamText": True, "bufferBehind": 15})
        self.assertEqual(payload["activeTrackIds"], [6])
        self.assertEqual([t["trackId"] for t in payload["media"]["tracks"]], [5, 6])
        self.app.set_languages({"audio": "eng", "subtitles": "eng"})
        self.assertEqual(self.channel.send_json.call_count, 1)
        handler = Mock(headers={}, wfile=io.BytesIO())
        handler.server.media_server = self.app.media_server
        handler.path = payload["media"]["contentId"]
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(handler.path).query)
        self.assertEqual(base64.b64decode(query["url"][0]).decode(), CDN)
        with patch("urllib.request.urlopen") as upstream:
            response = upstream.return_value.__enter__.return_value
            response.headers = {"Content-Type": "application/dash+xml"}
            response.read.return_value = MPD.encode()
            _Handler._serve_proxy(handler)
        handler.send_response.assert_called_once_with(200)
        body = handler.wfile.getvalue()
        handler.send_header.assert_any_call("Content-Length", str(len(body)))
        self.assertIn(JA.encode(), body)
        self.assertNotIn(EN.encode(), body)
        self.assertIn(VIDEO.encode(), body)
        self.assertIn(TEXT.encode(), body)
        self.sup._pending_restore = True
        self.sup._try_load()
        restored = self.channel.send_json.call_args.args[2]
        self.assertEqual(restored["media"], payload["media"])

    def test_roaming_preserves_selected_target_text_and_playhead(self):
        server = self.app.media_server
        server.lan_ip = "192.0.2.1"
        track = {"trackId": 1, "trackContentId": server.url_for(str(self.work / "en.vtt"))}
        self.sup.load(server.url_for(str(self.work / "japanese.cast.mp4")),
                      source_path=str(self.root / "original.mkv"), position=95,
                      audio_language="ja", text_language="en-US", tracks=[track], active_track_ids=[1])
        self.sup._state = State.PLAYING
        server.lan_ip = "192.0.2.2"
        self.app._refresh_media_address(self.sup, self.sup._session)
        payload = self.channel.send_json.call_args.args[2]
        media = payload["media"]
        self.assertIn("192.0.2.2", media["contentId"])
        self.assertTrue(media["contentId"].endswith("japanese.cast.mp4"))
        self.assertIn("192.0.2.2", media["tracks"][0]["trackContentId"])
        self.assertEqual(payload["currentTime"], 95)
        self.assertEqual(payload["activeTrackIds"], [1])
        self.assertEqual(media["customData"]["asset"]["extraConfig"]["preferredAudioLanguage"], "ja")

    def test_rejected_audio_change_never_sends_a_load(self):
        with patch.object(self.app, "preflight", return_value={"media": {"audio": [{"index": 1}]}}):
            result = self.app.cast("test.mp4", title="Example", audio_index=5)
        self.assertIn("error", result)
        self.channel.send_json.assert_not_called()

    def test_queue_text_language_does_not_follow_audio(self):
        self.app.set_languages({"audio": "jpn", "subtitles": "fre"})
        tracks = [{"track_id": 1, "language": "eng"}, {"track_id": 2, "language": "fre"}]
        with patch.object(self.app, "preflight", return_value={"media": {}}), \
             patch.object(self.app, "_scavenge_all_local_subtitles", return_value=tracks), \
             patch("castcast.service.resolve_title", return_value="Test"):
            self.app.queue([str(self.root / "one.mp4"), str(self.root / "two.mp4")])
        payload = self.channel.send_json.call_args.args[2]
        self.assertEqual([item["activeTrackIds"] for item in payload["items"]], [[2], [2]])

    def test_full_subtitles_win_over_forced_and_unavailable_stays_off(self):
        tracks = [{"track_id": 1, "language": "eng", "role": "forced-subtitle"},
                  {"track_id": 2, "language": "eng", "role": "subtitle"}]
        self.assertEqual(self.app._tracks_for_load(tracks)[1], [2])
        self.assertEqual(self.app._tracks_for_load(tracks, "jpn")[1], [])

    def test_no_session_no_false_subtitle_success(self):
        self.app._current_scavenged_tracks = [{"track_id": 4, "language": "eng"}]
        self.sup.status.active_track_ids = [1]
        for choice in (4, None):
            self.assertIn("error", self.app.select_subtitle_track(choice))
            self.assertEqual(self.sup.status.active_track_ids, [1])
        self.channel.send_json.assert_not_called()

    def test_prepared_indices_and_hevc_copy(self):
        original = {"audio": [{"index": 2}, {"index": 4}]}
        prepared = {"video": [{"codec": "hevc"}], "audio": [
            {"index": 1, "language": "eng", "codec": "aac"},
            {"index": 2, "language": "jpn", "codec": "aac"}]}
        def remux(cmd, **kwargs):
            Path(cmd[-1]).write_bytes(b"fixture")
            return Mock(returncode=0)
        with patch("castcast.service.have_ffmpeg", return_value=True), patch("subprocess.run", side_effect=remux) as run:
            _, lang = self.app._audio_target("prepared.mp4", prepared, "eng", original, 4)
            self.assertEqual(lang, "jpn")
            args = run.call_args.args[0]
            self.assertIn("0:2", args)
            self.assertNotIn("0:4", args)
            self.assertEqual(args[args.index("-c:v") + 1], "copy")
            self.assertEqual(args[args.index("-tag:v") + 1], "hvc1")
            with self.assertRaises(ValueError):
                self.app._audio_target("prepared.mp4", prepared, "eng", original, 3)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required")
    def test_explicit_source_streams_survive_remux_and_video_packets_match(self):
        src = self.root / "episode.mp4"
        srt = self.work / "input.srt"
        srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nExample\n")
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=320x180:d=1",
                        "-f", "lavfi", "-i", "sine=frequency=220:duration=1",
                        "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-i", str(srt),
                        "-map", "0", "-map", "1", "-map", "2", "-map", "3", "-c:v", "libx264",
                        "-c:a", "aac", "-c:s", "mov_text", "-metadata:s:a:0", "language=jpn",
                        "-metadata:s:a:1", "language=eng", "-metadata:s:s:0", "language=eng", str(src)], check=True)
        def packets(path):
            return subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:v",
                                            "-c:v", "copy", "-f", "hash", "-"])
        result = self.app.cast(str(src), title="Test", audio_index=1, subtitle_index=3)
        self.assertTrue(result.get("casting"), result)
        output, = self.work.glob("*.cast.mp4")
        self.assertEqual([a.language for a in probe(str(output)).audio], ["jpn"])
        self.assertEqual(packets(src), packets(output))
        payload = self.channel.send_json.call_args.args[2]
        self.assertEqual(payload["activeTrackIds"], [1])
        self.assertEqual(payload["media"]["tracks"][0]["trackId"], 1)
        self.assertEqual(payload["media"]["customData"]["asset"]["extraConfig"]["preferredAudioLanguage"], "ja")
