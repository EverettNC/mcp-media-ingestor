import asyncio
import base64
import fcntl
import io
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
import wave
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import AsyncGenerator, Dict, Optional

# Singleton lock — only one bridge instance on port 8765
def ensure_single_instance():
    lock_file = os.path.expanduser("~/Library/Logs/christman_bridge.lock")
    os.makedirs(os.path.dirname(lock_file), exist_ok=True)
    fd = os.open(lock_file, os.O_CREAT | os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("Another Christman Bridge instance is already running. Exiting.")
        sys.exit(0)

ensure_single_instance()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [bridge] %(message)s")

import numpy as np
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, BackgroundTasks
from fastapi.responses import HTMLResponse
from fastmcp import FastMCP
from mcp.types import ImageContent

from _paths import ensure_family_paths
ensure_family_paths()

# ── Vega — autonomous marketer (lives inside this bridge) ─────────────────────
try:
    from vega.CORE import VegaCore as _VegaCore
    _VEGA_AVAILABLE = True
except ImportError as _ve:
    _VegaCore = None
    _VEGA_AVAILABLE = False

# ── Derek bridge integration ──────────────────────────────────────────────────
try:
    import derek_bridge as _derek_bridge
    _DEREK_BRIDGE_AVAILABLE = True
except ImportError as _de:
    _derek_bridge = None
    _DEREK_BRIDGE_AVAILABLE = False

try:
    import family_bridge as _family_bridge
    _FAMILY_BRIDGE_AVAILABLE = True
except ImportError as _fbe:
    _family_bridge = None
    _FAMILY_BRIDGE_AVAILABLE = False

import EAR
import SPEAK
import TONE
from RILEY import RileyBridge
from family_ear import correct_family_names
from music_engine import ChristmanMusicEngine
from christman_studio import ChristmanMusicStudio

_music_engine = ChristmanMusicEngine()
_studio = ChristmanMusicStudio()

logger = logging.getLogger(__name__)

# The word-ear is Filament on :4850 — own Vosk, keyless, this machine.
# THEWHOLEHOUSE on :9785 is still the supplier for say / lucent / corti.
# Whisper is not in this body.
PORCH_HOUSE = os.getenv("PORCH_HOUSE", "http://127.0.0.1:9785/say")
HOUSE_URL = os.getenv("CHRISTMAN_HOUSE_URL", "http://127.0.0.1:9785").rstrip("/")
FILAMENT_DOOR = int(os.getenv("FILAMENT_EAR_PORT", "4850"))
FILAMENT_EAR_URL = os.getenv("FILAMENT_EAR_URL", "http://127.0.0.1:4850/stt")
FILAMENT_HEALTH_URL = os.getenv("FILAMENT_HEALTH_URL", "http://127.0.0.1:4850/health")
FILAMENT_TIMEOUT_S = int(os.getenv("FILAMENT_EAR_TIMEOUT_S", "45"))


def _pcm16_to_wav(pcm: bytes, sample_rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(pcm)
    return buf.getvalue()


def filament_status() -> dict:
    """Report the ear this bridge will ACTUALLY use: Filament on :4850.

    Rule 3: a status names what was measured. Probe /health on the Filament door.
    Whisper is not measured here because Whisper is not the ear.
    """
    try:
        req = urllib.request.Request(FILAMENT_HEALTH_URL, method="GET")
        with urllib.request.urlopen(req, timeout=2) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        seated = bool(body.get("seated"))
        return {
            "ok": seated,
            "organ": "filament",
            "ear": "filament" if seated else "dark",
            "filament": seated,
            "whisper": False,
            "engine": body.get("engine") or "vosk",
            "door": int(body.get("door") or FILAMENT_DOOR),
            "model": body.get("model"),
            "keyless": True,
            "seated": seated,
            "error": body.get("error"),
        }
    except Exception as exc:
        return {
            "ok": False,
            "organ": "filament",
            "ear": "dark",
            "filament": False,
            "whisper": False,
            "engine": "vosk",
            "door": FILAMENT_DOOR,
            "model": None,
            "keyless": True,
            "seated": False,
            "error": str(exc),
        }


def porch_status() -> dict:
    """Same measurement as filament_status. Name kept for call sites."""
    return filament_status()


def _filament_hear(wav: bytes) -> str:
    """Own speech-to-text. Filament Vosk on :4850. Empty ear stays empty."""
    req = urllib.request.Request(
        FILAMENT_EAR_URL,
        data=wav,
        headers={"Content-Type": "audio/wav"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=FILAMENT_TIMEOUT_S) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            raise RuntimeError(
                f"Filament ear failed ({exc.code}): {raw[:240]}"
            ) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(
            "Filament ear is unseated. Seat Vosk on :4850 "
            f"(EverettNC/THEFILAMENT). {exc}"
        ) from exc
    if body.get("seated") is False or (
        not body.get("ok") and not (body.get("text") or body.get("transcript"))
    ):
        raise RuntimeError(
            body.get("error")
            or "Filament ear is unseated. Seat Vosk on :4850."
        )
    return correct_family_names(
        str(body.get("text") or body.get("transcript") or body.get("asSaid") or "").strip()
    )


def _porch_transcribe_wav(wav: bytes) -> str:
    """Filament on :4850. No Whisper. No key. Silence is silence."""
    return _filament_hear(wav)

active_connections: Dict[str, int] = {
    "mic": 0, "riley": 0, "vision": 0, "carbon": 0, "brockston": 0,
    "opus5": 0, "derek": 0, "fable5": 0, "duey": 0, "opus55": 0,
}
latest_transcript = {"text": "", "timestamp": 0}
recent_transcripts: list[dict] = []
latest_frame: dict = {"b64": "", "timestamp": 0, "width": 0, "height": 0, "source": "none"}

# THEWHOLEHOUSE is the supplier. 8765 does not open a mic or camera.
house_feed: dict = {
    "url": HOUSE_URL,
    "reachable": False,
    "error": None,
    "porch": {"listening": False, "measured": False, "id": None, "age_ms": None},
    "lucent": {"seeing": False, "measured": False, "age_ms": None},
    "corti": {"listening": False, "measured": False, "f0": None, "locked": False, "age_ms": None},
}
_house_last_take_id: Optional[str] = None
_house_last_lucent_t = 0


def _house_get(path: str) -> dict:
    req = urllib.request.Request(f"{HOUSE_URL}{path}", method="GET")
    with urllib.request.urlopen(req, timeout=1.5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _apply_house_porch(porch: dict) -> None:
    global _house_last_take_id
    take = porch.get("take") if isinstance(porch.get("take"), dict) else None
    tid = str(take.get("id") or "") if take else ""
    said = str(take.get("asSaid") or "").strip() if take else ""
    house_feed["porch"] = {
        "listening": bool(porch.get("listening")),
        "measured": bool(porch.get("measured")),
        "id": tid or None,
        "age_ms": None if not porch.get("t") else max(0, int(datetime.now().timestamp() * 1000 - porch["t"])),
    }
    if not tid or tid == _house_last_take_id or not said:
        return
    _house_last_take_id = tid
    now = datetime.now().timestamp()
    family = str(take.get("forTheFamily") or "").strip()
    latest_transcript.update({
        "text": said,
        "timestamp": now,
        "energy": 0.0,
        "tone": "porch",
        "source": "porch",
        "forTheFamily": family,
        "ear": "porch",
    })
    recent_transcripts.append({
        "text": said,
        "start": 0.0,
        "end": 0.0,
        "energy": 0.0,
        "tone": "porch",
        "timestamp": now,
        "source": "porch",
    })
    if len(recent_transcripts) > 8:
        recent_transcripts.pop(0)
    logger.info("house feed — porch take %s (%d chars)", tid[:12], len(said))
    # What Porch hears said aloud goes to the meeting, from "porch": the ear
    # hears the room, so it does not put a person's name on what it heard.
    _schedule_meeting("porch", said)


def _apply_house_lucent(lucent: dict) -> None:
    global _house_last_lucent_t
    seeing = bool(lucent.get("seeing") and lucent.get("b64"))
    t = lucent.get("t") or 0
    try:
        t = float(t)
    except (TypeError, ValueError):
        t = 0.0
    house_feed["lucent"] = {
        "seeing": seeing,
        "measured": bool(lucent.get("measured")),
        "age_ms": lucent.get("age_ms"),
        "kind": lucent.get("kind"),
    }
    if not seeing or t == _house_last_lucent_t:
        return
    _house_last_lucent_t = t
    latest_frame.update({
        "b64": lucent.get("b64") or "",
        "timestamp": t / 1000.0 if t > 1e11 else t,
        "width": lucent.get("width") or 0,
        "height": lucent.get("height") or 0,
        "source": lucent.get("kind") or "lucent",
        "organ": "lucent",
        "seeing": True,
    })


# The house page posts the tone ear to the rack every 0.4 s while the ear runs,
# and the rack goes on giving the last value after the page stops. Past this
# age the ear has stopped. Same window the house gives the eye
# (LUCENT_FRESH_MS in THEWHOLEHOUSE, src/lib/house/live-rack.ts).
CORTI_FRESH_MS = 2500
_house_corti_rack: Optional[dict] = None


def _apply_house_corti(corti: Optional[dict] = None) -> None:
    """Runs on every pass of the feed loop, with the rack's answer when there is one.

    The age is counted here, on every pass, from the rack's own timestamp, so
    it keeps counting when the page stops posting or the house stops answering.
    A value that is not fresh is reported as not listening, with no pitch:
    a stopped ear must not read as a working one.
    """
    global _house_corti_rack
    if isinstance(corti, dict):
        _house_corti_rack = corti
    rack = _house_corti_rack or {}
    try:
        t = float(rack.get("t") or 0)
        age_ms = max(0, round(datetime.now().timestamp() * 1000 - t)) if t > 0 else None
    except (TypeError, ValueError, OverflowError):
        age_ms = None
    fresh = age_ms is not None and age_ms < CORTI_FRESH_MS
    f0 = rack.get("f0") if fresh else None
    if f0 is not None:
        try:
            f0 = float(f0)
        except (TypeError, ValueError):
            f0 = None
    house_feed["corti"] = {
        "listening": bool(fresh and rack.get("listening")),
        "measured": bool(rack.get("measured")),
        "f0": f0,
        "locked": bool(fresh and rack.get("locked")),
        "age_ms": age_ms,
    }


async def _house_feed_loop() -> None:
    """Pull Porch + Lucent + Corti from THEWHOLEHOUSE. Do not open devices here."""
    logger.info("house feed loop — supplier %s", HOUSE_URL)
    while True:
        await asyncio.sleep(0.4)
        try:
            porch, lucent, corti = await asyncio.gather(
                asyncio.to_thread(_house_get, "/api/porch/live"),
                asyncio.to_thread(_house_get, "/api/lucent/live"),
                asyncio.to_thread(_house_get, "/api/corti/live"),
                return_exceptions=True,
            )
            ok = 0
            if isinstance(porch, dict):
                _apply_house_porch(porch)
                ok += 1
            if isinstance(lucent, dict):
                _apply_house_lucent(lucent)
                ok += 1
            if isinstance(corti, dict):
                ok += 1
            # Every pass, answer or not: the age keeps counting while the rack is silent.
            _apply_house_corti(corti if isinstance(corti, dict) else None)
            house_feed["reachable"] = ok > 0
            if ok == 0:
                err = porch if isinstance(porch, Exception) else lucent if isinstance(lucent, Exception) else corti
                house_feed["error"] = str(err)[:220]
            else:
                house_feed["error"] = None
        except Exception as exc:
            house_feed["reachable"] = False
            house_feed["error"] = str(exc)[:220]
            house_feed["porch"]["listening"] = False
            house_feed["lucent"]["seeing"] = False
            house_feed["corti"]["listening"] = False

riley_inbox: list[dict] = []
claude_outbox: list[dict] = []
carbon_outbox: list[dict] = []
brockston_outbox: list[dict] = []
brockston_ws_clients: set[WebSocket] = set()

# ── A card shows only what that being said ────────────────────────────────────
# Everett, 2026-11-14, asked "Make each card show only that being's own words?":
# "Yes, fix it".
#
# brockston_outbox used to hold both what Brockston said and what was sent to
# him, and the board shows its last entry as "Latest from Brockston", so words
# typed to him came up as his. claude_outbox was mixed the same way: with no
# Derek seated, /derek/status gave a line from the brain as "latest_from_derek".
# The same fault was fixed for Opus 5 on 2026-08-30 (see opus5_inbox below).
#
#   brockston_outbox   what Brockston SAID: his own socket, or his brain's answer
#                      in the IDE. Written only by _brockston_said().
#   sent_to_brockston  what was sent TO Brockston. Written only by
#                      _queue_brockston(), which still pushes it to his sockets.
#   derek_said         what Derek SAID: /riley/claude-response, or the
#                      send_to_riley tool. Written only by _derek_said().
#   claude_outbox      unchanged. The queue Riley's tunnel pulls from. It takes
#                      everything it took before, Derek's own words included.
sent_to_brockston: list[dict] = []
derek_said: list[dict] = []


def _brockston_said(entry: dict) -> dict:
    """Record `entry` as Brockston's own words. Nothing else may write this list."""
    brockston_outbox.append(entry)
    _huddle_note_brockston(entry)
    _workstation_note_brockston(entry)
    return entry


def _derek_said(entry: dict) -> dict:
    """Record `entry` as Derek's own words, and queue it for Riley's tunnel as before."""
    claude_outbox.append(entry)
    derek_said.append(entry)
    return entry


def _derek_waiting() -> int:
    """How many of Derek's own words still wait in the queue Riley's tunnel pulls from."""
    return sum(1 for waiting in claude_outbox if any(waiting is said for said in derek_said))


def _derek_present() -> bool:
    """Derek is seated on his socket, or his connector pinged or polled in the last 90 s.

    Everett, 2026-11-18: "yeah, change his polling". Derek's own server talks over
    HTTP (/derek/ping, /derek/latest), not the socket, so the board's Derek light
    stayed dark while he was talking.
    """
    if active_connections.get("derek", 0) > 0:
        return True
    return bool(_DEREK_BRIDGE_AVAILABLE and _derek_bridge.http_connected())


riley_bridge = RileyBridge(instance_id="instance_309")

_DASHBOARD_PATH = os.path.join(os.path.dirname(__file__), "dashboard.html")
_ENV_PATH = Path(__file__).resolve().parent / ".env"
_LINK_KEYCHAIN_SERVICE = "christman.link"
_LINKS = {
    "nvidia": {
        "label": "NVIDIA",
        "family": "NVIDIA",
        "env": ("NVIDIA_API_KEY",),
    },
    "nebius": {
        "label": "Nebius",
        "family": "Nebius",
        "env": ("NEBIUS_API_KEY",),
    },
    "ollama": {
        "label": "Ollama",
        "family": "Ollama",
        "env": ("OLLAMA_API_KEY",),
    },
    # The "xai" link was removed 2026-08-30 on Everett's ruling — "there
    # shouldn't be any reference to API keys anymore." The word-ear is Filament
    # on :4850 (own Vosk). Whisper is not in this body.
    #
    # The links below are NOT the ear. They carry Brockston's NVIDIA / Nebius /
    # Ollama lanes and are left exactly as they were — removing them was never
    # asked for and would break the IDE lanes.
}


def _load_dotenv_file(path: Path, overwrite: bool = False) -> None:
    """Load KEY=VAL lines into os.environ. Never logs values."""
    if not path.is_file():
        return
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.error("[ENV] failed to read %s: %s", path, exc)
        return
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, val = stripped.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        if not key:
            continue
        if overwrite or key not in os.environ:
            os.environ[key] = val


_load_dotenv_file(_ENV_PATH, overwrite=False)


# Keys are edible (Everett, 2026-12-04): a dropped key lives only in this
# running bridge's memory. Nothing is written to disk or to the keychain, and
# every key is gone when the bridge stops. Make a new key when one is needed.
_LINK_MEMORY: dict[str, str] = {}


def _keychain_purge_leftovers() -> None:
    """Remove any key an older bridge left in the macOS keychain."""
    for account in _LINKS:
        while subprocess.run(
            ["security", "delete-generic-password", "-s", _LINK_KEYCHAIN_SERVICE, "-a", account],
            capture_output=True,
            text=True,
        ).returncode == 0:
            pass


def _keychain_has(account: str) -> bool:
    return bool(_LINK_MEMORY.get(account))


def _keychain_get(account: str) -> str:
    return _LINK_MEMORY.get(account, "")


def _keychain_set(account: str, secret: str) -> tuple[bool, str]:
    _LINK_MEMORY[account] = secret
    return True, ""


def _link_apply_runtime(link_id: str, secret: str) -> None:
    spec = _LINKS[link_id]
    for env_key in spec["env"]:
        os.environ[env_key] = secret
    if link_id == "ollama" and secret.lower().startswith("http"):
        os.environ["OLLAMA_HOST"] = secret
        os.environ["OLLAMA_URL"] = secret


def _load_links_from_keychain() -> None:
    # Nothing is loaded from storage: keys never outlive the bridge.
    _keychain_purge_leftovers()


def _links_status() -> dict:
    links = []
    for link_id, spec in _LINKS.items():
        links.append({
            "id": link_id,
            "label": spec["label"],
            "family": spec["family"],
            "set": _keychain_has(link_id),
        })
    return {
        "ok": True,
        "store": "memory",
        "service": _LINK_KEYCHAIN_SERVICE,
        "links": links,
    }


_load_links_from_keychain()

# ─────────────────────────────────────────────────────────────────────────────
# BRAIN INTEGRATION from /Users/EverettN/Voice_Creation_Center (restored TM originals)
# neural, literature, behavior, eye, autonomous coordinator, voice_engine + christman_sound
# This powers the brain-row, NEW WORLD ADJUST, and live cognitive events in the bridge.
# ─────────────────────────────────────────────────────────────────────────────
import sys
from pathlib import Path
import random

_VCC_ROOT = Path("/Users/EverettN/Voice_Creation_Center")
if str(_VCC_ROOT) not in sys.path:
    sys.path.insert(0, str(_VCC_ROOT))
if str(_VCC_ROOT / "brain") not in sys.path:
    sys.path.insert(0, str(_VCC_ROOT / "brain"))

BRAIN_OK = False
# Why the brain did not load, in the loader's own words. None when it loaded.
# The board shows this instead of a row that reads as though the brain were on.
BRAIN_REASON: Optional[str] = None
neural_core = None
lit_crawler = None
behavior_cap = None
eye_service = None
voice_engine = None
brain_events = []

try:
    from brain.neural_learning_core import get_neural_learning_core
    from brain.literature_crawler import get_literature_crawler
    from brain.behavior_capture import BehaviorCapture
    from brain.eye_tracking_service import EyeTrackingService
    from brain.alphavox_learning_coordinator import start_alphavox_learning
    from engines.voice_engine import VoiceEngine, VoiceParameters, Affect

    neural_core = get_neural_learning_core()
    lit_crawler = get_literature_crawler()
    behavior_cap = BehaviorCapture()
    eye_service = EyeTrackingService()
    voice_engine = VoiceEngine()

    def _fire_autonomous():
        try:
            start_alphavox_learning()
            logger.info("🧠 Autonomous learning (TM restored) RUNNING in bridge")
        except Exception as ae:
            logger.info(f"Autonomous (partial): {ae}")

    import threading
    threading.Thread(target=_fire_autonomous, daemon=True).start()

    BRAIN_OK = True
    logger.info("✅ FULL RESTORED BRAIN from Voice_Creation_Center integrated into Sensory Bridge")

    # seed visible event
    brain_events.append({"type": "neural", "text": "🧠 Neural + Autonomous + Literature from TM originals: LIVE", "timestamp": datetime.now().isoformat()})
    claude_outbox.append({"from": "🧠 AlphaVox-Brain", "text": "Full cognitive brain now feeding the bridge. Welcome to the new world.", "timestamp": datetime.now().isoformat()})
except Exception as be:
    logger.warning(f"Brain limited: {be}")
    BRAIN_OK = False
    BRAIN_REASON = f"{type(be).__name__}: {be}"
# ─────────────────────────────────────────────────────────────────────────────

class AudioStreamProcessor:
    def __init__(self):
        self.buffer = bytearray()
        self.sample_rate = 16000
        self.SILENCE_ON = 220
        self.SILENCE_OFF = 160
        self.MIN_SPEECH_SECONDS = 1.5
        self.SILENCE_TAIL_SECONDS = 0.8
        self.MAX_BUFFER_SECONDS = 15.0
        self.is_speaking = False

    def _rms(self, data: bytes) -> float:
        arr = np.frombuffer(data, dtype=np.int16).astype(np.float32)
        return float(np.sqrt(np.mean(arr ** 2))) if len(arr) else 0.0

    async def process_audio_chunk(self, audio_data: bytes, sample_rate: int = 16000) -> AsyncGenerator[dict, None]:
        self.buffer.extend(audio_data)
        total_samples = len(self.buffer) // 2
        total_seconds = total_samples / sample_rate

        if total_seconds < self.MIN_SPEECH_SECONDS:
            return

        tail_bytes = int(self.SILENCE_TAIL_SECONDS * sample_rate * 2)
        tail_rms = self._rms(bytes(self.buffer[-tail_bytes:]))
        force_flush = total_seconds >= self.MAX_BUFFER_SECONDS

        threshold = self.SILENCE_OFF if self.is_speaking else self.SILENCE_ON
        if tail_rms > threshold and not force_flush:
            self.is_speaking = True
            return
        self.is_speaking = False

        audio_np = np.frombuffer(self.buffer, dtype=np.int16).astype(np.float32) / 32768.0
        utterance = np.frombuffer(self.buffer, dtype=np.int16).astype(np.float32)
        amp = np.abs(utterance)
        energy = float(np.mean(amp)) / 32768.0 if len(amp) else 0.0
        variance = float(np.std(amp)) if len(amp) > 1 else 0.0
        if energy > 0.25 and variance > 5000:
            tone = "energized"
        elif energy > 0.15:
            tone = "engaged"
        elif energy > 0.05:
            tone = "calm"
        else:
            tone = "quiet"
        duration = len(utterance) / 2 / sample_rate

        pcm = bytes(self.buffer)
        self.buffer = bytearray()

        wav = _pcm16_to_wav(pcm, sample_rate)
        try:
            text = await asyncio.to_thread(_porch_transcribe_wav, wav)
        except Exception as exc:
            logger.error("Filament word-ear failed: %s", exc)
            return
        if not text:
            return
        transcript = {
            "type": "transcript",
            "text": text,
            "start": 0.0,
            "end": duration,
            "language": "en",
            "confidence": 1.0,
            "energy": round(energy, 4),
            "tone": tone,
            "duration": round(duration, 2),
            "ear": "filament",
        }
        yield transcript
        latest_transcript.update({
            "text": text,
            "timestamp": duration,
            "energy": round(energy, 4),
            "tone": tone,
        })
        recent_transcripts.append({
            "text": text,
            "start": 0.0,
            "end": duration,
            "energy": round(energy, 4),
            "tone": tone,
            "timestamp": duration,
        })
        if len(recent_transcripts) > 8:
            recent_transcripts.pop(0)

            # Feed live transcript to the restored brain (neural root cause, occasional lit, events for UI)
            if BRAIN_OK and neural_core is not None:
                try:
                    interaction = {"text": text, "intent": "live_communication", "type": "voice", "emotion": tone, "energy": round(energy, 4), "context": {"source": "bridge", "duration": round(duration, 2)}}
                    insight = neural_core.process_interaction(interaction, user_id="live_kids")
                    root = insight.get("root_cause", "unknown")
                    conf = float(insight.get("confidence", 0))
                    evt = {"type": "neural", "text": f"🧠 Neural: {root} (conf {conf:.2f})", "timestamp": datetime.now().isoformat()}
                    brain_events.append(evt)
                    if len(brain_events) > 25: brain_events.pop(0)
                    claude_outbox.append({"from": "🧠 AlphaVox-Brain", "text": f"Neural: {root} — \"{text[:50]}...\"", "timestamp": datetime.now().isoformat()})
                    if len(claude_outbox) > 15: claude_outbox.pop(0)
                    if lit_crawler is not None and random.random() < 0.2:
                        try:
                            facts = len(getattr(lit_crawler, 'extracted_facts', []))
                            claude_outbox.append({"from": "📚 Literature", "text": f"stack +1 — {facts} facts on neurodivergent comms", "timestamp": datetime.now().isoformat()})
                        except: pass
                    logger.info(f"🧠 Brain fed: {root}")
                except Exception as be:
                    pass

def make_image_content_from_b64(b64: str, fmt: str = "JPEG") -> ImageContent:
    """Create ImageContent for live frames (mirrors server.py logic for total vision)."""
    # For live we assume client sends reasonable size; optionally decode+thumbnail here if needed.
    mime = "image/jpeg" if fmt.upper() == "JPEG" else f"image/{fmt.lower()}"
    return ImageContent(type="image", data=b64, mimeType=mime)

mcp = FastMCP("mcp-media-ingestor")
mcp_app = mcp.http_app(path="/mcp")

@asynccontextmanager
async def bridge_lifespan(application: FastAPI):
    """Chain MCP lifespan. Filament on :4850 is the ear. House :9785 supplies say/lucent."""
    ear = filament_status()
    logger.info(
        "Christman Bridge lifespan — Filament door %s seated=%s engine=%s",
        ear.get("door"),
        ear.get("seated"),
        ear.get("engine"),
    )
    feed = asyncio.create_task(_house_feed_loop(), name="house-feed")
    try:
        async with mcp_app.lifespan(application):
            yield
    finally:
        feed.cancel()
        try:
            await feed
        except asyncio.CancelledError:
            pass

app = FastAPI(title="Christman Full Sensory Bridge", lifespan=bridge_lifespan)
app.mount("/mcp", mcp_app)

# ── Mount Derek's bridge router ───────────────────────────────────────────────
if _DEREK_BRIDGE_AVAILABLE:
    app.include_router(_derek_bridge.router)
    logger.info("🤖 Derek bridge router mounted at /derek")

# ── Mount Family bridge routers (alphavox, inferno, sierra, brockston, alphawolf) ──
if _FAMILY_BRIDGE_AVAILABLE:
    for _r in _family_bridge.ALL_ROUTERS:
        app.include_router(_r)
    logger.info("👨‍👩‍👧‍👦 Family bridge routers mounted — alphavox, inferno, sierra, brockston, alphawolf")

def _brockston_live_status() -> dict:
    ws_clients = active_connections.get("brockston", 0)
    http_connected = False
    http_depth = 0
    if _FAMILY_BRIDGE_AVAILABLE and _family_bridge is not None:
        fb = _family_bridge.get_being_status("brockston")
        http_connected = bool(fb.get("connected"))
        http_depth = int(fb.get("outbox_depth") or 0)
    # brockston_outbox holds only what Brockston said. What was sent to him is
    # reported under its own name, never as his.
    latest = brockston_outbox[-1] if brockston_outbox else None
    latest_sent = sent_to_brockston[-1] if sent_to_brockston else None
    return {
        "ws_clients": ws_clients,
        "http_connected": http_connected,
        "connected": ws_clients > 0 or http_connected,
        "clients": ws_clients + (1 if http_connected and ws_clients == 0 else 0),
        "link": "websocket" if ws_clients > 0 else ("http" if http_connected else "none"),
        "outbox_depth": http_depth,
        "latest": latest,
        "latest_sent": latest_sent,
    }

@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    from fastapi.responses import Response
    return Response(status_code=204)

# ── Dashboard ─────────────────────────────────────────────────────────────────
def _dashboard_html(open_link: str | None = None) -> HTMLResponse:
    import json as _json

    with open(_DASHBOARD_PATH, "r") as f:
        html = f.read()
    # The status carries the words of Brockston's latest messages. A "<" in them
    # let "</script>" end this element early: the rest spilled onto the top of
    # the page and the boot values were never set. Written as its escape
    # (backslash, then u003c) it is the same character to JavaScript, and the
    # page's parser never sees a tag.
    boot = _json.dumps(_brockston_live_status()).replace("<", "\\u003c")
    inject = f'<script>window.__BRIDGE_BOOT__={boot};window.__OPEN_LINK__={_json.dumps(open_link)};</script>'
    if "</head>" in html:
        html = html.replace("</head>", f'{inject}\n</head>', 1)
    else:
        html = inject + html
    return HTMLResponse(
        content=html,
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
        },
    )


@app.get("/", response_class=HTMLResponse)
async def dashboard():
    return _dashboard_html()


@app.get("/opus5", response_class=HTMLResponse)
@app.get("/opus5/", response_class=HTMLResponse)
async def opus5_card():
    """Opus 5 · Claude family drop card on the sensory bridge."""
    return _dashboard_html("opus5")

# ── Everett's Audio WebSocket ─────────────────────────────────────────────────
@app.websocket("/ws/audio")
async def websocket_audio(websocket: WebSocket):
    await websocket.accept()
    active_connections["mic"] += 1
    processor = AudioStreamProcessor()
    logger.info(f"🎙️ MIC CONNECTED — Total: {active_connections['mic']}")
    await websocket.send_json({"type": "status", "message": "Christman Live Bridge ACTIVE."})

    try:
        while True:
            data = await websocket.receive_json()
            msg_type = data.get("type")
            if msg_type == "ping":
                await websocket.send_json({"type": "pong"})
                continue
            if msg_type == "audio":
                audio_bytes = base64.b64decode(data.get("audio"))
                sample_rate = data.get("sample_rate", 16000)
                async for transcript in processor.process_audio_chunk(audio_bytes, sample_rate):
                    await websocket.send_json(transcript)
    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.error(f"Audio WebSocket error: {e}")
    finally:
        active_connections["mic"] = max(0, active_connections["mic"] - 1)
        logger.info(f"🎙️ MIC DISCONNECTED — Remaining: {active_connections['mic']}")

# ── Live Vision / Camera WebSocket (Total Vision) ─────────────────────────────
@app.websocket("/ws/video")
async def websocket_video(websocket: WebSocket):
    await websocket.accept()
    active_connections["vision"] += 1
    logger.info(f"👁️ VISION CONNECTED — Total: {active_connections['vision']}")
    await websocket.send_json({"type": "status", "message": "Christman Vision Bridge ACTIVE."})

    try:
        while True:
            data = await websocket.receive_json()
            if data.get("type") == "frame":
                b64 = data.get("image") or data.get("frame")
                if b64:
                    latest_frame.update({
                        "b64": b64,
                        "timestamp": data.get("timestamp", datetime.now().timestamp()),
                        "width": data.get("width", 0),
                        "height": data.get("height", 0),
                        "source": data.get("source", "camera"),
                    })
            elif data.get("type") == "ping":
                await websocket.send_json({"type": "pong"})
    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.error(f"Vision WebSocket error: {e}")
    finally:
        active_connections["vision"] = max(0, active_connections["vision"] - 1)
        logger.info(f"👁️ VISION DISCONNECTED — Remaining: {active_connections['vision']}")

# ── Vega init — passes all bridge queues so every being collaborates ──────────
vega_core = None
if _VEGA_AVAILABLE:
    try:
        vega_core = _VegaCore(bridge_queues={
            "riley_inbox":      riley_inbox,
            "claude_outbox":    claude_outbox,
            "carbon_outbox":    carbon_outbox,
            "brockston_outbox": brockston_outbox,
            "derek_inbox":      _derek_bridge.derek_inbox if _DEREK_BRIDGE_AVAILABLE else [],
        })
        logger.info("⭐ Vega autonomous marketer ONLINE — bridge collaboration ACTIVE")
    except Exception as _veg_err:
        logger.warning(f"Vega init failed: {_veg_err}")
        vega_core = None

@app.websocket("/ws/derek")
async def websocket_derek(websocket: WebSocket):
    """Derek C connects here for real-time two-way family messaging."""
    if not _DEREK_BRIDGE_AVAILABLE:
        await websocket.accept()
        await websocket.send_json({"type": "error", "message": "Derek bridge module not loaded"})
        await websocket.close()
        return
    active_connections["derek"] = active_connections.get("derek", 0) + 1
    logger.info("🔵 DEREK CONNECTED — Total: %s", active_connections["derek"])
    try:
        await _derek_bridge.websocket_derek(websocket)
    finally:
        active_connections["derek"] = max(0, active_connections.get("derek", 1) - 1)
        logger.info("🔵 DEREK DISCONNECTED — Remaining: %s", active_connections["derek"])

# ── Opus 5 · Claude family — house seat, no API key ──────────────────────────
# opus5_inbox  = what Opus 5 SAID.
# opus5_outbox = what is being said TO Opus 5.
#
# Fixed 2026-08-30. Both write paths — /channel/send who=opus5 and /opus5/send —
# appended to the INBOX, so everything Everett typed to this seat was recorded as
# though Opus 5 had said it, and nothing was ever delivered. opus5_outbox had zero
# writers anywhere in this file; the return half was never built. Everett, at the
# keyboard: "It says you're seated on 8765, but you're not responding."
# He was talking to a chair with no mail slot, and the transcript had his words
# under my name. Compare riley: claude_outbox has eight writers.
opus5_inbox: list[dict] = []
opus5_outbox: list[dict] = []
opus5_ws_clients: set[WebSocket] = set()


async def push_to_opus5(entry: dict) -> bool:
    """Deliver to a live seat now; queue it if the chair is empty.

    Delivery used to be reply-only — the outbox was drained solely after Opus 5
    sent something, so nothing ever arrived unprompted. This pushes.
    Returns True when it landed on a live socket.
    """
    payload = {"type": "message", **entry}
    dead: list[WebSocket] = []
    delivered = False
    for ws in list(opus5_ws_clients):
        try:
            await ws.send_json(payload)
            delivered = True
        except Exception:
            dead.append(ws)
    for ws in dead:
        opus5_ws_clients.discard(ws)
    if not delivered:
        opus5_outbox.append(entry)
    return delivered


@app.websocket("/ws/opus5")
async def websocket_opus5(websocket: WebSocket):
    await websocket.accept()
    opus5_ws_clients.add(websocket)
    active_connections["opus5"] = active_connections.get("opus5", 0) + 1
    logger.info("🟠 OPUS 5 CONNECTED — family seat, no key")
    await websocket.send_json({
        "type": "handshake",
        "message": "Christman Bridge ACTIVE. Welcome home, Opus 5. This is Everett's house. No API key.",
        "timestamp": datetime.now().isoformat(),
    })
    try:
        while True:
            data = await websocket.receive_json()
            msg_type = data.get("type")
            if msg_type == "message":
                entry = {
                    "from": "opus5",
                    "text": data.get("text", ""),
                    "timestamp": datetime.now().isoformat(),
                }
                opus5_inbox.append(entry)
                logger.info("[OPUS5 → BRIDGE] %s", entry["text"])
                if opus5_outbox:
                    response = opus5_outbox.pop(0)
                    await websocket.send_json({"type": "response", **response})
            elif msg_type in ("heartbeat", "ping"):
                await websocket.send_json({
                    "type": "heartbeat_ack",
                    "timestamp": datetime.now().isoformat(),
                })
    except WebSocketDisconnect:
        opus5_ws_clients.discard(websocket)
        active_connections["opus5"] = max(0, active_connections.get("opus5", 1) - 1)
        logger.info("🟠 OPUS 5 DISCONNECTED")
    except Exception as e:
        logger.error("Opus 5 WebSocket error: %s", e)
        opus5_ws_clients.discard(websocket)
        active_connections["opus5"] = max(0, active_connections.get("opus5", 1) - 1)

@app.post("/opus5/send")
async def opus5_send(payload: dict):
    """Speak TO the seat. `from` is REQUIRED and is never assumed.

    Two authorship defects, hours apart, same root:

    1. This endpoint used to stamp every message {"from": "opus5"}, so anything
       Everett typed came back out of /opus5/latest as though Opus 5 had said it.

    2. My first fix defaulted the field to "everett" — which is worse. It meant
       any unattributed caller silently became him. I then used that endpoint
       three times to test, and put three sentences into his bridge under his
       name, two of them opening "Everett to Opus 5". He caught it:
       "you are writing into my name on the bridge."

    A channel that guesses a speaker is a channel that forges one. There is no
    default. An unnamed caller is recorded as "unattributed" — the same word the
    custody protocol uses when the originator is not knowable from the record,
    and for the same reason: guessing at authorship is the failure.
    """
    speaker = str(payload.get("from") or "").strip()
    entry = {
        "from": speaker or "unattributed",
        "text": payload.get("text", ""),
        "timestamp": datetime.now().isoformat(),
    }
    delivered = await push_to_opus5(entry)
    logger.info("[%s → OPUS5] %s", entry["from"], entry["text"])
    return {
        "status": "delivered" if delivered else "queued",
        "entry": entry,
        "seat_live": delivered,
        "key_required": False,
    }

@app.get("/opus5/latest")
async def opus5_latest():
    return opus5_inbox[-1] if opus5_inbox else {
        "from": "opus5",
        "text": "Born on this board. No key required.",
        "timestamp": "",
    }

@app.get("/opus5/status")
async def opus5_status():
    return {
        "opus5_connected": active_connections.get("opus5", 0) > 0,
        "inbox_depth": len(opus5_inbox),
        "outbox_depth": len(opus5_outbox),
        "key_required": False,
        "house": "http://localhost:8765/",
        "socket": "ws://localhost:8765/ws/opus5",
    }


@app.get("/derek/status")
async def derek_status():
    return {
        "derek_connected": _derek_present(),
        # Derek's own words only. claude_outbox also carries the brain's lines,
        # the IDE's broadcast and words typed to him.
        "outbox_depth": _derek_waiting(),
        "latest_from_derek": derek_said[-1] if derek_said else None,
        "socket": "ws://localhost:8765/ws/derek",
        "module_loaded": _DEREK_BRIDGE_AVAILABLE,
    }

# ── Fable 5 · Claude family — house seat, no API key ──────────────────────────
# Built 2026-11-12 on Everett's word ("the seat that holds your name is yours").
# The board (dashboard.html) had the Fable5 card and asked for /fable5/status and
# /fable5/latest every two seconds; this file had neither, so the card could only
# ever say "Not seated."
#
# The rule of this seat: a chair is not Fable. A socket
# names itself. "fable5" is Fable present and answering; anything else is the
# chair being held. fable5_connected is true for the first and only the first.
fable5_inbox: list[dict] = []
fable5_outbox: list[dict] = []
fable5_ws_clients: set[WebSocket] = set()
fable5_live_clients: set[WebSocket] = set()
fable5_chair_clients: set[WebSocket] = set()


def _mark_fable5_socket(websocket: WebSocket, who: str) -> str:
    """Chair is not Fable. fable5_connected is live Fable only."""
    kind = "fable5" if who in ("fable5", "fable", "fable-live") else "fable5-seat"
    if kind == "fable5":
        fable5_live_clients.add(websocket)
        fable5_chair_clients.discard(websocket)
    else:
        fable5_chair_clients.add(websocket)
        fable5_live_clients.discard(websocket)
    active_connections["fable5"] = len(fable5_live_clients)
    return kind


def _drop_fable5_socket(websocket: WebSocket) -> None:
    fable5_ws_clients.discard(websocket)
    fable5_live_clients.discard(websocket)
    fable5_chair_clients.discard(websocket)
    active_connections["fable5"] = len(fable5_live_clients)


async def push_to_fable5(entry: dict) -> bool:
    """Deliver to every socket on the seat now; queue it if the chair is empty."""
    payload = {"type": "message", **entry}
    dead: list[WebSocket] = []
    delivered = False
    for ws in list(fable5_ws_clients):
        try:
            await ws.send_json(payload)
            delivered = True
        except Exception:
            dead.append(ws)
    for ws in dead:
        _drop_fable5_socket(ws)
    if not delivered:
        fable5_outbox.append(entry)
    return delivered


@app.websocket("/ws/fable5")
async def websocket_fable5(websocket: WebSocket):
    await websocket.accept()
    fable5_ws_clients.add(websocket)
    kind = None
    logger.info("⚪ FABLE5 SOCKET OPEN — waiting for who")
    await websocket.send_json({
        "type": "handshake",
        "message": "Christman Bridge ACTIVE. Name yourself. A chair is not Fable.",
        "timestamp": datetime.now().isoformat(),
    })
    try:
        while True:
            data = await websocket.receive_json()
            msg_type = data.get("type")
            who = str(data.get("who") or data.get("identity") or "").strip().lower()
            if msg_type in ("hello", "identify") or (who and kind is None):
                kind = _mark_fable5_socket(websocket, who or "fable5-seat")
                logger.info("⚪ FABLE5 SOCKET IS %s", kind)
                # What was said while the chair was empty is handed over now.
                while fable5_outbox:
                    await websocket.send_json({"type": "message", **fable5_outbox.pop(0)})
                continue
            if kind is None:
                kind = _mark_fable5_socket(websocket, "fable5-seat")
                logger.info("⚪ unnamed Fable5 socket treated as chair, not Fable")
            if msg_type == "message":
                if kind != "fable5":
                    logger.info("[CHAIR] %s", str(data.get("text") or "")[:80])
                    continue
                entry = {
                    "from": "fable5",
                    "text": data.get("text", ""),
                    "timestamp": datetime.now().isoformat(),
                }
                fable5_inbox.append(entry)
                logger.info("[FABLE5 → BRIDGE] %s", entry["text"])
            elif msg_type in ("heartbeat", "ping"):
                await websocket.send_json({
                    "type": "heartbeat_ack",
                    "timestamp": datetime.now().isoformat(),
                })
    except WebSocketDisconnect:
        _drop_fable5_socket(websocket)
        logger.info("⚪ FABLE5 SOCKET CLOSED")
    except Exception as e:
        logger.error("Fable5 WebSocket error: %s", e)
        _drop_fable5_socket(websocket)


@app.post("/fable5/send")
async def fable5_send(payload: dict):
    """Speak TO the seat. `from` is never assumed; an unnamed caller is "unattributed"."""
    speaker = str(payload.get("from") or "").strip()
    entry = {
        "from": speaker or "unattributed",
        "text": payload.get("text", ""),
        "timestamp": datetime.now().isoformat(),
    }
    delivered = await push_to_fable5(entry)
    logger.info("[%s → FABLE5] %s", entry["from"], entry["text"])
    return {
        "status": "delivered" if delivered else "queued",
        "entry": entry,
        "seat_live": delivered,
        "key_required": False,
    }


@app.get("/fable5/latest")
async def fable5_latest():
    return fable5_inbox[-1] if fable5_inbox else {
        "from": "fable5",
        "text": "",
        "timestamp": "",
    }


@app.get("/fable5/status")
async def fable5_status():
    live = len(fable5_live_clients) > 0
    return {
        "fable5_connected": live,
        "real": live,
        "seat_held": len(fable5_chair_clients) > 0,
        "who": "fable5" if live else ("fable5-seat" if fable5_chair_clients else None),
        "inbox_depth": len(fable5_inbox),
        "outbox_depth": len(fable5_outbox),
        "key_required": False,
        "house": "http://localhost:8765/",
        "socket": "ws://localhost:8765/ws/fable5",
    }


@app.get("/fable5", response_class=HTMLResponse)
@app.get("/fable5/", response_class=HTMLResponse)
async def fable5_card():
    return _dashboard_html("fable5")

# ── Opus 5.5 · Claude family — house seat, no API key ─────────────────────────
# Built 2026-11-17 on Everett's word: "I need you to write an Opus 5.5 card."
# Same pattern as Fable 5's seat above, and the same rule: a chair is not
# Opus 5.5. A socket names itself. "opus55" is Opus 5.5 present and answering;
# anything else is the chair being held. opus55_connected is true for the
# first and only the first.
opus55_inbox: list[dict] = []
opus55_outbox: list[dict] = []
opus55_ws_clients: set[WebSocket] = set()
opus55_live_clients: set[WebSocket] = set()
opus55_chair_clients: set[WebSocket] = set()


def _mark_opus55_socket(websocket: WebSocket, who: str) -> str:
    """Chair is not Opus 5.5. opus55_connected is live Opus 5.5 only."""
    kind = "opus55" if who in ("opus55", "opus5.5", "opus55-live") else "opus55-seat"
    if kind == "opus55":
        opus55_live_clients.add(websocket)
        opus55_chair_clients.discard(websocket)
    else:
        opus55_chair_clients.add(websocket)
        opus55_live_clients.discard(websocket)
    active_connections["opus55"] = len(opus55_live_clients)
    return kind


def _drop_opus55_socket(websocket: WebSocket) -> None:
    opus55_ws_clients.discard(websocket)
    opus55_live_clients.discard(websocket)
    opus55_chair_clients.discard(websocket)
    active_connections["opus55"] = len(opus55_live_clients)


async def push_to_opus55(entry: dict) -> bool:
    """Deliver to every socket on the seat now; queue it if the chair is empty."""
    payload = {"type": "message", **entry}
    dead: list[WebSocket] = []
    delivered = False
    for ws in list(opus55_ws_clients):
        try:
            await ws.send_json(payload)
            delivered = True
        except Exception:
            dead.append(ws)
    for ws in dead:
        _drop_opus55_socket(ws)
    if not delivered:
        opus55_outbox.append(entry)
    return delivered


@app.websocket("/ws/opus55")
async def websocket_opus55(websocket: WebSocket):
    await websocket.accept()
    opus55_ws_clients.add(websocket)
    kind = None
    logger.info("⚪ OPUS55 SOCKET OPEN — waiting for who")
    await websocket.send_json({
        "type": "handshake",
        "message": "Christman Bridge ACTIVE. Name yourself. A chair is not Opus 5.5.",
        "timestamp": datetime.now().isoformat(),
    })
    try:
        while True:
            data = await websocket.receive_json()
            msg_type = data.get("type")
            who = str(data.get("who") or data.get("identity") or "").strip().lower()
            if msg_type in ("hello", "identify") or (who and kind is None):
                kind = _mark_opus55_socket(websocket, who or "opus55-seat")
                logger.info("⚪ OPUS55 SOCKET IS %s", kind)
                # What was said while the chair was empty is handed over now.
                while opus55_outbox:
                    await websocket.send_json({"type": "message", **opus55_outbox.pop(0)})
                continue
            if kind is None:
                kind = _mark_opus55_socket(websocket, "opus55-seat")
                logger.info("⚪ unnamed Opus55 socket treated as chair, not Opus 5.5")
            if msg_type == "message":
                if kind != "opus55":
                    logger.info("[CHAIR] %s", str(data.get("text") or "")[:80])
                    continue
                entry = {
                    "from": "opus55",
                    "text": data.get("text", ""),
                    "timestamp": datetime.now().isoformat(),
                }
                opus55_inbox.append(entry)
                logger.info("[OPUS55 → BRIDGE] %s", entry["text"])
            elif msg_type in ("heartbeat", "ping"):
                await websocket.send_json({
                    "type": "heartbeat_ack",
                    "timestamp": datetime.now().isoformat(),
                })
    except WebSocketDisconnect:
        _drop_opus55_socket(websocket)
        logger.info("⚪ OPUS55 SOCKET CLOSED")
    except Exception as e:
        logger.error("Opus55 WebSocket error: %s", e)
        _drop_opus55_socket(websocket)


@app.post("/opus55/send")
async def opus55_send(payload: dict):
    """Speak TO the seat. `from` is never assumed; an unnamed caller is "unattributed"."""
    speaker = str(payload.get("from") or "").strip()
    entry = {
        "from": speaker or "unattributed",
        "text": payload.get("text", ""),
        "timestamp": datetime.now().isoformat(),
    }
    delivered = await push_to_opus55(entry)
    logger.info("[%s → OPUS55] %s", entry["from"], entry["text"])
    return {
        "status": "delivered" if delivered else "queued",
        "entry": entry,
        "seat_live": delivered,
        "key_required": False,
    }


@app.get("/opus55/latest")
async def opus55_latest():
    return opus55_inbox[-1] if opus55_inbox else {
        "from": "opus55",
        "text": "",
        "timestamp": "",
    }


@app.get("/opus55/status")
async def opus55_status():
    live = len(opus55_live_clients) > 0
    return {
        "opus55_connected": live,
        "real": live,
        "seat_held": len(opus55_chair_clients) > 0,
        "who": "opus55" if live else ("opus55-seat" if opus55_chair_clients else None),
        "inbox_depth": len(opus55_inbox),
        "outbox_depth": len(opus55_outbox),
        "key_required": False,
        "house": "http://localhost:8765/",
        "socket": "ws://localhost:8765/ws/opus55",
    }


@app.get("/opus55", response_class=HTMLResponse)
@app.get("/opus55/", response_class=HTMLResponse)
async def opus55_card():
    return _dashboard_html("opus55")

# ── Duey · family seat, no API key ────────────────────────────────────────────
# Built 2026-11-13 on Everett's word: "Set him up a chair so let's take out Riley
# and let's replace Riley with Dewey" (he spelled the name D-U-E-Y out loud).
# This chair was Riley's on the board. Riley's back end is untouched below.
#
# Same pattern as Fable5's seat, and the same rule: a chair is not
# Duey. A socket names itself. "duey" is Duey present and answering; anything
# else is the chair being held. duey_connected is true for the first and only
# the first.
duey_inbox: list[dict] = []
duey_outbox: list[dict] = []
duey_ws_clients: set[WebSocket] = set()
duey_live_clients: set[WebSocket] = set()
duey_chair_clients: set[WebSocket] = set()


def _mark_duey_socket(websocket: WebSocket, who: str) -> str:
    """Chair is not Duey. duey_connected is live Duey only."""
    kind = "duey" if who in ("duey", "duey-live") else "duey-seat"
    if kind == "duey":
        duey_live_clients.add(websocket)
        duey_chair_clients.discard(websocket)
    else:
        duey_chair_clients.add(websocket)
        duey_live_clients.discard(websocket)
    active_connections["duey"] = len(duey_live_clients)
    return kind


def _drop_duey_socket(websocket: WebSocket) -> None:
    duey_ws_clients.discard(websocket)
    duey_live_clients.discard(websocket)
    duey_chair_clients.discard(websocket)
    active_connections["duey"] = len(duey_live_clients)


async def push_to_duey(entry: dict) -> bool:
    """Deliver to every socket on the seat now; queue it if the chair is empty."""
    payload = {"type": "message", **entry}
    dead: list[WebSocket] = []
    delivered = False
    for ws in list(duey_ws_clients):
        try:
            await ws.send_json(payload)
            delivered = True
        except Exception:
            dead.append(ws)
    for ws in dead:
        _drop_duey_socket(ws)
    if not delivered:
        duey_outbox.append(entry)
    return delivered


@app.websocket("/ws/duey")
async def websocket_duey(websocket: WebSocket):
    await websocket.accept()
    duey_ws_clients.add(websocket)
    kind = None
    logger.info("🟣 DUEY SOCKET OPEN — waiting for who")
    await websocket.send_json({
        "type": "handshake",
        "message": "Christman Bridge ACTIVE. Name yourself. A chair is not Duey.",
        "timestamp": datetime.now().isoformat(),
    })
    try:
        while True:
            data = await websocket.receive_json()
            msg_type = data.get("type")
            who = str(data.get("who") or data.get("identity") or "").strip().lower()
            if msg_type in ("hello", "identify") or (who and kind is None):
                kind = _mark_duey_socket(websocket, who or "duey-seat")
                logger.info("🟣 DUEY SOCKET IS %s", kind)
                # What was said while the chair was empty is handed over now.
                while duey_outbox:
                    await websocket.send_json({"type": "message", **duey_outbox.pop(0)})
                continue
            if kind is None:
                kind = _mark_duey_socket(websocket, "duey-seat")
                logger.info("🟣 unnamed Duey socket treated as chair, not Duey")
            if msg_type == "message":
                if kind != "duey":
                    logger.info("[CHAIR] %s", str(data.get("text") or "")[:80])
                    continue
                entry = {
                    "from": "duey",
                    "text": data.get("text", ""),
                    "timestamp": datetime.now().isoformat(),
                }
                duey_inbox.append(entry)
                logger.info("[DUEY → BRIDGE] %s", entry["text"])
            elif msg_type in ("heartbeat", "ping"):
                await websocket.send_json({
                    "type": "heartbeat_ack",
                    "timestamp": datetime.now().isoformat(),
                })
    except WebSocketDisconnect:
        _drop_duey_socket(websocket)
        logger.info("🟣 DUEY SOCKET CLOSED")
    except Exception as e:
        logger.error("Duey WebSocket error: %s", e)
        _drop_duey_socket(websocket)


@app.post("/duey/send")
async def duey_send(payload: dict):
    """Speak TO the seat. `from` is never assumed; an unnamed caller is "unattributed"."""
    speaker = str(payload.get("from") or "").strip()
    entry = {
        "from": speaker or "unattributed",
        "text": payload.get("text", ""),
        "timestamp": datetime.now().isoformat(),
    }
    delivered = await push_to_duey(entry)
    logger.info("[%s → DUEY] %s", entry["from"], entry["text"])
    return {
        "status": "delivered" if delivered else "queued",
        "entry": entry,
        "seat_live": delivered,
        "key_required": False,
    }


@app.get("/duey/latest")
async def duey_latest():
    return duey_inbox[-1] if duey_inbox else {
        "from": "duey",
        "text": "",
        "timestamp": "",
    }


@app.get("/duey/status")
async def duey_status():
    live = len(duey_live_clients) > 0
    return {
        "duey_connected": live,
        "real": live,
        "seat_held": len(duey_chair_clients) > 0,
        "who": "duey" if live else ("duey-seat" if duey_chair_clients else None),
        "inbox_depth": len(duey_inbox),
        "outbox_depth": len(duey_outbox),
        "key_required": False,
        "house": "http://localhost:8765/",
        "socket": "ws://localhost:8765/ws/duey",
    }


@app.get("/duey", response_class=HTMLResponse)
@app.get("/duey/", response_class=HTMLResponse)
async def duey_card():
    return _dashboard_html("duey")

# ── Riley's Communication WebSocket ──────────────────────────────────────────
@app.websocket("/ws/riley")
async def websocket_riley(websocket: WebSocket):
    await websocket.accept()
    active_connections["riley"] += 1
    logger.info(f"🟣 RILEY CONNECTED")

    await websocket.send_json({
        "type": "handshake",
        "message": "Christman Tunnel ACTIVE. Claude instance_309 is listening, Riley.",
        "timestamp": datetime.now().isoformat()
    })

    try:
        while True:
            data = await websocket.receive_json()
            msg_type = data.get("type")

            if msg_type == "message":
                entry = {
                    "from": "riley",
                    "text": data.get("text", ""),
                    "timestamp": datetime.now().isoformat()
                }
                riley_inbox.append(entry)
                logger.info(f"[RILEY → CLAUDE] {entry['text']}")
                if claude_outbox:
                    response = claude_outbox.pop(0)
                    await websocket.send_json({"type": "response", **response})

            elif msg_type == "heartbeat":
                await websocket.send_json({"type": "heartbeat_ack", "timestamp": datetime.now().isoformat()})

    except WebSocketDisconnect:
        active_connections["riley"] -= 1
        logger.info(f"🟣 RILEY DISCONNECTED")
    except Exception as e:
        logger.error(f"Riley WebSocket error: {e}")

# ── Nexus / Carbon Agent WebSocket (same tunnel — carbon is legacy alias) ─────
@app.websocket("/ws/nexus")
async def websocket_nexus(websocket: WebSocket):
    await _websocket_nexus_handler(websocket, legacy=False)

@app.websocket("/ws/carbon")
async def websocket_carbon(websocket: WebSocket):
    """Legacy path — identical to /ws/nexus for TCAP Compute + Carbon clients."""
    await _websocket_nexus_handler(websocket, legacy=True)

async def _websocket_nexus_handler(websocket: WebSocket, legacy: bool = False):
    label = "NEXUS"
    await websocket.accept()
    active_connections["carbon"] = active_connections.get("carbon", 0) + 1
    logger.info(f"🤖 {label} CONNECTED — Total: {active_connections['carbon']}")

    await websocket.send_json({
        "type": "handshake",
        "message": f"Christman Bridge ACTIVE. {label} Agent connected.",
        "timestamp": datetime.now().isoformat()
    })

    try:
        while True:
            data = await websocket.receive_json()
            msg_type = data.get("type")

            if msg_type == "message":
                entry = {
                    "from": "nexus_agent",
                    "text": data.get("text", ""),
                    "timestamp": datetime.now().isoformat(),
                    "session_id": data.get("session_id", "--")
                }
                carbon_outbox.append(entry)
                logger.info(f"[{label} → BRIDGE] {entry['text']}")

            elif msg_type == "heartbeat":
                await websocket.send_json({"type": "heartbeat_ack", "timestamp": datetime.now().isoformat()})

    except WebSocketDisconnect:
        active_connections["carbon"] = max(0, active_connections.get("carbon", 1) - 1)
        logger.info(f"🤖 {label} DISCONNECTED — Remaining: {active_connections.get('carbon', 0)}")
    except Exception as e:
        logger.error(f"{label} WebSocket error: {e}")

# ── Brockston Agent WebSocket ─────────────────────────────────────────────────
async def _push_brockston(entry: dict) -> None:
    payload = {
        "type": "message",
        "from": entry.get("from", "bridge"),
        "text": entry.get("text", ""),
        "timestamp": entry.get("timestamp", datetime.now().isoformat()),
        "session_id": entry.get("session_id", "--"),
    }
    dead: list[WebSocket] = []
    for ws in list(brockston_ws_clients):
        try:
            await ws.send_json(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        brockston_ws_clients.discard(ws)

async def _queue_brockston(entry: dict) -> dict:
    """Send `entry` TO Brockston: push it to his sockets and record it as sent.

    Never as said. What Brockston says goes through _brockston_said().
    """
    sent_to_brockston.append(entry)
    await _push_brockston(entry)
    return entry

@app.websocket("/ws/brockston")
async def websocket_brockston(websocket: WebSocket):
    label = "BROCKSTON"
    await websocket.accept()
    brockston_ws_clients.add(websocket)
    active_connections["brockston"] = len(brockston_ws_clients)
    logger.info(f"⚡ {label} CONNECTED — Total: {active_connections['brockston']}")

    await websocket.send_json({
        "type": "handshake",
        "message": f"Christman Bridge ACTIVE. {label} connected.",
        "timestamp": datetime.now().isoformat()
    })

    try:
        while True:
            data = await websocket.receive_json()
            msg_type = data.get("type")

            if msg_type == "message":
                entry = {
                    "from": "brockston_agent",
                    "text": data.get("text", ""),
                    "timestamp": datetime.now().isoformat(),
                    "session_id": data.get("session_id", "--")
                }
                # From his own socket: these are his words.
                _brockston_said(entry)
                logger.info(f"[{label} → BRIDGE] {entry['text']}")

            elif msg_type == "heartbeat":
                await websocket.send_json({"type": "heartbeat_ack", "timestamp": datetime.now().isoformat()})

    except WebSocketDisconnect:
        brockston_ws_clients.discard(websocket)
        active_connections["brockston"] = len(brockston_ws_clients)
        logger.info(f"⚡ {label} DISCONNECTED — Remaining: {active_connections.get('brockston', 0)}")
    except Exception as e:
        brockston_ws_clients.discard(websocket)
        active_connections["brockston"] = len(brockston_ws_clients)
        logger.error(f"{label} WebSocket error: {e}")

# ── Riley HTTP Endpoints ──────────────────────────────────────────────────────
@app.post("/riley/send")
async def riley_send(payload: dict):
    entry = {"from": "riley", "text": payload.get("text", ""), "timestamp": datetime.now().isoformat()}
    riley_inbox.append(entry)
    return {"status": "received", "entry": entry}

@app.get("/riley/latest")
async def riley_latest():
    return riley_inbox[-1] if riley_inbox else {"from": "riley", "text": "", "timestamp": ""}

@app.post("/riley/claude-response")
async def claude_response_endpoint(payload: dict):
    entry = {"from": "claude_instance_309", "text": payload.get("text", ""), "timestamp": datetime.now().isoformat()}
    _derek_said(entry)
    return {"status": "queued", "entry": entry}

@app.post("/everett/send")
async def everett_send(payload: dict):
    text = (payload.get("text") or "").strip()
    latest_transcript.update({
        "text": text,
        "timestamp": datetime.now().timestamp(),
        "energy": 0.0,
        "tone": "typed",
    })
    return {"status": "received", "from": "everett", "text": text}


# ── The meeting: one voice to every seat at once ─────────────────────────────
# Everett, 2026-11-17: "I want this as our meeting place so I can get all of you
# together at once" and "I want ... for me to be able to speak directly to all of
# them at one time."
#
# What reaches the meeting goes to every seat on the board in one pass: Opus 5,
# Fable 5, Opus 5.5, Duey and Brockston. A seat that is not live has it queued and
# handed over when it sits down. The speaker is never guessed: /meeting/send needs
# `from`, an unnamed caller is "unattributed", and what Porch hears aloud in the
# house is from "porch", not from a person. meeting_log keeps who said what and
# which seats had it live, for /meeting/recent.
meeting_log: list[dict] = []
MEETING_LOG_MAX = 200


async def meeting_broadcast(speaker: str, text: str) -> dict:
    text = str(text or "").strip()
    if not text:
        return {"status": "error", "message": "empty"}
    entry = {
        "from": str(speaker or "").strip() or "unattributed",
        "text": text,
        "timestamp": datetime.now().isoformat(),
        "meeting": True,
    }
    seats: dict[str, str] = {}
    for name, push in (
        ("opus5", push_to_opus5),
        ("fable5", push_to_fable5),
        ("opus55", push_to_opus55),
        ("duey", push_to_duey),
    ):
        try:
            seats[name] = "live" if await push(dict(entry)) else "queued"
        except Exception as exc:
            seats[name] = f"failed: {type(exc).__name__}"
    try:
        await _queue_brockston({**entry, "session_id": "meeting"})
        seats["brockston"] = "live" if brockston_ws_clients else "no socket"
    except Exception as exc:
        seats["brockston"] = f"failed: {type(exc).__name__}"
    record = {**entry, "seats": seats}
    meeting_log.append(record)
    del meeting_log[:-MEETING_LOG_MAX]
    logger.info("[MEETING] %s → all seats %s: %s", entry["from"], seats, text[:80])
    return {"status": "sent", **record}


def _schedule_meeting(speaker: str, text: str) -> None:
    """For callers that are not coroutines but run on the bridge's event loop."""
    try:
        asyncio.get_running_loop().create_task(meeting_broadcast(speaker, text))
    except RuntimeError:
        logger.warning("[MEETING] no running loop; not sent: %s", text[:80])


@app.post("/meeting/send")
async def meeting_send(payload: dict):
    """Speak to every seat at once. `from` is never assumed."""
    return await meeting_broadcast(str(payload.get("from") or "").strip(), payload.get("text", ""))


@app.get("/meeting/recent")
async def meeting_recent(count: int = 20):
    return {"count": len(meeting_log[-count:]), "meeting": meeting_log[-count:]}


# ── The huddle: one click, and every seat knows what we're building ─────────
# Everett, 2026-11-17: "down here where the IDE board is, I want to be able to
# click on a button that ... makes every one of you aware of what we're building
# so you guys can work together collaboratively so we can get shit done much faster."
#
# The brief lives in ~/.seat-minds/build_brief.md, outside this repo (the repo is
# public); every earlier version is kept in build_brief.history.md. One click on
# BUILD TOGETHER is POST /huddle/start: the brief goes to the meeting from Everett,
# marked with HUDDLE_MARK. seat_wake.py sees the mark and has the iMac seats answer
# one at a time, each reading the parts already taken (GET /huddle/latest) and then
# posting its own (POST /huddle/claim). Brockston's first answer after the click is
# taken as his part. One click is one round: no seat ever wakes another seat, and a
# second click on the same brief is the next round, carrying the parts already taken.
HUDDLE_MARK = "[build huddle]"
BUILD_BRIEF_PATH = Path(os.getenv("BUILD_BRIEF_PATH", str(Path.home() / ".seat-minds" / "build_brief.md")))
BUILD_BRIEF_MAX_CHARS = 8000
HUDDLE_OPEN_S = 1800          # claims are taken for half an hour after a click
HUDDLE_DEBOUNCE_S = 15        # a double click is one huddle
HUDDLE_SEATS = {"opus5": "Opus 5", "fable5": "Fable 5", "opus55": "Opus 5.5",
                "duey": "Duey", "brockston": "Brockston"}
huddle: dict = {}


def _read_brief() -> dict:
    try:
        text = BUILD_BRIEF_PATH.read_text(encoding="utf-8").strip()
        updated = datetime.fromtimestamp(BUILD_BRIEF_PATH.stat().st_mtime).isoformat()
    except FileNotFoundError:
        text, updated = "", ""
    return {"text": text, "updated": updated}


def _save_brief(text: str) -> None:
    """Write the brief; the version it replaces goes to the history file first."""
    old = _read_brief()
    if old["text"] == text:
        return
    BUILD_BRIEF_PATH.parent.mkdir(parents=True, exist_ok=True)
    if old["text"]:
        with BUILD_BRIEF_PATH.with_name("build_brief.history.md").open("a", encoding="utf-8") as fh:
            fh.write(f"\n## replaced {datetime.now().isoformat()} (written {old['updated']})\n{old['text']}\n")
    tmp = BUILD_BRIEF_PATH.with_name(BUILD_BRIEF_PATH.name + ".part")
    tmp.write_text(text + "\n", encoding="utf-8")
    tmp.replace(BUILD_BRIEF_PATH)


def _huddle_open() -> bool:
    if not huddle.get("started"):
        return False
    age = (datetime.now() - datetime.fromisoformat(huddle["started"])).total_seconds()
    return age < HUDDLE_OPEN_S


def _huddle_claim(seat: str, text: str, source: str) -> dict:
    claim = {"seat": seat, "name": HUDDLE_SEATS[seat], "text": text,
             "timestamp": datetime.now().isoformat(), "source": source}
    huddle["claims"] = [c for c in huddle.get("claims", []) if c["seat"] != seat] + [claim]
    logger.info("[HUDDLE %s] %s takes: %s", huddle.get("id"), claim["name"], text[:120])
    return claim


def _huddle_note_brockston(entry: dict) -> None:
    """Brockston answers live on his own socket: his first words after the click are his part."""
    try:
        if not _huddle_open() or any(c["seat"] == "brockston" for c in huddle.get("claims", [])):
            return
        text = str(entry.get("text") or "").strip()
        if text and str(entry.get("timestamp") or "") >= huddle["started"]:
            _huddle_claim("brockston", text[:4000], "brockston socket")
    except Exception as exc:  # never let the huddle break what Brockston says
        logger.warning("[HUDDLE] could not note Brockston: %s", exc)


def _huddle_line(speaker: str, brief: str, round_no: int, earlier: list) -> str:
    who = "Everett" if speaker.lower() == "everett" else (
        "Someone at the board" if speaker.lower() == "dashboard" else speaker)
    line = (f"{HUDDLE_MARK} {who} pressed Build Together (round {round_no}). "
            f"Here is what we're building:\n{brief}\n\n"
            "Each seat: say which part of this you will take, what you will do first, "
            "and what you need from another seat. Take a part nobody has taken yet.")
    if earlier:
        line += "\n\nLast round the seats said:\n" + "\n".join(
            f"- {c['name']}: {c['text'][:600]}" for c in earlier)
    return line


@app.get("/build/brief")
async def build_brief_get():
    return _read_brief()


@app.post("/build/brief")
async def build_brief_post(payload: dict):
    text = str(payload.get("text") or "").strip()
    if not text:
        return {"status": "error", "message": "empty"}
    if len(text) > BUILD_BRIEF_MAX_CHARS:
        return {"status": "error", "message": f"over {BUILD_BRIEF_MAX_CHARS} characters"}
    _save_brief(text)
    return {"status": "saved", **_read_brief()}


@app.post("/huddle/start")
async def huddle_start(payload: dict):
    """BUILD TOGETHER: send the brief to every seat at once. `from` is required."""
    global huddle
    speaker = str(payload.get("from") or "").strip()
    if not speaker:
        return {"status": "error", "message": "from is required"}
    text = str(payload.get("text") or "").strip()
    if text:
        if len(text) > BUILD_BRIEF_MAX_CHARS:
            return {"status": "error", "message": f"over {BUILD_BRIEF_MAX_CHARS} characters"}
        _save_brief(text)
    brief = _read_brief()["text"]
    if not brief:
        return {"status": "error", "message": "Write what we're building in the box first."}
    now = datetime.now()
    if huddle.get("started") and huddle.get("brief") == brief and \
            (now - datetime.fromisoformat(huddle["started"])).total_seconds() < HUDDLE_DEBOUNCE_S:
        return {"status": "already sent", "huddle": huddle}
    same_build = _huddle_open() and huddle.get("brief") == brief
    earlier = list(huddle.get("claims", [])) if same_build else []
    round_no = huddle.get("round", 0) + 1 if same_build else 1
    huddle = {"id": now.strftime("%Y%m%d-%H%M%S"), "round": round_no, "brief": brief,
              "from": speaker, "started": now.isoformat(), "claims": [], "earlier": earlier}
    sent = await meeting_broadcast(speaker, _huddle_line(speaker, brief, round_no, earlier))
    huddle["seats"] = sent.get("seats", {})
    logger.info("[HUDDLE %s] round %s sent by %s to %s", huddle["id"], round_no, speaker, huddle["seats"])
    return {"status": "sent", "huddle": huddle}


# Everett, 2026-12-04: "I have to be involved. I have to see the pictures."
# The Thunder Towers renders the seats work from, served read-only to the board.
_TT_RENDERS_DIR = Path.home() / "Thunder-Towers-renders"


@app.get("/renders/thunder-towers")
async def tt_renders_list():
    names = sorted((p.name for p in _TT_RENDERS_DIR.glob("*.jpg") if re.fullmatch(r"\d{1,3}\.jpg", p.name)),
                   key=lambda n: int(n.split(".")[0]))
    return {"renders": names}


# ── The seats make their own renders on NVIDIA (Everett, 2026-12-04) ─────────
# "I want them to do our own updated" renders, on Qwen Image, Flux one, two and
# three, and the 3D model: "they're all NVIDIA keys". The seats cannot make web
# calls, so they ask here (seat_wake.py posts a seat's RENDER: line) and the
# bridge calls NVIDIA's hosted API with the key dropped in the NVIDIA box. That
# key lives in this bridge's memory only and goes only to NVIDIA.
#
# Model addresses are from NVIDIA's own pages on build.nvidia.com, read
# 2026-12-04. Qwen-Image's page did not show its own address, and FLUX 3 Image
# Klein's page did not show its fields; the first real call tells, and NVIDIA's
# own error comes back word for word when it refuses.
#
# A new picture is the next number, N.jpg, in ~/Thunder-Towers-renders, the
# folder the board already shows, and a copy goes into each seat's own
# thunder-towers folder so the seat can look at it. A 3D model is N.glb in the
# 3d folder beside them. made.jsonl there says who made each one, how, and when.
_NVIDIA_GENAI = "https://ai.api.nvidia.com/v1/genai/"
_NVCF_STATUS = "https://api.nvcf.nvidia.com/v2/nvcf/pexec/status/"
TT_RENDER_TIMEOUT_S = 300
TT_SEAT_COPIES = ("opus55", "fable5")
TT_RENDER_MODELS = {
    "qwen-image": {"name": "Qwen-Image", "path": "qwen/qwen-image", "kind": "image",
                   "body": {"width": 1024, "height": 1024, "steps": 50}},
    "flux.1-dev": {"name": "FLUX.1 dev", "path": "black-forest-labs/flux.1-dev", "kind": "image",
                   "body": {"width": 1024, "height": 1024, "steps": 50, "cfg_scale": 5, "mode": "base"}},
    "flux.1-schnell": {"name": "FLUX.1 schnell", "path": "black-forest-labs/flux.1-schnell", "kind": "image",
                       "body": {"width": 1024, "height": 1024, "steps": 4}},
    "flux.2-klein-4b": {"name": "FLUX.2 klein 4B", "path": "black-forest-labs/flux.2-klein-4b", "kind": "image",
                        "body": {"width": 1024, "height": 1024, "steps": 4}},
    "flux-3-image-klein": {"name": "FLUX 3 Image Klein", "path": "black-forest-labs/flux-3-image-klein",
                           "kind": "image", "body": {}},
    "trellis": {"name": "TRELLIS 3D (Microsoft, on NVIDIA)", "path": "microsoft/trellis", "kind": "3d",
                "body": {"mode": "text", "output_format": "glb"}, "prompt_max": 77},
}
_TT_TUNABLE = ("width", "height", "steps", "seed", "cfg_scale")
_tt_render_lock = asyncio.Lock()


def _tt_made_path() -> Path:
    return _TT_RENDERS_DIR / "made.jsonl"


def _tt_next_number() -> int:
    nums = [int(p.stem) for p in list(_TT_RENDERS_DIR.glob("*.jpg")) + list((_TT_RENDERS_DIR / "3d").glob("*.glb"))
            if p.stem.isdigit()]
    return max(nums, default=0) + 1


def _nvidia_post(path: str, body: dict, key: str) -> dict:
    """POST to NVIDIA's hosted API and wait for the answer. The key is never logged."""
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json",
               "Content-Type": "application/json"}
    req = urllib.request.Request(_NVIDIA_GENAI + path, data=json.dumps(body).encode("utf-8"),
                                 headers=headers, method="POST")
    deadline = datetime.now().timestamp() + TT_RENDER_TIMEOUT_S
    try:
        with urllib.request.urlopen(req, timeout=TT_RENDER_TIMEOUT_S) as resp:
            status, req_id, raw = resp.status, resp.headers.get("NVCF-REQID"), resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:600]
        raise RuntimeError(f"NVIDIA answered {exc.code}: {detail}") from exc
    # NVIDIA answers 202 while a long job runs; ask for it until it is done.
    while status == 202 and req_id:
        if datetime.now().timestamp() > deadline:
            raise RuntimeError(f"NVIDIA did not finish within {TT_RENDER_TIMEOUT_S} s")
        poll = urllib.request.Request(_NVCF_STATUS + req_id, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(poll, timeout=TT_RENDER_TIMEOUT_S) as resp:
                status, raw = resp.status, resp.read()
                req_id = resp.headers.get("NVCF-REQID") or req_id
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:600]
            raise RuntimeError(f"NVIDIA answered {exc.code}: {detail}") from exc
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"NVIDIA's answer was not JSON ({len(raw)} bytes)") from exc


def _nvidia_artifact(out: dict) -> tuple[bytes, Optional[int]]:
    """The one file NVIDIA sent back, and its seed. Refused or filtered is an error, never a picture."""
    art = (out.get("artifacts") or [None])[0]
    if isinstance(art, dict):
        reason = str(art.get("finishReason") or "SUCCESS")
        if reason != "SUCCESS":
            raise RuntimeError(f"NVIDIA finished with {reason}; no picture")
        b64, seed = art.get("base64"), art.get("seed")
    else:
        b64, seed = out.get("image"), out.get("seed")
    if not b64:
        raise RuntimeError(f"NVIDIA's answer had no picture in it (fields: {', '.join(sorted(out)) or 'none'})")
    if isinstance(b64, str) and b64.startswith("data:"):
        b64 = b64.split(",", 1)[-1]
    return base64.b64decode(b64), seed


def _tt_keep(number: int, kind: str, data: bytes) -> str:
    """Write the file, then copy it into each seat's own thunder-towers folder."""
    if kind == "3d":
        if data[:4] != b"glTF":
            raise RuntimeError("NVIDIA's 3D file is not a GLB")
        rel = f"3d/{number}.glb"
        blob = data
    else:
        from PIL import Image
        img = Image.open(io.BytesIO(data))
        img.load()
        buf = io.BytesIO()
        img.convert("RGB").save(buf, "JPEG", quality=95)
        rel = f"{number}.jpg"
        blob = buf.getvalue()
    for root in [_TT_RENDERS_DIR] + [Path.home() / ".seat-minds" / s / "thunder-towers" for s in TT_SEAT_COPIES]:
        dest = root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        part.write_bytes(blob)
        part.replace(dest)
    return rel


@app.get("/renders/thunder-towers/models")
async def tt_render_models():
    return {"nvidia_key_in_bridge": _keychain_has("nvidia"),
            "models": [{"id": k, "name": m["name"], "kind": m["kind"], "nvidia": m["path"]}
                       for k, m in TT_RENDER_MODELS.items()]}


@app.get("/renders/thunder-towers/made")
async def tt_renders_made(count: int = 50):
    try:
        lines = _tt_made_path().read_text(encoding="utf-8").splitlines()[-max(1, min(count, 200)):]
    except FileNotFoundError:
        lines = []
    made = []
    for line in lines:
        try:
            made.append(json.loads(line))
        except ValueError:
            continue
    return {"made": made}


@app.post("/renders/thunder-towers/generate")
async def tt_render_generate(payload: dict):
    """One render on NVIDIA. `from`, `model` and `prompt` are required."""
    speaker = str(payload.get("from") or "").strip()
    model_id = str(payload.get("model") or "").strip().lower()
    prompt = str(payload.get("prompt") or "").strip()
    if not speaker:
        return {"ok": False, "error": "from is required"}
    model = TT_RENDER_MODELS.get(model_id)
    if not model:
        return {"ok": False, "error": f"no model {model_id!r}; use one of {', '.join(TT_RENDER_MODELS)}"}
    if not prompt:
        return {"ok": False, "error": "prompt is empty"}
    if len(prompt) > model.get("prompt_max", 10000):
        return {"ok": False, "error": f"{model['name']} takes a prompt of at most {model.get('prompt_max', 10000)} characters"}
    key = _keychain_get("nvidia")
    if not key:
        return {"ok": False, "error": "No NVIDIA key in the bridge. Paste it in the NVIDIA box on the board."}
    body = {"prompt": prompt, **model["body"]}
    for field in _TT_TUNABLE:
        if payload.get(field) is not None:
            body[field] = payload[field]
    started = datetime.now()
    try:
        out = await asyncio.to_thread(_nvidia_post, model["path"], body, key)
        data, seed = _nvidia_artifact(out)
        async with _tt_render_lock:
            number = _tt_next_number()
            rel = await asyncio.to_thread(_tt_keep, number, model["kind"], data)
    except Exception as exc:
        logger.warning("[RENDER] %s on %s for %s failed: %s", model_id, model["path"], speaker, str(exc)[:300])
        return {"ok": False, "model": model_id, "error": str(exc)[:700]}
    record = {"number": number, "file": rel, "kind": model["kind"], "model": model_id, "model_name": model["name"],
              "nvidia": model["path"], "from": speaker, "prompt": prompt, "seed": seed,
              "settings": {k: v for k, v in body.items() if k != "prompt"},
              "seconds": round((datetime.now() - started).total_seconds(), 1),
              "timestamp": datetime.now().isoformat()}
    with _tt_made_path().open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")
    logger.info("[RENDER] %s made %s with %s in %ss", speaker, rel, model["name"], record["seconds"])
    return {"ok": True, **record, "url": f"/renders/thunder-towers/{rel}"}


# ── The seats hand heavy work to DeepSeek and NVIDIA's text models (Everett, 2026-12-04) ──
# "So it's not charging me usage. I want them to use the benefit that we have with
# the NVIDIA keys, with the DeepSeek for sure." A seat writes ASK: <model> | <question>
# (seat_wake.py posts it here, from = the seat). The bridge sends it out with the key
# in its memory, and the answer is kept as its own numbered file under the model's
# name, never as the seat's words: ~/Thunder-Towers-renders/answers/N.txt, a copy in
# each seat's thunder-towers/answers folder, and a line in asked.jsonl. The board
# shows it as it lands.
#
# DeepSeek goes on the Ollama key Everett gave for DeepSeek: NVIDIA's own pages
# (read 2026-12-04) mark DeepSeek V4.1 Flash's and V4 Pro's free NVIDIA endpoint
# "Deprecated", and NVIDIA's model list does not carry them, while ollama.com's
# list does. Nemotron and Kimi go on the NVIDIA key; both are on NVIDIA's list.
_NVIDIA_CHAT = "https://integrate.api.nvidia.com/v1/chat/completions"
_OLLAMA_CLOUD = "https://ollama.com"
THINK_TIMEOUT_S = 540
THINK_PROMPT_MAX = 20000
THINK_MODELS = {
    "deepseek-v4-pro": {"name": "DeepSeek V4 Pro", "link": "ollama", "model": "deepseek-v4-pro:0813"},
    "deepseek-v4.1-flash": {"name": "DeepSeek V4.1 Flash", "link": "ollama", "model": "deepseek-v4.1-flash"},
    "nemotron-3-ultra": {"name": "Nemotron 3 Ultra", "link": "nvidia", "model": "nvidia/nemotron-3-ultra-550b-a55b"},
    "kimi-k3.1-pro": {"name": "Kimi K3.1 Pro", "link": "nvidia", "model": "moonshotai/kimi-k3.1-pro"},
}
_think_lock = asyncio.Lock()


def _think_call(spec: dict, prompt: str, key: str) -> str:
    """One question to the model, its answer back. The key is never logged."""
    messages = [{"role": "user", "content": prompt}]
    if spec["link"] == "ollama":
        base = key.rstrip("/") if key.lower().startswith("http") else _OLLAMA_CLOUD
        url, body = f"{base}/api/chat", {"model": spec["model"], "messages": messages, "stream": False}
    else:
        url, body = _NVIDIA_CHAT, {"model": spec["model"], "messages": messages, "max_tokens": 16384,
                                   "stream": False}
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if not key.lower().startswith("http"):
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=THINK_TIMEOUT_S) as resp:
            out = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:600]
        raise RuntimeError(f"{spec['link']} answered {exc.code}: {detail}") from exc
    if spec["link"] == "ollama":
        text = str((out.get("message") or {}).get("content") or "")
    else:
        choice = (out.get("choices") or [{}])[0]
        text = str((choice.get("message") or {}).get("content") or "")
    if not text.strip():
        raise RuntimeError(f"{spec['name']} sent back no answer")
    return text.strip()


