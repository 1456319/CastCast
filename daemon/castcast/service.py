# synchronization-map: section=core-service; role=daemon-orchestrator; boundaries=api-contract,media-routing,config-state,operations-release; doc=docs/SYNCHRONIZATION_MAP.md
# EDITING OF THIS FILE MAY CAUSE CATASTROPHIC APP DESYCHRONIZATION. Reference the directory at at ~/docs/synchronization_map.md to determine what other files must be adjusted in order to ensure absolute synchronization is maintained. This is to ensure that the APK, termux daemon, and chromecast portions of the app are always in synchronous, deterministic states.
"""The daemon service object: owns the supervisor, media server, library and
the pre-flight pipeline.
"""

from __future__ import annotations

import collections
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Callable, Dict, List, Optional

from . import capability, health, remux
from .amazon import get_config_path, get_saved_auth
from .peacock_drm import extract_variant_id, fetch_peacock_manifest
from .channel import DEFAULT_TEXT_TRACK_STYLE
from .discovery import CastDevice, DeviceCache, resolve
from .mediaserver import MediaServer, guess_mime
from .languages import Languages, TAGS, select_dash_audio
from .opensubtitles import download_best, language3
from .probe import FFMPEG, MediaInfo, ProbeError, have_ffmpeg, have_ffprobe, probe
from .supervisor import MediaSession, State, Supervisor
from .metadata import TMDBClient, parse_filename, resolve_title, parse_intent_url, resolve_amazon_media_info
from .subtitles_remote import (
    LANGUAGE_NAMES,
    parse_youtube_subtitles,
    SubDLClient,
    download_subtitle_to_vtt,
)
from .inspect_content import inspect_file_content, ContentType
try:
    from .dots_synthesizer import synthesize_dots_video
    from .text_synthesizer import synthesize_text_video
except (ImportError, ModuleNotFoundError):
    synthesize_dots_video = None
    synthesize_text_video = None

if os.path.isdir("/storage/emulated/0"):
    DEFAULT_MEDIA_ROOT = "/storage/emulated/0/Download/CastCast/Chromecast"
else:
    DEFAULT_MEDIA_ROOT = os.path.expanduser("~/Download/CastCast/Chromecast")

SUBTITLE_EXTENSIONS = {".vtt", ".srt", ".ass", ".ssa", ".sub"}

VIDEO_EXTENSIONS = {
    ".avi",
    ".flv",
    ".m3u8",
    ".m2ts",
    ".m4v",
    ".mkv",
    ".mov",
    ".mp4",
    ".mpd",
    ".mpeg",
    ".mpg",
    ".ts",
    ".webm",
    ".wmv",
}

def have_ytdlp() -> bool:
    return (
        importlib.util.find_spec("yt_dlp") is not None
        or bool(shutil.which("yt-dlp"))
        or os.path.exists("/data/data/com.termux/files/usr/bin/yt-dlp")
    )


class LogBuffer:
    """Ring buffer of log lines, with fan-out to live listeners (SSE)."""

    def __init__(self, capacity: int = 500):
        self._lines = collections.deque(maxlen=capacity)
        self._lock = threading.Lock()
        self._listeners: List[Callable[[dict], None]] = []
        self._seq = 0

    def add(self, message: str, level: str = "info") -> None:
        with self._lock:
            self._seq += 1
            entry = {"seq": self._seq, "ts": time.time(), "level": level,
                     "message": message}
            self._lines.append(entry)
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(entry)
            except Exception:  # noqa: BLE001
                pass

    def recent(self, since: int = 0) -> List[dict]:
        with self._lock:
            return [line for line in self._lines if line["seq"] > since]

    def subscribe(self, listener) -> None:
        with self._lock:
            self._listeners.append(listener)

    def unsubscribe(self, listener) -> None:
        with self._lock:
            if listener in self._listeners:
                self._listeners.remove(listener)


from .rules import RuleManager

