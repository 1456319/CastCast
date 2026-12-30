# synchronization-map: section=media-routing; role=playback-languages; boundaries=core-service,config-state,cast-sender-receiver; doc=docs/SYNCHRONIZATION_MAP.md
"""Choose languages before LOAD. Never switch audio on a running Ultra."""

from dataclasses import dataclass
import re

from .opensubtitles import language3
from .subtitles_remote import LANGUAGE_NAMES


# Preserve the original Shaka English locale. Local files use ISO 639-2.
TAGS = {
    "eng": "en-US", "jpn": "ja", "spa": "es", "fre": "fr", "ger": "de",
    "por": "pt", "ita": "it", "zho": "zh", "kor": "ko", "rus": "ru",
    "hin": "hi", "ara": "ar", "pol": "pl", "nld": "nl", "swe": "sv",
    "nor": "no", "dan": "da", "fin": "fi", "ell": "el", "tur": "tr",
    "heb": "he", "tha": "th", "vie": "vi", "ind": "id", "ces": "cs",
    "hun": "hu", "ukr": "uk",
}
CHOICES = {code: LANGUAGE_NAMES[code] for code in TAGS}


@dataclass(frozen=True)
class Languages:
    audio: str = "eng"
    subtitles: str = "eng"

    @classmethod
    def parse(cls, data):
        if not isinstance(data, dict) or any(
            not isinstance(data.get(key), str) or data[key] not in TAGS
            for key in ("audio", "subtitles")
        ):
            raise ValueError("Select a supported audio and subtitle language")
        return cls(data["audio"], data["subtitles"])

    def status(self):
        return {"audio": self.audio, "subtitles": self.subtitles, "choices": CHOICES}


# Retain original XML bytes outside discarded audio sets. Reserializing the
# entire MPD can change namespace prefixes, including provider-specific tags.
_PERIOD = re.compile(r"<(?:[\w.-]+:)?Period\b[^>]*?(?:/>|>.*?</(?:[\w.-]+:)?Period\s*>)", re.S)
_SET = re.compile(r"<(?:[\w.-]+:)?AdaptationSet\b[^>]*?(?:/>|>.*?</(?:[\w.-]+:)?AdaptationSet\s*>)", re.S)
_AUDIO = re.compile(r"""\b(?:contentType\s*=\s*['"]audio['"]|mimeType\s*=\s*['"]audio[/'"])""", re.I)
_OTHER = re.compile(r"""\b(?:contentType\s*=\s*['"](?:text|video|subtitle)|mimeType\s*=\s*['"](?:video|text|application/ttml)|height\s*=|codecs\s*=\s*['"](?:stpp|wvtt))""", re.I)
_STREAM_TAG = re.compile(r"<(?:[\w.-]+:)?(?:AdaptationSet|Representation)\b[^>]*>")
_LANG = re.compile(r"""\blang\s*=\s*['"]([^'"]+)['"]""", re.I)


def _audio_language(tag):
    if not _AUDIO.search(tag) or _OTHER.search(tag):
        return None
    # Never infer English from a missing label or split mixed representations.
    codes = {language3(value, "und") for element in _STREAM_TAG.findall(tag)
             for value in _LANG.findall(element)}
    return next(iter(codes)) if len(codes) == 1 else None


def select_dash_audio(xml: str, preferred: str) -> tuple[str, str]:
    """Restrict each Period independently. Prefer the requested language across periods."""
    selected = None

    def filter_period(period):
        nonlocal selected
        groups = [(m, _audio_language(m.group())) for m in _SET.finditer(period)]
        known = [code for _, code in groups if code and code not in ("und", "mul", "zxx")]
        if not known:
            return period
        fallback = "eng" if "eng" in known else known[0]
        chosen = preferred if preferred in known else fallback
        if selected is None or chosen == preferred:
            selected = chosen
        # Keep every bitrate/codec/role for the chosen language and uncertain
        # groups. Dropping an unlabelled group can silence an entire period.
        keep = []
        start = 0
        for match, code in groups:
            if code in known and code != chosen:
                keep.append(period[start:match.start()])
                start = match.end()
        return "".join(keep) + period[start:]

    if _PERIOD.search(xml):
        result = _PERIOD.sub(lambda m: filter_period(m.group()), xml)
    else:
        result = filter_period(xml)
    return result, selected or preferred
