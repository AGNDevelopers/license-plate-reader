"""LPR plate events in the platform's unified event envelope (post-processing SCHEMA.md 1.1.0, the
format Zone Director and Scene Intelligence use; see PLATFORM_INTEGRATION.md).

One PlateTracker event (lpr_demo.py) becomes one envelope:
    plate_read           a plate was read and logged                   low,  no actions by default
    plate_watchlist_hit  the plate is on the watchlist (lpr_config)    high, voice + NX bookmark
    plate_unreadable     a vehicle was seen, plate never read clearly  low,  NX bookmark (manual check)

Pure functions: no database, no web, no files (lpr_store.py does those). Modelled on
scene-intelligence/si_events.py: same text cleaning, UUID check, ISO UTC timestamps, bookmark only
with an NX camera id, voice dropped after 120 s, escalation through the NX email rule.

`source_module` "lpr" and the plate_* reason codes are proposals: they must be added to SCHEMA.md
and the Post-Processing validator (Phase 2).
"""
import re
import unicodedata
import uuid
from datetime import datetime, timezone

SCHEMA_VERSION = "1.1.0"
SOURCE_MODULE = "lpr"

READ, WATCHLIST, UNREADABLE = "plate_read", "plate_watchlist_hit", "plate_unreadable"
REASONS = (READ, WATCHLIST, UNREADABLE)
SEVERITY = {READ: "low", WATCHLIST: "high", UNREADABLE: "low"}
DECISION = {READ: None, WATCHLIST: "violation", UNREADABLE: None}
CAPTIONS = {READ: "Plate read", WATCHLIST: "Watchlist plate", UNREADABLE: "Plate unreadable"}
VOICE_WORDS = {READ: "Vehicle", WATCHLIST: "Watchlist vehicle", UNREADABLE: "Vehicle, plate unreadable"}
# Existing tone ids (zone-director/zone_director/tones.py; Post-Processing accepts only those).
# LPR's own tones would be added there, as SI did (Phase 2, needs that repo).
TONES = {READ: "notice", WATCHLIST: "watchlist", UNREADABLE: "notice"}
SOUND_MODES = ("voice", "tone", "off")

# Agreed in PLATFORM_INTEGRATION.md: every car is a plate_read, so no bookmark / sound by default
# (volume); watchlist hits speak and bookmark; unreadable plates bookmark for a manual check.
DEFAULT_ACTIONS = {
    READ: {"sound": "off", "bookmark": False, "escalate": {"enabled": False, "recipients": [], "urgent": False}},
    WATCHLIST: {"sound": "voice", "bookmark": True, "escalate": {"enabled": False, "recipients": [], "urgent": True}},
    UNREADABLE: {"sound": "off", "bookmark": True, "escalate": {"enabled": False, "recipients": [], "urgent": False}},
}
EMAIL_GROUP_MINUTES, EMAIL_GROUP_RANGE = 15, (1, 60)
CAPTURES_KEEP_DAYS, CAPTURES_KEEP_RANGE = 30, (1, 3650)
DEFAULT_CONFIG = {
    "camera_id": None,      # NX device UUID; empty = no nx_bookmark actions (the event is still sent)
    "camera_name": "Camera",
    "camera_label": "",     # short spoken name ("Gate 1"); empty = camera_name
    "site": "",
    "watchlist": [],
    "muted": False,
    "email_group_minutes": EMAIL_GROUP_MINUTES,
    "captures_keep_days": CAPTURES_KEEP_DAYS,
    "actions": DEFAULT_ACTIONS,
}

VOICE_MAX_AGE_SEC = 120
# Bookmark window: from the first sighting minus a lead to the last sighting plus a tail. In "best"
# mode the event fires ~1 s after the car leaves, so the event time itself is too late to start from.
BOOKMARK_LEAD_MS, BOOKMARK_TAIL_MS = 2000, 2000
BOOKMARK_MIN_MS, BOOKMARK_MAX_MS = 8000, 120000
NX_ESCALATION_CAPTION = "airaFace Restricted Alert Escalation"
MAX_RECIPIENTS, MAX_ESCALATION_TEXT, GROUP_TEXT_MAX = 20, 2000, 300
WATCHLIST_MAX, PLATE_MIN, PLATE_MAX = 5000, 2, 12
_EMAIL = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}$")


