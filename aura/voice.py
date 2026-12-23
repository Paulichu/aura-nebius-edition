"""Voice profiles for Aura — Nebius Edition (browser TTS/STT).

Voice runs entirely in the browser via the Web Speech API
(``speechSynthesis`` for text-to-speech, ``SpeechRecognition`` for
speech-to-text). No audio is sent to the Aura backend, no key is
needed, and nothing is recorded or stored server-side. Availability
depends on the browser/OS: Chrome/Edge ship recognition (which may
use the vendor's cloud service — the UI says so), Firefox typically
has synthesis only. The UI must report unsupported features honestly
instead of pretending.

Two profiles, as the owner asked: **female** and **male**. Browsers
do not expose a voice's gender, so picking is a name heuristic
(common female/male voice names per language + explicit keywords)
plus pitch/rate defaults. The owner can always override with a
specific installed voice in the UI; the heuristic never claims
certainty about a voice.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

# UI language -> BCP-47 tag for synthesis/recognition.
LANG_TAGS = {"pl": "pl-PL", "en": "en-US", "de": "de-DE"}

VOICE_PROFILES: Dict[str, Dict[str, Any]] = {
    "female": {
        "id": "female",
        "label": {"pl": "Kobiecy", "en": "Female", "de": "Weiblich"},
        "pitch": 1.1,
        "rate": 1.0,
    },
    "male": {
        "id": "male",
        "label": {"pl": "Męski", "en": "Male", "de": "Männlich"},
        "pitch": 0.85,
        "rate": 0.98,
    },
}

DEFAULT_PROFILE = "female"

# Explicit keywords some platforms put in voice names.
_FEMALE_KEYWORDS = ("female", "woman", "kobieta", "kobiecy", "weiblich", "frau")
_MALE_KEYWORDS = ("male", "man", "mężczyzna", "męski", "männlich", "mann", "herr")

# Common installed-voice first names (Windows/macOS/Android/Chrome).
# Heuristic only — used to rank, never asserted as fact in the UI.
_FEMALE_NAMES = {
    # Polish
    "agnieszka", "ewa", "zofia", "paulina", "katarzyna", "magdalena",
    "anna", "maja", "natalia", "joanna",
    # English
    "zira", "samantha", "victoria", "karen", "moira", "tessa", "fiona",
    "veena", "aria", "jenny", "michelle", "ana", "emma", "ava", "allison",
    "susan", "catherine", "serena", "kate", "stephanie", "joanna", "salli",
    "kimberly", "amy", "nicole", "lucy",
    # German
    "katja", "hedda", "marlene", "vicki", "petra", "yannick", "amala",
    "laila", "seraphina", "elke", "greta", "hanna", "louisa",
}
# Note: "yannick" is male in some catalogues; keep lists conservative.
_FEMALE_NAMES.discard("yannick")

_MALE_NAMES = {
    # Polish
    "marek", "jan", "piotr", "krzysztof", "tomasz", "adam", "michał",
    "paweł", "jacek", "wojciech",
    # English
    "david", "daniel", "alex", "fred", "thomas", "guy", "christopher",
    "eric", "brian", "matthew", "justin", "kevin", "russell", "arthur",
    "george", "ryan", "aaron", "gordon", "lee", "oliver",
    # German
    "stefan", "hans", "conrad", "killian", "florian", "bernd", "klaus",
    "yannick", "dieter", "gerhard", "helmut",
}


def lang_tag(lang: str) -> str:
    """BCP-47 tag for a UI language (pl/en/de); unknown -> en-US."""
    return LANG_TAGS.get((lang or "").strip().lower()[:2], "en-US")


def get_profile(profile_id: str) -> Dict[str, Any]:
    """One voice profile; unknown ids fall back to the default."""
    profile = VOICE_PROFILES.get((profile_id or "").strip().lower())
    return dict(profile or VOICE_PROFILES[DEFAULT_PROFILE])


def public_voice_info() -> Dict[str, Any]:
    """Payload for GET /voice: profiles + honest browser-only scope."""
    return {
        "engine": "browser-web-speech-api",
        "server_audio": False,
        "note": (
            "Text-to-speech and speech-to-text run in the browser "
            "(speechSynthesis / SpeechRecognition). No audio reaches "
            "the Aura backend and nothing is recorded server-side. "
            "Recognition availability depends on the browser and may "
            "use the browser vendor's service."
        ),
        "default_profile": DEFAULT_PROFILE,
        "profiles": [dict(p) for p in VOICE_PROFILES.values()],
        "lang_tags": dict(LANG_TAGS),
        "gender_detection": (
            "heuristic by voice name (browsers expose no gender); "
            "the owner can pick a specific installed voice instead"
        ),
    }


def _name_tokens(name: str) -> List[str]:
    return [t for t in re.split(r"[^a-zà-ÿąćęłńóśźż]+", (name or "").lower()) if t]


def voice_gender_hint(name: str) -> Optional[str]:
    """'female' / 'male' / None from a voice name. Heuristic only."""
    tokens = set(_name_tokens(name))
    # Whole-token keywords only: "man" hides inside Samantha/German,
    # and "female" contains "male" — substring matching would flip both.
    if tokens & set(_FEMALE_KEYWORDS):
        return "female"
    if tokens & set(_MALE_KEYWORDS):
        return "male"
    if tokens & _FEMALE_NAMES:
        return "female"
    if tokens & _MALE_NAMES:
        return "male"
    return None


def pick_voice(voices: List[Dict[str, Any]], profile_id: str, lang: str) -> Optional[Dict[str, Any]]:
    """Rank installed browser voices for a profile + language.

    `voices` items: {"name": str, "lang": str, "default": bool?} as
    reported by speechSynthesis.getVoices(). Scoring: exact language
    tag > same language family > gender hint matches profile >
    browser default. Returns the best voice dict (with an added
    "gender_hint") or None when no voices exist. The frontend mirrors
    this logic; this copy is the tested reference.
    """
    if not voices:
        return None
    profile = get_profile(profile_id)["id"]
    tag = lang_tag(lang).lower()
    family = tag.split("-")[0]

    def score(voice: Dict[str, Any]) -> int:
        vlang = str(voice.get("lang") or "").lower().replace("_", "-")
        points = 0
        if vlang == tag:
            points += 70
        elif vlang.split("-")[0] == family:
            points += 45
        hint = voice_gender_hint(str(voice.get("name") or ""))
        if hint == profile:
            points += 25
        elif hint is not None:
            points -= 25
        if voice.get("default"):
            points += 5
        if "natural" in str(voice.get("name") or "").lower():
            points += 3
        return points

    best = max(voices, key=score)
    return {**best, "gender_hint": voice_gender_hint(str(best.get("name") or ""))}


def clamp_voice_settings(pitch: Any, rate: Any) -> Dict[str, float]:
    """Clamp user pitch/rate to Web Speech API-safe ranges."""
    def _clamp(value: Any, default: float, low: float, high: float) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return default
        return max(low, min(high, number))

    return {"pitch": _clamp(pitch, 1.0, 0.5, 2.0), "rate": _clamp(rate, 1.0, 0.5, 2.0)}