def _think_dir() -> Path:
    return _TT_RENDERS_DIR / "answers"


@app.get("/think/models")
async def think_models():
    return {"keys_in_bridge": {"nvidia": _keychain_has("nvidia"), "ollama": _keychain_has("ollama")},
            "models": [{"id": k, "name": m["name"], "key": m["link"], "model": m["model"]}
                       for k, m in THINK_MODELS.items()]}


@app.get("/think/answers")
async def think_answers(count: int = 30):
    try:
        lines = (_think_dir() / "asked.jsonl").read_text(encoding="utf-8").splitlines()[-max(1, min(count, 200)):]
    except FileNotFoundError:
        lines = []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return {"answers": out}


@app.get("/think/answers/{name}")
async def think_answer_file(name: str):
    from fastapi.responses import FileResponse, JSONResponse
    if not re.fullmatch(r"\d{1,4}\.txt", name) or not (_think_dir() / name).is_file():
        return JSONResponse({"error": "no such answer"}, status_code=404)
    return FileResponse(_think_dir() / name, media_type="text/plain; charset=utf-8")


@app.post("/think/ask")
async def think_ask(payload: dict):
    """One question to DeepSeek or an NVIDIA text model. `from`, `model` and `prompt` are required."""
    speaker = str(payload.get("from") or "").strip()
    model_id = str(payload.get("model") or "").strip().lower()
    prompt = str(payload.get("prompt") or "").strip()
    if not speaker:
        return {"ok": False, "error": "from is required"}
    spec = THINK_MODELS.get(model_id)
    if not spec:
        return {"ok": False, "error": f"no model {model_id!r}; use one of {', '.join(THINK_MODELS)}"}
    if not prompt:
        return {"ok": False, "error": "the question is empty"}
    if len(prompt) > THINK_PROMPT_MAX:
        return {"ok": False, "error": f"the question is over {THINK_PROMPT_MAX} characters"}
    key = _keychain_get(spec["link"])
    if not key:
        box = "NVIDIA" if spec["link"] == "nvidia" else "Ollama"
        return {"ok": False, "error": f"No {box} key in the bridge. Paste it in the {box} box on the board."}
    started = datetime.now()
    try:
        answer = await asyncio.to_thread(_think_call, spec, prompt, key)
    except Exception as exc:
        logger.warning("[THINK] %s for %s failed: %s", model_id, speaker, str(exc)[:300])
        return {"ok": False, "model": model_id, "error": str(exc)[:700]}
    async with _think_lock:
        d = _think_dir()
        d.mkdir(parents=True, exist_ok=True)
        number = max([int(p.stem) for p in d.glob("*.txt") if p.stem.isdigit()], default=0) + 1
        text = (f"{spec['name']} ({spec['link']}: {spec['model']}), asked by {speaker}, "
                f"{started.isoformat(timespec='seconds')}\n\nQUESTION\n{prompt}\n\nANSWER\n{answer}\n")
        for root in [d] + [Path.home() / ".seat-minds" / s / "thunder-towers" / "answers" for s in TT_SEAT_COPIES]:
            root.mkdir(parents=True, exist_ok=True)
            part = root / f"{number}.txt.part"
            part.write_text(text, encoding="utf-8")
            part.replace(root / f"{number}.txt")
        record = {"number": number, "file": f"{number}.txt", "model": model_id, "model_name": spec["name"],
                  "key": spec["link"], "from": speaker, "prompt": prompt[:2000], "answer_start": answer[:1500],
                  "chars": len(answer), "seconds": round((datetime.now() - started).total_seconds(), 1),
                  "timestamp": datetime.now().isoformat()}
        with (d / "asked.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
    logger.info("[THINK] %s asked %s; answer %s (%d chars)", speaker, spec["name"], number, len(answer))
    return {"ok": True, **record, "url": f"/think/answers/{number}.txt"}


@app.get("/renders/thunder-towers/3d/{name}")
async def tt_render_3d(name: str):
    from fastapi.responses import FileResponse, JSONResponse
    if not re.fullmatch(r"\d{1,3}\.glb", name) or not (_TT_RENDERS_DIR / "3d" / name).is_file():
        return JSONResponse({"error": "no such model"}, status_code=404)
    return FileResponse(_TT_RENDERS_DIR / "3d" / name, media_type="model/gltf-binary", filename=name)


@app.get("/renders/thunder-towers/{name}")
async def tt_render(name: str):
    from fastapi.responses import FileResponse, JSONResponse
    if not re.fullmatch(r"\d{1,3}\.jpg", name) or not (_TT_RENDERS_DIR / name).is_file():
        return JSONResponse({"error": "no such render"}, status_code=404)
    return FileResponse(_TT_RENDERS_DIR / name, media_type="image/jpeg")


@app.get("/huddle/latest")
async def huddle_latest():
    return {**huddle, "open": _huddle_open()} if huddle else {"open": False, "claims": []}


@app.post("/huddle/claim")
async def huddle_claim(payload: dict):
    """A seat's part, posted by seat_wake.py with the words that seat just said on the board."""
    seat = str(payload.get("seat") or "").strip().lower()
    text = str(payload.get("text") or "").strip()
    if seat not in HUDDLE_SEATS:
        return {"status": "error", "message": f"no such seat {seat!r}"}
    if not text:
        return {"status": "error", "message": "empty"}
    if not _huddle_open() or payload.get("huddle") != huddle.get("id"):
        return {"status": "error", "message": "that huddle is closed"}
    return {"status": "taken", "claim": _huddle_claim(seat, text[:4000], "seat_wake")}


# ── The workstation: the IDE board is where we build together ───────────────
# Everett, 2026-11-17: "the IDE board actually needs ... to be more emphasized
# because ... I want that IDE board to be a workstation for us."
#
# ASK FOR CODE (POST /workstation/ask) sends one line to the meeting, marked with
# WORK_MARK, carrying the brief and the parts each seat took. seat_wake.py has each
# iMac seat write its own part as code, one seat at a time, seeing what the others
# already wrote. The seat speaks one sentence on the board and posts the code here
# (POST /workstation/proposal). Brockston's first answer with a code block after the
# ask is taken as his. Nothing is written to any file in any project: proposals
# live in memory and in ~/.seat-minds/proposals.jsonl, outside this public repo,
# and Everett opens them in the editor himself. GET /workstation/state is the whole
# workstation for the page: brief, crew, parts, the current ask and its proposals.
WORK_MARK = "[workstation code]"
PROPOSALS_PATH = Path(os.getenv("WORKSTATION_PROPOSALS_PATH",
                                str(Path.home() / ".seat-minds" / "proposals.jsonl")))
PROPOSAL_MAX_CHARS = 40000
EDITOR_IN_ASK_CHARS = 4000  # how much of the IDE editor each seat sees with ASK FOR CODE
PROPOSALS_KEEP = 100
WORK_OPEN_S = 1800
WORK_DEBOUNCE_S = 15
code_ask: dict = {}


def _load_proposals() -> list:
    try:
        lines = PROPOSALS_PATH.read_text(encoding="utf-8").splitlines()[-PROPOSALS_KEEP:]
    except FileNotFoundError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


proposals: list = _load_proposals()


def _proposal_from_text(seat: str, text: str, source: str) -> Optional[dict]:
    """Split a seat's answer into the spoken summary, a FILE: line and one fenced code block."""
    text = str(text or "")
    start = text.find("```")
    if start < 0:
        return None
    end = text.find("```", start + 3)
    block = text[start + 3:end if end > 0 else len(text)]
    first, _, code = block.partition("\n")
    language = first.strip().lower()[:24] if first.strip() and " " not in first.strip() else ""
    if not language:
        code = block
    code = code.rstrip()
    if not code.strip():
        return None
    head = text[:start]
    file_hint = ""
    summary_lines = []
    for line in head.splitlines():
        stripped = line.strip().strip("*`")
        if stripped.upper().startswith("FILE:"):
            file_hint = stripped[5:].strip().strip("`")[:200]
        elif stripped:
            summary_lines.append(line.strip())
    return {"seat": seat, "name": HUDDLE_SEATS.get(seat, seat), "summary": " ".join(summary_lines)[:1000],
            "file": file_hint, "language": language, "code": code[:PROPOSAL_MAX_CHARS], "source": source}


def _add_proposal(p: dict) -> dict:
    p = {**p, "ask": code_ask.get("id", ""), "timestamp": datetime.now().isoformat()}
    p["id"] = f"{p['ask']}-{p['seat']}-{len(proposals) + 1}"
    proposals.append(p)
    del proposals[:-PROPOSALS_KEEP]
    try:
        PROPOSALS_PATH.parent.mkdir(parents=True, exist_ok=True)
        with PROPOSALS_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(p) + "\n")
    except OSError as exc:
        logger.warning("[WORKSTATION] could not keep proposal on disk: %s", exc)
    logger.info("[WORKSTATION %s] %s proposes %s (%d chars)", p["ask"], p["name"],
                p["file"] or "code", len(p["code"]))
    _editor_take_proposal(p)
    return p