# --- cleaning ------------------------------------------------------------------------------------
def _clean_text(value, limit=60, fallback="Camera"):
    """Text as it may go into speech or an NX caption: no control or invisible formatting
    characters, at most `limit` characters (same rule as SI/ZD)."""
    text = "".join(" " if unicodedata.category(c).startswith("C") else c for c in str(value or ""))
    text = " ".join(text.split()) or fallback
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _uuid_or_none(value):
    try:
        return str(uuid.UUID(str(value))) if value else None
    except ValueError:
        return None


def normalize_plate(value):
    """Plates compare upper-case without spaces or dashes: "abc-1234" == "ABC 1234" == "ABC1234"."""
    return re.sub(r"[^0-9A-Z]", "", str(value or "").upper())


def clean_watchlist(value):
    """De-duplicated normalized plates from a list or a text (one per line, or comma/semicolon
    separated). Spaces inside a plate are ignored ("NIC 4391" is one plate)."""
    items = re.split(r"[\n,;]+", value) if isinstance(value, str) else value if isinstance(value, list) else []
    out, seen = [], set()
    for item in items:
        p = normalize_plate(item)
        if PLATE_MIN <= len(p) <= PLATE_MAX and p not in seen:
            seen.add(p)
            out.append(p)
    return out[:WATCHLIST_MAX]


def clean_recipients(value):
    out = []
    for r in value if isinstance(value, list) else []:
        r = str(r).strip()
        if _EMAIL.match(r) and r.lower() not in (x.lower() for x in out):
            out.append(r)
    return out[:MAX_RECIPIENTS]


def _int_in(value, default, lo, hi):
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return min(max(value, lo), hi)


def clean_config(value):
    """lpr_config.json with anything missing or unreadable set to the default, so a hand-edited
    or older file can't break events."""
    value = value if isinstance(value, dict) else {}
    actions = value.get("actions") if isinstance(value.get("actions"), dict) else {}
    out_actions = {}
    for reason in REASONS:
        mine = actions.get(reason) if isinstance(actions.get(reason), dict) else {}
        base = DEFAULT_ACTIONS[reason]
        esc = mine.get("escalate") if isinstance(mine.get("escalate"), dict) else {}
        out_actions[reason] = {
            "sound": mine.get("sound") if mine.get("sound") in SOUND_MODES else base["sound"],
            "bookmark": mine.get("bookmark") if isinstance(mine.get("bookmark"), bool) else base["bookmark"],
            "escalate": {"enabled": esc.get("enabled") is True, "recipients": clean_recipients(esc.get("recipients")),
                         "urgent": esc.get("urgent") if isinstance(esc.get("urgent"), bool) else base["escalate"]["urgent"]},
        }
    return {
        "camera_id": _uuid_or_none(value.get("camera_id")),
        "camera_name": _clean_text(value.get("camera_name"), 60, "Camera"),
        "camera_label": _clean_text(value.get("camera_label"), 40, ""),
        "site": _clean_text(value.get("site"), 60, ""),
        "watchlist": clean_watchlist(value.get("watchlist")),
        "muted": value.get("muted") is True,
        "email_group_minutes": _int_in(value.get("email_group_minutes"), EMAIL_GROUP_MINUTES, *EMAIL_GROUP_RANGE),
        "captures_keep_days": _int_in(value.get("captures_keep_days"), CAPTURES_KEEP_DAYS, *CAPTURES_KEEP_RANGE),
        "actions": out_actions,
    }