class CastService:
    def __init__(self, config: dict):
        self.config = config
        self.log_buffer = LogBuffer()

        media_roots = config.get("media_roots") or [DEFAULT_MEDIA_ROOT]
        self.media_roots = [os.path.expanduser(r) for r in media_roots]
        self.work_dir = os.path.expanduser(
            config.get("work_dir") or os.path.join(self.media_roots[0], ".castcast"))

        self.cache = DeviceCache(os.path.expanduser(
            config.get("device_cache") or get_config_path("devices.json")))

        self.rules = RuleManager(self.work_dir)

        from . import amazon_drm
        amazon_drm.set_log_callback(lambda msg, level="info": self.log(msg, level))

        self.media_server = MediaServer(
            roots=self.media_roots + [self.work_dir],
            port=int(config.get("media_port") or 0),
            bind=config.get("bind") or "0.0.0.0",
            logger=lambda msg, level="info": self.log(msg, level),
            on_telemetry=lambda data: self._emit("telemetry_anomaly", data),
            work_dir=self.work_dir
        )

        self.supervisor: Optional[Supervisor] = None
        self.device: Optional[CastDevice] = None

        self._probe_cache: Dict[str, tuple] = {}   # path -> (mtime, MediaInfo)
        self._remuxer = remux.Remuxer(on_update=self._on_remux_update)
        self._remux_thread: Optional[threading.Thread] = None
        self.default_language = language3(config.get("default_language") or "eng")
        initial = self.default_language if self.default_language in TAGS else "eng"
        self.languages = Languages(initial, initial)
        self.language_path = get_config_path("languages.json")
        try:
            with open(self.language_path, encoding="utf-8") as saved:
                self.languages = Languages.parse(json.load(saved))
        except FileNotFoundError:
            pass
        except (ValueError, OSError) as exc:
            self.log(f"Ignoring unreadable playback preferences: {exc}", "warn")
        self.opensubtitles_api_key = self._config_value(
            "opensubtitles_api_key",
            "OPENSUBTITLES_API_KEY",
        )
        self.opensubtitles_token = self._config_value(
            "opensubtitles_token",
            "OPENSUBTITLES_TOKEN",
        )
        self.subdl_api_key = self._config_value(
            "subdl_api_key",
            "SUBDL_API_KEY",
        )
        self._queued_for_later = set()
        self._queued_languages: dict[str, Languages] = {}
        self._current_scavenged_tracks: List[dict] = []
        self._queue_item_scavenged: dict[str, list[dict]] = {}
        self._current_source_type: str = "local"
        self._current_media_path: str = ""
        self._current_youtube_info: dict = {}
        self._lock = threading.RLock()
        self._events: List[Callable[[str, dict], None]] = []
        self._watchdog: Optional[threading.Thread] = None
        self._stop = threading.Event()
        
        self.amazon_queue_path = get_config_path("amazon_queue.json")
        self.amazon_queue = []
        if os.path.exists(self.amazon_queue_path):
            try:
                with open(self.amazon_queue_path, "r") as f:
                    self.amazon_queue = json.load(f)
            except Exception as e:
                self.log(f"Failed to load amazon_queue: {e}", "warn")
                
        self.resume_state_path = get_config_path("resume_state.json")
        self.resume_state = {}
        if os.path.exists(self.resume_state_path):
            try:
                with open(self.resume_state_path, "r") as f:
                    self.resume_state = json.load(f)
            except Exception as e:
                self.log(f"Failed to load resume_state: {e}", "warn")

    def set_languages(self, data: dict) -> dict:
        """Save both defaults atomically. A live session owns its original choices."""
        choices = Languages.parse(data)
        directory = os.path.dirname(self.language_path)
        with self._lock:
            os.makedirs(directory, exist_ok=True)
            tmp = tempfile.NamedTemporaryFile(dir=directory, mode="w", delete=False)
            try:
                with tmp:
                    json.dump({"audio": choices.audio, "subtitles": choices.subtitles}, tmp)
                os.replace(tmp.name, self.language_path)
            finally:
                if os.path.exists(tmp.name):
                    os.unlink(tmp.name)
            self.languages = choices
        return choices.status()

    def save_amazon_queue(self):
        with self._lock:
            os.makedirs(os.path.dirname(self.amazon_queue_path), exist_ok=True)
            try:
                with open(self.amazon_queue_path, "w") as f:
                    json.dump(self.amazon_queue, f)
                self._emit("amazon_queue", {"items": self.amazon_queue})
            except Exception as e:
                self.log(f"Failed to save amazon_queue: {e}", "warn")

    def resolve_amazon_title_async(self, url: str):
        def worker():
            try:
                real_title = resolve_title(url, provider="amazon")
            except Exception as e:
                self.log(f"Async title resolution failed for {url}: {e}", "warn")
                real_title = "Amazon Video"

            resolved_gti = ""
            if real_title and real_title != "Amazon Video":
                try:
                    info = resolve_amazon_media_info(url)
                    if isinstance(info, dict):
                        resolved_gti = info.get("gti") or ""
                except Exception:
                    pass

            with self._lock:
                changed = False
                for item in self.amazon_queue:
                    if item.get("url") == url:
                        if real_title and item.get("title") != real_title:
                            item["title"] = real_title
                            changed = True
                        if resolved_gti and resolved_gti.startswith("amzn1.dv.gti.") and item.get("gti") != resolved_gti:
                            item["gti"] = resolved_gti
                            changed = True
                if changed:
                    self.save_amazon_queue()
        threading.Thread(target=worker, daemon=True, name="TitleResolverThread").start()

    def _config_value(self, key: str, env_name: str) -> str:
        return str(self.config.get(key) or os.environ.get(env_name, ""))

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        os.makedirs(self.work_dir, exist_ok=True)
        self.media_server.start()
        self.log(f"media roots: {', '.join(self.media_roots)}")
        if not have_ffprobe():
            self.log("ffprobe not found -- pre-flight checks disabled. "
                     "Check FFprobe in CastCast setup.", "warn")
        if not have_ffmpeg():
            self.log("ffmpeg not found -- remuxing disabled.", "warn")

        self._watchdog = threading.Thread(target=self._watch, name="castcast-watchdog",
                                          daemon=True)
        self._watchdog.start()

        auto = self.config.get("auto_connect_host") or self.config.get("static_host")
        if auto:
            self.connect(auto, int(self.config.get("static_port") or 8009))

    def stop(self) -> None:
        self._stop.set()
        if self.supervisor:
            self.supervisor.stop()
        self.media_server.stop()

    def log(self, message: str, level: str = "info") -> None:
        self.log_buffer.add(message, level)

    def subscribe(self, listener) -> None:
        self._events.append(listener)

    def unsubscribe(self, listener) -> None:
        if listener in self._events:
            self._events.remove(listener)

    def _on_media_status(self, payload: dict) -> None:
        source_path = payload.get("source_path")
        if not source_path:
            return
        with self._lock:
            if source_path != self._current_media_path:
                self._current_media_path = source_path
                if hasattr(self, "_queue_item_scavenged") and source_path in self._queue_item_scavenged:
                    self._current_scavenged_tracks = self._queue_item_scavenged[source_path]
                    self._current_source_type = "local"
                elif os.path.isfile(source_path):
                    self._current_scavenged_tracks = self._scavenge_all_local_subtitles(source_path)
                    self._current_source_type = "local"

    def _emit(self, kind: str, payload: Optional[dict] = None) -> None:
        if kind == "media" and isinstance(payload, dict):
            self._on_media_status(payload)
        for listener in list(self._events):
            try:
                listener(kind, payload)
            except Exception:  # noqa: BLE001
                pass

    def _watch(self) -> None:
        """Notice when the phone roams to a different network.

        Our LOAD URL embeds our own LAN IP.  If that IP changes mid-cast the
        receiver's HTTP pull breaks, and no amount of CASTv2 reconnecting will
        fix it -- we have to re-issue the LOAD with the new URL.
        """
        while not self._stop.wait(5.0):
            try:
                supervisor = self.supervisor
                session = supervisor._session if supervisor else None
                if supervisor:
                    # save resume state
                    if session and session.source_path and supervisor.status:
                        pos = supervisor.status.position
                        if pos and pos > 10.0:
                            self.resume_state[session.source_path] = pos
                            try:
                                with open(self.resume_state_path, "w") as f:
                                    json.dump(self.resume_state, f)
                            except Exception as e:
                                self.log(f"Failed to save resume_state: {e}", "warn")

                if self.media_server.refresh_lan_ip() and supervisor and session:
                    if supervisor is self.supervisor and session is supervisor._session:
                        self._refresh_media_address(supervisor, session)
            except Exception as exc:  # noqa: BLE001
                self.log(f"watchdog: {exc}", "warn")

    def _refresh_media_address(self, supervisor: Supervisor, session: MediaSession) -> None:
        # source_path is the original file or provider page. The actual media
        # URL points at the selected remux or a language-specific manifest.
        from urllib.parse import urlsplit

        parsed = urlsplit(session.url)
        server = self.media_server
        if (parsed.scheme != "http" or parsed.port != server.port or
                not parsed.path.startswith((f"/{server.root_token}/", "/proxy/"))):
            return
        old = f"http://{parsed.netloc}/"
        new = f"http://{server.lan_ip}:{server.port}/"
        if old == new:
            return

        supervisor.refresh_media_address(session, old, new)

    # -- devices -----------------------------------------------------------

    def discover(self, timeout: float = 4.0) -> List[dict]:
        self.log("browsing _googlecast._tcp.local ...")
        devices = resolve(
            static_host=self.config.get("static_host"),
            static_port=int(self.config.get("static_port") or 8009),
            cache=self.cache, timeout=timeout)
        self.log(f"discovery finished: {len(devices)} device(s)")
        return [d.to_dict() for d in devices]

    def connect(self, host: str, port: int = 8009, friendly_name: str = "") -> dict:
        with self._lock:
            if self.supervisor:
                self.supervisor.stop()
            cached = next((device for device in self.cache.all() if device.host == host), None)
            self.device = CastDevice(host=host, port=port,
                                     friendly_name=friendly_name or (cached.friendly_name if cached else host),
                                     model=cached.model if cached else "",
                                     source="manual")
            self.supervisor = Supervisor(
                host, port,
                on_event=self._emit,
                logger=lambda msg, lvl="info": self.log(msg, lvl),
                on_finished=self.auto_advance,
                device_auth=bool(self.config.get("device_auth")),
            )
            self.supervisor.start()
        self.log(f"connecting to {host}:{port}")
        return self.status()

    def disconnect(self) -> dict:
        with self._lock:
            if self.supervisor:
                self.supervisor.stop()
                self.supervisor = None
            self.device = None
        self.log("disconnected")
        return self.status()

    def status(self) -> dict:
        out = {
            "connected": bool(self.supervisor),
            "device": self.device.to_dict() if self.device else None,
            "amazon_authenticated": self._amazon_authenticated(),
            "languages": self.languages.status(),
            "media_server": {
                "base_url": self.media_server.base_url,
                "lan_ip": self.media_server.lan_ip,
                "port": self.media_server.port,
                "roots": self.media_roots,
                "public_url": self.media_server.public_url,
            },
            "tools": {"ffmpeg": have_ffmpeg(), "ffprobe": have_ffprobe(), "yt_dlp": have_ytdlp()},
            "remux": self._remuxer.job.to_dict() if self._remuxer.job else None,
        }
        out["cast"] = self.supervisor.snapshot() if self.supervisor else {
            "state": State.DISCONNECTED.value}
        return out

    @staticmethod
    def _amazon_authenticated() -> bool:
        try:
            return bool(get_saved_auth())
        except (OSError, ValueError):
            return False

    def health(self) -> dict:
        """Readiness: can this daemon actually cast, and if not, what fixes it?

        Separate from ``status()`` because the phone needs to distinguish
        "daemon not running" from "daemon running but storage permission
        missing" from "daemon running but no LAN route" -- three failures whose
        remedies have nothing in common.
        """
        from . import __version__

        report = health.evaluate(
            media_roots=self.media_roots,
            lan_ip=self.media_server.lan_ip,
            media_port=self.media_server.port,
            media_server_running=self.media_server.running,
            version=__version__,
        )
        report.checks.extend([
            health.Check("drm_tunnel", "HTTPS DRM tunnel", bool(self.media_server.public_url),
                         remedy="Verify network access to the HTTPS tunnel provider", blocking=False),
            health.Check("amazon_auth", "Prime Video account", self._amazon_authenticated(),
                         remedy="Pair your account in CastCast", blocking=False),
        ])
        out = report.to_dict()
        out["connected"] = bool(self.supervisor)
        return out

    # -- library and pre-flight -------------------------------------------

    def library(self, deep: bool = False) -> List[dict]:
        """List castable-looking files, with cached pre-flight verdicts."""
        entries = []
        for root in self.media_roots:
            if not os.path.isdir(root):
                self.log(f"media root does not exist: {root}", "warn")
                continue
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if not d.startswith(".") and d != "trash"]
                for filename in sorted(filenames):
                    if os.path.splitext(filename)[1].lower() not in VIDEO_EXTENSIONS:
                        continue
                    full = os.path.join(dirpath, filename)
                    item = {
                        "path": full,
                        "name": filename,
                        "rel": os.path.relpath(full, root),
                        "title": resolve_title(full),
                        "size_bytes": _size(full),
                    }
                    if deep:
                        item.update(self.preflight(full))
                    entries.append(item)
        return entries

    def probe_cached(self, path: str) -> MediaInfo:
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            mtime = 0.0
        cached = self._probe_cache.get(path)
        if cached and cached[0] == mtime:
            return cached[1]
        info = probe(path)
        self._probe_cache[path] = (mtime, info)
        return info

    def preflight(self, path: str) -> dict:
        """Probe + verdict + remux plan, without touching the device."""
        if not have_ffprobe():
            # Degrade rather than fail closed: an already-valid MP4 should
            # still cast on a box without ffmpeg installed. We just cannot
            # promise anything about it.
            return {"error": None, "media": None, "verdict": None, "plan": None,
                    "tools_missing": True,
                    "warning": "ffprobe is not installed, so this file was not "
                               "pre-flighted. If it fails to play, an unsupported "
                               "codec or container is the likely cause. "
                               "On Termux: pkg install ffmpeg"}

        try:
            info = self.probe_cached(path)
        except ProbeError as exc:
            return {"error": str(exc), "media": None, "verdict": None, "plan": None}

        model = self.device.model.lower() if self.device else ""
        is_ultra = not model or any(name in model for name in ("ultra", "chromecast with google tv", "streamer"))

        verdict = capability.evaluate(
            info,
            prefer_fmp4=bool(self.config.get("prefer_fmp4")),
            assume_avr_passthrough=bool(self.config.get("avr_passthrough")),
            is_ultra=is_ultra
        )
        plan = remux.build_plan(info, verdict, self.work_dir, is_ultra=is_ultra)
        remaster_plan = remux.build_4k_remaster_plan(info, self.work_dir)

        # If we already produced a converted copy, point at it.
        ready = None
        if plan and os.path.exists(plan.output_path):
            ready = plan.output_path

        return {
            "media": info.to_dict(),
            "verdict": verdict.to_dict(),
            "plan": plan.to_dict() if plan else None,
            "remaster_plan": remaster_plan.to_dict() if remaster_plan else None,
            "prepared_path": ready,
        }

    def prepare(self, path: str, force: bool = False) -> dict:
        """Run the remux for ``path`` in the background."""
        report = self.preflight(path)
        if report.get("error"):
            return report
        plan_dict = report.get("plan")
        if not plan_dict:
            self.log(f"{os.path.basename(path)} needs no processing")
            return report
        if report.get("prepared_path") and not force:
            self.log(f"reusing existing converted file: {report['prepared_path']}")
            return report
        if self._remuxer.busy:
            return {**report, "error": "another conversion is already running"}

        plan_kwargs = dict(plan_dict)
        plan_kwargs.pop("shell_command", None)
        plan = remux.RemuxPlan(**plan_kwargs)

        self.log(f"converting: {plan.description}")
        self.log(f"$ {plan.shell_command}")

        def worker():
            duration = report.get("media", {}).get("duration_s", 0.0)
            self._remuxer.run(plan, duration_s=duration)

        self._remux_thread = threading.Thread(target=worker, name="castcast-remux",
                                              daemon=True)
        self._remux_thread.start()
        return report

    def remaster(self, path: str, force: bool = False) -> dict:
        """Run the high-fidelity 4K remaster in the background."""
        report = self.preflight(path)
        if report.get("error"):
            return report
        plan_dict = report.get("remaster_plan")
        if not plan_dict:
            return {**report, "error": "file does not qualify for 4K remastering (already 4K or not video)"}

        # Check if output already exists
        plan_kwargs = dict(plan_dict)
        plan_kwargs.pop("shell_command", None)
        plan = remux.RemuxPlan(**plan_kwargs)

        if os.path.exists(plan.output_path) and not force:
            self.log(f"reusing existing remastered file: {plan.output_path}")
            return report

        if not hasattr(self, "_remaster_queue"):
            import queue
            self._remaster_queue = queue.Queue()
            def queue_worker():
                while True:
                    _path, job_plan, duration = self._remaster_queue.get()
                    self.log(f"Starting queued remaster: {job_plan.description}")
                    # wait until not busy
                    self._remuxer.idle_event.wait()
                    self._remuxer.run(job_plan, duration_s=duration)
                    self._remaster_queue.task_done()
            t = threading.Thread(target=queue_worker, daemon=True, name="castcast-remaster-queue")
            t.start()

        duration = report.get("media", {}).get("duration_s", 0.0)
        self._remaster_queue.put((path, plan, duration))

        qsize = self._remaster_queue.qsize()
        self.log(f"Queued for overnight remastering: {os.path.basename(path)} (Queue position: {qsize})")
        return {**report, "queued": True, "queue_position": qsize}

    def cancel_prepare(self) -> dict:
        self._remuxer.cancel()
        self.log("conversion cancelled", "warn")
        return self.status()

    def _on_remux_update(self, job: remux.RemuxJob) -> None:
        if job.state in ("done", "failed", "cancelled"):
            if not getattr(job, "_logged_terminal_state", False):
                job._logged_terminal_state = True
                level = "info" if job.state == "done" else "warn"
                action = "download" if (job.plan and "download" in (job.plan.description or "").lower()) else "conversion"
                self.log(f"{action} {job.state}"
                         + (f": {job.error}" if job.error else ""), level)
        self._emit("remux", job.to_dict())

        if job.state in ("done", "failed", "cancelled") and job.plan and job.plan.input_path in self._queued_for_later:
            path = job.plan.input_path
            self._queued_for_later.discard(path)
            languages = self._queued_languages.pop(path, self.languages)
            if job.state == "done" and self.supervisor and self.supervisor._state.value != "disconnected":
                self._insert_queued_item(path, languages)

    def _insert_queued_item(self, path: str, languages: Languages) -> None:
        report = self.preflight(path)
        verdict = report.get("verdict")
        target = path

        if verdict and verdict.get("needs_processing"):
            prepared = report.get("prepared_path")
            if prepared:
                target = prepared
            else:
                self.log(f"queue_insert: skipping {os.path.basename(path)} because it still needs conversion", "warn")
                return

        info = report.get("media") or {}
        try:
            target = self._queue_audio_target(path, target, info, languages)
        except (OSError, ValueError, ProbeError, subprocess.TimeoutExpired) as exc:
            self.log(f"queue_insert: audio selection failed for {path}: {exc}", "warn")
            return

        try:
            url = self.media_server.url_for(target)
        except ValueError as exc:
            self.log(f"queue_insert: skipping {os.path.basename(path)} due to url error: {exc}", "warn")
            return

        title = resolve_title(path)
        scavenged = self._scavenge_all_local_subtitles(path, info)
        tracks, active_track_ids = self._tracks_for_load(scavenged, languages.subtitles)

        item = {
            "autoplay": True,
            "preloadTime": 10.0,
            "media": {
                "contentId": url,
                "streamType": "BUFFERED",
                "contentType": self._get_content_type(target, info),
                "customData": {
                    "sourcePath": path
                },
                "metadata": {
                    "metadataType": 1,
                    "title": title
                }
            }
        }

        duration = float(info.get("duration_s") or 0.0)
        if duration:
            item["media"]["duration"] = duration
        if tracks:
            item["media"]["tracks"] = tracks
            item["media"]["textTrackStyle"] = DEFAULT_TEXT_TRACK_STYLE
        if active_track_ids:
            item["activeTrackIds"] = active_track_ids

        if self.supervisor:
            with self._lock:
                self._queue_item_scavenged[path] = scavenged
            self.supervisor.queue_insert(item)

    # -- casting -----------------------------------------------------------

    def auto_advance(self, source_path: str) -> None:
        with self._lock:
            if hasattr(self, "amazon_queue") and self.amazon_queue:
                next_item = self.amazon_queue.pop(0)
                self.save_amazon_queue()
                self.log(f"amazon_queue auto-advancing to {next_item.get('title', next_item.get('url'))}")
                threading.Thread(
                    target=self.cast,
                    args=(next_item["url"],),
                    kwargs={"title": next_item.get("title")},
                    daemon=True,
                ).start()
                return

        entries = self.library(deep=False)
        for i, entry in enumerate(entries):
            if entry["path"] == source_path:
                if i + 1 < len(entries):
                    next_entry = entries[i + 1]
                    if os.path.dirname(next_entry["path"]) == os.path.dirname(source_path):
                        self.log(f"auto-advancing to {next_entry['name']}")
                        # Run cast in a background thread to avoid blocking the supervisor receiver thread
                        threading.Thread(
                            target=self.cast,
                            args=(next_entry["path"],),
                            kwargs={"title": next_entry.get("title")},
                            daemon=True,
                        ).start()
                break

    def cast(self, path: str, *, allow_unsafe: bool = False,
             auto_prepare: bool = True, subtitle_path: str = "",
             subtitle_language: str = "", audio_index: Optional[int] = None,
             subtitle_index: Optional[int] = None, license_url: str = None,
             offline_drm_token: str = None, title: str = None) -> dict:
        """The whole pipeline: pre-flight, convert if needed, serve, LOAD."""
        if not self.supervisor:
            return {"error": "not connected to a device"}

        with self._lock:
            self._current_scavenged_tracks = []
            self._current_media_path = path
            self._current_youtube_info = {}
            self._queue_item_scavenged = {}

        clean_path = path
        url_match = re.search(r'((?:https?|intent)://[^\s]+)', path)
        if url_match:
            clean_path = parse_intent_url(url_match.group(1))
            path = clean_path

        is_url = bool(clean_path.startswith(("http://", "https://")))
        if is_url:
            path_lower = clean_path.lower()
            if "amazon.com" in path_lower or "primevideo.com" in path_lower or "gti=" in path_lower:
                self._current_source_type = "amazon"
            elif "peacocktv.com" in path_lower or "peacock" in path_lower:
                self._current_source_type = "peacock"
            elif "youtube.com" in path_lower or "youtu.be" in path_lower:
                self._current_source_type = "youtube"
            else:
                self._current_source_type = "web"
        else:
            self._current_source_type = "local"

        if offline_drm_token:
            self.log("Offline DRM token provided. Registering with local proxy.")
            license_url = self.media_server.add_drm_token(offline_drm_token)
        
        # ========================================================================================
        # AMAZON PRIME VIDEO 4K UHD CASTING PIPELINE (WIDEVINE DRM)
        # ========================================================================================
        # 1. Overview: This block handles casting Amazon Prime Video content in 4K UHD with
        #    Widevine DRM to a Chromecast Ultra. The entire pipeline is:
        #    Detect Amazon URL -> extract title ID -> fetch 4K manifest from Amazon API ->
        #    proxy manifest through local server (which fixes malformed PSSH boxes) -> establish
        #    HTTPS tunnel for license proxy -> tell Chromecast to load the proxied manifest with
        #    the license server URL.
        #
        # 2. The manifest proxy: The Amazon MPD URL is base64-encoded and routed through our local
        #    `/proxy/` endpoint. This is critical because our proxy performs three in-flight
        #    transformations on the DASH manifest: BaseURL injection, PlayReady stripping, and
        #    Widevine PSSH box wrapping. Without this proxy, the Chromecast's Widevine CDM cannot
        #    parse Amazon's non-standard PSSH tags.
        #
        # 3. DRM token storage: The `actor_token` and `playback_envelope` are stored in
        #    `self.media_server.drm_tokens` keyed by `amazon_{title_id}`. These are later
        #    retrieved by the `/amazon/license` POST handler in mediaserver.py when the
        #    Chromecast's CDM sends a license challenge.
        #
        # 4. License URL routing: If a public HTTPS tunnel is available
        #    (`self.media_server.public_url`), we use it as the license server URL. This is
        #    REQUIRED because the Chromecast enforces HTTPS for DRM license servers (mixed content
        #    policy). The Shaka Player Demo receiver (`07AEE832`) will silently refuse to send
        #    the license challenge over plain HTTP.
        #
        # WARNING: Do not attempt to 'simplify' this by downloading the video with yt-dlp first.
        #          Amazon's 4K content is DRM-encrypted and cannot be decrypted locally — the
        #          Widevine keys are only available to the Chromecast's hardware CDM. The entire
        #          point of this proxy architecture is to let the Chromecast decrypt the stream
        #          natively while we handle the non-standard manifest format and license proxying.
        #
        # WARNING: Do not add additional video formats (H.264, VP9) to the Amazon API request in
        #          amazon_drm.py. This will cause Amazon to return a mixed-codec manifest that may
        #          include lower-quality streams. The Chromecast Ultra natively supports H.265/HEVC
        #          at 4K — requesting only H.265 ensures we get the highest quality stream.
        if is_url and ("amazon.com" in path_lower or "primevideo.com" in path_lower or "gti=" in path_lower):
            return self._cast_amazon(clean_path, title=title)
        if is_url and ("peacocktv.com" in path_lower or "peacock" in path_lower):
            return self._cast_peacock(clean_path, title=title)
        if not path:
            return {"error": "Media path is empty or could not be resolved"}
            
        url_match = re.search(r'((?:https?|intent)://[^\s]+)', path)
        if url_match:
            path = parse_intent_url(url_match.group(1))

        if path.startswith(("http://", "https://")):

            if self.rules.is_drm(path):
                self.log(f"Warning: {path} has previously triggered DRM flags. Playback may fail organically.", "warn")

            if license_url:
                self.log(f"DRM license URL provided. Bypassing download and casting directly: {path}")
                # content_type detection is important because the Shaka Player receiver uses content_type to decide which parser to use. Getting this wrong will cause a parse error on the Chromecast.
                content_type = "application/dash+xml" if ".mpd" in path else "application/vnd.apple.mpegurl" if ".m3u8" in path else "video/mp4"
                resume_pos = max(0.0, self.resume_state.get(path, 0.0) - 10.0)
                self.supervisor.load(
                    path,
                    content_type=content_type,
                    title=title or resolve_title(path),
                    source_path=path,
                    license_url=license_url,
                    position=resume_pos
                )
                return {"casting": True, "url": path, "drm": True}

            headers = self.rules.get_headers(path)
            if headers:
                self.log(f"Applying persistent ruleset headers for {path}")
                self.media_server.register_intercept(path, headers)
                path = self.media_server.get_proxied_url(path)
                # We skip yt-dlp for proxied streams
            else:
                if not have_ytdlp():
                    return {"error": "yt-dlp is required to download web streams."}

                if self._remuxer.busy:
                    return {"error": "Another conversion or download is currently running."}

                self.log(f"Downloading web stream to Queue: {path}")

                youtube_dir = os.path.join(self.media_roots[0], "youtube")
                try:
                    os.makedirs(youtube_dir, exist_ok=True)
                except OSError:
                    import tempfile
                    youtube_dir = os.path.join(tempfile.gettempdir(), "castcast", "youtube")
                    os.makedirs(youtube_dir, exist_ok=True)

                def download_worker():
                    from .remux import RemuxJob, RemuxPlan
                    from .probe import FFMPEG

                    ffmpeg_path = shutil.which(FFMPEG) or (
                        "/data/data/com.termux/files/usr/bin/ffmpeg"
                        if os.path.exists("/data/data/com.termux/files/usr/bin/ffmpeg")
                        else FFMPEG
                    )
                    ytdlp_bin = shutil.which("yt-dlp") or (
                        "/data/data/com.termux/files/usr/bin/yt-dlp"
                        if os.path.exists("/data/data/com.termux/files/usr/bin/yt-dlp")
                        else "yt-dlp"
                    )

                    node_bin = shutil.which("node") or (
                        "/data/data/com.termux/files/usr/bin/node"
                        if os.path.exists("/data/data/com.termux/files/usr/bin/node")
                        else None
                    )
                    js_args = ["--remote-components", "ejs:github", "--js-runtimes", f"node:{node_bin}"] if node_bin else []

                    cmd = [
                        ytdlp_bin, "--newline", "--no-continue",
                        "--ffmpeg-location", ffmpeg_path,
                        "-4",
                        *js_args,
                        "--extractor-args", "youtube:player_client=mweb,web",
                        "--sponsorblock-remove", "sponsor,intro,outro,selfpromo,interaction",
                        "--write-subs", "--write-auto-subs", "--sub-langs", "en,en-US,en-GB,eng,en-orig", "--embed-subs",
                        "--no-abort-on-error",
                        "-o", os.path.join(youtube_dir, "%(title)s.%(ext)s"),
                        "-f", "bestvideo[vcodec^=vp9]+bestaudio/bestvideo[vcodec^=avc]+bestaudio/best",
                        "--merge-output-format", "mkv",
                        "--",
                        path
                    ]

                    plan = RemuxPlan(
                        input_path=path,
                        output_path=os.path.join(youtube_dir, "downloading..."),
                        description=f"Downloading {path} to Queue",
                        estimated="A few minutes depending on network"
                    )
                    job.plan = plan
                    self._on_remux_update(job)

                    try:
                        if (os.environ.get("CASTCAST_EMBEDDED") == "1" or not shutil.which("yt-dlp")) and importlib.util.find_spec("yt_dlp") is not None:
                            from yt_dlp import YoutubeDL, parse_options
                            from .probe import FFPROBE

                            # yt-dlp looks for the two conventional names in one directory.
                            tools = os.path.join(self.work_dir, "yt-dlp-tools")
                            os.makedirs(tools, exist_ok=True)
                            for name, tool in (("ffmpeg", FFMPEG), ("ffprobe", FFPROBE)):
                                target = shutil.which(tool) or tool
                                link = os.path.join(tools, name)
                                if not os.path.lexists(link):
                                    os.symlink(target, link)
                            cmd[cmd.index("--ffmpeg-location") + 1] = tools

                            def progress(event):
                                if job.state == "cancelled":
                                    raise RuntimeError("Download cancelled")
                                size = event.get("total_bytes") or event.get("total_bytes_estimate")
                                if size:
                                    job.progress = event.get("downloaded_bytes", 0) / size
                                    self._on_remux_update(job)

                            params = parse_options(cmd[1:]).ydl_opts
                            params.update(progress_hooks=[progress], postprocessor_hooks=[progress],
                                          socket_timeout=15, quiet=True)
                            with YoutubeDL(params) as ydl:
                                result = ydl.download([path])
                            if job.state != "cancelled":
                                job.state = "done" if result == 0 else "failed"
                                job.error = "" if result == 0 else "yt-dlp download failed"
                                job.progress = 1.0 if result == 0 else job.progress
                            return
                        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                        with self._remuxer._lock:
                            self._remuxer._proc = proc

                        last_lines: List[str] = []
                        last_error = ""
                        for line in proc.stdout:
                            line_s = line.strip()
                            if line_s:
                                last_lines.append(line_s)
                                if len(last_lines) > 10:
                                    last_lines.pop(0)
                            if line_s.lower().startswith(("error:", "yt-dlp: error:")):
                                self.log(f"[yt-dlp] {line_s}", "warn")
                                last_error = line_s
                            elif line_s.lower().startswith(("warning:", "yt-dlp: warning:")):
                                self.log(f"[yt-dlp] {line_s}", "warn")
                            m = re.search(r'\[download\]\s+([\d\.]+)%', line)
                            if m:
                                job.progress = float(m.group(1)) / 100.0
                                self._on_remux_update(job)
                        proc.wait()
                        if job.state != "cancelled":
                            if proc.returncode != 0:
                                job.state = "failed"
                                job.error = last_error or (last_lines[-1] if last_lines else "yt-dlp returned non-zero exit code")
                            else:
                                job.state = "done"
                                job.progress = 1.0
                    except Exception as exc:
                        if job.state != "cancelled":
                            job.state = "failed"
                            job.error = str(exc)
                    finally:
                        job.finished_at = time.time()
                        self._on_remux_update(job)
                        if job.state == "done":
                            self.log("Download complete! Refresh the queue to cast it.")
                        time.sleep(4)

                        with self._remuxer._lock:
                            if self._remuxer.job is job:
                                self._remuxer.job = None
                                self._remuxer._proc = None
                        self._emit("remux", None)

                from .remux import RemuxJob, RemuxPlan
                with self._remuxer._lock:
                    if self._remuxer.busy:
                        return {"error": "A conversion or download is already running."}
                    job = RemuxJob(plan=RemuxPlan(path, "", description="Downloading"),
                                   state="running", started_at=time.time())
                    self._remuxer.job = job
                threading.Thread(target=download_worker, daemon=True).start()
                return {"converting": True, "description": "Downloading to Queue..."}

        if not is_url and os.path.isfile(path):
            ext = os.path.splitext(path)[1].lower()
            if ext not in VIDEO_EXTENSIONS:
                try:
                    file_size = os.path.getsize(path)
                except OSError:
                    file_size = 0
                content_type = inspect_file_content(path)
                if content_type == ContentType.BINARY and file_size > 10 * 1024 * 1024:
                    return {"error": f"Binary file too large for optical stream synthesis ({file_size / (1024 * 1024):.1f}MB > 10MB limit)."}
                elif content_type == ContentType.TEXT_CODE and file_size > 25 * 1024 * 1024:
                    return {"error": f"Text file too large for slide synthesis ({file_size / (1024 * 1024):.1f}MB > 25MB limit)."}

                rendered_dir = os.path.join(self.work_dir, "rendered")
                try:
                    os.makedirs(rendered_dir, exist_ok=True)
                except OSError:
                    import tempfile
                    rendered_dir = os.path.join(tempfile.gettempdir(), "castcast", "rendered")
                    os.makedirs(rendered_dir, exist_ok=True)
                self.media_server.add_root(rendered_dir)

                stem = os.path.splitext(os.path.basename(path))[0]
                file_hash = hashlib.sha256(path.encode("utf-8")).hexdigest()[:8]
                is_ultra = bool(getattr(self.supervisor, "is_ultra", getattr(self.device, "is_ultra", True)))

                try:
                    if content_type == ContentType.BINARY:
                        if synthesize_dots_video is None:
                            return {"error": "Binary dot matrix synthesizer is not available (missing dependencies)."}
                        out_video = os.path.join(rendered_dir, f"{stem}_{file_hash}_dots.mp4")
                        self.log(f"Synthesizing binary dot matrix video for {path}")
                        synthesize_dots_video(path, out_video, is_ultra=is_ultra, repeat=8)
                        mode = "binary"
                    else:
                        if synthesize_text_video is None:
                            return {"error": "Text code slide synthesizer is not available (missing dependencies)."}
                        out_video = os.path.join(rendered_dir, f"{stem}_{file_hash}_slides.mp4")
                        self.log(f"Synthesizing code slide video for {path}")
                        synthesize_text_video(path, out_video, hold_per_page=6.0)
                        mode = "text"
                except Exception as exc:
                    self.log(f"Failed to synthesize video for {path}: {exc}", "error")
                    return {"error": f"Synthesis failed: {exc}"}

                url = self.media_server.url_for(out_video)
                stream_title = title or f"[Data Stream] {os.path.basename(path)}"
                self.supervisor.load(
                    url,
                    content_type="video/mp4",
                    title=stream_title,
                    source_path=path,
                    position=0.0
                )
                return {"casting": True, "synthesized": True, "mode": mode, "url": url}

        report = self.preflight(path)
        if report.get("error") and not allow_unsafe:
            return report
        if report.get("tools_missing"):
            self.log(report["warning"], "warn")

        verdict = report.get("verdict")
        target = path

        if verdict and verdict.get("needs_processing"):
            prepared = report.get("prepared_path")
            if prepared:
                target = prepared
                self.log(f"using previously converted file: {os.path.basename(prepared)}")
            elif allow_unsafe:
                fatal = [i["message"] for i in verdict["issues"] if i["severity"] == "fatal"]
                self.log("casting despite predicted failure (allow_unsafe): "
                         + "; ".join(fatal), "warn")
            elif auto_prepare:
                # Do not silently burn phone battery on a full re-encode.
                if verdict.get("video_action") == "transcode":
                    return {
                        **report,
                        "error": "this file needs a full video re-encode, which is slow "
                                 "and lossy. Call /prepare explicitly to accept that, or "
                                 "pass allow_unsafe to try casting anyway.",
                        "requires_confirmation": True,
                    }
                self.prepare(path)
                return {**report, "error": "conversion started; retry the cast when it "
                                           "finishes", "converting": True}
            else:
                return {**report, "error": "file needs conversion before casting",
                        "requires_confirmation": True}

        languages = self.languages
        original_info = report.get("media") or {}
        info = probe(target).to_dict() if target != path else original_info
        try:
            target, audio_language = self._audio_target(
                target, info, languages.audio, original_info, audio_index)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            return {"error": f"Audio selection failed: {exc}"}

        if hasattr(self.media_server, "add_root"):
            if os.path.isfile(path):
                self.media_server.add_root(os.path.dirname(os.path.realpath(path)))
            if os.path.isfile(target):
                self.media_server.add_root(os.path.dirname(os.path.realpath(target)))

        # Local subtitle scavenging (Tier 1: embedded streams + directory sidecars)
        media_info = original_info if (original_info.get("subtitles")) else info
        scavenged_tracks = self._scavenge_all_local_subtitles(path, media_info)

        if subtitle_path:
            matching = [t for t in scavenged_tracks if t.get("vtt_path") == subtitle_path]
            if matching:
                selected_id = matching[0]["track_id"]
            else:
                selected_id = len(scavenged_tracks) + 1
                lang = language3(subtitle_language or self.default_language)
                scavenged_tracks.append({
                    "track_id": selected_id,
                    "language": lang,
                    "label": f"{LANGUAGE_NAMES.get(lang, lang.upper())} [External]",
                    "vtt_path": subtitle_path,
                    "source": "sidecar",
                })
            tracks, _ = self._tracks_for_load(scavenged_tracks)
            active_track_ids = [selected_id]
        else:
            tracks, active_track_ids = self._tracks_for_load(scavenged_tracks, languages.subtitles)
            if subtitle_index is not None:
                # Source stream indices are unrelated to the receiver's text IDs.
                mapped = next((t for t in scavenged_tracks if t.get("source_index") == subtitle_index), None)
                if (type(subtitle_index) is not int or not mapped or
                        not any(t["trackId"] == mapped["track_id"] for t in tracks)):
                    return {"error": "Selected subtitle could not be served as WebVTT. Choose another track."}
                active_track_ids = [mapped["track_id"]]

        with self._lock:
            self._current_scavenged_tracks = scavenged_tracks

        try:
            url = self.media_server.url_for(target)
        except ValueError as exc:
            return {**report, "error": str(exc)}

        title_base = os.path.basename(path)
        if not title:
            tmdb_key = self.config.get("tmdb_api_key", "")
            # Fast non-blocking TMDB scrape
            tmdb = TMDBClient(tmdb_key)
            enriched = tmdb.enrich(title_base)
            title = enriched["title"]
            subtitle = enriched.get("subtitle", "")
            poster_url = enriched.get("poster_url", "")
            backdrop_url = enriched.get("backdrop_url", "")
        else:
            subtitle = ""
            poster_url = ""
            backdrop_url = ""

        text_language = next((t["language"] for t in tracks if t["trackId"] in active_track_ids),
                             languages.subtitles)
        content_type = self._get_content_type(target, info)
        resume_pos = max(0.0, self.resume_state.get(path, 0.0) - 10.0)

        self.supervisor.load(
            url,
            content_type=content_type,
            title=title,
            subtitle=subtitle,
            poster_url=poster_url,
            backdrop_url=backdrop_url,
            duration=float(info.get("duration_s") or 0.0),
            source_path=path,
            tracks=tracks,
            active_track_ids=active_track_ids,
            license_url=license_url,
            audio_language=TAGS.get(audio_language, audio_language),
            text_language=TAGS.get(text_language, text_language),
            position=resume_pos
        )


        pv = (info.get("video") or [{}])
        resolution = f"{pv[0].get('width')}x{pv[0].get('height')}" if pv and pv[0] else "?"
        device_name = self.device.friendly_name if self.device else "?"
        self.log(f"casting {title} [{resolution}] -> {device_name}")
        return {**report, "casting": True, "url": url}

    def _cast_amazon(self, path: str, title: Optional[str] = None, resume_pos: Optional[float] = None, manifest_text: Optional[str] = None) -> dict:
        import urllib.parse
        import urllib.request
        from . import amazon_drm
        languages = self.languages

        self.log(f"DEBUG-ONLY: _cast_amazon processing path: {path}", "debug")
        with self._lock:
            self._current_scavenged_tracks = []
        self._current_source_type = "amazon"
        self._current_media_path = path

        parsed = urllib.parse.urlparse(path)
        qs = urllib.parse.parse_qs(parsed.query)
        title_id = qs.get("gti", [""])[0]
        if not title_id:
            m_gti = re.search(r'(amzn1\.dv\.gti\.[a-f0-9-]+)', path)
            if m_gti:
                title_id = m_gti.group(1)
        if not title_id:
            m = re.search(r'/(?:detail|dp|product)/([a-zA-Z0-9_.-]+)', parsed.path)
            if m:
                title_id = m.group(1)

        needs_title = not title or title in ("Fetching title...", "Unknown title", "Amazon Video")
        needs_gti = not (title_id and title_id.startswith("amzn1.dv.gti."))

        if needs_title or needs_gti:
            if needs_title:
                resolved = resolve_title(path, provider="amazon")
                if resolved and resolved not in ("Fetching title...", "Unknown title", "Amazon Video"):
                    title = resolved
            if needs_gti or not title or title in ("Fetching title...", "Unknown title", "Amazon Video"):
                resolved_info = resolve_amazon_media_info(path)
                if needs_gti:
                    resolved_gti = resolved_info.get("gti")
                    if resolved_gti and resolved_gti.startswith("amzn1.dv.gti."):
                        title_id = resolved_gti
                if not title or title in ("Fetching title...", "Unknown title", "Amazon Video"):
                    title = resolved_info.get("title") or title or "Amazon Video"

        if not title_id:
            self.log("DEBUG-ONLY: Could not extract Amazon title ID from URL", "warn")
            return {"error": "Could not extract Amazon title ID from URL"}

        self.log(f"Detected Amazon Title ID: {title_id} ({title})")
        amazon_data = amazon_drm.fetch_amazon_4k_manifest(title_id)

        proxied_path = self.media_server.get_proxied_url(amazon_data["mpd_url"], audio=languages.audio)
        self.log(f"Amazon 4K Manifest (Proxied): {proxied_path}")

        self.media_server.drm_tokens[f"amazon_{title_id}"] = {
            "actor_token": amazon_data["actor_token"],
            "playback_envelope": amazon_data["playback_envelope"]
        }
        license_url = self.media_server.amazon_license_url(title_id)
        if license_url:
            self.log("Using the HTTPS license tunnel")
        elif os.environ.get("CASTCAST_EMBEDDED") == "1":
            return {"error": "HTTPS license tunnel is not ready. Check Prime Video status and retry."}
        else:
            license_url = f"http://{self.media_server.lan_ip}:{self.media_server.port}/amazon/license?title_id={title_id}"
            self.log("Warning: Using local HTTP proxy for DRM. This may fail due to Chromecast Mixed Content restrictions.", "warn")

        # Fetch and parse manifest subtitles
        if not manifest_text:
            manifest_text = amazon_data.get("manifest_text")
        if not manifest_text and amazon_data.get("mpd_url"):
            try:
                self.log(f"DEBUG-ONLY: Fetching Amazon MPD manifest for subtitle parsing: {amazon_data['mpd_url']}", "debug")
                req = urllib.request.Request(amazon_data["mpd_url"], headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=5) as resp:
                    manifest_text = resp.read().decode("utf-8", "replace")
            except Exception as exc:
                self.log(f"DEBUG-ONLY: Failed to fetch Amazon MPD manifest for subtitles: {exc}", "warn")
                manifest_text = ""

        tracks = []
        if manifest_text:
            try:
                self.log("DEBUG-ONLY: Parsing MPD subtitles from Amazon manifest", "debug")
                tracks = amazon_drm.parse_mpd_subtitles(manifest_text)
                with self._lock:
                    self._current_scavenged_tracks = tracks
                self.log(f"Discovered {len(tracks)} Amazon subtitle tracks from manifest", "info")
            except Exception as exc:
                self.log(f"Error parsing MPD subtitles: {exc}", "warn")
                tracks = []

        caf_tracks, active_track_ids = self._tracks_for_load(tracks, languages.subtitles)
        # Shaka and the proxy must agree, even when an episode lacks the dub.
        if isinstance(manifest_text, bytes):
            manifest_text = manifest_text.decode("utf-8", "replace")
        _, audio_language = select_dash_audio(manifest_text or "", languages.audio)
        if audio_language != languages.audio:
            self.log(f"Prime audio {languages.audio} unavailable, using {audio_language}", "warn")

        content_type = "application/dash+xml"
        if resume_pos is None:
            raw_pos = max(self.resume_state.get(proxied_path, 0.0), self.resume_state.get(path, 0.0))
            resume_pos = max(0.0, raw_pos - 10.0)

        with self._lock:
            changed = False
            for item in self.amazon_queue:
                if item.get("url") == path:
                    if title and title != "Amazon Video" and item.get("title") != title:
                        item["title"] = title
                        changed = True
                    if title_id and title_id.startswith("amzn1.dv.gti.") and not item.get("gti"):
                        item["gti"] = title_id
                        changed = True
            if changed:
                self.save_amazon_queue()

        self.supervisor.load(
            proxied_path,
            content_type=content_type,
            title=title,
            source_path=path,
            license_url=license_url,
            position=resume_pos,
            tracks=caf_tracks,
            audio_language=TAGS.get(audio_language, audio_language),
            text_language=TAGS[languages.subtitles],
            active_track_ids=active_track_ids
        )
        return {"casting": True, "url": proxied_path, "drm": True}

    def _cast_peacock(self, path: str, title: Optional[str] = None, resume_pos: Optional[float] = None) -> dict:
        self.log(f"DEBUG-ONLY: _cast_peacock processing path: {path}", "debug")
        with self._lock:
            self._current_scavenged_tracks = []
        self._current_source_type = "peacock"
        self._current_media_path = path

        variant_id = extract_variant_id(path)
        manifest_info = fetch_peacock_manifest(variant_id)

        user_token = manifest_info.get("user_token")
        if user_token:
            self.media_server.drm_tokens[f"peacock_{variant_id}"] = user_token
            self.media_server.drm_tokens["peacock_user_token"] = user_token

        upstream_license_url = manifest_info.get("license_url")
        if upstream_license_url:
            self.media_server.drm_tokens[f"peacock_license_url_{variant_id}"] = upstream_license_url

        raw_mpd_url = manifest_info.get("manifest_url") or manifest_info.get("streamUrl", "")
        if hasattr(self.media_server, "get_proxied_url"):
            proxied_url = self.media_server.get_proxied_url(raw_mpd_url)
        else:
            import base64
            encoded = base64.b64encode(raw_mpd_url.encode("utf-8")).decode("utf-8")
            proxied_url = f"http://{self.media_server.lan_ip}:{self.media_server.port}/proxy/?url={encoded}"

        license_url = None
        if hasattr(self.media_server, "peacock_license_url"):
            license_url = self.media_server.peacock_license_url(variant_id)
        if not license_url:
            public_url = getattr(self.media_server, "public_url", None)
            host = getattr(self.media_server, "host", None) or getattr(self.media_server, "lan_ip", "127.0.0.1")
            port = getattr(self.media_server, "port", 8000)
            if public_url:
                license_url = f"{public_url}/peacock/license"
            else:
                license_url = f"http://{host}:{port}/peacock/license"

        if resume_pos is None:
            raw_pos = max(self.resume_state.get(proxied_url, 0.0), self.resume_state.get(path, 0.0)) if hasattr(self, "resume_state") else 0.0
            resume_pos = max(0.0, raw_pos - 10.0)

        stream_title = title or "Peacock Stream"
        self.supervisor.load(
            proxied_url,
            content_type="application/dash+xml",
            title=stream_title,
            source_path=path,
            license_url=license_url,
            position=resume_pos,
        )

        return {
            "casting": True,
            "url": proxied_url,
            "drm": True,
            "provider": "peacock",
            "title": stream_title,
        }

    play_media = cast

    def queue(self, paths: list[str]) -> dict:
        """Queue multiple items for playback. Pre-flights each and only queues castable ones."""
        if not self.supervisor:
            return {"error": "not connected to a device"}

        languages = self.languages
        items = []
        item_scavenged = []
        skipped = 0
        preparing = 0

        for path in paths:
            report = self.preflight(path)
            verdict = report.get("verdict")
            target = path

            if verdict and verdict.get("needs_processing"):
                prepared = report.get("prepared_path")
                if prepared:
                    target = prepared
                    self.log(f"queue: using previously converted file: {os.path.basename(prepared)}")
                else:
                    self.log(f"queue: preparing {os.path.basename(path)} for later queueing")
                    self._queued_for_later.add(path)
                    self._queued_languages[path] = languages
                    result = self.prepare(path)
                    if isinstance(result, dict) and result.get("error"):
                        self._queued_for_later.discard(path)
                        self._queued_languages.pop(path, None)
                        self.log(f"queue: {result['error']}", "warn")
                        skipped += 1
                        continue
                    preparing += 1
                    continue

            info = report.get("media") or {}
            try:
                target = self._queue_audio_target(path, target, info, languages)
            except (OSError, ValueError, ProbeError, subprocess.TimeoutExpired) as exc:
                self.log(f"queue: audio selection failed for {path}: {exc}", "warn")
                skipped += 1
                continue

            try:
                url = self.media_server.url_for(target)
            except ValueError as exc:
                self.log(f"queue: skipping {os.path.basename(path)} due to url error: {exc}", "warn")
                skipped += 1
                continue

            title = resolve_title(path)
            scavenged = self._scavenge_all_local_subtitles(path, info)
            tracks, active_track_ids = self._tracks_for_load(scavenged, languages.subtitles)

            item = {
                "autoplay": True,
                "preloadTime": 10.0,
                "media": {
                    "contentId": url,
                    "streamType": "BUFFERED",
                    "contentType": self._get_content_type(target, info),
                    "customData": {
                        "sourcePath": path
                    },
                    "metadata": {
                        "metadataType": 1,
                        "title": title
                    }
                }
            }

            duration = float(info.get("duration_s") or 0.0)
            if duration:
                item["media"]["duration"] = duration
            if tracks:
                item["media"]["tracks"] = tracks
                item["media"]["textTrackStyle"] = DEFAULT_TEXT_TRACK_STYLE
            if active_track_ids:
                item["activeTrackIds"] = active_track_ids

            items.append(item)
            item_scavenged.append(scavenged)

        if not items:
            return {"error": "no castable items found in the provided paths"}

        first_path = items[0].get("media", {}).get("customData", {}).get("sourcePath", "")
        with self._lock:
            self._current_scavenged_tracks = item_scavenged[0]
            self._current_source_type = "local"
            self._current_media_path = first_path
            self._queue_item_scavenged = {
                it.get("media", {}).get("customData", {}).get("sourcePath", ""): sc
                for it, sc in zip(items, item_scavenged)
            }

        self.supervisor.queue_load(items)
        return {"queued": len(items), "skipped": skipped, "preparing": preparing}

    def _queue_audio_target(self, path: str, target: str, info: dict, languages: Languages) -> str:
        if len(info.get("audio") or []) < 2:
            return target
        actual = probe(target).to_dict() if target != path else info
        return self._audio_target(target, actual, languages.audio, info)[0]

    def _audio_target(self, target: str, info: dict, preferred: str, original: dict,
                      requested: Optional[int] = None) -> tuple[str, str]:
        audio = info.get("audio") or []
        if requested is not None:
            # Preparation maps 0:a in order, but removing subtitles renumbers
            # the streams. Never apply an original index to the prepared file.
            source = original.get("audio") or []
            ordinal = next((i for i, a in enumerate(source) if a.get("index") == requested), None)
            if type(requested) is not int or ordinal is None or len(source) != len(audio):
                raise ValueError("The selected audio stream is unavailable. Scan the file again.")
            selected = audio[ordinal]
        else:
            selected = self._first_stream_for_language(audio, preferred)
            if not selected:
                selected = self._first_stream_for_language(audio, "eng") or (audio[0] if audio else None)
        if not selected:
            return target, preferred
        lang = language3(selected.get("language"), "und")
        if lang == "und":
            lang = preferred
        if len(audio) == 1 or (requested is None and audio[0] is selected and lang == "eng"):
            # Keep the established English-first fast path for large files.
            return target, lang
        if not have_ffmpeg():
            raise ValueError("FFmpeg is required to isolate the selected audio track.")
        video = (info.get("video") or [{}])[0]
        stream = selected["index"]
        out = self._language_output_path(target, f"{lang}.{stream}")
        if not os.path.exists(out) or os.path.getmtime(out) < os.path.getmtime(target):
            # Only expose a complete output, even on timeout or low storage.
            fd, tmp = tempfile.mkstemp(dir=self.work_dir, suffix=".mp4")
            os.close(fd)
            try:
                cmd = self._default_audio_remux_command(target, selected, tmp, video.get("codec"))
                proc = subprocess.run(cmd, capture_output=True, timeout=900, check=False)
                if proc.returncode or not os.path.getsize(tmp):
                    detail = proc.stderr.decode("utf-8", "replace").strip().splitlines()
                    raise ValueError(detail[-1] if detail else "FFmpeg did not produce a playable file")
                os.replace(tmp, out)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        self.log(f"Using audio stream {stream} ({lang}), video copied", "debug")
        return out, lang

    def _first_stream_for_language(
        self,
        streams: list,
        language: str,
        *,
        forced: Optional[bool] = None,
    ) -> Optional[dict]:
        for stream in streams:
            if language3(stream.get("language"), "und") != language:
                continue
            if forced is not None and bool(stream.get("forced")) != forced:
                continue
            return stream
        return None

    def _default_audio_remux_command(self, source: str, audio: dict, output: str,
                                     video_codec: str = "") -> list:
        codec = audio.get("codec")
        audio_args = ["-c:a", "copy"]
        if codec not in capability.NATIVE_AUDIO_CODECS and codec not in capability.PASSTHROUGH_AUDIO_CODECS:
            channels = audio.get("channels") or 2
            audio_args = ["-c:a", "aac", "-b:a", "640k" if channels > 2 else "192k"]
            if channels > 6:
                audio_args += ["-ac", "6"]
        return [
            FFMPEG,
            "-hide_banner",
            "-y",
            "-i",
            source,
            "-map",
            "0:v:0",
            "-map",
            f"0:{audio.get('index')}",
            "-c:v", "copy",
            *(["-tag:v", "hvc1"] if video_codec == "hevc" else []),
            *audio_args,
            "-sn",
            "-dn",
            "-map_chapters",
            "-1",
            "-disposition:a:0",
            "default",
            "-movflags",
            "+faststart",
            output,
        ]

    def _subtitle_extract_command(self, source: str, subtitle: dict, output: str) -> list:
        return [
            FFMPEG,
            "-hide_banner",
            "-y",
            "-i",
            source,
            "-map",
            f"0:{subtitle.get('index')}",
            "-f",
            "webvtt",
            output,
        ]

    def _language_output_path(self, path: str, language: str) -> str:
        stem = os.path.splitext(os.path.basename(path))[0]
        digest = hashlib.sha1((path + language).encode()).hexdigest()[:10]
        return os.path.join(self.work_dir, f"{stem}.{language}.{digest}.cast.mp4")

    def _extract_default_subtitle(self, path: str, info: dict) -> str:
        preferred = self.default_language
        sidecar = self._find_sidecar_subtitle(path, preferred)
        if sidecar:
            self.log(f"DEBUG-ONLY: selected sidecar {preferred} subtitles: {os.path.basename(sidecar)}", "debug")
            return sidecar

        subtitles = info.get("subtitles") or []
        if not subtitles:
            self.log(f"DEBUG-ONLY: no sidecar or embedded {preferred} subtitles found", "debug")
            return ""
        if not have_ffmpeg():
            self.log(f"DEBUG-ONLY: embedded {preferred} subtitles found but ffmpeg is unavailable", "debug")
            return ""
        selected = self._first_stream_for_language(subtitles, preferred, forced=False)
        selected = selected or self._first_stream_for_language(
            subtitles,
            preferred,
        )
        if not selected:
            self.log(f"DEBUG-ONLY: no embedded {preferred} subtitle track found", "debug")
            return ""
        stem = hashlib.sha1((path + preferred + "sub").encode()).hexdigest()[:12]
        out = os.path.join(self.work_dir, f"{stem}.{preferred}.vtt")
        if os.path.exists(out) and os.path.getmtime(out) >= os.path.getmtime(path):
            self.log(
                f"DEBUG-ONLY: using cached embedded {preferred} subtitles: {os.path.basename(out)}",
                "debug",
            )
            return out
        cmd = self._subtitle_extract_command(path, selected, out)
        self.log(
            f"DEBUG-ONLY: extracting embedded {preferred} subtitles for sideload: {' '.join(cmd)}",
            "debug",
        )
        proc = subprocess.run(cmd, capture_output=True, timeout=300, check=False)
        if proc.returncode != 0:
            detail = proc.stderr.decode("utf-8", "replace").strip().splitlines()
            reason = detail[-1] if detail else proc.returncode
            self.log(f"embedded subtitle extraction failed: {reason}", "warn")
            return ""
        return out

    def _find_sidecar_subtitle(self, path: str, language: str) -> str:
        directory = os.path.dirname(path)
        stem = os.path.splitext(os.path.basename(path))[0]
        if not os.path.isdir(directory):
            return ""

        lang = language3(language)
        candidates = []
        for filename in os.listdir(directory):
            full = os.path.join(directory, filename)
            name_stem, ext = os.path.splitext(filename)
            if ext.lower() not in SUBTITLE_EXTENSIONS or not os.path.isfile(full):
                continue
            if name_stem == stem:
                candidates.append((2, full))
            elif name_stem.lower() in {f"{stem}.{lang}".lower(), f"{stem}.{lang[:2]}".lower(), f"{stem}.english".lower(), f"{stem}.eng".lower(), f"{stem}.en".lower()}:
                candidates.append((0, full))
            elif name_stem.lower().startswith(stem.lower() + ".") and re.search(r"(^|[._ -])(eng|en|english)([._ -]|$)", name_stem.lower()):
                candidates.append((1, full))
        if not candidates:
            return ""
        candidates.sort(key=lambda item: (item[0], item[1].lower()))
        selected = candidates[0][1]
        if os.path.splitext(selected)[1].lower() == ".vtt":
            return selected
        if not have_ffmpeg():
            self.log(f"DEBUG-ONLY: sidecar subtitles require WebVTT conversion but ffmpeg is unavailable: {os.path.basename(selected)}", "warn")
            return ""
        out = self._sidecar_vtt_path(selected, lang)
        if os.path.exists(out) and os.path.getmtime(out) >= os.path.getmtime(selected):
            return out
        cmd = [FFMPEG, "-hide_banner", "-y", "-i", selected, "-f", "webvtt", out]
        self.log(f"DEBUG-ONLY: converting sidecar subtitles to WebVTT: {' '.join(cmd)}", "debug")
        proc = subprocess.run(cmd, capture_output=True, timeout=120, check=False)
        if proc.returncode != 0:
            detail = proc.stderr.decode("utf-8", "replace").strip().splitlines()
            reason = detail[-1] if detail else proc.returncode
            self.log(f"sidecar subtitle conversion failed: {reason}", "warn")
            return ""
        return out

    def _sidecar_vtt_path(self, path: str, language: str) -> str:
        stem = os.path.splitext(os.path.basename(path))[0]
        digest = hashlib.sha1((path + language + "sidecar").encode()).hexdigest()[:12]
        return os.path.join(self.work_dir, f"{stem}.{language}.{digest}.vtt")

    def request_subtitles(self, path: str, language: str = "") -> dict:
        """Download the best OpenSubtitles match and re-LOAD current media with it."""
        if not self.supervisor:
            return {"error": "not connected to a device"}
        lang = language3(language or self.default_language)
        result = download_best(path, self.work_dir, self.opensubtitles_api_key,
                               language=lang, token=self.opensubtitles_token)
        result.url = self.media_server.url_for(result.path)
        self.log(f"downloaded {lang} subtitles from OpenSubtitles: {os.path.basename(result.path)}")

        snap = self.supervisor.snapshot()
        cast_result = self.cast(path, allow_unsafe=True, auto_prepare=False,
                                subtitle_path=result.path, subtitle_language=lang)
        if not cast_result.get("error") and snap.get("position"):
            self.supervisor.seek(float(snap.get("position") or 0.0))
        return {**cast_result, "subtitles": result.__dict__}

    def _embedded_vtt_path(self, path: str, index: int, language: str) -> str:
        stem = os.path.splitext(os.path.basename(path))[0]
        digest = hashlib.sha1((path + str(index) + language + "embedded").encode()).hexdigest()[:12]
        return os.path.join(self.work_dir, f"{stem}.{language}.{index}.{digest}.vtt")

    def _scavenge_all_local_subtitles(self, path: str, info: dict) -> list[dict]:
        """Scavenge all local subtitles (embedded container streams + directory sidecars).

        Extracts/converts all streams to WebVTT in work_dir and assigns incremental track IDs.
        Preserves 4K UHD qualification by strictly avoiding video re-encoding / hardsubbing.
        """
        tracks: list[dict] = []
        track_id = 1
        seen_paths = set()

        self.log(f"DEBUG-ONLY: scavenging local subtitles for {os.path.basename(path)}", "debug")

        # 1. Embedded container subtitle streams
        subtitles = (info or {}).get("subtitles") or []
        if subtitles:
            self.log(f"DEBUG-ONLY: found {len(subtitles)} embedded subtitle stream(s)", "debug")
            if not have_ffmpeg():
                self.log("DEBUG-ONLY: embedded subtitles found but ffmpeg is unavailable", "debug")
            else:
                for sub in subtitles:
                    codec = (sub.get("codec") or "").lower()
                    idx = sub.get("index")
                    if codec in {"pgs", "hdmv_pgs_subtitle", "dvd_subtitle", "dvdsub", "pgssub"}:
                        self.log(
                            f"DEBUG-ONLY: skipping bitmap subtitle stream {idx} (codec: {codec}) to preserve hardware overlay",
                            "debug",
                        )
                        continue

                    raw_lang = sub.get("language") or "und"
                    lang = language3(raw_lang)
                    lang_name = LANGUAGE_NAMES.get(lang, lang.upper())
                    title = (sub.get("title") or "").strip()
                    if title and title.lower() not in {lang_name.lower(), lang.lower()}:
                        label = f"{lang_name} ({title}) [Embedded]"
                    else:
                        label = f"{lang_name} [Embedded]"

                    out_path = self._embedded_vtt_path(path, idx, lang)
                    is_cached = False
                    if os.path.exists(out_path) and os.path.exists(path):
                        try:
                            is_cached = os.path.getsize(out_path) > 0 and os.path.getmtime(out_path) >= os.path.getmtime(path)
                        except OSError:
                            is_cached = False

                    if is_cached:
                        self.log(
                            f"DEBUG-ONLY: using cached embedded {lang} subtitles: {os.path.basename(out_path)}",
                            "debug",
                        )
                    else:
                        cmd = self._subtitle_extract_command(path, sub, out_path)
                        self.log(
                            f"DEBUG-ONLY: extracting embedded subtitle track {idx} ({lang}): {' '.join(cmd)}",
                            "debug",
                        )
                        try:
                            proc = subprocess.run(cmd, capture_output=True, timeout=300, check=False)
                            if proc.returncode != 0:
                                detail = proc.stderr.decode("utf-8", "replace").strip().splitlines()
                                reason = detail[-1] if detail else proc.returncode
                                self.log(f"embedded subtitle extraction failed (stream {idx}): {reason}", "warn")
                                if os.path.exists(out_path):
                                    try:
                                        os.unlink(out_path)
                                    except OSError:
                                        pass
                                continue
                        except (subprocess.TimeoutExpired, OSError) as exc:
                            self.log(f"embedded subtitle extraction error (stream {idx}): {exc}", "warn")
                            if os.path.exists(out_path):
                                try:
                                    os.unlink(out_path)
                                except OSError:
                                    pass
                            continue

                    tracks.append({
                        "track_id": track_id,
                        "language": lang,
                        "label": label,
                        "vtt_path": out_path,
                        "source": "embedded",
                        "source_index": idx,
                        "forced": bool(sub.get("forced")),
                    })
                    seen_paths.add(out_path)
                    track_id += 1

        # 2. Directory sidecar subtitle files
        directory = os.path.dirname(os.path.abspath(path))
        stem = os.path.splitext(os.path.basename(path))[0]
        if os.path.isdir(directory):
            self.log(f"DEBUG-ONLY: scanning directory {directory} for sidecar subtitles matching {stem}", "debug")
            try:
                entries = sorted(os.listdir(directory))
            except OSError as exc:
                self.log(f"failed to read directory {directory}: {exc}", "warn")
                entries = []

            for filename in entries:
                full = os.path.join(directory, filename)
                name_stem, ext = os.path.splitext(filename)
                if ext.lower() not in SUBTITLE_EXTENSIONS:
                    continue
                if not os.path.isfile(full):
                    continue

                if name_stem != stem and not (
                    name_stem.lower().startswith(stem.lower() + ".")
                    or name_stem.lower().startswith(stem.lower() + "-")
                    or name_stem.lower().startswith(stem.lower() + "_")
                ):
                    continue

                # Parse language from sidecar filename
                if name_stem.lower() == stem.lower():
                    lang = self.default_language
                    extra = ""
                else:
                    remainder = name_stem[len(stem):].lstrip("._- ")
                    tokens = [t for t in re.split(r"[._ -]+", remainder) if t]
                    extracted_lang = None
                    extra_tokens = []
                    for token in tokens:
                        t_lower = token.lower()
                        if t_lower in {"forced", "default", "cc", "sdh", "commentary"}:
                            extra_tokens.append(token)
                            continue
                        parsed_lang = language3(t_lower)
                        if not extracted_lang and parsed_lang and (
                            t_lower in LANGUAGE_NAMES or t_lower in {"english", "spanish", "french", "german"}
                        ):
                            extracted_lang = parsed_lang
                        else:
                            extra_tokens.append(token)
                    if not extracted_lang:
                        extracted_lang = self.default_language
                    lang = extracted_lang
                    extra = " ".join(extra_tokens)

                lang_name = LANGUAGE_NAMES.get(lang, lang.upper())
                if extra:
                    label = f"{lang_name} ({extra}) [Sidecar]"
                else:
                    label = f"{lang_name} [Sidecar]"

                if ext.lower() == ".vtt":
                    vtt_path = full
                else:
                    if not have_ffmpeg():
                        self.log(
                            f"DEBUG-ONLY: sidecar subtitles require WebVTT conversion but ffmpeg is unavailable: {filename}",
                            "warn",
                        )
                        continue
                    out_path = self._sidecar_vtt_path(full, lang)
                    is_cached = False
                    if os.path.exists(out_path) and os.path.exists(full):
                        try:
                            is_cached = os.path.getsize(out_path) > 0 and os.path.getmtime(out_path) >= os.path.getmtime(full)
                        except OSError:
                            is_cached = False

                    if is_cached:
                        self.log(
                            f"DEBUG-ONLY: using cached sidecar {lang} subtitles: {os.path.basename(out_path)}",
                            "debug",
                        )
                    else:
                        cmd = [FFMPEG, "-hide_banner", "-y", "-i", full, "-f", "webvtt", out_path]
                        self.log(f"DEBUG-ONLY: converting sidecar subtitles to WebVTT: {' '.join(cmd)}", "debug")
                        try:
                            proc = subprocess.run(cmd, capture_output=True, timeout=120, check=False)
                            if proc.returncode != 0:
                                detail = proc.stderr.decode("utf-8", "replace").strip().splitlines()
                                reason = detail[-1] if detail else proc.returncode
                                self.log(f"sidecar subtitle conversion failed: {reason}", "warn")
                                if os.path.exists(out_path):
                                    try:
                                        os.unlink(out_path)
                                    except OSError:
                                        pass
                                continue
                        except (subprocess.TimeoutExpired, OSError) as exc:
                            self.log(f"sidecar subtitle conversion error ({filename}): {exc}", "warn")
                            if os.path.exists(out_path):
                                try:
                                    os.unlink(out_path)
                                except OSError:
                                    pass
                            continue
                    vtt_path = out_path

                if vtt_path in seen_paths:
                    continue

                tracks.append({
                    "track_id": track_id,
                    "language": lang,
                    "label": label,
                    "vtt_path": vtt_path,
                    "source": "sidecar",
                    "forced": "forced" in extra.lower(),
                })
                seen_paths.add(vtt_path)
                track_id += 1

        self.log(f"DEBUG-ONLY: scavenged {len(tracks)} local subtitle track(s) for {os.path.basename(path)}", "debug")
        return tracks

    def _tracks_for_load(self, tracks: list[dict] | str = "", language: str = "") -> tuple[list[dict], list[int]]:
        if isinstance(tracks, str):
            if not tracks:
                return [], []
            try:
                url = self.media_server.url_for(tracks)
            except ValueError as exc:
                self.log(f"failed to generate url for subtitle path {tracks}: {exc}", "warn")
                return [], []
            lang = language3(language or self.default_language)
            return ([{
                "trackId": 1,
                "type": "TEXT",
                "trackContentId": url,
                "trackContentType": "text/vtt",
                "name": LANGUAGE_NAMES.get(lang, lang.upper()),
                "language": lang,
                "subtype": "SUBTITLES",
            }], [1])

        if not tracks:
            return [], []

        caf_tracks = []
        active_track_ids: list[int] = []
        default_active_id = None
        default_forced = False

        for t in tracks:
            track_id = t.get("track_id", t.get("trackId"))
            if track_id is None:
                continue
            lang = t.get("language") or "und"
            vtt_path = t.get("vtt_path")
            if vtt_path:
                try:
                    url = self.media_server.url_for(vtt_path)
                except ValueError as exc:
                    self.log(f"skipping subtitle track {track_id} ({vtt_path}) due to url error: {exc}", "warn")
                    continue
            else:
                url = t.get("trackContentId", "")

            caf_tracks.append({
                "trackId": track_id,
                "type": "TEXT",
                "trackContentId": url,
                "trackContentType": t.get("mime_type") or t.get("trackContentType") or "text/vtt",
                "name": t.get("label") or t.get("name") or LANGUAGE_NAMES.get(lang, lang.upper()),
                "language": lang,
                "subtype": "SUBTITLES",
            })
            if language3(lang, "und") == (language or self.languages.subtitles):
                forced = bool(t.get("forced")) or "forced" in (t.get("role") or "").lower()
                if default_active_id is None or (default_forced and not forced):
                    default_active_id = track_id
                    default_forced = forced

        if default_active_id is not None:
            active_track_ids = [default_active_id]

        return caf_tracks, active_track_ids

    def select_subtitle_track(self, track_id: Optional[int]) -> dict:
        self.log(f"DEBUG-ONLY: selecting subtitle track {track_id}", "debug")
        if not self.supervisor:
            return {"error": "not connected to a device"}

        if isinstance(track_id, bool):
            return {"error": f"invalid track_id: {track_id}"}

        try:
            tid = 0 if track_id is None else int(track_id)
        except (ValueError, TypeError):
            return {"error": f"invalid track_id: {track_id}"}

        if tid:
            with self._lock:
                valid_ids = {t["track_id"] for t in self._current_scavenged_tracks if "track_id" in t}
            if tid not in valid_ids:
                return {"error": f"track_id {tid} not found in available tracks"}

        requested = [tid] if tid else []
        if self.supervisor.set_active_tracks(requested) is None:
            return {"error": "Subtitle change was not sent. Wait for playback to start and try again."}
        return {"active_track_ids": requested}

    def get_available_subtitles(self) -> dict:
        active_track_ids = []
        if self.supervisor and hasattr(self.supervisor, "status"):
            active_track_ids = getattr(self.supervisor.status, "active_track_ids", []) or []
        with self._lock:
            tracks_copy = list(self._current_scavenged_tracks)
        return {
            "source_type": self._current_source_type,
            "active_track_ids": active_track_ids,
            "tracks": tracks_copy,
            "remote_supported": self._current_source_type in ("local", "youtube"),
        }

    def list_remote_subtitles(self, query: str = "", imdb_id: str = "", languages: list[str] | None = None) -> list[dict]:
        self.log(f"DEBUG-ONLY: list_remote_subtitles source_type={self._current_source_type}", "debug")
        if self._current_source_type == "youtube":
            info = getattr(self, "_current_youtube_info", None)
            if not info and getattr(self, "_current_media_path", ""):
                try:
                    cmd = ["yt-dlp", "--dump-json", "--skip-download", self._current_media_path]
                    self.log(f"DEBUG-ONLY: extracting youtube subtitles info with yt-dlp: {self._current_media_path}", "debug")
                    if (os.environ.get("CASTCAST_EMBEDDED") == "1" or not shutil.which("yt-dlp")) and importlib.util.find_spec("yt_dlp") is not None:
                        from yt_dlp import YoutubeDL
                        with YoutubeDL({"quiet": True, "socket_timeout": 12}) as ydl:
                            info = self._current_youtube_info = ydl.extract_info(self._current_media_path, download=False)
                        return parse_youtube_subtitles(info or {})
                    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
                    if proc.returncode == 0 and proc.stdout:
                        import json
                        self._current_youtube_info = json.loads(proc.stdout)
                        info = self._current_youtube_info
                except Exception as exc:
                    self.log(f"DEBUG-ONLY: failed to extract youtube info via yt-dlp: {exc}", "debug")
            return parse_youtube_subtitles(info or {})

        elif self._current_source_type == "local":
            q = query
            if not q and not imdb_id and getattr(self, "_current_media_path", ""):
                parsed = parse_filename(os.path.basename(self._current_media_path))
                q = parsed.get("title") or resolve_title(self._current_media_path)
            client = SubDLClient(
                api_key=getattr(self, "subdl_api_key", ""),
                opensubtitles_api_key=getattr(self, "opensubtitles_api_key", ""),
                opensubtitles_token=getattr(self, "opensubtitles_token", ""),
            )
            langs = languages or [self.languages.subtitles]
            return client.search(imdb_id=imdb_id, query=q, languages=langs)

        return []

    def fetch_and_activate_remote_subtitle(self, language: str, track_type: str, url: str) -> dict:
        self.log(f"DEBUG-ONLY: fetch_and_activate_remote_subtitle lang={language} type={track_type} url={url}", "debug")
        if not self.supervisor:
            return {"error": "not connected to a device"}

        # Idempotency check: if track already fetched, activate existing track immediately
        with self._lock:
            for existing in self._current_scavenged_tracks:
                if existing.get("url") == url or existing.get("download_url") == url:
                    tid = existing.get("track_id")
                    if tid is not None:
                        self.log(f"DEBUG-ONLY: activating already-fetched remote subtitle track {tid}", "debug")
                        self.supervisor.set_active_tracks([tid])
                        return {
                            "track_id": tid,
                            "active_track_ids": [tid],
                            "track": existing,
                        }

            existing_ids = [t["track_id"] for t in self._current_scavenged_tracks if "track_id" in t]
            new_track_id = max(existing_ids, default=0) + 1

        lang3 = language3(language or self.default_language)
        lang_name = LANGUAGE_NAMES.get(lang3, lang3.upper())

        filename_hint = f"remote_{lang3}_{new_track_id}.vtt"
        try:
            vtt_path = download_subtitle_to_vtt(
                url=url,
                work_dir=self.work_dir,
                filename_hint=filename_hint,
                opensubtitles_api_key=getattr(self, "opensubtitles_api_key", ""),
                opensubtitles_token=getattr(self, "opensubtitles_token", ""),
            )
        except Exception as exc:
            self.log(f"DEBUG-ONLY: failed to download remote subtitle {url}: {exc}", "warn")
            return {"error": f"Failed to download remote subtitle: {exc}"}

        if track_type == "autogenerated":
            label = f"{lang_name} (autogenerated)"
        elif track_type == "translated":
            label = f"{lang_name} (translated)"
        else:
            label = f"{lang_name} [Remote]"

        try:
            media_url = self.media_server.url_for(vtt_path)
        except Exception as exc:
            self.log(f"DEBUG-ONLY: url_for failed for {vtt_path}: {exc}", "warn")
            media_url = ""

        new_track = {
            "track_id": new_track_id,
            "language": lang3,
            "label": label,
            "vtt_path": vtt_path,
            "source": "remote",
            "type": track_type,
            "url": url,
        }

        caf_track = {
            "trackId": new_track_id,
            "type": "TEXT",
            "trackContentId": media_url,
            "trackContentType": "text/vtt",
            "name": label,
            "language": lang3,
            "subtype": "SUBTITLES",
        }

        with self._lock:
            self._current_scavenged_tracks.append(new_track)
            tracks_copy = list(self._current_scavenged_tracks)
            if hasattr(self.supervisor, "_session") and self.supervisor._session:
                session = self.supervisor._session
                if hasattr(session, "tracks") and isinstance(session.tracks, list):
                    if not any(isinstance(t, dict) and t.get("trackId") == new_track_id for t in session.tracks):
                        session.tracks.append(caf_track)

        caf_tracks, _ = self._tracks_for_load(tracks_copy)
        current_pos = self.supervisor.snapshot().get("position", 0.0) if hasattr(self.supervisor, "snapshot") else 0.0
        # Reload media with the updated tracks array at the current position, preserving the active stream
        if hasattr(self.supervisor, "is_active") and self.supervisor.is_active():
            session = self.supervisor._session
            if session and getattr(session, "content_id", None):
                self.supervisor.load(
                    session.content_id,
                    content_type=getattr(session, "content_type", "video/mp4"),
                    title=getattr(session, "title", ""),
                    subtitle=getattr(session, "subtitle", ""),
                    poster_url=getattr(session, "poster_url", ""),
                    backdrop_url=getattr(session, "backdrop_url", ""),
                    duration=getattr(session, "duration", 0.0),
                    source_path=getattr(session, "source_path", self._current_media_path),
                    autoplay=getattr(session, "autoplay", True),
                    license_url=getattr(session, "license_url", ""),
                    tracks=caf_tracks,
                    active_track_ids=[new_track_id],
                    audio_language=session.audio_language,
                    text_language=TAGS.get(lang3, lang3),
                    position=current_pos,
                )
            else:
                self.supervisor.set_active_tracks([new_track_id])
        else:
            self.supervisor.set_active_tracks([new_track_id])
        return {
            "track_id": new_track_id,
            "active_track_ids": [new_track_id],
            "track": new_track,
        }

    # -- transport passthrough --------------------------------------------

    def _require(self):
        if not self.supervisor:
            raise RuntimeError("not connected to a device")
        return self.supervisor

    def play(self):
        self._require().play()
        return self.status()

    def pause(self):
        self._require().pause()
        return self.status()

    def seek(self, position: float):
        self._require().seek(position)
        return self.status()

    def stop_media(self):
        self._require().stop_media()
        return self.status()

    def set_volume(self, level: float):
        self._require().set_volume(level)
        return self.status()

    def trash(self, path: str) -> dict:
        resolved = self._resolve_under_media_root(path)
        if not resolved:
            return {"error": "file not in media roots"}
        target_root, safe_path = resolved
        trash_dir = os.path.join(target_root, "trash")
        os.makedirs(trash_dir, exist_ok=True)
        rel = os.path.relpath(safe_path, target_root)
        dest = self._unique_trash_path(os.path.join(trash_dir, rel))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.move(safe_path, dest)

        # Check if in queue and remove
        session = getattr(self.supervisor, "_session", None) if self.supervisor else None
        if session and session.queue_items:
            item_ids_to_remove = []
            for item in session.queue_items:
                media = item.get("media", {})
                custom_data = media.get("customData", {})
                content_id = media.get("contentId", "")
                if custom_data.get("sourcePath") in {path, safe_path} or os.path.basename(safe_path) in content_id:
                    item_id = item.get("itemId")
                    if item_id is not None:
                        item_ids_to_remove.append(item_id)
            if item_ids_to_remove:
                self.supervisor.queue_remove(item_ids_to_remove)

        return {"trashed": dest}

    def delete(self, path: str) -> dict:
        resolved = self._resolve_under_trash(path)
        if not resolved:
            return {"error": "file not found in trash"}
        os.remove(resolved)
        return {"deleted": resolved}

    def _resolve_under_media_root(self, path: str) -> Optional[tuple[str, str]]:
        real_path = os.path.realpath(os.path.expanduser(path))
        for root in self.media_roots:
            real_root = os.path.realpath(root)
            try:
                rel = os.path.relpath(real_path, real_root)
            except ValueError:
                continue
            if rel == "trash" or rel.startswith("trash" + os.sep):
                return None
            if rel != os.pardir and not rel.startswith(os.pardir + os.sep) and os.path.isfile(real_path):
                return real_root, real_path
        return None

    def _resolve_under_trash(self, path: str) -> str:
        real_path = os.path.realpath(os.path.expanduser(path))
        for root in self.media_roots:
            trash_root = os.path.realpath(os.path.join(root, "trash"))
            try:
                rel = os.path.relpath(real_path, trash_root)
            except ValueError:
                continue
            if rel != os.pardir and not rel.startswith(os.pardir + os.sep) and os.path.isfile(real_path):
                return real_path
        return ""

    def _unique_trash_path(self, path: str) -> str:
        if not os.path.exists(path):
            return path
        stem, ext = os.path.splitext(path)
        counter = 1
        while True:
            candidate = f"{stem}.{counter}{ext}"
            if not os.path.exists(candidate):
                return candidate
            counter += 1

    def get_trash(self) -> List[dict]:
        entries = []
        for root in self.media_roots:
            trash_dir = os.path.join(root, "trash")
            if not os.path.isdir(trash_dir):
                continue
            for filename in sorted(os.listdir(trash_dir)):
                full = os.path.join(trash_dir, filename)
                if os.path.isfile(full):
                    entries.append({
                        "path": full,
                        "name": filename,
                        "rel": os.path.relpath(full, root),
                        "size_bytes": os.path.getsize(full),
                    })
        return entries

    def set_muted(self, muted: bool):
        self._require().set_muted(muted)
        return self.status()

    def handle_intercept(self, payload: dict) -> dict:
        url = payload.get("url")
        if not url: return {"error": "missing url"}
        req_type = payload.get("type")
        headers = payload.get("headers", {})

        if req_type == "drm":
            self.log(f"Discovery: DRM flag detected on {url}. Playback may fail.", "warn")
            self.rules.register_drm(url)
        elif req_type == "manifest":
            self.log(f"Discovery: Valid stream detected ({url}) with {len(headers)} headers.", "info")
            self.rules.register_manifest(url, headers)
            # Phase 3: Register the proxy ruleset
            self.media_server.register_intercept(url, headers)

            # Auto-cast the proxied stream!
            proxy_url = self.media_server.get_proxied_url(url)

            if getattr(self, "supervisor", None):
                self.log(f"Discovery: Routing intercepted stream through local proxy to TV...", "info")
                try:
                    self.cast(proxy_url, allow_unsafe=True, auto_prepare=False)
                except Exception as e:
                    self.log(f"Discovery Cast failed: {e}", "warn")
                    self.media_server.trigger_telemetry(url, str(e))

        return {"status": "intercept_logged", "url": url}



    def _get_content_type(self, target: str, info: dict) -> str:
        content_type = guess_mime(target)
        pv = (info.get("video") or [{}])
        if pv and pv[0]:
            v = pv[0]
            if v.get("hdr_format") == "Dolby Vision" and v.get("codec") == "hevc" and v.get("dv_profile") is not None and v.get("dv_level") is not None:
                # Only use specific codec string for supported profiles (5 and 8)
                # to prevent breaking playback (fallback to HDR10) for unsupported profiles like 7.
                if v.get("dv_profile") in (5, 8):
                    content_type = f'video/mp4; codecs="dvhe.{v.get("dv_profile"):02d}.{v.get("dv_level"):02d}"'
        return content_type

def _size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0