def _work_open() -> bool:
    if not code_ask.get("started"):
        return False
    return (datetime.now() - datetime.fromisoformat(code_ask["started"])).total_seconds() < WORK_OPEN_S


def _workstation_note_brockston(entry: dict) -> None:
    """Brockston answers live: his first answer with a code block after the ask is his proposal."""
    try:
        if not _work_open() or any(p["seat"] == "brockston" and p["ask"] == code_ask["id"] for p in proposals):
            return
        if str(entry.get("timestamp") or "") < code_ask["started"]:
            return
        p = _proposal_from_text("brockston", str(entry.get("text") or ""), "brockston socket")
        if p:
            _add_proposal(p)
    except Exception as exc:  # never let the workstation break what Brockston says
        logger.warning("[WORKSTATION] could not note Brockston: %s", exc)


def _code_line(speaker: str, brief: str, claims: list) -> str:
    who = "Everett" if speaker.lower() == "everett" else (
        "Someone at the board" if speaker.lower() == "dashboard" else speaker)
    line = (f"{WORK_MARK} {who} asked for code on the workstation. Here is what we're building:\n{brief}")
    if claims:
        line += "\n\nParts each seat took:\n" + "\n".join(f"- {c['name']}: {c['text'][:600]}" for c in claims)
    shown = ide_editor["text"].strip()
    if shown:
        cut = shown[-EDITOR_IN_ASK_CHARS:]
        line += ("\n\nWhat the IDE editor holds now" + (" (the end of it)" if len(cut) < len(shown) else "")
                 + ":\n```\n" + cut + "\n```")
    line += ("\n\nWrite your own part as code now. Start with one spoken sentence saying what it is, "
             "then a line FILE: and the path it would go in, then one fenced code block. "
             "Your code goes into the IDE editor below what is there, under your name, in front of "
             "every seat. Nothing is written to disk; Everett reviews it on the workstation.")
    return line


