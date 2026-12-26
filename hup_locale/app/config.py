"""Configurazione dell'app: legge /data/options.json (o HUP_OPTIONS per lo sviluppo)."""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from datetime import time
from zoneinfo import ZoneInfo

log = logging.getLogger("hup.config")


@dataclass
class Room:
    name: str
    camera: str
    goal: str
    motion: str | None = None
    satellite: str | None = None
    speaker: str | None = None


@dataclass
class Satellite:
    entity: str
    motion: list[str] = field(default_factory=list)


@dataclass
class Speaker:
    name: str
    entity: str


@dataclass
class Config:
    llm_provider: str
    gemini_api_key: str
    gemini_model: str
    gemini_vision_model: str
    anthropic_api_key: str
    anthropic_model: str
    assistant_name: str
    personality: str
    person_entity: str
    sleep_entity: str | None
    privacy_entity: str | None
    system_entity: str | None
    camera_power_entity: str | None
    quiet_start: time
    quiet_end: time
    tz: ZoneInfo
    rooms: list[Room]
    satellites: list[Satellite]
    feedback_script: str
    reply_pipeline: str
    notify_service: str | None
    tts_entity: str
    speaker_select: str | None
    speakers: list[Speaker]
    telegram_bot_token: str
    telegram_chat_id: str
    check_interval_minutes: int
    min_minutes_between_checks: int
    motion_cleared_minutes: int
    reminder_minutes: int
    postpone_minutes: int
    max_reminders: int
    max_open_tasks: int
    postpone_entity: str | None
    max_tasks_entity: str | None
    voice_presence_minutes: int
    voice_reply_timeout_minutes: int
    data_dir: str = "/data"
    warnings: list[str] = field(default_factory=list)  # opzioni sbagliate, mostrate nel pannello

    def room(self, name: str) -> Room | None:
        key = name.strip().lower()
        for r in self.rooms:
            if r.name.lower() == key:
                return r
        return None


def _parse_time(value: str) -> time:
    hh, mm = value.strip().split(":")[:2]
    return time(int(hh), int(mm))


def _optional(o: dict, key: str, default: str | None = None) -> str | None:
    """Entità facoltativa: vuoto o "none" la disattiva."""
    value = str(o.get(key, default) or "").strip()
    return None if value.lower() in ("", "none") else value


DEFAULTS_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.yaml")


def _shipped_rooms() -> dict[str, dict]:
    """Le stanze predefinite della versione installata (da config.yaml), per nome."""
    try:
        import yaml  # noqa: PLC0415
        with open(DEFAULTS_PATH, encoding="utf-8") as fh:
            rooms = yaml.safe_load(fh)["options"]["rooms"]
        return {r["name"].lower(): r for r in rooms}
    except Exception:  # noqa: BLE001
        return {}


def _shipped_option(key: str, default):
    try:
        import yaml  # noqa: PLC0415
        with open(DEFAULTS_PATH, encoding="utf-8") as fh:
            return yaml.safe_load(fh)["options"].get(key, default)
    except Exception:  # noqa: BLE001
        return default


def fill_room_defaults(o: dict, shipped: dict[str, dict]) -> dict:
    """Completa le stanze salvate con i campi nuovi delle versioni successive (es. altoparlanti).

    Un campo scritto dall'utente vince sempre; il valore "none" lo disattiva.
    """
    for room in o.get("rooms", []):
        base = shipped.get(str(room.get("name", "")).lower(), {})
        for key in ("motion", "satellite", "speaker"):
            if not room.get(key) and base.get(key):
                room[key] = base[key]
            if str(room.get(key, "")).lower() == "none":
                room[key] = None
    return o


def load(path: str | None = None) -> Config:
    path = path or os.environ.get("HUP_OPTIONS", "/data/options.json")
    with open(path, encoding="utf-8") as fh:
        o = json.load(fh)
    o = fill_room_defaults(o, _shipped_rooms())
    if not o.get("speakers"):
        o["speakers"] = _shipped_option("speakers", [])
    if "speaker_select" not in o:
        o["speaker_select"] = _shipped_option("speaker_select", None)
    return from_dict(o, data_dir=os.environ.get("HUP_DATA_DIR", os.path.dirname(path) or "/data"))