# --- time ----------------------------------------------------------------------------------------
def iso_utc(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def local_text(ms):
    """The box's local time, 'YYYY-MM-DD HH:MM:SS' (as SI's detected_time)."""
    return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M:%S")


def wall_times(ev, now_ms):
    """(first_seen_ms, last_seen_ms) on the wall clock for an event from a live source, whose
    tracker times are seconds on any clock that runs at real speed: the event fired `now_ms`."""
    t = float(ev.get("time", 0))
    first = float(ev.get("first_seen", t))
    last = float(ev.get("last_seen", t))
    return int(now_ms - (t - first) * 1000), int(now_ms - (t - last) * 1000)


def bookmark_window(first_ms, last_ms):
    """(start_ms, duration_ms): the whole sighting plus a lead and a tail, within limits."""
    start = int(first_ms) - BOOKMARK_LEAD_MS
    length = int(last_ms) - int(first_ms) + BOOKMARK_LEAD_MS + BOOKMARK_TAIL_MS
    return start, min(max(length, BOOKMARK_MIN_MS), BOOKMARK_MAX_MS)


# --- events --------------------------------------------------------------------------------------
def spoken_plate(plate):
    """'ABC1234' -> 'A B C 1 2 3 4', so a speaker says letters, not a word."""
    return " ".join(normalize_plate(plate))


GRADES = ("confirmed", "likely", "check")
GRADE_TEXT = {"confirmed": "Confirmed", "likely": "Likely - please check", "check": "Needs a manual check"}


def grade_of(ev):
    """The tracker's clarity grade (PlateTracker doc); events from before grading: unread = check."""
    g = ev.get("grade")
    return g if g in GRADES else "check" if ev.get("unread") else "confirmed"


def reason_for(ev, watchlist):
    if ev.get("unread"):
        return UNREADABLE
    return WATCHLIST if normalize_plate(ev.get("plate")) in set(watchlist or ()) else READ


def summary_for(reason, plate, camera_name, grade="confirmed"):
    where = _clean_text(camera_name)
    if reason == WATCHLIST:
        return (f"Possible watchlist plate {plate} at {where} (not confirmed)" if grade == "likely"
                else f"Watchlist plate {plate} at {where}")
    if reason == UNREADABLE:
        return f"Vehicle at {where}, plate unreadable" + (f" (best guess {plate})" if plate else "")
    return f"Plate {plate} (likely, not confirmed) read at {where}" if grade == "likely" else f"Plate {plate} read at {where}"


def actions_for(reason, config, *, camera_id, camera_name, plate, summary, timestamp, start_ms, duration_ms,
                grade="confirmed"):
    """requested_actions for one plate event, from config["actions"] (cleaned).
    `camera_name` is what people hear and read (the camera's label if set). A "likely" (unconfirmed)
    plate is announced as "possible" and its bookmark caption carries a question mark."""
    mine = config["actions"][reason]
    camera = _clean_text(camera_name)
    group_key = _clean_text(camera_id or camera_name, GROUP_TEXT_MAX)
    out = []
    if mine["sound"] != "off" and not config["muted"]:
        words = ("Possible " + VOICE_WORDS[reason].lower() if grade == "likely" and reason == WATCHLIST else VOICE_WORDS[reason]) \
            + (f". {spoken_plate(plate)}" if plate and reason != UNREADABLE else "")
        out.append({"type": "voice_alert", "text": f"{words}, {camera}." if mine["sound"] == "voice" else "",
                    "tone": TONES[reason], "max_age_sec": VOICE_MAX_AGE_SEC})
    if mine["bookmark"] and camera_id:
        # NX bookmarks belong to one camera: none when this camera isn't linked to NX.
        out.append({"type": "nx_bookmark", "camera_id": camera_id,
                    "caption": _clean_text(f"Plate {plate}{'?' if grade == 'likely' else ''}" if plate and reason != UNREADABLE
                                           else CAPTIONS[reason], 60),
                    "description": _clean_text(f"{summary}, {timestamp}", 500),
                    "start_ms": int(start_ms), "duration_ms": int(duration_ms), "tags": ["lpr", reason]})
    esc = mine["escalate"]
    if esc["enabled"] and esc["recipients"]:
        out.append({"type": "escalate", "caption": NX_ESCALATION_CAPTION, "recipients": esc["recipients"],
                    "description": _clean_text(f"Plate Reader: {summary}, {timestamp}. Sent automatically by Plate Reader.",
                                               MAX_ESCALATION_TEXT),
                    "automatic": True,
                    "group": {"key": group_key, "window_sec": config["email_group_minutes"] * 60, "urgent": esc["urgent"],
                              "title": _clean_text(f"Plate Reader: alerts on {camera}", GROUP_TEXT_MAX),
                              "line": _clean_text(f"{timestamp}: {summary}", GROUP_TEXT_MAX)}})
    return out


def build_plate_event(ev, config, *, first_seen_ms, last_seen_ms, linked, source=None, camera_name=None,
                      thumbnail_url=None, event_id=None, emitted_at_ms=None):
    """One tracker event (PlateTracker._emit / _finalize) as an envelope.

    `config`: cleaned lpr_config. `first_seen_ms` / `last_seen_ms`: the sighting on the wall clock
    (wall_times). `linked`: the frames come from the configured camera, so its NX id applies; demo,
    webcam and video-file sources are never linked (no bookmark on a camera that didn't see it).
    `camera_name`: overrides the configured name (e.g. "Drive-by demo")."""
    reason = reason_for(ev, config["watchlist"])
    grade = grade_of(ev)
    plate = normalize_plate(ev.get("plate")) or None
    camera_id = config["camera_id"] if linked else None
    name = _clean_text(camera_name or config["camera_name"])
    spoken_name = config["camera_label"] if linked and config["camera_label"] else name
    detected = local_text(first_seen_ms)
    summary = summary_for(reason, plate, spoken_name, grade)
    start_ms, duration_ms = bookmark_window(first_seen_ms, last_seen_ms)
    context = {"description": summary, "detected_time": detected, "track_id": ev.get("track"),
               "votes": ev.get("votes"), "reads": ev.get("reads"),
               "first_seen": iso_utc(first_seen_ms), "last_seen": iso_utc(last_seen_ms),
               # clarity grade (lpr_demo.PlateTracker): confirmed | likely (please check) | check (manual)
               "grade": grade, "clear_reads": ev.get("clear_reads"),
               "alternatives": [{"plate": normalize_plate(a.get("plate")), "score": a.get("score"), "clear": a.get("clear", 0)}
                                for a in (ev.get("alternatives") or []) if normalize_plate(a.get("plate"))][:3]}
    if ev.get("frame") is not None:
        context["frame"] = ev["frame"]  # video frame number (lpr_demo.py)
    if source:
        context["source"] = _clean_text(source, 40, "")
    if config["site"]:
        context["site"] = config["site"]
    if reason == UNREADABLE and plate:
        context["best_guess"] = plate
    return {
        "schema_version": SCHEMA_VERSION,
        "event_id": str(event_id or uuid.uuid4()),
        "correlation_id": None,
        # When the event was made; kept on resend so Post-Processing knows how old it is.
        "emitted_at": iso_utc(emitted_at_ms if emitted_at_ms is not None else datetime.now(timezone.utc).timestamp() * 1000),
        "source_module": SOURCE_MODULE,
        "timestamp": iso_utc(first_seen_ms),
        "camera": {"id": camera_id, "name": name},
        "reason_code": reason,
        "severity": "medium" if reason == WATCHLIST and grade == "likely" else SEVERITY[reason],
        "decision": DECISION[reason],
        "subject": {"plate": None if reason == UNREADABLE else plate, "confidence": round(float(ev.get("ocr_conf") or 0), 3)},
        "context": context,
        "media": {"thumbnail_url": thumbnail_url, "clip_url": None, "position_ms": start_ms, "duration_ms": duration_ms},
        "source_ref": {"track_id": ev.get("track")},
        "requested_actions": actions_for(reason, config, camera_id=camera_id, camera_name=spoken_name, plate=plate,
                                         summary=summary, timestamp=detected, start_ms=start_ms, duration_ms=duration_ms,
                                         grade=grade),
    }