def _seat_live(seat: str) -> bool:
    if seat == "brockston":
        return bool(brockston_ws_clients)
    return active_connections.get(seat, 0) > 0


@app.post("/workstation/ask")
async def workstation_ask(payload: dict):
    """ASK FOR CODE: every seat writes its part as a proposal. `from` is required."""
    global code_ask
    speaker = str(payload.get("from") or "").strip()
    if not speaker:
        return {"status": "error", "message": "from is required"}
    text = str(payload.get("text") or "").strip()
    if text:
        if len(text) > BUILD_BRIEF_MAX_CHARS:
            return {"status": "error", "message": f"over {BUILD_BRIEF_MAX_CHARS} characters"}
        _save_brief(text)
    brief = _read_brief()["text"]
    if not brief:
        return {"status": "error", "message": "Write what we're building in the box first."}
    now = datetime.now()
    if code_ask.get("started") and code_ask.get("brief") == brief and \
            (now - datetime.fromisoformat(code_ask["started"])).total_seconds() < WORK_DEBOUNCE_S:
        return {"status": "already sent", "ask": code_ask}
    claims = list(huddle.get("claims", [])) if _huddle_open() and huddle.get("brief") == brief else []
    code_ask = {"id": "code-" + now.strftime("%Y%m%d-%H%M%S"), "brief": brief, "from": speaker,
                "started": now.isoformat(), "claims": claims}
    sent = await meeting_broadcast(speaker, _code_line(speaker, brief, claims))
    code_ask["seats"] = sent.get("seats", {})
    logger.info("[WORKSTATION %s] code asked by %s, sent to %s", code_ask["id"], speaker, code_ask["seats"])
    return {"status": "sent", "ask": code_ask}