def from_dict(o: dict, data_dir: str = "/data") -> Config:
    warnings: list[str] = []

    def parsed(key: str, default: str, parse):
        """Un'opzione scritta male non deve impedire l'avvio: uso il predefinito e lo segnalo."""
        value = o.get(key, default)
        try:
            return parse(value)
        except (ValueError, KeyError, OSError, AttributeError):  # ZoneInfoNotFoundError è un KeyError
            warnings.append(f"Opzione {key} non valida ({value!r}): uso {default}")
            log.warning(warnings[-1])
            return parse(default)

    rooms: list[Room] = []
    for r in o.get("rooms", []):
        room = Room(name=r["name"].strip(), camera=r["camera"].strip(), goal=r.get("goal", ""),
                    motion=_optional(r, "motion"), satellite=_optional(r, "satellite"),
                    speaker=_optional(r, "speaker"))
        if any(x.name.lower() == room.name.lower() for x in rooms):
            warnings.append(f"Stanza {room.name} ripetuta: uso solo la prima")
            log.warning(warnings[-1])
            continue
        rooms.append(room)
    sats = [Satellite(entity=s["entity"], motion=list(s.get("motion") or [])) for s in o.get("satellites", [])]
    return Config(
        llm_provider=o.get("llm_provider", "gemini"),
        gemini_api_key=o.get("gemini_api_key", "") or "",
        gemini_model=o.get("gemini_model", "gemini-flash-latest"),
        gemini_vision_model=o.get("gemini_vision_model") or "gemini-flash-lite-latest",
        anthropic_api_key=o.get("anthropic_api_key", "") or "",
        anthropic_model=o.get("anthropic_model", "claude-sonnet-5-5"),
        assistant_name=o.get("assistant_name", "Hup"),
        personality=o.get("personality", "Amichevole e diretto."),
        person_entity=o.get("person_entity", "person.dario"),
        sleep_entity=_optional(o, "sleep_entity"),
        privacy_entity=_optional(o, "privacy_entity"),
        system_entity=_optional(o, "system_entity", "input_boolean.pulizie_mode"),
        camera_power_entity=_optional(o, "camera_power_entity"),
        quiet_start=parsed("quiet_hours_start", "23:30", _parse_time),
        quiet_end=parsed("quiet_hours_end", "07:00", _parse_time),
        tz=parsed("timezone", "Europe/Rome", ZoneInfo),
        rooms=rooms,
        satellites=sats,
        feedback_script=o.get("feedback_script", "script.hup_risposta"),
        reply_pipeline=o.get("reply_pipeline", "Gemini?"),
        notify_service=_optional(o, "notify_service"),
        tts_entity=o.get("tts_entity", "tts.google_ai_tts"),
        speaker_select=_optional(o, "speaker_select"),
        speakers=[Speaker(name=x["name"], entity=x["entity"]) for x in o.get("speakers", [])],
        telegram_bot_token=o.get("telegram_bot_token", "") or "",
        telegram_chat_id=str(o.get("telegram_chat_id", "") or ""),
        check_interval_minutes=int(o.get("check_interval_minutes", 30)),
        min_minutes_between_checks=int(o.get("min_minutes_between_checks", 10)),
        motion_cleared_minutes=int(o.get("motion_cleared_minutes", 3)),
        reminder_minutes=int(o.get("reminder_minutes", 30)),
        postpone_minutes=int(o.get("postpone_minutes", 20)),
        max_reminders=int(o.get("max_reminders", 1)),
        max_open_tasks=int(o.get("max_open_tasks", 1)),
        postpone_entity=_optional(o, "postpone_entity", "input_number.hup_rimanda_minuti"),
        max_tasks_entity=_optional(o, "max_tasks_entity", "input_number.hup_compiti_massimi"),
        voice_presence_minutes=int(o.get("voice_presence_minutes", 10)),
        voice_reply_timeout_minutes=int(o.get("voice_reply_timeout_minutes", 3)),
        data_dir=data_dir,
        warnings=warnings,
    )