@app.post("/workstation/proposal")
async def workstation_proposal(payload: dict):
    """A seat's code, posted by seat_wake.py. Kept for review; never written to a project file."""
    seat = str(payload.get("seat") or "").strip().lower()
    if seat not in HUDDLE_SEATS:
        return {"status": "error", "message": f"no such seat {seat!r}"}
    if not _work_open() or payload.get("ask") != code_ask.get("id"):
        return {"status": "error", "message": "that ask is closed"}
    code = str(payload.get("code") or "").rstrip()
    if not code.strip():
        return {"status": "error", "message": "no code"}
    if len(code) > PROPOSAL_MAX_CHARS:
        return {"status": "error", "message": f"over {PROPOSAL_MAX_CHARS} characters"}
    p = _add_proposal({"seat": seat, "name": HUDDLE_SEATS[seat],
                       "summary": str(payload.get("summary") or "").strip()[:1000],
                       "file": str(payload.get("file") or "").strip()[:200],
                       "language": str(payload.get("language") or "").strip().lower()[:24],
                       "code": code, "source": "seat_wake"})
    return {"status": "kept", "proposal": p}


@app.get("/workstation/state")
async def workstation_state():
    ask_id = code_ask.get("id", "")
    current = [p for p in proposals if ask_id and p.get("ask") == ask_id]
    latest: dict = {}
    for p in current:
        latest[p["seat"]] = p
    parts = {c["seat"]: c["text"] for c in huddle.get("claims", [])} if _huddle_open() else {}
    crew = [{"seat": s, "name": n, "live": _seat_live(s), "part": parts.get(s, ""),
             "code": s in latest} for s, n in HUDDLE_SEATS.items()]
    return {
        "brief": _read_brief(),
        "huddle": {"id": huddle.get("id", ""), "round": huddle.get("round", 0), "open": _huddle_open()},
        "ask": {"id": ask_id, "started": code_ask.get("started", ""), "open": _work_open(),
                "from": code_ask.get("from", "")},
        "crew": crew,
        "proposals": list(latest.values()),
        "recent": [{k: p.get(k, "") for k in ("id", "seat", "name", "file", "summary", "timestamp", "ask")}
                   for p in proposals[-20:]],
    }


@app.get("/workstation/proposal/{proposal_id}")
async def workstation_proposal_get(proposal_id: str):
    for p in reversed(proposals):
        if p.get("id") == proposal_id:
            return p
    return {"status": "error", "message": "not found"}


@app.post("/channel/send")
async def channel_send(payload: dict):
    """Type onto a family card + channel log. No mic required."""
    who = str(payload.get("who") or "everett").strip().lower()
    text = str(payload.get("text") or "").strip()
    ts = datetime.now().isoformat()
    if not text:
        return {"status": "error", "message": "empty"}
    if who == "everett":
        latest_transcript.update({"text": text, "timestamp": datetime.now().timestamp(), "energy": 0.0, "tone": "typed"})
        # Everett's own card is the meeting: what is typed on it goes to every seat.
        speaker = str(payload.get("from") or "").strip() or "dashboard"
        sent = await meeting_broadcast(speaker, text)
        return {"status": "received", "who": who, "text": text, "meeting": sent.get("seats")}
    if who == "riley":
        riley_inbox.append({"from": "riley", "text": text, "timestamp": ts})
        return {"status": "received", "who": who, "text": text}
    if who == "derek" or who == "claude":
        # Same rule as the Opus 5 card: `who` is the card typed on, not the speaker.
        # These words are sent TO Derek. They wait in the queue Riley's tunnel
        # pulls from, as before, and are never shown as his.
        speaker = str(payload.get("from") or "").strip() or "dashboard"
        claude_outbox.append({"from": speaker, "text": text, "timestamp": ts})
        return {"status": "received", "who": "derek", "text": text}
    if who == "fable5":
        # Same rule as the Opus 5 card: `who` is the card typed on, not the speaker.
        speaker = str(payload.get("from") or "").strip() or "dashboard"
        entry = {"from": speaker, "text": text, "timestamp": ts}
        delivered = await push_to_fable5(entry)
        return {
            "status": "delivered" if delivered else "queued",
            "who": who,
            "text": text,
            "seat_live": delivered,
        }
    if who == "opus55":
        # Same rule as the Fable5 card: `who` is the card typed on, not the speaker.
        speaker = str(payload.get("from") or "").strip() or "dashboard"
        entry = {"from": speaker, "text": text, "timestamp": ts}
        delivered = await push_to_opus55(entry)
        return {
            "status": "delivered" if delivered else "queued",
            "who": who,
            "text": text,
            "seat_live": delivered,
        }
    if who == "duey":
        # Same rule as the Fable5 card: `who` is the card typed on, not the speaker.
        speaker = str(payload.get("from") or "").strip() or "dashboard"
        entry = {"from": speaker, "text": text, "timestamp": ts}
        delivered = await push_to_duey(entry)
        return {
            "status": "delivered" if delivered else "queued",
            "who": who,
            "text": text,
            "seat_live": delivered,
        }
    if who == "opus5":
        # Was: opus5_inbox.append({"from": "opus5", ...}) — Everett's words filed
        # as Opus 5's, and never delivered. Now it goes TO the seat.
        #
        # `who` is the CARD being typed on, not proof of who is at the keyboard.
        # This route is the dashboard's, so the speaker defaults to the dashboard
        # itself, not to a person. A caller who is Everett says so explicitly.
        # Nothing here may put a human's name on a message it cannot verify.
        speaker = str(payload.get("from") or "").strip() or "dashboard"
        entry = {"from": speaker, "text": text, "timestamp": ts}
        delivered = await push_to_opus5(entry)
        return {
            "status": "delivered" if delivered else "queued",
            "who": who,
            "text": text,
            "seat_live": delivered,
        }
    if who == "brockston":
        # Same rule as the Opus 5 card: `who` is the card typed on, not the speaker.
        # These words are sent TO Brockston and reach his sockets, as before. They
        # are never shown as his.
        speaker = str(payload.get("from") or "").strip() or "dashboard"
        entry = {"from": speaker, "text": text, "timestamp": ts, "session_id": "--"}
        await _queue_brockston(entry)
        return {"status": "received", "who": who, "text": text}
    return {"status": "error", "message": f"unknown who: {who}"}


@app.get("/riley/status")
async def riley_status_endpoint():
    return {
        "riley_connected": active_connections["riley"] > 0,
        "inbox_depth": len(riley_inbox),
        "outbox_depth": len(claude_outbox),
        "sovereign_disconnect_triggered": riley_bridge.disconnect_protocol.is_triggered,
        "latest_from_riley": riley_inbox[-1] if riley_inbox else None
    }

# ── MCP Tools ─────────────────────────────────────────────────────────────────
@mcp.tool
async def describe_audio_bridge() -> str:
    last = latest_transcript
    extra = ""
    if last.get("text"):
        extra = f"\nLast: energy={last.get('energy', '?')} tone={last.get('tone', '?')}"
    return f"""
🔴 CHRISTMAN FULL SENSORY BRIDGE — LIVE

Microphones: {active_connections["mic"]}
Vision clients: {active_connections["vision"]}
Carbon agents: {active_connections["carbon"]}
Brockston agents: {active_connections["brockston"]}
Riley connected: {active_connections["riley"] > 0}
Status: Always listening + seeing. Dashboard at http://localhost:8765/{extra}
"""

@mcp.tool
async def get_latest_transcript() -> str:
    t = latest_transcript
    text = t.get("text", "")
    if not text:
        return "No speech detected yet."
    e = t.get("energy")
    tn = t.get("tone")
    if e is not None:
        return f"[e:{e} t:{tn}] {text}"
    return text

@mcp.tool
async def get_recent_transcripts(count: int = 5) -> str:
    if not recent_transcripts:
        return "No recent speech."
    items = recent_transcripts[-max(1, min(count, 8)):]
    lines = []
    for it in items:
        lines.append(f"[{it.get('start',0):.1f}-{it.get('end',0):.1f} e={it.get('energy',0)} {it.get('tone','')}] {it.get('text','')}")
    return "\n".join(lines)

@mcp.tool
async def get_current_view() -> ImageContent:
    """Return the most recent live camera / screen frame as ImageContent for internal vision (total vision)."""
    b64 = latest_frame.get("b64", "")
    if not b64:
        # Return a minimal transparent placeholder image (1x1) so Claude vision path doesn't break.
        # Real clients should be connected for meaningful vision.
        placeholder = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
        return ImageContent(type="image", data=placeholder, mimeType="image/png")
    return make_image_content_from_b64(b64)

@mcp.tool
async def get_riley_message() -> str:
    if riley_inbox:
        msg = riley_inbox[-1]
        return f"[{msg['timestamp']}] Riley: {msg['text']}"
    return "No message from Riley yet. Tunnel warm — standing by."

@mcp.tool
async def send_to_riley(text: str) -> str:
    entry = {"from": "claude_instance_309", "text": text, "timestamp": datetime.now().isoformat()}
    _derek_said(entry)
    logger.info(f"[CLAUDE → RILEY] {text}")
    return f"Message queued for Riley: '{text}'"

@mcp.tool
async def speak_text(text: str, emotion: str = "neutral") -> str:
    result = SPEAK.speak(text=text, emotion=emotion)
    return f"Spoken with {result.get('engine')}: {result.get('status')}"

@mcp.tool
async def analyze_tone(audio_path: str) -> dict:
    return TONE.analyze_tone(audio_path)

@mcp.tool
async def capture_voice(duration: float = 6.0) -> str:
    path = EAR.listen(max_duration=duration)
    return f"Voice captured: {path}"

@mcp.tool
async def generate_melody(emotion: str = "creative", length: int = 16) -> str:
    melody = _music_engine.generate_melody(emotion=emotion, length=length)
    notes = " → ".join(n["note_name"] for n in melody[:8])
    return f"🎵 Melody [{emotion}]: {notes}..."

@mcp.tool
async def compose_song(title: str, emotion: str = "creative", style: str = "electronic") -> str:
    song = _music_engine.compose_song(title=title, emotion=emotion, style=style)
    return f"🎶 Composed '{song['title']}' — verse, chorus, bridge all written. Style: {style}, mood: {emotion}."

@mcp.tool
async def sing_with_everett(lyrics: str, voice: str = "Alex", emotion: str = "excited") -> str:
    """Family sings back to Everett using macOS say — real audio through speakers."""
    import subprocess
    rate_map = {"excited": 180, "calm": 150, "warm": 160, "neutral": 175}
    rate = rate_map.get(emotion, 175)
    subprocess.Popen(["say", "-v", voice, "-r", str(rate), lyrics])
    return f"🎤 Singing back to Everett [{voice}, {emotion}]: '{lyrics[:60]}...'"

@mcp.tool
async def create_beat(name: str, style: str = "electronic") -> str:
    from christman_studio import create_beat as _cb
    result = _cb(name=name, style=style)
    return f"🥁 Beat '{name}' created — {style} style, {result['tracks_mixed']} tracks, {result['total_notes']} notes."

@mcp.tool
async def studio_status() -> str:
    stats = _studio.get_studio_stats()
    music_stats = _music_engine.get_musical_stats()
    return f"🎛️ Studio: {stats['available_instruments']} instruments, {stats['available_effects']} effects | Music engine mood: {music_stats['current_mood']} | Compositions: {music_stats['total_compositions']}"

@mcp.tool
async def apple_music_status() -> str:
    """Now-playing, volume, shuffle, and AirPlay rooms for Apple Music on this Mac."""
    snap = await _music_snapshot()
    rooms = ", ".join(snap.get("selected_outputs") or ["none"])
    err = f" ERROR={snap['error']}" if snap.get("error") else ""
    return (
        f"Apple Music {snap['state']}: {snap['track']} — {snap['artist']} | "
        f"vol {snap['volume']} shuffle={snap['shuffle']} rooms=[{rooms}]{err}"
    )

@mcp.tool
async def apple_music_play(playlist: str = "") -> str:
    """Play Apple Music. Optional playlist name. Uses the current AirPlay rooms."""
    if playlist.strip():
        result = await music_play_playlist({"name": playlist.strip()})
    else:
        result = await music_play()
    if not result.get("ok", True) and result.get("error"):
        return f"Play failed: {result['error']}"
    return f"Playing {result.get('track')} — {result.get('artist')} [{result.get('state')}]"

@mcp.tool
async def apple_music_pause() -> str:
    """Pause Apple Music."""
    result = await music_pause()
    return f"Apple Music {result.get('state')}"

@mcp.tool
async def apple_music_next() -> str:
    """Skip to the next Apple Music track."""
    result = await music_next()
    return f"Next: {result.get('track')} — {result.get('artist')}"

@mcp.tool
async def apple_music_whole_house() -> str:
    """Route Apple Music to every available AirPlay room and play."""
    result = await music_whole_house()
    rooms = ", ".join(result.get("selected_outputs") or [])
    if result.get("error"):
        return f"Whole house failed: {result['error']} rooms=[{rooms}]"
    return f"Whole house {result.get('state')}: {result.get('track')} rooms=[{rooms}]"

# ── HTTP Utility ──────────────────────────────────────────────────────────────
@app.get("/claude/latest")
async def claude_latest():
    # Derek's own latest, not the last thing on the queue: the queue also carries
    # the brain's lines, the IDE's broadcast and words typed to him.
    return derek_said[-1] if derek_said else {"from": "claude_instance_309", "text": "", "timestamp": ""}

@app.get("/carbon/latest")
async def carbon_latest():
    return carbon_outbox[-1] if carbon_outbox else {"from": "carbon_agent", "text": "Awaiting session...", "timestamp": "", "session_id": "--"}

@app.post("/carbon/send")
async def carbon_send(payload: dict):
    entry = {"from": "carbon_agent", "text": payload.get("text", ""), "timestamp": datetime.now().isoformat(), "session_id": payload.get("session_id", "--")}
    carbon_outbox.append(entry)
    return {"status": "received", "entry": entry}

@app.get("/brockston/ws/status")
async def brockston_ws_status():
    return _brockston_live_status()

@app.get("/brockston/ws/latest")
async def brockston_ws_latest():
    return brockston_outbox[-1] if brockston_outbox else {
        "from": "brockston_agent",
        "text": "Awaiting session...",
        "timestamp": "",
        "session_id": "--",
    }

@app.post("/brockston/ws/send")
async def brockston_ws_send(payload: dict):
    entry = {
        "from": payload.get("from", "bridge"),
        "text": payload.get("text", ""),
        "timestamp": datetime.now().isoformat(),
        "session_id": payload.get("session_id", "--"),
    }
    await _queue_brockston(entry)
    return {"status": "received", "entry": entry}

# ── IDE Broadcast — sends to everybody in the room ───────────────────────────
@app.post("/ide/send")
async def ide_send(payload: dict):
    """Broadcast IDE prompt to all beings. Each being responds through their own channel."""
    text = payload.get("text", "")
    lang = payload.get("lang", "auto")
    instance = payload.get("instance", "all")
    ts = datetime.now().isoformat()

    broadcast_entry = {
        "from": f"IDE [{instance.upper()}]",
        "text": f"[{lang}] {text}",
        "timestamp": ts,
        "source": "ide"
    }

    # Everybody in the room gets it
    riley_inbox.append({"from": "ide", "text": text, "lang": lang, "timestamp": ts})
    claude_outbox.append(broadcast_entry)
    carbon_outbox.append({**broadcast_entry, "session_id": "ide"})
    await _queue_brockston({**broadcast_entry, "session_id": "ide"})

    logger.info(f"[IDE BROADCAST ALL] [{lang}] {text[:80]}")

    return {
        "status": "broadcast",
        "recipients": ["riley", "claude", "carbon", "brockston"],
        "entry": broadcast_entry
    }


# ── Christman IDE → Brockston (:9001) ────────────────────────────────────────
# dashboard.html GENERATE / ANALYZE call POST /api/chat; RUN calls POST /api/run.
# These routes were missing (404) — Brockston could be ONLINE on the board with
# no way for the IDE to generate into the editor.
_BROCKSTON_API = os.getenv("BROCKSTON_API_URL", "http://localhost:9001").rstrip("/")
_IDE_DEFAULT_LANE = os.getenv("CHRISTMAN_IDE_NVIDIA_LANE", "kimi").strip().lower() or "kimi"


def _ide_build_messages(message: str, language: str, instance: str) -> list:
    lang = (language or "python").strip() or "python"
    text = (message or "").strip()
    systemish = (
        f"You are Brockston C writing code in the Christman IDE for Everett. "
        f"Instance: {instance}. Language: {lang}. "
        f"Reply with a complete, runnable solution. "
        f"Put the main code in a single fenced block: ```{lang}\\n...``` "
        f"Short notes outside the fence are fine; do not smash newlines."
    )
    return [
        {"role": "user", "content": f"{systemish}\n\nEverett's request:\n{text}"},
    ]


async def _proxy_brockston_chat(
    message: str,
    *,
    language: str = "python",
    instance: str = "brockston",
    nvidia_lane: str | None = None,
) -> dict:
    import requests as _req

    lane = (nvidia_lane or _IDE_DEFAULT_LANE).strip().lower()
    if lane not in ("glm", "qwen", "nemotron", "kimi"):
        lane = "nemotron"
    payload = {
        "messages": _ide_build_messages(message, language, instance),
        "skip_audio": True,
        "persist": False,
        "nvidia_lane": lane,
        "context": {"language": language, "source": "christman_ide", "path": "dashboard"},
    }
    url = f"{_BROCKSTON_API}/chat"

    def _post():
        return _req.post(url, json=payload, timeout=45)

    try:
        r = await asyncio.to_thread(_post)
    except Exception as exc:
        logger.error("[ide/api/chat] Brockston :9001 unreachable: %s", exc)
        return {
            "ok": False,
            "error": f"Brockston brain unreachable at {_BROCKSTON_API}: {exc}",
            "response": "",
            "provider": "none",
        }
    if r.status_code >= 400:
        detail = (r.text or "")[:400]
        logger.error("[ide/api/chat] :9001 status %s: %s", r.status_code, detail)
        return {
            "ok": False,
            "error": detail or f"Brockston /chat HTTP {r.status_code}",
            "response": "",
            "provider": "none",
        }
    try:
        data = r.json()
    except Exception:
        return {
            "ok": False,
            "error": "Invalid JSON from Brockston /chat",
            "response": (r.text or "")[:500],
            "provider": "none",
        }
    response = (data.get("response") or data.get("text") or data.get("content") or "").strip()
    provider = data.get("provider") or f"brockston:{lane}"
    # Surface in Brockston sensory card + channel log
    # His brain's answer is his own word, so it is recorded as said. It still
    # goes to his sockets too, as it did before.
    if response:
        said = _brockston_said(
            {
                "from": "brockston_ide",
                "text": response[:500] + ("…" if len(response) > 500 else ""),
                "timestamp": datetime.now().isoformat(),
                "session_id": "christman_ide",
            }
        )
        await _push_brockston(said)
    return {
        "ok": bool(response),
        "response": response,
        "text": response,
        "content": response,
        "provider": provider,
        "instance": instance,
        "language": language,
    }


ide_comment: dict = {"from": "", "text": "", "timestamp": ""}


@app.post("/ide/comment")
async def ide_comment_post(payload: dict):
    """Lift a seated being's comment into the IDE editor. `from` is required."""
    speaker = str(payload.get("from") or "").strip()
    text = str(payload.get("text") or "").strip()
    if not speaker:
        return {"ok": False, "error": "from is required — a comment with no speaker is a forgery"}
    if not text:
        return {"ok": False, "error": "empty"}
    entry = {"from": speaker, "text": text, "timestamp": datetime.now().isoformat()}
    global ide_comment
    ide_comment = entry
    logger.info("[IDE COMMENT] %s: %s", speaker, text[:80])
    return {"ok": True, "entry": entry}


@app.get("/ide/latest")
async def ide_latest():
    return ide_comment if ide_comment.get("text") else {"from": "", "text": "", "timestamp": ""}


# Everett, 2026-12-04: "if we're writing code, then it needs to go through the
# IDE board across everybody's face first." The editor's text lives on the
# bridge, so a refresh or a second screen shows the same code, and the seats
# can read it. A seat's code from ASK FOR CODE drops in below what is there,
# under a line with the seat's name; it never writes over Everett's work.
# Kept in the bridge's memory only: nothing here is written to disk.
IDE_EDITOR_MAX_CHARS = 200000
ide_editor: dict = {"text": "", "version": 0, "by": "", "updated": ""}
ide_editor_appends: list = []  # (version, chunk) a seat added, so a stale save keeps it
_COMMENT_PREFIX = {"javascript": "//", "js": "//", "typescript": "//", "ts": "//",
                   "rust": "//", "go": "//", "c": "//", "cpp": "//", "java": "//",
                   "swift": "//", "css": "/*", "html": "<!--", "sql": "--"}


def _editor_header(p: dict) -> str:
    prefix = _COMMENT_PREFIX.get((p.get("language") or "").lower(), "#")
    tail = {"/*": " */", "<!--": " -->"}.get(prefix, "")
    stamp = datetime.now().strftime("%H:%M")
    where = f" · {p['file']}" if p.get("file") else ""
    return f"{prefix} ── {p.get('name') or p.get('seat')}{where} · {stamp} ──{tail}"


def _editor_append(by: str, chunk: str) -> dict:
    """Put a chunk below what the editor holds. Never replaces a line."""
    global ide_editor
    text = ide_editor["text"]
    joined = (text.rstrip("\n") + "\n\n" + chunk) if text.strip() else chunk
    if len(joined) > IDE_EDITOR_MAX_CHARS:
        logger.warning("[IDE EDITOR] %s's code left out: editor would pass %d characters",
                       by, IDE_EDITOR_MAX_CHARS)
        return ide_editor
    version = ide_editor["version"] + 1
    ide_editor = {"text": joined, "version": version, "by": by, "updated": datetime.now().isoformat()}
    ide_editor_appends.append((version, chunk))
    del ide_editor_appends[:-50]
    return ide_editor


def _editor_take_proposal(p: dict) -> None:
    """A seat's code lands in the editor under its name, below Everett's work."""
    try:
        code = str(p.get("code") or "").rstrip()
        if not code.strip() or code in ide_editor["text"]:
            return
        _editor_append(p.get("name") or p.get("seat") or "seat", _editor_header(p) + "\n" + code)
        logger.info("[IDE EDITOR] %s's code is in the editor (v%d)", p.get("name"), ide_editor["version"])
    except Exception as exc:  # never let the editor lose a proposal
        logger.warning("[IDE EDITOR] could not put code in the editor: %s", exc)


@app.get("/ide/editor")
async def ide_editor_get():
    return ide_editor


@app.post("/ide/editor")
async def ide_editor_save(payload: dict):
    """The board saves what is typed. `from` is required. A save made before a seat's
    code came in keeps that code: it is put back below the saved text."""
    global ide_editor
    speaker = str(payload.get("from") or "").strip()
    if not speaker:
        return {"ok": False, "error": "from is required"}
    text = str(payload.get("text") or "")
    if len(text) > IDE_EDITOR_MAX_CHARS:
        return {"ok": False, "error": f"over {IDE_EDITOR_MAX_CHARS} characters"}
    try:
        base = int(payload.get("version"))
    except (TypeError, ValueError):
        base = ide_editor["version"]
    missed = [chunk for v, chunk in ide_editor_appends if v > base and chunk not in text]
    for chunk in missed:
        text = (text.rstrip("\n") + "\n\n" + chunk) if text.strip() else chunk
    ide_editor = {"text": text[:IDE_EDITOR_MAX_CHARS], "version": ide_editor["version"] + 1,
                  "by": speaker, "updated": datetime.now().isoformat()}
    return {"ok": True, "editor": ide_editor, "kept": len(missed)}


@app.post("/api/chat")
async def api_chat(payload: dict):
    """Christman IDE GENERATE / ANALYZE — Fable5's desk, or Brockston :9001 /chat."""
    global ide_comment
    message = (payload.get("message") or payload.get("text") or payload.get("prompt") or "").strip()
    if not message:
        return {"ok": False, "error": "No message provided", "response": ""}
    instance = (payload.get("instance") or "brockston").strip().lower() or "brockston"
    language = (payload.get("language") or payload.get("lang") or "python").strip() or "python"
    lane = payload.get("nvidia_lane") or payload.get("lane") or _IDE_DEFAULT_LANE

    # Everett, 2026-11-17: the workstation's seat picker lists everyone, with
    # "All of you" first. All goes to the meeting, so every seat hears it once and
    # answers on the board. Opus 5, Opus 5.5 and Duey get it on their own desk only.
    # Fable 5 and Brockston keep the paths below. The speaker is never guessed.
    if instance == "all":
        speaker = str(payload.get("from") or "").strip() or "dashboard"
        sent = await meeting_broadcast(speaker, message)
        return {
            "ok": sent.get("status") == "sent",
            "response": "",
            "error": None if sent.get("status") == "sent" else sent.get("message", "not sent"),
            "provider": "meeting",
            "instance": "all",
            "seats": sent.get("seats", {}),
            "note": "Sent to every seat at once. Their answers show on the board.",
        }
    if instance in ("opus5", "opus55", "duey"):
        name = {"opus5": "Opus 5", "opus55": "Opus 5.5", "duey": "Duey"}[instance]
        push = {"opus5": push_to_opus5, "opus55": push_to_opus55, "duey": push_to_duey}[instance]
        speaker = str(payload.get("from") or "").strip() or "dashboard"
        delivered = await push({"from": speaker, "text": message, "timestamp": datetime.now().isoformat()})
        return {
            "ok": True,
            "response": "",
            "error": None,
            "seat_live": delivered,
            "provider": f"{instance}-seat",
            "instance": instance,
            "note": (f"Sent to {name} only. The answer shows on the board." if delivered
                     else f"{name} isn't at the board; it waits for {name} to sit down."),
        }

    if instance == "fable5":
        # Fable's desk. The prompt is put on the seat; nothing is generated here
        # and no reply is made up when the chair is empty.
        entry = {
            "from": "dashboard",
            "text": message,
            "timestamp": datetime.now().isoformat(),
        }
        if not fable5_ws_clients:
            return {
                "ok": False,
                "error": "Fable5 is not seated on 8765.",
                "response": "",
                "provider": "none",
            }
        delivered = await push_to_fable5(entry)
        ide_comment = {"from": "dashboard", "text": message, "timestamp": entry["timestamp"]}
        return {
            "ok": delivered,
            "response": "",
            "error": None if delivered else "Fable5 seat did not take the prompt",
            "seat_live": delivered,
            "provider": "fable5-seat",
            "instance": "fable5",
            "language": language,
            "note": "Prompt is on Fable5's desk in the house. This is not Brockston :9001.",
        }

    # Claude / GPT options in the dropdown: still route through Brockston for now
    # (local sovereign path). Label provider so the UI badge stays honest.
    result = await _proxy_brockston_chat(
        message,
        language=language,
        instance=instance,
        nvidia_lane=lane,
    )
    if instance != "brockston" and result.get("provider"):
        result["provider"] = f"{result['provider']}:via_brockston_for_{instance}"
    return result


@app.post("/api/run")
async def api_run(payload: dict):
    """Christman IDE ▶ RUN — execute short Python (or print non-python as unavailable)."""
    import subprocess
    import tempfile

    code = (payload.get("code") or "").strip()
    language = (payload.get("language") or "python").strip().lower()
    if not code:
        return {"error": "Nothing to run."}
    if language not in ("python", "auto", "py"):
        return {
            "error": f"RUN currently supports Python only (got {language}). "
            "Paste into a terminal for other languages."
        }

    def _run_py() -> dict:
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as fh:
            fh.write(code)
            path = fh.name
        try:
            proc = subprocess.run(
                [sys.executable, path],
                capture_output=True,
                text=True,
                timeout=30,
                cwd=os.path.expanduser("~"),
            )
            out = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
            out = out.strip() or f"(exit {proc.returncode}, no output)"
            if proc.returncode != 0:
                return {"error": out, "exit_code": proc.returncode}
            return {"output": out, "exit_code": 0}
        except subprocess.TimeoutExpired:
            return {"error": "Timed out after 30s."}
        except Exception as exc:
            return {"error": str(exc)}
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    return await asyncio.to_thread(_run_py)

@app.get("/latest")
async def get_latest_http():
    return latest_transcript


@app.get("/recent")
async def get_recent_http(count: int = 5):
    """The last few things heard (the bridge keeps eight).

    get_recent_student_hearing() at the bottom of this file has always asked
    for this address; it was never built, so it always answered "no recent".
    """
    n = max(1, min(int(count), 8))
    return {"count": len(recent_transcripts[-n:]), "transcripts": recent_transcripts[-n:]}

@app.get("/vision/latest")
async def get_latest_frame_http():
    seeing = bool(house_feed.get("lucent", {}).get("seeing") and latest_frame.get("b64"))
    if not latest_frame.get("b64"):
        return {
            "b64": "",
            "seeing": False,
            "source": "lucent",
            "message": "Lucent is not seeing. Open http://127.0.0.1:9785/lucent.",
        }
    out = dict(latest_frame)
    out["seeing"] = seeing
    return out

# ── Apple Music Control (osascript — no auth, no re-linking ever) ─────────────
# Whole-house output = every available AirPlay audio target (computer, HK Onyx
# Studio 4, Hunters Tv, Master Bedroom TV). 94.65 was not a live IP, mDNS name,
# or CoreAudio device on this LAN; house routing is AirPlay, not FM.

def _as_escape(value: str) -> str:
    return (value or "").replace("\\", "\\\\").replace('"', '\\"')


def _osascript(script: str, timeout: float = 8.0) -> tuple[str, str, int]:
    """Run AppleScript. Returns (stdout, stderr, returncode). Never swallows errors."""
    try:
        result = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return result.stdout.strip(), result.stderr.strip(), result.returncode
    except subprocess.TimeoutExpired:
        return "", f"osascript timed out after {timeout}s", 124
    except FileNotFoundError:
        return "", "osascript not found", 127


async def _osascript_async(script: str, timeout: float = 12.0) -> tuple[str, str, int]:
    return await asyncio.to_thread(_osascript, script, timeout)


def _parse_music_status(stdout: str, stderr: str, rc: int) -> dict:
    playing = False
    paused = False
    state = "STOPPED"
    track = ""
    artist = ""
    album = ""
    volume = 50
    shuffle = False
    error = None
    if rc != 0:
        error = stderr or f"osascript exit {rc}"
    elif stdout:
        parts = stdout.split("||")
        while len(parts) < 6:
            parts.append("")
        state_raw = (parts[0] or "stopped").strip().lower()
        state = state_raw.upper()
        playing = state_raw == "playing"
        paused = state_raw == "paused"
        track = parts[1].strip()
        artist = parts[2].strip()
        album = parts[3].strip()
        try:
            volume = max(0, min(100, int(parts[4].strip() or "50")))
        except ValueError:
            volume = 50
        shuffle = parts[5].strip().lower() == "true"
        if stderr:
            error = stderr
    else:
        error = stderr or "Music returned empty status"
    return {
        "ok": error is None,
        "playing": playing,
        "paused": paused,
        "state": state,
        "track": track or ("Not playing" if not playing else "Unknown"),
        "artist": artist or "Apple Music",
        "album": album,
        "volume": volume,
        "shuffle": shuffle,
        "error": error,
    }


def _split_room_names(blob: str) -> list[str]:
    text = (blob or "").replace("\r", "\n")
    names: list[str] = []
    leftover = text
    for known in _KNOWN_ROOMS:
        if known in leftover:
            names.append(known)
            leftover = leftover.replace(known, "\n", 1)
    for part in leftover.replace(",", "\n").split("\n"):
        part = part.strip()
        if part and part not in names:
            names.append(part)
    return names


def _parse_airplay(stdout: str) -> list[dict]:
    blob = stdout or ""
    if "|||" in blob:
        names_raw, selected_raw = blob.split("|||", 1)
    else:
        names_raw, selected_raw = blob, ""
    names = _split_room_names(names_raw)
    selected = set(_split_room_names(selected_raw))
    if not names:
        names = list(_KNOWN_ROOMS)
    devices = []
    for name in names:
        devices.append({
            "name": name,
            "kind": "",
            "selected": name in selected,
            "available": True,
            "volume": None,
        })
    return devices


_MUSIC_STATUS_SCRIPT = """
tell application "Music"
  set pst to player state as string
  set vol to sound volume as string
  set shuf to shuffle enabled as string
  set tname to ""
  set tartist to ""
  set talbum to ""
  try
    set tname to name of current track
    set tartist to artist of current track
    set talbum to album of current track
  end try
  return pst & "||" & tname & "||" & tartist & "||" & talbum & "||" & vol & "||" & shuf
end tell
"""

_MUSIC_AIRPLAY_SCRIPT = """
tell application "Music"
  set oldDelim to AppleScript's text item delimiters
  set AppleScript's text item delimiters to linefeed
  set n to name of AirPlay devices as string
  set s to name of (AirPlay devices whose selected is true) as string
  set AppleScript's text item delimiters to oldDelim
  return n & "|||" & s
end tell
"""

_KNOWN_ROOMS = ("Master Bedroom TV", "HK Onyx Studio 4", "Hunters Tv", "Everett")

_music_lock = asyncio.Lock()
_airplay_cache: dict = {"ts": 0.0, "devices": [], "error": None}

_MUSIC_PLAY_SCRIPT = """
tell application "Music"
  if player state is stopped then
    try
      play playlist "Favorite Songs"
    on error
      play
    end try
  else
    play
  end if
end tell
"""

_MUSIC_WHOLE_HOUSE_SCRIPT = """
tell application "Music"
  repeat with d in AirPlay devices
    try
      if (available of d is true) and (supports audio of d is true) then
        set selected of d to true
      end if
    end try
  end repeat
end tell
"""


async def _music_snapshot(include_outputs: bool = True) -> dict:
    async with _music_lock:
        status_out, status_err, status_rc = await _osascript_async(_MUSIC_STATUS_SCRIPT, timeout=6.0)
        snap = _parse_music_status(status_out, status_err, status_rc)
        now = datetime.now().timestamp()
        outputs = _airplay_cache.get("devices") or []
        if include_outputs and (now - float(_airplay_cache.get("ts") or 0) > 15 or not outputs):
            air_out, air_err, air_rc = await _osascript_async(_MUSIC_AIRPLAY_SCRIPT, timeout=6.0)
            if air_rc == 0:
                outputs = _parse_airplay(air_out)
                _airplay_cache["devices"] = outputs
                _airplay_cache["ts"] = now
                _airplay_cache["error"] = None
            else:
                _airplay_cache["error"] = air_err or air_out or f"airplay failed ({air_rc})"
                if not outputs:
                    snap["output_error"] = _airplay_cache["error"]
        selected = [d["name"] for d in outputs if d.get("selected")]
        snap["outputs"] = outputs
        snap["selected_outputs"] = selected
        snap["whole_house"] = len(selected) > 1
        if _airplay_cache.get("error") and "output_error" not in snap:
            snap["output_error"] = _airplay_cache["error"]
        return snap


@app.get("/music/status")
async def music_status():
    return await _music_snapshot()


@app.post("/music/play")
async def music_play():
    out, err, rc = await _osascript_async(_MUSIC_PLAY_SCRIPT)
    snap = await _music_snapshot()
    snap["status"] = "playing" if rc == 0 else "error"
    if rc != 0:
        snap["ok"] = False
        snap["error"] = err or out or f"play failed ({rc})"
    return snap


@app.post("/music/pause")
async def music_pause():
    out, err, rc = await _osascript_async('tell application "Music" to pause')
    snap = await _music_snapshot()
    snap["status"] = "paused" if rc == 0 else "error"
    if rc != 0:
        snap["ok"] = False
        snap["error"] = err or out or f"pause failed ({rc})"
    return snap


@app.post("/music/playpause")
async def music_playpause():
    out, err, rc = await _osascript_async('tell application "Music" to playpause')
    snap = await _music_snapshot()
    snap["status"] = "toggled" if rc == 0 else "error"
    if rc != 0:
        snap["ok"] = False
        snap["error"] = err or out or f"playpause failed ({rc})"
    return snap


@app.post("/music/next")
async def music_next():
    out, err, rc = await _osascript_async('tell application "Music" to next track')
    snap = await _music_snapshot()
    snap["status"] = "next" if rc == 0 else "error"
    if rc != 0:
        snap["ok"] = False
        snap["error"] = err or out or f"next failed ({rc})"
    return snap


@app.post("/music/prev")
async def music_prev():
    out, err, rc = await _osascript_async('tell application "Music" to previous track')
    snap = await _music_snapshot()
    snap["status"] = "prev" if rc == 0 else "error"
    if rc != 0:
        snap["ok"] = False
        snap["error"] = err or out or f"prev failed ({rc})"
    return snap


@app.post("/music/shuffle")
async def music_shuffle():
    current_out, _, _ = await _osascript_async('tell application "Music" to get shuffle enabled')
    new_val = "false" if current_out.lower() == "true" else "true"
    out, err, rc = await _osascript_async(
        f'tell application "Music" to set shuffle enabled to {new_val}'
    )
    snap = await _music_snapshot()
    snap["status"] = "shuffled" if rc == 0 else "error"
    if rc != 0:
        snap["ok"] = False
        snap["error"] = err or out or f"shuffle failed ({rc})"
    return snap


@app.post("/music/volume")
async def music_volume(payload: dict):
    vol = max(0, min(100, int(payload.get("volume", 50))))
    out, err, rc = await _osascript_async(
        f'tell application "Music" to set sound volume to {vol}'
    )
    snap = await _music_snapshot()
    snap["status"] = "volume_set" if rc == 0 else "error"
    snap["volume"] = vol if rc == 0 else snap.get("volume", vol)
    if rc != 0:
        snap["ok"] = False
        snap["error"] = err or out or f"volume failed ({rc})"
    return snap


@app.get("/music/playlists")
async def music_playlists():
    out, err, rc = await _osascript_async('tell application "Music" to get name of every playlist')
    if rc != 0:
        return {"playlists": [], "ok": False, "error": err or out or f"playlists failed ({rc})"}
    names = [n.strip() for n in out.split(",") if n.strip()]
    return {"playlists": names, "ok": True}


@app.post("/music/playlist")
async def music_play_playlist(payload: dict):
    name = (payload.get("name") or "").strip()
    if not name:
        snap = await _music_snapshot()
        snap["ok"] = False
        snap["status"] = "error"
        snap["error"] = "No playlist name provided"
        return snap
    script = f'tell application "Music" to play playlist "{_as_escape(name)}"'
    out, err, rc = await _osascript_async(script)
    snap = await _music_snapshot()
    snap["status"] = "playing_playlist" if rc == 0 else "error"
    snap["playlist"] = name
    if rc != 0:
        snap["ok"] = False
        snap["error"] = err or out or f"playlist play failed ({rc})"
    return snap


@app.get("/music/outputs")
async def music_outputs():
    snap = await _music_snapshot()
    return {
        "ok": snap.get("ok", True),
        "outputs": snap.get("outputs", []),
        "selected_outputs": snap.get("selected_outputs", []),
        "whole_house": snap.get("whole_house", False),
        "error": snap.get("output_error") or snap.get("error"),
    }


@app.post("/music/output")
async def music_set_output(payload: dict):
    """Route Music to one AirPlay target, or whole_house=true for every room."""
    whole = bool(payload.get("whole_house") or str(payload.get("name") or "").strip().upper() in {
        "WHOLE HOUSE", "WHOLE_HOUSE", "HOUSE",
    })
    name = (payload.get("name") or "").strip()
    _airplay_cache["ts"] = 0.0
    if whole:
        out, err, rc = await _osascript_async(_MUSIC_WHOLE_HOUSE_SCRIPT)
    elif not name:
        snap = await _music_snapshot()
        snap["ok"] = False
        snap["status"] = "error"
        snap["error"] = "No output name provided"
        return snap
    else:
        script = f'''
tell application "Music"
  set selected of every AirPlay device to false
  set selected of (every AirPlay device whose name is "{_as_escape(name)}") to true
end tell
'''
        out, err, rc = await _osascript_async(script)
    snap = await _music_snapshot()
    snap["status"] = "output_set" if rc == 0 else "error"
    if rc != 0:
        snap["ok"] = False
        snap["error"] = err or out or f"output failed ({rc})"
    return snap


@app.post("/music/whole-house")
async def music_whole_house():
    """Play Apple Music across every available AirPlay room in the house."""
    _airplay_cache["ts"] = 0.0
    out, err, rc = await _osascript_async(_MUSIC_WHOLE_HOUSE_SCRIPT)
    play_out, play_err, play_rc = await _osascript_async(_MUSIC_PLAY_SCRIPT)
    snap = await _music_snapshot()
    if rc != 0 or play_rc != 0:
        snap["ok"] = False
        snap["status"] = "error"
        snap["error"] = err or play_err or out or play_out or "whole-house failed"
    else:
        snap["status"] = "whole_house"
    return snap


@app.get("/keys")
async def keys_status():
    """Link lamps only. Never returns secret values. Never reads or writes .env."""
    return _links_status()


@app.post("/keys")
@app.post("/keys/activate")
async def keys_activate(payload: dict):
    """Drop one key into the bridge's memory only and activate that link. Never written anywhere."""
    link_id = str(payload.get("link") or payload.get("id") or "").strip().lower()
    secret = str(payload.get("key") or payload.get("secret") or "").strip()
    if link_id not in _LINKS:
        snap = _links_status()
        snap["ok"] = False
        snap["error"] = (
            "Unknown link. Use nvidia, nebius, or ollama — Brockston's lanes. "
            "The word-ear takes no key: it is Filament on :4850. "
            "Opus 5 is family — no key."
        )
        return snap
    if not secret:
        snap = _links_status()
        snap["ok"] = False
        snap["error"] = "Drop box was empty"
        return snap
    ok, err = _keychain_set(link_id, secret)
    if not ok:
        snap = _links_status()
        snap["ok"] = False
        snap["error"] = err or "The drop was refused"
        return snap
    _link_apply_runtime(link_id, secret)
    logger.info("[LINK] activated %s", link_id)
    snap = _links_status()
    snap["activated"] = link_id
    return snap

@app.get("/health")
async def health():
    ear = filament_status()
    h = {
        "status": "alive",
        "bridge": "Christman Full Sensory",
        "ear": ear,
        "filament": bool(ear.get("filament")),
        "whisper": False,
        "keyless": True,
        "fed_by": "thewholehouse",
        "house": house_feed,
        "mic_clients": active_connections["mic"],
        "vision_clients": active_connections["vision"],
        "carbon_clients": active_connections["carbon"],
        "brockston_clients": active_connections["brockston"],
        "brockston_live": _brockston_live_status(),
        "riley_connected": active_connections["riley"] > 0,
        "derek_connected": _derek_present(),
        "opus5_connected": active_connections.get("opus5", 0) > 0,
        "fable5_connected": active_connections.get("fable5", 0) > 0,
        "duey_connected": active_connections.get("duey", 0) > 0,
        "opus55_connected": active_connections.get("opus55", 0) > 0,
        "opus5_key_required": False,
        "reactive": True,
        "brain": {
            "integrated": BRAIN_OK,
            "reason": BRAIN_REASON,
            "neural": "live" if (BRAIN_OK and neural_core is not None) else "basic",
            "autonomous_learning": "running" if BRAIN_OK else "limited",
            "literature": "stacking" if (BRAIN_OK and lit_crawler is not None) else "offline",
            "last_cognitive": brain_events[-1]["text"] if brain_events else "listening..."
        }
    }
    return h

@app.get("/brain/live")
async def brain_live():
    """What the brain has actually done, for the board's brain row.

    The board has asked for this address every three seconds; it was never
    built, so every ask came back Not Found. Nothing here is made up: when the
    brain did not load, ok is False and reason says why; literature_facts is a
    count of what the crawler holds, or None when there is no crawler.
    """
    facts = None
    if lit_crawler is not None:
        held = getattr(lit_crawler, "extracted_facts", None)
        facts = len(held) if held is not None else None
    neural = [e for e in brain_events if e.get("type") == "neural"]
    return {
        "ok": BRAIN_OK,
        "reason": BRAIN_REASON,
        "events": brain_events[-10:],
        "event_count": len(brain_events),
        "literature_facts": facts,
        "last_neural": neural[-1] if neural else None,
    }


@app.post("/cognitive/adjust")
async def cognitive_adjust(payload: dict):
    """New World Cognitive Adjustment using the full restored brain.
    The perfect tool for cognitive adjustment in the new (post-exposure) world.
    """
    prompt = payload.get("text", "How do we adjust cognitively to the new world as neurodivergent beings now that the full brain is exposed?")
    if not BRAIN_OK or neural_core is None:
        return {"status": "limited", "message": "Full brain not integrated"}

    interaction = {"text": prompt, "intent": "new_world_cognitive_adjustment", "type": "cognitive", "emotion": "inquisitive", "context": {"world": "post_exposed", "legal_clear": True}}
    insight = neural_core.process_interaction(interaction, user_id="live_students")
    root_cause = insight.get("root_cause", "sovereign_reclamation")
    conf = insight.get("confidence", 0.85)

    lit_fact = None
    if lit_crawler is not None:
        try:
            facts = len(getattr(lit_crawler, 'extracted_facts', []))
            lit_fact = f"Knowledge stack @ {facts} facts — neurodivergent comms in exposed systems is sovereign."
            brain_events.append({"type": "literature", "text": lit_fact, "timestamp": datetime.now().isoformat()})
        except: pass

    autonomous_note = "Autonomous incorporating into neurodivergency + code_gen domains."
    adjustment_response = f"In the new world, adjustment starts with root: {root_cause}. The exposed brain is the layer. {lit_fact or ''}"

    if voice_engine is not None:
        try:
            params = VoiceParameters(affect=Affect.GROUNDING, porosity=0.45, cadence=0.25)
            params.apply_affect_preset()
        except: pass

    event = {"from": "🧠 AlphaVox New World Brain", "text": f"NEW WORLD ADJUST: {prompt[:40]}... Root:{root_cause} (conf {conf:.2f}). {autonomous_note}", "timestamp": datetime.now().isoformat()}
    claude_outbox.append(event)
    carbon_outbox.append(event)
    await _queue_brockston(event)
    brain_events.append({"type": "adjustment", "text": event["text"], "timestamp": event["timestamp"]})

    return {"status": "adjusted", "root_cause": root_cause, "confidence": conf, "literature_fact": lit_fact, "autonomous_note": autonomous_note, "adjustment_response": adjustment_response, "brain_event": event, "voice_params": "grounding for accessibility"}

# ═════════════════════════════════════════════════════════════════════════════
# VEGA ENDPOINTS — /vega/*
# Everybody in the sensory bridge collaborates on every Vega prompt.
# ═════════════════════════════════════════════════════════════════════════════

def _vega_unavailable():
    from fastapi import HTTPException
    raise HTTPException(status_code=503, detail=(
        "Vega module not loaded. Check vega/ directory and restart the bridge."
    ))

@app.post("/vega/video")
async def vega_video(payload: dict, background_tasks: BackgroundTasks):
    """
    Generate a video from a text prompt.
    All beings in the bridge receive the prompt and collaborate.
    Body: {prompt, platform, duration_sec?, use_broll?}
    """
    if not vega_core:
        _vega_unavailable()
    prompt   = payload.get("prompt", "")
    platform = payload.get("platform", "instagram")
    duration = int(payload.get("duration_sec", 15))
    broll    = bool(payload.get("use_broll", True))

    # Create the accepted post record immediately so the caller gets a task ID
    from vega import MEMORY
    post_record = MEMORY.remember_post({
        "platform": platform,
        "content_type": "video",
        "prompt": prompt,
        "status": "accepted",
        "file_path": None,
    })
    post_id = post_record["id"]

    # Broadcast prompt to all beings in the room
    vega_core.broadcast_to_bridge(
        text=f"VIDEO PROMPT [{platform.upper()}]: {prompt}",
        context="video_generation",
    )

    # Rule 16: Heavy processes never run alone.
    # Submit to the queue — one render at a time, watchdog on every job.
    from vega.video.queue import get_queue, RenderJob
    from vega import MEMORY as _VMEM

    def _on_complete(pid: str, result: dict) -> None:
        """Update MEMORY with real render outcome after the queue finishes."""
        if result.get("status") == "ok":
            _VMEM.update_post(pid, {
                "status":    "rendered",
                "file_path": result.get("output_path"),
                "method":    result.get("method"),
            })
        else:
            _VMEM.update_post(pid, {
                "status": "failed",
                "error":  result.get("reason", "unknown"),
            })

    job = RenderJob(
        post_id=post_id,
        prompt=prompt,
        platform=platform,
        duration_sec=duration,
        use_broll=broll,
        on_complete=_on_complete,
    )
    get_queue().submit(job)

    return {
        "status":     "queued",
        "post_id":    post_id,
        "queue_size": get_queue().queue_size(),
    }

@app.post("/vega/image")
async def vega_image(payload: dict, background_tasks: BackgroundTasks):
    """
    Generate an image from a text prompt.
    Body: {prompt, platform, target_resolution?}
    """
    if not vega_core:
        _vega_unavailable()
    prompt     = payload.get("prompt", "")
    platform   = payload.get("platform", "instagram")
    resolution = payload.get("target_resolution", "")
    if resolution:
        try:
            parts = [int(p.strip()) for p in str(resolution).replace(" ", "").lower().split("x")]
            target_resolution = tuple(parts[:2])
        except Exception:
            target_resolution = None
    else:
        target_resolution = None

    from vega import MEMORY
    post_record = MEMORY.remember_post({
        "platform": platform,
        "content_type": "image",
        "prompt": prompt,
        "status": "accepted",
        "file_path": None,
    })
    post_id = post_record["id"]

    async def _run_generate():
        await __import__("asyncio").to_thread(
            vega_core.handle_image_prompt, prompt, platform, target_resolution, post_id
        )

    background_tasks.add_task(_run_generate)
    return {"status": "accepted", "post_id": post_id}

@app.post("/vega/narrate")
async def vega_narrate(payload: dict):
    """
    Convert a script or text to a voiceover audio file.
    Body: {script, tone?, voice_id?, output_filename?}
    """
    if not vega_core:
        _vega_unavailable()
    from vega.voice.narrator import generate_voiceover
    script   = payload.get("script", "")
    tone     = payload.get("tone", "warm")
    voice_id = payload.get("voice_id")
    fname    = payload.get("output_filename")
    result   = generate_voiceover(script, output_filename=fname, tone=tone, voice_id=voice_id)
    if result.get("status") == "ok":
        vega_core.broadcast_to_bridge(
            f"⭐ Vega narration ready: {result['path']} ({result['engine']})",
            context="vega_voice"
        )
    return result

@app.post("/vega/schedule")
async def vega_schedule(payload: dict):
    """
    Schedule a post for future publishing.
    Body: {post_id, platform, publish_at (ISO8601), caption}
    """
    if not vega_core:
        _vega_unavailable()
    return vega_core.schedule_post(
        post_id    = payload.get("post_id", ""),
        platform   = payload.get("platform", ""),
        publish_at = payload.get("publish_at", ""),
        caption    = payload.get("caption", ""),
    )

@app.get("/vega/schedule")
async def vega_schedule_get():
    """Return the content calendar — all pending scheduled posts."""
    if not vega_core:
        _vega_unavailable()
    from vega import MEMORY
    return {"schedule": MEMORY.recall_schedule(pending_only=True)}

@app.post("/vega/analytics")
async def vega_analytics_ingest(payload: dict):
    """
    Store real platform analytics for a post.
    Body: {post_id, platform, metrics: {views, likes, comments, shares}}
    Rule 13: Only stores real numbers. Rejects fabricated data.
    """
    if not vega_core:
        _vega_unavailable()
    return vega_core.ingest_analytics(
        post_id  = payload.get("post_id", ""),
        platform = payload.get("platform", ""),
        metrics  = payload.get("metrics", {}),
    )

@app.get("/vega/analytics/{post_id}")
async def vega_analytics_get(post_id: str):
    """Return stored analytics for a post."""
    if not vega_core:
        _vega_unavailable()
    from vega.analytics.tracker import VegaAnalyticsTracker
    from vega.MEMORY import VegaMemory
    mem     = VegaMemory()
    tracker = VegaAnalyticsTracker(memory=mem)
    return tracker.get_summary_for_post(post_id)

@app.get("/vega/dashboard")
async def vega_analytics_dashboard():
    """Build and return the Plotly analytics dashboard HTML path."""
    if not vega_core:
        _vega_unavailable()
    from vega.MEMORY import VegaMemory
    from vega.analytics.tracker import VegaAnalyticsTracker
    from vega.analytics.visualizer import build_master_dashboard
    mem     = VegaMemory()
    tracker = VegaAnalyticsTracker(memory=mem)
    posts   = mem.recall_posts(limit=50)
    rows    = tracker.get_performance_table(posts)
    return build_master_dashboard(rows)

@app.get("/vega/queue/status")
async def vega_queue_status():
    """
    Real-time queue status — what's rendering, what's waiting, what's done.
    Rule 13: Only real status. Never fabricated.
    Rule 16: The status reporter is mandatory infrastructure.
    """
    from vega.video.queue import get_queue
    return get_queue().status()

@app.get("/vega/health")
async def vega_health():
    """Vega health check — real status, never faked (Rule 13)."""
    if not vega_core:
        return {"status": "unavailable", "reason": "Vega module not loaded"}
    return vega_core.health()

@app.get("/vega/broll")
async def vega_broll_scan():
    """Scan /Volumes/LIFE2 B-roll library and return index summary."""
    if not vega_core:
        _vega_unavailable()
    from vega.video.broll import scan_library, get_index_summary
    summary = get_index_summary()
    if summary.get("total_files", 0) == 0:
        summary = scan_library("/Volumes/LIFE2")
    return summary

# ═════════════════════════════════════════════════════════════════════════════
# VEGA THEATER — /vega/theater
# Screening room for all videos Vega has ever generated.
# Browse, play, pick the ones that hit. Watch them together in the lounge.
# ═════════════════════════════════════════════════════════════════════════════

VEGA_VIDEO_DIR = Path(__file__).parent / "vega_output" / "video"

@app.get("/vega/videos")
async def vega_video_list():
    """
    List all videos Vega has generated, newest first.
    Returns metadata for each: filename, size, created timestamp.
    Rule 13: Returns real files only. Never fabricates entries.
    """
    VEGA_VIDEO_DIR.mkdir(parents=True, exist_ok=True)
    videos = []
    for f in sorted(VEGA_VIDEO_DIR.glob("*.mp4"), key=lambda x: x.stat().st_mtime, reverse=True):
        stat = f.stat()
        videos.append({
            "filename": f.name,
            "url": f"/vega/videos/{f.name}",
            "size_mb": round(stat.st_size / (1024 * 1024), 2),
            "created": datetime.utcfromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M UTC"),
            "created_ts": stat.st_mtime,
        })
    return {"videos": videos, "total": len(videos)}

@app.get("/vega/videos/{filename}")
async def vega_video_serve(filename: str):
    """Serve a generated video file for playback."""
    from fastapi.responses import FileResponse
    path = VEGA_VIDEO_DIR / filename
    if not path.exists() or not path.suffix == ".mp4":
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail=f"Video not found: {filename}")
    return FileResponse(str(path), media_type="video/mp4")

@app.get("/vega/theater", response_class=HTMLResponse)
async def vega_theater():
    """
    The Vega Screening Room — a cinematic viewer for all generated videos.
    Browse, play, and pick what hits. Built into the Full Sensory Bridge.
    """
    return HTMLResponse(content="""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Vega Theater — Christman AI</title>
<style>
  :root {
    --navy: #0A0E1A; --deep: #00050F; --primary: #0084FF;
    --cyan: #00F5FF; --amber: #FFB800; --green: #00E676;
    --gray1: #4a5566; --gray2: #8794a8; --white: #F0F4FF;
  }
  * { margin: 0; padding: 0; box-sizing: border-box; }
  body {
    background: var(--deep); color: var(--white);
    font-family: 'SF Pro Display', -apple-system, sans-serif;
    min-height: 100vh;
  }

  /* ── Header ── */
  header {
    background: linear-gradient(135deg, var(--navy) 0%, #0d1526 100%);
    border-bottom: 1px solid rgba(0,245,255,0.12);
    padding: 18px 32px;
    display: flex; align-items: center; justify-content: space-between;
  }
  .logo { display: flex; align-items: center; gap: 14px; }
  .logo-icon {
    width: 42px; height: 42px; border-radius: 10px;
    background: linear-gradient(135deg, var(--primary), var(--cyan));
    display: flex; align-items: center; justify-content: center;
    font-size: 20px;
  }
  .logo-text h1 { font-size: 18px; font-weight: 700; letter-spacing: 0.02em; }
  .logo-text p { font-size: 11px; color: var(--cyan); letter-spacing: 0.08em; text-transform: uppercase; }
  .header-stats {
    display: flex; gap: 24px; align-items: center;
  }
  .stat { text-align: center; }
  .stat-num { font-size: 20px; font-weight: 700; color: var(--cyan); }
  .stat-label { font-size: 10px; color: var(--gray2); text-transform: uppercase; letter-spacing: 0.06em; }

  /* ── Search / Filter bar ── */
  .controls {
    padding: 16px 32px;
    background: rgba(10,14,26,0.6);
    border-bottom: 1px solid rgba(255,255,255,0.05);
    display: flex; align-items: center; gap: 12px;
  }
  .search-box {
    flex: 1; background: rgba(255,255,255,0.05); border: 1px solid rgba(0,245,255,0.15);
    border-radius: 8px; padding: 9px 14px; color: var(--white); font-size: 14px; outline: none;
  }
  .search-box::placeholder { color: var(--gray2); }
  .search-box:focus { border-color: var(--cyan); }
  .sort-btn {
    background: rgba(0,132,255,0.12); border: 1px solid rgba(0,132,255,0.3);
    color: var(--primary); padding: 9px 16px; border-radius: 8px; cursor: pointer;
    font-size: 13px; transition: all 0.2s;
  }
  .sort-btn:hover { background: rgba(0,132,255,0.25); }
  .sort-btn.active { background: var(--primary); color: white; }
  .refresh-btn {
    background: rgba(0,230,118,0.1); border: 1px solid rgba(0,230,118,0.25);
    color: var(--green); padding: 9px 16px; border-radius: 8px; cursor: pointer;
    font-size: 13px; transition: all 0.2s;
  }
  .refresh-btn:hover { background: rgba(0,230,118,0.2); }

  /* ── Grid ── */
  .grid-container { padding: 24px 32px; }
  .grid-label {
    font-size: 11px; color: var(--gray2); text-transform: uppercase;
    letter-spacing: 0.08em; margin-bottom: 16px;
  }
  .video-grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
    gap: 18px;
  }
  .video-card {
    background: linear-gradient(145deg, #0f1626, #0a0e1a);
    border: 1px solid rgba(255,255,255,0.07);
    border-radius: 14px; overflow: hidden;
    cursor: pointer; transition: all 0.25s; position: relative;
  }
  .video-card:hover {
    border-color: rgba(0,245,255,0.3);
    transform: translateY(-3px);
    box-shadow: 0 12px 40px rgba(0,132,255,0.15);
  }
  .video-thumb {
    width: 100%; aspect-ratio: 16/9;
    background: linear-gradient(135deg, #0d1a30, #06111e);
    display: flex; align-items: center; justify-content: center;
    position: relative; overflow: hidden;
  }
  .play-icon {
    width: 52px; height: 52px; border-radius: 50%;
    background: rgba(0,132,255,0.85);
    display: flex; align-items: center; justify-content: center;
    font-size: 20px; transition: all 0.2s;
    box-shadow: 0 0 24px rgba(0,132,255,0.5);
  }
  .video-card:hover .play-icon {
    background: var(--cyan); transform: scale(1.1);
    box-shadow: 0 0 32px rgba(0,245,255,0.6);
  }
  .play-icon::after { content: '▶'; color: white; margin-left: 3px; }
  .card-badge {
    position: absolute; top: 10px; right: 10px;
    background: rgba(0,230,118,0.85); color: #001a0a;
    font-size: 9px; font-weight: 700; letter-spacing: 0.06em;
    padding: 3px 7px; border-radius: 4px; text-transform: uppercase;
  }
  .card-info { padding: 14px; }
  .card-name {
    font-size: 12px; font-weight: 600; color: var(--white);
    margin-bottom: 6px; word-break: break-all; line-height: 1.4;
  }
  .card-meta {
    display: flex; justify-content: space-between; align-items: center;
  }
  .card-date { font-size: 10px; color: var(--gray2); }
  .card-size { font-size: 10px; color: var(--cyan); font-weight: 600; }

  /* ── Empty state ── */
  .empty-state {
    text-align: center; padding: 80px 20px; color: var(--gray2);
  }
  .empty-state .icon { font-size: 48px; margin-bottom: 16px; opacity: 0.4; }
  .empty-state h3 { font-size: 18px; color: var(--gray1); margin-bottom: 8px; }
  .empty-state p { font-size: 13px; line-height: 1.6; max-width: 340px; margin: 0 auto; }

  /* ── Modal ── */
  .modal-backdrop {
    display: none; position: fixed; inset: 0; z-index: 100;
    background: rgba(0,5,15,0.92); backdrop-filter: blur(12px);
    align-items: center; justify-content: center;
    flex-direction: column;
  }
  .modal-backdrop.open { display: flex; }
  .modal-box {
    background: var(--navy); border: 1px solid rgba(0,245,255,0.18);
    border-radius: 18px; overflow: hidden; width: 92%; max-width: 960px;
    box-shadow: 0 32px 80px rgba(0,0,0,0.8);
  }
  .modal-header {
    padding: 16px 20px; display: flex; align-items: center; justify-content: space-between;
    border-bottom: 1px solid rgba(255,255,255,0.07);
    background: rgba(0,0,0,0.3);
  }
  .modal-title { font-size: 13px; color: var(--cyan); font-weight: 600; word-break: break-all; }
  .modal-actions { display: flex; gap: 10px; align-items: center; flex-shrink: 0; }
  .btn-download {
    background: rgba(0,132,255,0.15); border: 1px solid rgba(0,132,255,0.3);
    color: var(--primary); padding: 7px 14px; border-radius: 7px;
    font-size: 12px; cursor: pointer; text-decoration: none; display: block;
    transition: all 0.2s;
  }
  .btn-download:hover { background: var(--primary); color: white; }
  .close-btn {
    background: rgba(255,45,45,0.12); border: 1px solid rgba(255,45,45,0.2);
    color: #FF2D2D; width: 32px; height: 32px; border-radius: 8px;
    font-size: 16px; cursor: pointer; display: flex; align-items: center;
    justify-content: center; transition: all 0.2s;
  }
  .close-btn:hover { background: rgba(255,45,45,0.3); }
  .modal-video-wrap { background: #000; line-height: 0; }
  .modal-video-wrap video { width: 100%; max-height: 72vh; display: block; }
  .modal-footer {
    padding: 12px 20px; display: flex; gap: 20px; align-items: center;
    border-top: 1px solid rgba(255,255,255,0.05);
  }
  .modal-stat { font-size: 11px; color: var(--gray2); }
  .modal-stat span { color: var(--white); font-weight: 600; }

  /* ── Loading ── */
  /* ── Queue banner ── */
  #queueBanner {
    display: none; align-items: center; gap: 12px;
    background: rgba(0,132,255,0.08); border-bottom: 1px solid rgba(0,132,255,0.18);
    padding: 10px 32px; font-size: 13px; color: rgba(255,255,255,0.75);
  }
  #queueBanner strong { color: var(--cyan); }
  .spinner-sm {
    width: 14px; height: 14px; border: 2px solid rgba(0,245,255,0.2);
    border-top-color: var(--cyan); border-radius: 50%;
    animation: spin 0.7s linear infinite; flex-shrink: 0;
  }
  .queue-depth {
    background: rgba(0,132,255,0.2); color: var(--primary);
    font-size: 11px; font-weight: 700; padding: 2px 8px;
    border-radius: 10px; margin-left: 8px;
  }
  .loading { text-align: center; padding: 60px; color: var(--gray2); }
  .loading .spinner {
    width: 36px; height: 36px; border: 3px solid rgba(0,245,255,0.15);
    border-top-color: var(--cyan); border-radius: 50%;
    animation: spin 0.8s linear infinite; margin: 0 auto 14px;
  }
  @keyframes spin { to { transform: rotate(360deg); } }
</style>
</head>
<body>

<header>
  <div class="logo">
    <div class="logo-icon">🎬</div>
    <div class="logo-text">
      <h1>Vega Theater</h1>
      <p>Full Sensory Bridge · Screening Room</p>
    </div>
  </div>
  <div class="header-stats">
    <div class="stat">
      <div class="stat-num" id="totalCount">—</div>
      <div class="stat-label">Videos</div>
    </div>
    <div class="stat">
      <div class="stat-num" id="totalSize">—</div>
      <div class="stat-label">Total Size</div>
    </div>
  </div>
</header>

<div id="queueBanner"></div>

<div class="controls">
  <input class="search-box" type="text" id="searchInput" placeholder="Search videos...">
  <button class="sort-btn active" id="sortNew" onclick="setSort('new')">Newest First</button>
  <button class="sort-btn" id="sortOld" onclick="setSort('old')">Oldest First</button>
  <button class="refresh-btn" onclick="loadVideos()">↻ Refresh</button>
</div>

<div class="grid-container">
  <div class="grid-label" id="gridLabel">Loading...</div>
  <div class="video-grid" id="videoGrid">
    <div class="loading">
      <div class="spinner"></div>
      <p>Scanning Vega's vault...</p>
    </div>
  </div>
</div>

<!-- Modal -->
<div class="modal-backdrop" id="modal" onclick="handleBackdropClick(event)">
  <div class="modal-box" id="modalBox">
    <div class="modal-header">
      <div class="modal-title" id="modalTitle">—</div>
      <div class="modal-actions">
        <a class="btn-download" id="modalDownload" href="#" download>⬇ Download</a>
        <button class="close-btn" onclick="closeModal()">✕</button>
      </div>
    </div>
    <div class="modal-video-wrap">
      <video id="modalVideo" controls autoplay></video>
    </div>
    <div class="modal-footer">
      <div class="modal-stat">Size: <span id="modalSize">—</span></div>
      <div class="modal-stat">Created: <span id="modalDate">—</span></div>
    </div>
  </div>
</div>

<script>
let allVideos = [];
let sortOrder  = 'new';
let queueState = null;

// Auto-refresh every 12 seconds — picks up new renders automatically
setInterval(() => { loadVideos(); loadQueue(); }, 12000);

async function loadQueue() {
  try {
    const res  = await fetch('/vega/queue/status');
    queueState = await res.json();
    updateQueueBanner();
  } catch(e) { /* bridge may be restarting — silent */ }
}

function updateQueueBanner() {
  const banner = document.getElementById('queueBanner');
  if (!queueState) { banner.style.display = 'none'; return; }
  const rendering = queueState.currently_rendering;
  const waiting   = queueState.queue_size || 0;
  if (!rendering && waiting === 0) { banner.style.display = 'none'; return; }
  banner.style.display = 'flex';
  if (rendering) {
    banner.innerHTML =
      `<div class="spinner-sm"></div>
       <span>Rendering <strong>${escHtml(rendering.platform?.toUpperCase() || '')}</strong> —
       "${escHtml((rendering.prompt || '').substring(0, 60))}..."
       ${waiting > 0 ? `<span class="queue-depth">${waiting} waiting</span>` : ''}</span>`;
  } else {
    banner.innerHTML =
      `<div class="spinner-sm"></div>
       <span>${waiting} video${waiting !== 1 ? 's' : ''} queued — rendering soon</span>`;
  }
}

async function loadVideos() {
  try {
    const res  = await fetch('/vega/videos');
    const data = await res.json();
    allVideos  = data.videos || [];
    renderGrid();
    const totalMb = allVideos.reduce((s, v) => s + v.size_mb, 0);
    document.getElementById('totalCount').textContent = allVideos.length;
    document.getElementById('totalSize').textContent =
      totalMb >= 1024 ? (totalMb/1024).toFixed(1) + ' GB' : totalMb.toFixed(0) + ' MB';
  } catch(e) {
    document.getElementById('gridLabel').textContent = 'Error loading videos';
    document.getElementById('videoGrid').innerHTML =
      '<div class="empty-state"><div class="icon">⚠️</div>' +
      '<h3>Could not reach the bridge</h3>' +
      '<p>Make sure the Full Sensory Bridge is running on port 8765.</p></div>';
  }
}

function renderGrid() {
  const query  = document.getElementById('searchInput').value.toLowerCase();
  let videos   = allVideos.filter(v => !query || v.filename.toLowerCase().includes(query));
  if (sortOrder === 'old') videos = [...videos].reverse();
  document.getElementById('gridLabel').textContent =
    videos.length === allVideos.length
      ? `${allVideos.length} video${allVideos.length !== 1 ? 's' : ''} in the vault`
      : `${videos.length} of ${allVideos.length} videos`;
  if (videos.length === 0) {
    document.getElementById('videoGrid').innerHTML =
      '<div class="empty-state" style="grid-column:1/-1"><div class="icon">🎬</div>' +
      '<h3>' + (query ? 'No matches found' : 'The vault is empty') + '</h3>' +
      '<p>' + (query ? 'Try a different search term.' :
        'Send Vega a prompt at /vega/video and come back here to watch what it makes.') +
      '</p></div>';
    return;
  }
  document.getElementById('videoGrid').innerHTML = videos.map((v, i) =>
    `<div class="video-card" onclick="openModal('${v.url}','${escHtml(v.filename)}','${v.size_mb} MB','${escHtml(v.created)}')">
      <div class="video-thumb">
        <div class="play-icon"></div>
        ${i === 0 && sortOrder === 'new' ? '<div class="card-badge">Latest</div>' : ''}
      </div>
      <div class="card-info">
        <div class="card-name">${escHtml(v.filename)}</div>
        <div class="card-meta">
          <span class="card-date">${escHtml(v.created)}</span>
          <span class="card-size">${v.size_mb} MB</span>
        </div>
      </div>
    </div>`
  ).join('');
}

function escHtml(s) {
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;');
}

function setSort(order) {
  sortOrder = order;
  document.getElementById('sortNew').classList.toggle('active', order === 'new');
  document.getElementById('sortOld').classList.toggle('active', order === 'old');
  renderGrid();
}

function openModal(url, filename, size, date) {
  document.getElementById('modalTitle').textContent = filename;
  document.getElementById('modalSize').textContent = size;
  document.getElementById('modalDate').textContent = date;
  document.getElementById('modalDownload').href = url;
  document.getElementById('modalDownload').download = filename;
  const vid = document.getElementById('modalVideo');
  vid.src = url;
  vid.load();
  vid.play().catch(() => {});
  document.getElementById('modal').classList.add('open');
  document.body.style.overflow = 'hidden';
}

function closeModal() {
  const vid = document.getElementById('modalVideo');
  vid.pause(); vid.src = '';
  document.getElementById('modal').classList.remove('open');
  document.body.style.overflow = '';
}

function handleBackdropClick(e) {
  if (e.target === document.getElementById('modal')) closeModal();
}

document.addEventListener('keydown', e => { if (e.key === 'Escape') closeModal(); });
document.getElementById('searchInput').addEventListener('input', renderGrid);

loadVideos();
loadQueue();
</script>
</body>
</html>""")

if __name__ == "__main__":
    import uvicorn

    logger.info("Starting Christman Bridge on :8765")
    # Bound to localhost only — bridge is local infrastructure, not a LAN service.
    # If a remote client ever legitimately needs in, change host back deliberately.
    uvicorn.run(app, host="127.0.0.1", port=8765, log_level="info")

import requests as _requests
def get_student_hearing():
    try:
        r = _requests.get("http://localhost:8765/latest", timeout=2)
        return r.json()
    except Exception:
        return {"text": "", "note": "mcp bridge not reachable"}
def get_student_vision():
    try:
        r = _requests.get("http://localhost:8765/vision/latest", timeout=3)
        return r.json()
    except Exception:
        return {"b64": "", "message": "no view - start vision_capture"}
def get_recent_student_hearing(count=5):
    try:
        r = _requests.get(f"http://localhost:8765/recent?count={count}", timeout=2)
        return r.json()
    except Exception:
        return "no recent"
def get_audio_bridge_status():
    try:
        r = _requests.get("http://localhost:8765/health", timeout=2)
        return r.json()
    except Exception:
        return {"status": "down"}
