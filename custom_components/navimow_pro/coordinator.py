"""DataUpdateCoordinator for Navimow (Private).

Polls the private cloud on a fixed interval and produces a single, defensively
parsed snapshot dict consumed by every entity. All blocking work (crypto + IO)
runs in one executor job per cycle so the event loop is never blocked.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import math
import re
import threading
import time
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import NavimowAuthError, NavimowCloudClient, NavimowError, Tokens, is_auth_error
from .api.client import (
    CMD_STATUS_ANSWERED,
    CMD_STATUS_PENDING,
    CMD_STATUS_QUEUED,
    NavimowCommandError,
)
from .const import (
    ACTIVE_STATES,
    ACTIVITY_ERROR,
    CONF_ACCESS_TOKEN,
    CONF_DEVICE_ID,
    CONF_LANGUAGE,
    CONF_MOWER_HOST,
    CONF_REFRESH_TOKEN,
    CONF_REGION,
    CONF_UID,
    CONF_VEHICLE_SN,
    CONF_VEHICLE_TYPE,
    DEFAULT_LANGUAGE,
    DEFAULT_REGION,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    FAST_SCAN_INTERVAL,
    MOW_SCAN_INTERVAL,
    MOW_SOON_WINDOW,
    IDLE_SCAN_INTERVAL,
    ERROR_CLEAR_POLLS,
    ERROR_CODES,
    TRAIL_DECIDE_POLLS,
    cut_height_control,
    model_lacks,
    ERROR_RESUME_HINT,
    is_docked,
    state_activity,
    ACTIVITY_MOWING,
    KNOWN_STATES,
    OPT_ZONES,
    SLOW_REFRESH_EVERY,
    SWATH_WIDTH_M,
    STATE_FAMILY_LABELS,
    STATE_IDLE_DOCKED_POST,
    STATE_MOWING,
    STATE_RETURNING,
    TRAIL_MAX_POINTS,
    TRAIL_MIN_STEP_M,
    ZONE_RESET_DROP,
    OPT_BLADE_GAPS,
    OPT_MOWER_PATH,
    OPT_REAL_SCENE,
    VEHICLE_STATE_LABELS,
    VEHICLE_STATE_TO_ACTIVITY,
    decode_partition_id_list,
    encode_partition_ids,
)

_LOGGER = logging.getLogger(__name__)

# Slow-changing endpoints refreshed only every SLOW_REFRESH_EVERY cycles.
_SLOW_KEYS = ("set_list", "maintenance", "today_plan", "map_list")

# The app's message feed (#28) is read on the slow cycle, and also for a few
# minutes after the mower heads home, docks or faults -- the moments someone
# wants to know why -- at most every _MESSAGES_GAP_S seconds.
_MESSAGES_FOLLOWUP_S = 180
_MESSAGES_GAP_S = 30
_MESSAGES_KEEP = 10

# The mower's own path (beta): read for the zone being cut at most this often,
# once for the job's zones when the mower docks, and once after a restart.
_PATH_MOWING_S = 60
# A title the app did not fill in: "Completed on %@".
_UNFILLED = re.compile(r"%(?:\d+\$)?[@a-zA-Z]|\{\{[^{}]*\}\}")

# Persist the reconstructed mowed trail so it survives HA restarts/updates.
# The store is written at most once per _TRAIL_SAVE_DELAY seconds and only when
# the trail actually changed (keeps SD-card writes low on HAOS).
_TRAIL_STORE_VERSION = 1
# One file now holds a trail per zone, so it is written less often while cutting.
_TRAIL_SAVE_DELAY = 60

# Firmware version for the device page (#33): read at startup, then twice a
# day; after a failed read, again in half an hour.
_FIRMWARE_REFRESH_S = 12 * 3600
_FIRMWARE_RETRY_S = 1800

# The real-scene package: re-read at most this often, and only
# when its version changes. The orthophoto is tens-to-hundreds of KB.
_TERRAIN_REFRESH_S = 1800
_TERRAIN_RETRY_S = 300
_TERRAIN_MAX_BYTES = 8_000_000

# The app's mowing reports (totals and this month). The cloud works them out
# once a day, so an hourly read is plenty; after a failure, again in 10 minutes.
_REPORTS_REFRESH_S = 3600
_REPORTS_RETRY_S = 600
# The weather hold: every 5 minutes, and every minute while one lasts.
_WEATHER_IDLE_S = 300
_WEATHER_HOLD_S = 60
# What holds the mower, in the order one is named when several do at once,
# with the field get-vehicle-weather reports it in.
_WEATHER_FIELDS = (
    ("rain", "rainState"),
    ("snow", "snowState"),
    ("frost", "frostState"),
    ("wind", "stormState"),
    ("heat", "highTemperatureState"),
)
WEATHER_HOLD_STATES = ("none", *(name for name, _ in _WEATHER_FIELDS))
_FIRMWARE_WIRE = re.compile(r"0[0-9A-Fa-f]{3}")


def trail_store(hass: HomeAssistant, entry_id: str) -> Store:
    """Per-entry Store that persists the reconstructed mowed trail.

    Shared with ``async_remove_entry`` in ``__init__`` so the key/version stay in
    sync (the store file must be deleted when the integration is removed).
    """
    return Store(hass, _TRAIL_STORE_VERSION, f"{DOMAIN}_trail_{entry_id}")


def _find(obj: Any, *keys: str) -> Any:
    """Recursively return the first value found for any of ``keys`` (DFS)."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in keys:
                return v
        for v in obj.values():
            found = _find(v, *keys)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _find(v, *keys)
            if found is not None:
                return found
    return None


def _as_int(value: Any) -> int | None:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def signal_idle(own: int | None, other: int | None) -> bool:
    """Whether a link's signal reading belongs to the link not in use (#33).

    A mower on 4G reports its Wi-Fi signal as 0 the whole time, and a 0 reads
    like a fault. When one link reads 0 while the other carries a signal, the
    mower is simply using the other one, so the 0 says nothing about coverage.
    Both at 0 stays a 0: that one is worth seeing.
    """
    return own == 0 and (other or 0) > 0


def firmware_version(payload: Any) -> str | None:
    """The main firmware version as the app writes it (get-firmware-list, #33).

    Each module comes as ``{"type", "version"}``, four characters on the wire,
    and the app shows "1." and then the last three, dot-separated: on an X450,
    ``sw`` (the app's "ACU firmware") ``005D`` reads 1.0.5.D. Only that shape is
    rewritten; a version in any other shape is shown as it came.
    """
    modules = _find(payload, "firmwareList")
    for item in modules if isinstance(modules, list) else []:
        if isinstance(item, dict) and str(item.get("type") or "").lower() == "sw":
            wire = str(item.get("version") or "").strip()
            if _FIRMWARE_WIRE.fullmatch(wire):
                return "1." + ".".join(wire[1:])
            return wire or None
    return None


def _as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _valid_map_id(value: Any) -> bool:
    """A usable map id: present, and not the 0 some mowers report in its place."""
    return value is not None and str(value).strip() not in ("", "0")


def _rain_delay_wire(value: Any) -> int | None:
    """delayedPileSet as the mower reports it: a two-digit hex string.

    Wire units are quarter hours, so 6 h is 24, reported "18". Read as decimal
    first, "18" gave 4.5 h, and 8, 9 and 10 h passed for 5, 6 and 7 -- valid
    looking, and wrong (#24). It is written in hex too (number.py). An actual
    number, should a firmware send one, is taken as it is.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip(), 16)
    except ValueError:
        return None


def _as_bool(value: Any) -> bool | None:
    """Interpret the mower's many truthy encodings ('01', 1, '1', True)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    s = str(value).strip().lower()
    if s in ("1", "01", "true", "on", "yes"):
        return True
    if s in ("0", "00", "false", "off", "no", ""):
        return False
    return None


def _parse_zone_options(raw: str | None) -> list[dict]:
    """Parse the 'id:name,id:name' options string into zone dicts."""
    zones: list[dict] = []
    if not raw:
        return zones
    for chunk in str(raw).split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if ":" in chunk:
            rid_s, name = chunk.split(":", 1)
        else:
            rid_s, name = chunk, f"Zone {chunk}"
        rid = _as_int(rid_s)
        if rid is None:
            continue
        zones.append({"id": rid, "name": name.strip() or f"Zone {rid}"})
    return zones


# --------------------------------------------------------------------- map
# Weekday numbering is 1=Sun .. 7=Sat.
_WEEKDAYS = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat")


def _zstd_available() -> bool:
    """Whether this host has a zstd decoder at all."""
    try:
        import compression.zstd  # noqa: F401  # type: ignore[import-not-found]
        return True
    except ImportError:
        pass
    try:
        import zstandard  # noqa: F401  # type: ignore[import-not-found]
        return True
    except ImportError:
        return False


def _zstd_decompress(raw: bytes) -> bytes | None:
    """Decompress a ZSTD frame that carries no content-size header.

    The map blob is a raw ZSTD frame without the (optional) decompressed-size in
    its header, so a one-shot ``decompress()`` cannot pre-size its output and
    fails. Both paths below stream the output instead:

    * Python 3.14+ stdlib ``compression.zstd`` (the HA host), and
    * the ``zstandard`` PyPI package via ``stream_reader`` (fallback).

    Returns the decompressed bytes, or ``None`` if no decoder is available /
    the frame is unreadable (the integration then degrades to "no map").
    """
    # 1) Python 3.14+ standard library `compression.zstd` (no external dep).
    try:
        import compression.zstd as _cz  # type: ignore[import-not-found]
    except Exception as err:  # noqa: BLE001 - module not built into this Python.
        _LOGGER.warning("map: stdlib compression.zstd unavailable (%s)", err)
    else:
        try:
            return _cz.decompress(raw)
        except Exception:  # noqa: BLE001
            _LOGGER.warning("map: compression.zstd.decompress failed", exc_info=True)
            try:  # headerless frame -> stream via the decompressor object.
                return _cz.ZstdDecompressor().decompress(raw)
            except Exception:  # noqa: BLE001
                _LOGGER.warning("map: compression.zstd streaming failed", exc_info=True)
    # 2) zstandard PyPI package (fallback; stream_reader handles headerless frames).
    try:
        import zstandard  # type: ignore[import-not-found]

        return zstandard.ZstdDecompressor().stream_reader(io.BytesIO(raw)).read()
    except Exception:  # noqa: BLE001 - no usable decoder available.
        _LOGGER.warning("map: no zstd decoder available (map geometry disabled)")
        return None


def _points_xy(points: Any) -> list[list[float]]:
    """Extract [x, y] pairs from a list of [x, y, flag, seq, ...] points."""
    out: list[list[float]] = []
    if not isinstance(points, list):
        return out
    for p in points:
        if isinstance(p, (list, tuple)) and len(p) >= 2:
            x, y = _as_float(p[0]), _as_float(p[1])
            if x is not None and y is not None:
                out.append([x, y])
    return out


def _boundary_points(points: Any) -> tuple[list[list[float]], list[int | None]]:
    """Split a BOUNDARY point list into an [x, y] polygon and per-point flags.

    Each raw point is ``[x, y, attr, seq, ...]``; ``attr`` (3rd element) is the
    boundary segment attribute that drives the perimeter line style (dashed vs
    solid). Returns ``(polygon, flags)`` with ``flags[i]`` aligned to
    ``polygon[i]`` (``None`` when a point carries no attribute).
    """
    poly: list[list[float]] = []
    flags: list[int | None] = []
    if not isinstance(points, list):
        return poly, flags
    for p in points:
        if isinstance(p, (list, tuple)) and len(p) >= 2:
            x, y = _as_float(p[0]), _as_float(p[1])
            if x is None or y is None:
                continue
            poly.append([x, y])
            flags.append(_as_int(p[2]) if len(p) >= 3 else None)
    return poly, flags


def _enum_label(value: Any) -> str:
    """A categorical field as a short, safe label for the inventory.

    Numbers pass as they are; a string only if it looks like an identifier
    ("TUNNEL", "channel_2"). Anything else -- free text, a name someone typed --
    becomes "?", so this can never carry what a user wrote.
    """
    if isinstance(value, bool) or value is None:
        return "?"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    if 0 < len(text) <= 24 and text.replace("_", "").replace("-", "").isalnum():
        return text
    return "?"


_SHAPE_DEPTH = 5
_SHAPE_KEYS = 24


def _shape(value: Any, depth: int = 0) -> Any:
    """The structure of a value with every value taken out.

    Types, lengths and field names only: ``[[1.5, 2.0, 1, 0], ...]`` comes back as
    ``{"list": 14, "item": {"list": 4, "item": "number"}}``. That is enough to
    write a decoder for a field nobody has read yet, and it cannot carry a
    coordinate, a name or an id, because none of those survive -- only the fact
    that they exist and what kind of thing they are.
    """
    if depth >= _SHAPE_DEPTH:
        return "..."
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "str"
    if value is None:
        return "null"
    if isinstance(value, dict):
        keys = list(value)[:_SHAPE_KEYS]
        shape = {str(k): _shape(value[k], depth + 1) for k in keys}
        if len(value) > _SHAPE_KEYS:
            shape["..."] = f"{len(value) - _SHAPE_KEYS} more keys"
        return shape
    if isinstance(value, (list, tuple)):
        if not value:
            return {"list": 0}
        return {"list": len(value), "item": _shape(value[0], depth + 1)}
    return type(value).__name__


def _extract_geometry(geom: dict) -> dict:
    """Reduce the raw map_detail object to the shapes the UI needs.

    Zones come from ``sub_maps`` (the BOUNDARY element of each), the dock from a
    CHARGING_PILE element (same world frame as the boundaries).
    """
    zones: list[dict] = []
    station: dict | None = None
    for sm in geom.get("sub_maps") or []:
        if not isinstance(sm, dict):
            continue
        zid = _as_int(sm.get("id"))
        polygon: list[list[float]] = []
        boundary_flags: list[int | None] = []
        for el in sm.get("elements") or []:
            if not isinstance(el, dict):
                continue
            etype = el.get("type")
            if etype == "BOUNDARY" and not polygon:
                polygon, boundary_flags = _boundary_points(el.get("points"))
            elif etype == "CHARGING_PILE" and station is None:
                pos = _points_xy([el.get("position")])
                if pos:
                    station = {
                        "x": pos[0][0],
                        "y": pos[0][1],
                        "direction": _as_float(el.get("direction")),
                    }
        if zid is None and not polygon:
            continue
        zones.append(
            {
                "id": zid,
                "name": str(sm.get("name") or (f"Zone {zid}" if zid is not None else "Zone")),
                "area": _as_float(sm.get("area")),
                "polygon": polygon,
                "boundary_flags": boundary_flags,
            }
        )

    obstacles = [
        pts
        for ob in (geom.get("obstacles") or [])
        if isinstance(ob, dict) and (pts := _points_xy(ob.get("points")))
    ]
    vision_off = [
        pts
        for vo in (geom.get("vision_off_areas") or [])
        if isinstance(vo, dict) and (pts := _points_xy(vo.get("points")))
    ]
    # Channels between zones -- the connecting paths the app draws as thin grey
    # lines (#15). Layout from a 0.6.4 diagnostics shape: each tunnel carries the
    # two zone ids it links ("connection"), a name, and [x, y, flag] points in the
    # same frame as the boundaries. One mower reported nine where its app shows
    # two, so the kinds are counted in the inventory below until it is clear which
    # ones the app leaves out.
    tunnels: list[dict] = []
    tunnel_kinds: dict[str, int] = {}
    for tn in geom.get("tunnels") or []:
        if not isinstance(tn, dict):
            continue
        kind = f"{_enum_label(tn.get('type'))}/{_enum_label(tn.get('tunnel_type'))}"
        tunnel_kinds[kind] = tunnel_kinds.get(kind, 0) + 1
        pts = _points_xy(tn.get("points"))
        if len(pts) < 2:
            continue
        link = [z for z in (tn.get("connection") or []) if _as_int(z) is not None]
        tunnels.append({"points": pts, "zones": [_as_int(z) for z in link], "kind": kind})
    # What the blob actually holds, as names and counts only -- never values.
    # The decoder reads sub_maps, obstacles and vision_off_areas, and inside a
    # sub-map only BOUNDARY and CHARGING_PILE; anything else is dropped in
    # silence, which is how "the app draws the corridors between zones and the
    # integration does not" (#15) turned into guesswork. Now a diagnostics file
    # answers it: if a corridor is in there, its container or element type shows
    # up here under a name nobody has read yet.
    element_types: dict[str, int] = {}
    for sm in geom.get("sub_maps") or []:
        if not isinstance(sm, dict):
            continue
        for el in sm.get("elements") or []:
            if isinstance(el, dict):
                name = str(el.get("type") or "?")
                element_types[name] = element_types.get(name, 0) + 1

    return {
        "area": _as_float(geom.get("area")),
        "zones": zones,
        "obstacles": obstacles,
        "vision_off": vision_off,
        "station": station,
        "tunnels": tunnels,
        "inventory": {
            "keys": sorted(str(k) for k in geom),
            "sub_maps": len(geom.get("sub_maps") or []),
            "element_types": dict(sorted(element_types.items())),
            # Knowing a key exists is not enough to draw it: "tunnels" turned up
            # on two mowers in #12 and #15 and its layout was still a guess. The
            # shape of every top-level key but sub_maps (summarised above) says
            # how to read it -- and whether it is empty at all, which is the
            # whole question for obstacles_tbd.
            "shapes": {
                str(k): _shape(v)
                for k, v in sorted(geom.items(), key=lambda kv: str(kv[0]))
                if k != "sub_maps"
            },
            "decoded": ["sub_maps/BOUNDARY", "sub_maps/CHARGING_PILE",
                        "obstacles", "vision_off_areas", "tunnels"],
            # How many tunnels of each type/tunnel_type -- enum labels and counts,
            # no geometry. Which of them the app actually shows is still open.
            "tunnel_kinds": dict(sorted(tunnel_kinds.items())),
        },
    }


def _parse_map_detail(blob: Any) -> dict | None:
    """base64 -> zstd -> JSON -> map_detail(JSON string) -> reduced geometry.

    Fully defensive: any failure returns ``None`` (the map degrades gracefully).
    ``blob`` is the ``data`` field of map-detail-compress (a base64 string).
    """
    if not blob or not isinstance(blob, str):
        return None
    try:
        raw = base64.b64decode(blob)
    except Exception:  # noqa: BLE001
        return None
    decompressed = _zstd_decompress(raw)
    if not decompressed:
        return None
    try:
        outer = json.loads(decompressed)
        detail = outer.get("map_detail") if isinstance(outer, dict) else None
        geom = json.loads(detail) if isinstance(detail, str) else detail
    except (ValueError, TypeError):
        return None
    if not isinstance(geom, dict):
        return None
    try:
        return _extract_geometry(geom)
    except Exception:  # noqa: BLE001 - never raise into the coordinator.
        _LOGGER.debug("map geometry extraction failed", exc_info=True)
        return None


def _parse_map_detail_plain(data: Any) -> dict | None:
    """Extract geometry from the UNCOMPRESSED /map/index/map-detail response.

    ``data`` is a DeviceMapInfo dict whose ``map_detail`` field is a JSON string
    (the same geometry that the -compress variant zstd-packs). No zstd needed.
    Fully defensive: any failure returns ``None``.
    """
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (ValueError, TypeError):
            return None
    if not isinstance(data, dict):
        return None
    detail = data.get("map_detail")
    geom: Any = None
    if isinstance(detail, str) and detail.strip():
        try:
            geom = json.loads(detail)
        except (ValueError, TypeError):
            geom = None
    elif isinstance(detail, dict):
        geom = detail
    if not isinstance(geom, dict) or "sub_maps" not in geom:
        return None
    try:
        return _extract_geometry(geom)
    except Exception:  # noqa: BLE001 - never raise into the coordinator.
        _LOGGER.debug("plain map geometry extraction failed", exc_info=True)
        return None


def _slot_hhmm(slot: Any) -> str | None:
    """15-minute slot index from 00:00 -> 'HH:MM' (39 -> '09:45')."""
    s = _as_int(slot)
    if s is None:
        return None
    m = s * 15
    return f"{(m // 60) % 24:02d}:{m % 60:02d}"


def _schedule_source(set_list: Any) -> Any:
    """The *live* weekly plan the app shows and the robot obeys.

    The current schedule lives in ``workPlanV2`` (a.k.a. ``plan_v2``). The legacy
    ``plan`` field is dead -- the app stopped maintaining it and it stays frozen
    at an old value, so it is used only as a last resort: editing a day updates
    ``workPlanV2`` while ``plan`` does not move. The two accepted
    key spellings cover whichever the ``set-list`` response uses.
    """
    if not isinstance(set_list, dict):
        return None
    return (
        set_list.get("plan_v2")
        or set_list.get("workPlanV2")
        or set_list.get("plan")
    )


def _parse_schedule(set_list: Any, zone_names: dict) -> list[dict]:
    """Normalize the weekly mowing plan into a UI/calendar-friendly structure.

    Source: :func:`_schedule_source` (``workPlanV2``/``plan_v2``; the legacy
    ``plan`` only as a fallback). Entry: ``{day:1-7 (1=Sun), open:0/1,
    period:[{start_time,end_time,partition_ids}|[start,end]]}``; start/end are
    15-minute slots from 00:00, empty ``partition_ids`` means all zones. Fully
    defensive.
    """
    plan = _schedule_source(set_list)
    if not isinstance(plan, list):
        return []
    out: list[dict] = []
    for entry in plan:
        if not isinstance(entry, dict):
            continue
        day = _as_int(entry.get("day"))
        if day is None or not 1 <= day <= 7:
            continue
        periods: list[dict] = []
        for p in entry.get("period") or []:
            if isinstance(p, dict):
                s, e = _as_int(p.get("start_time")), _as_int(p.get("end_time"))
                raw_ids = p.get("partition_ids") or []
            elif isinstance(p, (list, tuple)) and len(p) >= 2:
                s, e, raw_ids = _as_int(p[0]), _as_int(p[1]), []
            else:
                continue
            if s is None or e is None:
                continue
            ids = [i for i in (_as_int(x) for x in raw_ids) if i is not None]
            names = [zone_names.get(i, f"Zone {i}") for i in ids] if ids else ["All zones"]
            periods.append(
                {
                    "start_min": s * 15,
                    "end_min": e * 15,
                    "start_hhmm": _slot_hhmm(s),
                    "end_hhmm": _slot_hhmm(e),
                    "zone_ids": ids,
                    "zone_names": names,
                }
            )
        out.append(
            {
                "day": day,
                "weekday": _WEEKDAYS[day - 1],
                "enabled": bool(_as_bool(entry.get("open"))),
                "periods": periods,
            }
        )
    return out


def _point_in(x: float, y: float, poly: list) -> bool:
    """Even-odd point-in-polygon test."""
    inside = False
    j = len(poly) - 1
    for i in range(len(poly)):
        xi, yi = poly[i][0], poly[i][1]
        xj, yj = poly[j][0], poly[j][1]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def _parse_work_position(raw: Any) -> tuple[int | None, float | None]:
    """(zone id being cut, its progress %) from ``map_work_position``.

    The blob is 32-bit big-endian words; word 3 is the zone the mower is working
    and word 4 its progress in hundredths of a percent. Confirmed against the
    app's own log line (``currentMowBoundary=5, currentMowProgress=396`` next to
    a blob decoding to ``[8, 6, 0, 5, 396]``) and against a second mower, where
    word 3 matched the zone its per-zone coverage was advancing on.

    ``0`` and ``0xFFFFFFFF`` both mean "not working a zone right now".
    """
    text = str(raw or "").strip()
    if len(text) < 40:
        return None, None
    try:
        words = [int(text[i : i + 8], 16) for i in range(0, 40, 8)]
    except ValueError:
        return None, None
    zone_id, progress = words[3], words[4]
    if zone_id in (0, 0xFFFFFFFF):
        return None, None
    return zone_id, round(progress / 100, 2) if progress != 0xFFFFFFFF else None


def _state_label(
    state_code: str,
    progress: int | None = None,
    battery: int | None = None,
    charge_limit: int | None = None,
) -> str:
    """Readable state; unknown codes fall back to their family, not "Unknown".

    Only five codes are individually known, but the first byte reliably tells the
    family -- so an unrecognised 03xx still reads "Stopped (fault)" rather than
    leaving the user staring at a number.

    The code a mower reports back in the dock after a trip (0102) is the same
    whether the job is done or it came back halfway to charge, so only the
    job's progress tells them apart: finished at 100 %, below it charging until
    the battery reaches the charge limit, then waiting to resume.
    """
    if not state_code:
        return "Unknown"
    if state_code == STATE_IDLE_DOCKED_POST:
        if progress is None:
            return "Docked"
        if progress < 100:
            if battery is not None and battery < (charge_limit or 100):
                return "Charging (job unfinished)"
            return "Docked (job unfinished)"
    known = VEHICLE_STATE_LABELS.get(state_code)
    if known:
        return known
    family = STATE_FAMILY_LABELS.get(state_code[:2])
    return f"{family} ({state_code})" if family else f"Unknown ({state_code})"


def _state_code(index2: Any) -> str:
    """The mower's raw state code from an index2 payload ('' when absent)."""
    if not isinstance(index2, dict):
        return ""
    return str(index2.get("vehicle_state") or index2.get("vehicleState") or "").strip()


def _collect_error_codes(obj: Any, out: list[str], depth: int = 0) -> None:
    """Pull fault codes out of whatever shape the endpoint returned.

    The payload's exact layout is not documented and we have never seen one
    with a fault present, so rather than guess a schema this walks the structure
    and picks up anything that looks like a code. Unknown shapes simply yield
    nothing instead of raising.
    """
    if depth > 6 or obj is None:
        return
    if isinstance(obj, dict):
        for key, value in obj.items():
            if isinstance(value, (str, int)) and re.fullmatch(
                r"(?i)(error|fault|hint)?_?code", str(key)
            ):
                code = str(value).strip()
                if code and code not in out:
                    out.append(code)
            else:
                _collect_error_codes(value, out, depth + 1)
    elif isinstance(obj, list):
        for item in obj:
            _collect_error_codes(item, out, depth + 1)


def _parse_errors(payload: Any, inline: Any) -> tuple[bool, str | None, list[str]]:
    """(has_fault, human text, codes) from the fault endpoint, falling back to index2.

    Codes are translated through our own ERROR_CODES descriptions; anything we do
    not recognise is still surfaced as "Fault <code>" rather than swallowed, so a
    stopped mower is never silent.

    The raw codes come back alongside the prose so the sensor can publish them as
    attributes: an automation should be able to match on a number rather than on
    an English sentence that a translation or a reworded description would break.
    """
    codes: list[str] = []
    _collect_error_codes(payload, codes)
    if not codes:
        _collect_error_codes(inline, codes)
    if not codes:
        # Last resort: a plain description carried inline.
        if isinstance(inline, list) and inline and isinstance(inline[0], dict):
            desc = inline[0].get("desc") or inline[0].get("message")
            if desc:
                return True, str(desc), []
        return False, None, []
    parts = [ERROR_CODES.get(c, f"Fault {c}") for c in codes[:3]]
    text = "; ".join(parts)
    if any(c in ERROR_CODES for c in codes):
        text = f"{text} ({ERROR_RESUME_HINT})"
    return True, text, codes


def _first(item: dict, *keys: str) -> Any:
    """The first of ``keys`` the item has with a value."""
    for key in keys:
        value = item.get(key)
        if value not in (None, ""):
            return value
    return None


def _parse_messages(payload: Any) -> list[dict] | None:
    """The app's message feed, newest first: ``[{time, title, content, code, text}]``.

    ``None`` when the feed did not answer, ``[]`` when it answered with nothing.
    ``text`` is what the app shows as the headline: the title, or the body when
    the title is missing or was never filled in ("Completed on %@" is a real
    one), or the bare code as a last resort.
    """
    if not isinstance(payload, dict) or "vehicle_message_list" not in payload:
        return None
    items = payload.get("vehicle_message_list")
    out: list[tuple[float, dict]] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        stamp = _as_float(
            _first(item, "addtime", "add_time", "create_time", "createTime", "timestamp", "time")
        )
        if stamp and stamp > 10_000_000_000:  # milliseconds
            stamp /= 1000.0
        title = str(_first(item, "title", "message_title", "messageTitle") or "").strip()
        content = " ".join(
            str(_first(item, "content", "message_content", "messageContent") or "").split()
        )
        if _UNFILLED.search(title):
            title = ""
        code = _first(item, "vendor_code", "error_code", "event_code", "message_code", "code")
        code = str(code).strip() if code is not None else None
        text = title or content or (f"Message {code}" if code else "")
        if not text:
            continue
        try:
            when = datetime.fromtimestamp(stamp, timezone.utc).isoformat() if stamp else None
        except (OverflowError, OSError, ValueError):
            when = None
        out.append(
            (
                stamp or 0.0,
                {
                    "time": when,
                    "title": title[:255] or None,
                    "content": content[:255] or None,
                    "code": code,
                    "text": text[:255],
                },
            )
        )
    out.sort(key=lambda pair: pair[0], reverse=True)
    return [message for _, message in out[:_MESSAGES_KEEP]]


def _decode_path_data(payload: Any) -> list[dict] | None:
    """The rows of a get-path-info-data-compress answer, or None if unreadable.

    The answer is base64 of a zstd frame of JSON; an already decoded list is
    taken as it is. ``None`` covers both a garbled answer and a host with no
    zstd decoder -- the map then keeps the trail it rebuilds itself.
    """
    if isinstance(payload, dict):
        for key in ("data", "pathData", "path_data"):
            if key in payload:
                return _decode_path_data(payload[key])
        return None
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if not isinstance(payload, str) or not payload.strip():
        return [] if payload in (None, "", []) else None
    try:
        frame = base64.b64decode(payload.strip(), validate=False)
    except ValueError:
        return None
    raw = _zstd_decompress(frame)
    if not raw:
        return None
    try:
        rows = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else None


_PATH_SUMMARY_VALUES = 20  # distinct pid / pt values a path summary lists


def _value_counts(values: list) -> dict[str, int]:
    """How many points carry each value, the commonest first, capped."""
    counts: dict[str, int] = {}
    for value in values:
        counts[str(value)] = counts.get(str(value), 0) + 1
    ordered = sorted(counts.items(), key=lambda kv: -kv[1])
    out = dict(ordered[:_PATH_SUMMARY_VALUES])
    if len(ordered) > _PATH_SUMMARY_VALUES:
        out["<more>"] = sum(n for _, n in ordered[_PATH_SUMMARY_VALUES:])
    return out


def _point_drawn(kr: str, pt: str) -> bool | None:
    """Whether the app draws a point of the mower's path, from its two flags.

    The app's rule, worked out by vahesoo: path type ``pt`` "06" always breaks
    the line; types "00" and "01" are drawn whatever the blade did; any other
    type only with the blade turning (``kr`` "01"). None for a point with
    neither flag, drawn as before the flags were known.
    """
    if pt == "06":
        return False
    if pt in ("00", "01") or kr == "01":
        return True
    if kr == "00" or pt:
        return False
    return None


def _flag(value: Any) -> str:
    return str(value if value is not None else "").strip()


def _path_summary(row: dict, points: list[dict]) -> dict:
    """What one zone's path is made of, for diagnostics: no coordinates (#15).

    A zone mowed over three days with breaks came back as its edge and an
    empty middle, while the app showed it all but cut. What the answer holds:
    the row's own fields, the point flags ``pid``, ``pt`` and ``kr`` (with the
    ``kr``/``pt`` pairs), how often ``pid`` changes along the path, any point
    times, and how far apart consecutive points are.
    """
    pids = [p.get("pid") for p in points]
    summary: dict[str, Any] = {
        "row": {
            k: v for k, v in row.items()
            if k != "points" and (v is None or isinstance(v, (str, int, float, bool)))
        },
        "row_lists": sorted(
            str(k) for k, v in row.items() if k != "points" and isinstance(v, (list, dict))
        ),
        "points": len(points),
        "point_fields": sorted({str(k) for p in points for k in p}),
        "pid": _value_counts(pids),
        "pid_changes": sum(1 for a, b in zip(pids, pids[1:]) if a != b),
        "pt": _value_counts([p.get("pt") for p in points]),
        "kr_pt": _value_counts([f"{_flag(p.get('kr'))}/{_flag(p.get('pt'))}" for p in points]),
    }
    xy = [(_as_float(p.get("x")), _as_float(p.get("y"))) for p in points]
    xy = [(x, y) for x, y in xy if x is not None and y is not None]
    steps = sorted(math.dist(a, b) for a, b in zip(xy, xy[1:]))
    if steps:
        summary["spacing_m"] = {
            "median": round(steps[len(steps) // 2], 2),
            "max": round(steps[-1], 2),
            "over_2": sum(1 for s in steps if s > 2.0),
        }
    times: dict[str, list[float]] = {}
    for p in points:
        stamp = _as_float(p.get("timestamp"))
        if stamp:
            span = times.setdefault(str(p.get("pid")), [stamp, stamp])
            span[0], span[1] = min(span[0], stamp), max(span[1], stamp)
    if times:
        summary["pid_times"] = dict(list(times.items())[:_PATH_SUMMARY_VALUES])
    return summary


def _parse_path_row(row: dict) -> dict | None:
    """One zone of the mower's path: ``{zone, start, pct, points, blade_off, left_out, summary}``.

    ``points`` are ``[x, y, cut]``, ``cut`` whether the app draws the point
    (see _point_drawn). Thinned to TRAIL_MAX_POINTS by stride, keeping every
    point where ``cut`` changes so a stretch left out is not thinned away.
    ``blade_off`` counts the points with kr "00", ``left_out`` those the app
    does not draw.
    """
    zid = _as_int(row.get("partitionId"))
    if not zid or zid <= 0:
        return None
    raw_points = [p for p in row.get("points") or [] if isinstance(p, dict)]
    points: list[list] = []
    for p in raw_points:
        x, y = _as_float(p.get("x")), _as_float(p.get("y"))
        if x is None or y is None:
            continue
        cut = _point_drawn(_flag(p.get("kr")), _flag(p.get("pt")))
        points.append([round(x, 2), round(y, 2), cut])
    left_out = sum(1 for p in points if p[2] is False)
    if len(points) > TRAIL_MAX_POINTS:
        stride = -(-len(points) // TRAIL_MAX_POINTS)
        points = [
            p for i, p in enumerate(points)
            if i % stride == 0 or i == len(points) - 1 or p[2] != points[i - 1][2]
        ]
    return {
        "zone": zid,
        "start": _as_int(row.get("startTime")),
        "pct": _as_int(row.get("partitionPercentage")),
        "points": points,
        "blade_off": sum(1 for p in raw_points if _flag(p.get("kr")) == "00"),
        "left_out": left_out,
        "summary": _path_summary(row, raw_points),
    }


def _path_runs(points: list[list], blade_gaps: bool, tail: list[list[float]]) -> dict:
    """What to draw for one zone: ``{"path": [stretch, ...], "tail": stretch}``.

    With ``blade_gaps`` a point the app does not draw breaks the stretch and
    is not drawn either. The tail -- our own samples since the path was read --
    is joined to the path's last point so the two read as one line. It is kept
    apart because only our samples are split where they jump: the mower's path
    is drawn as it is, as the app does, however far apart its points are.
    """
    runs: list[list[list[float]]] = [[]]
    for x, y, cut in points:
        if blade_gaps and cut is False:
            if runs[-1]:
                runs.append([])
            continue
        runs[-1].append([x, y])
    runs = [run for run in runs if run]
    joined: list[list[float]] = []
    if tail:
        start = [runs[-1][-1]] if runs and points and not (blade_gaps and points[-1][2] is False) else []
        joined = start + [list(p) for p in tail]
    return {"path": runs, "tail": joined}


def _fetch_terrain(url: str) -> dict | None:
    """Download the real-scene zip and pull out the orthophoto and its bounds.

    The zip (from get-iot-file type 2) holds ``merge2d_*.webp`` (the lawn seen
    from above) and ``merge2d_*.json`` with ``minX/maxX/minY/maxY`` in the
    map's own XY frame. Returns ``{bounds, image}`` with the image as a webp
    data URI, or ``None`` on any trouble -- the map must never break over it.
    """
    try:
        with urllib.request.urlopen(url, timeout=30) as resp:  # noqa: S310 - vendor URL
            blob = resp.read(_TERRAIN_MAX_BYTES)
        zf = zipfile.ZipFile(io.BytesIO(blob))
        names = zf.namelist()
        jname = next((n for n in names if n.endswith(".json")), None)
        iname = next((n for n in names if "merge2d" in n and n.endswith(".webp")), None)
        if not jname or not iname:
            return None
        meta = json.loads(zf.read(jname))
        bounds = {k: _as_float(meta.get(k)) for k in ("minX", "maxX", "minY", "maxY")}
        if any(v is None for v in bounds.values()) or bounds["maxX"] <= bounds["minX"]:
            return None
        image = "data:image/webp;base64," + base64.b64encode(zf.read(iname)).decode()
        return {"bounds": bounds, "image": image}
    except Exception:  # noqa: BLE001 - see the docstring
        _LOGGER.debug("real scene: fetch/parse failed", exc_info=True)
        return None


def _parse_reports(total: Any, month: Any) -> dict[str, float | None]:
    """The app's mowing reports: area mowed (m2) and time (h), in all and this month."""
    total = total if isinstance(total, dict) else {}
    month = month if isinstance(month, dict) else {}
    area = month.get("mowingArea")
    duration = month.get("mowingDuration")
    return {
        "mowed_total": _as_float(total.get("totalMowingArea")),
        "hours_total": _as_float(total.get("totalMowingTime")),
        "mowed_month": _as_float(area.get("totalArea")) if isinstance(area, dict) else None,
        "hours_month": (
            _as_float(duration.get("totalDuration")) if isinstance(duration, dict) else None
        ),
    }


def _parse_weather(payload: Any) -> dict | None:
    """Whether the mower is holding for the weather: ``{state, active, rain_level}``.

    Each field is 0 or 1. ``state`` names the first hold in _WEATHER_FIELDS
    order, "none" when every field is 0; a value other than 0 or 1 is left
    unknown rather than guessed. None when the cloud sent none of the fields.
    """
    if not isinstance(payload, dict) or not any(key in payload for _, key in _WEATHER_FIELDS):
        return None
    active: list[str] = []
    unclear = False
    for name, key in _WEATHER_FIELDS:
        value = _as_int(payload.get(key))
        if value == 1:
            active.append(name)
        elif value != 0:
            unclear = True
    return {
        "state": active[0] if active else (None if unclear else "none"),
        "active": active,
        "rain_level": payload.get("rainLevel"),
    }


def _parse_coverage(raw_list: Any, zone_names: dict) -> dict | None:
    """Per-zone mowing coverage from get-path-info-time.

    Input: ``[{partitionId, area, finishedArea, partitionPercentage, endTime,
    endTimeAlias}, ...]``. Output: ``{overall_pct, total_area, finished_area,
    last_end_code, zones:[{id,name,area,finished,pct,end_code}]}`` or ``None``
    when there is nothing to report.

    ``endTimeAlias`` looks like the reason a zone's session ended (8 came with a
    low-battery return, #28), but its meanings are not known yet, so it is
    passed on raw: per zone, and for the zone that ended last.
    """
    if not isinstance(raw_list, list) or not raw_list:
        return None
    zones: list[dict] = []
    tot_area = 0.0
    tot_fin = 0.0
    last_end: tuple[float, int | None] = (0.0, None)
    for it in raw_list:
        if not isinstance(it, dict):
            continue
        zid = _as_int(it.get("partitionId"))
        area = _as_float(it.get("area"))
        fin = _as_float(it.get("finishedArea"))
        pct = _as_int(it.get("partitionPercentage"))
        if area is not None:
            tot_area += area
        if fin is not None:
            tot_fin += fin
        end_code = _as_int(it.get("endTimeAlias"))
        end_time = _as_float(it.get("endTime"))
        if end_code is not None and end_code != -1 and end_time and end_time > last_end[0]:
            last_end = (end_time, end_code)
        zones.append(
            {
                "id": zid,
                "name": zone_names.get(zid, f"Zone {zid}") if zid is not None else "Zone",
                "area": area,
                "finished": fin,
                "pct": pct,
                "end_code": end_code,
                "end": end_time,
            }
        )
    if not zones:
        return None
    overall = round(100.0 * tot_fin / tot_area) if tot_area > 0 else None
    return {
        "overall_pct": overall,
        "total_area": round(tot_area, 2),
        "finished_area": round(tot_fin, 2),
        "last_end_code": last_end[1],
        "zones": zones,
    }


# A zone's finished area must grow by more than this (m2) to count as mowed.
_ZONE_GROWTH_M2 = 0.1


def _unix(value: Any) -> float | None:
    """A cloud time as Unix seconds: None for 0 or nothing, milliseconds scaled."""
    stamp = _as_float(value)
    if not stamp or stamp <= 0:
        return None
    return stamp / 1000.0 if stamp > 1e11 else stamp


def _zone_times(
    stored: dict[int, dict],
    zones: list[dict],
    now: float,
    mowing: bool = False,
    working: int | None = None,
) -> dict[int, dict]:
    """When each zone was last mowed and last completed, as Unix seconds.

    ``stored`` is the previous answer, ``zones`` the coverage zones (id, name,
    finished area, percentage, end time). A zone was mowed when its finished
    area has grown since it was last seen while the mower is mowing it --
    ``working``, the zone it reports, or any zone when it reports none -- or at
    its end time if that is later, which also covers a mow while Home
    Assistant was off. Growth at any other time is the cloud working a zone's
    area out again once a mow is over, not a mow. It was completed
    at the end time of a session that left it at 100 %, or, with no end time,
    when it was seen reaching 100 %. A zone started over keeps both: that is
    what they are for. Zones no longer reported are dropped.
    """
    out: dict[int, dict] = {}
    for zone in zones:
        zid = zone.get("id")
        if zid is None:
            continue
        before = stored.get(zid) or {}
        mowed, completed = before.get("mowed"), before.get("completed")
        fin, pct, end = zone.get("finished"), zone.get("pct"), _unix(zone.get("end"))
        if end is not None:
            end = min(end, now)
        prev_fin, prev_pct = before.get("finished"), before.get("pct")
        if (
            mowing
            and (working is None or working == zid)
            and fin is not None
            and prev_fin is not None
            and fin > prev_fin + _ZONE_GROWTH_M2
        ):
            mowed = now
        if end is not None and (mowed is None or end > mowed):
            mowed = end
        if pct is not None and pct >= 100:
            if end is not None:
                if completed is None or end > completed:
                    completed = end
            elif prev_pct is not None and prev_pct < 100:
                completed = now
        out[zid] = {
            "name": zone.get("name") or before.get("name"),
            "mowed": mowed,
            "completed": completed,
            "finished": fin if fin is not None else prev_fin,
            "pct": pct if pct is not None else prev_pct,
        }
    return out


def _swath_width_m(device_info: Any) -> float:
    """Cutting width in metres, from the mower when it says so.

    ``mowingPathWidth`` is millimetres. Bounded before use: a nonsense value
    would either hide the trail or paint over the whole lawn, and neither
    failure would be obvious as a bad reading.
    """
    mm = _as_int(_find(device_info, "mowingPathWidth"))
    if mm is None or not 100 <= mm <= 1000:
        return SWATH_WIDTH_M
    return mm / 1000.0


def _number_limits(device_info: Any) -> dict[str, dict[str, int]]:
    """Per-setting min/max the mower publishes for itself.

    ``batteryConfig`` is absent or empty on some models, and a bound is only
    used when the mower gives both ends of it -- half a range is worse than the
    static one, since it would silently widen the other side.
    """
    out: dict[str, dict[str, int]] = {}
    for entity_key, lo_key, hi_key in (
        ("return_battery_level", "returnBatteryLevelMin", "returnBatteryLevelMax"),
        ("charging_limit", "chargingLimitMin", "chargingLimitMax"),
    ):
        lo = _as_int(_find(device_info, lo_key))
        hi = _as_int(_find(device_info, hi_key))
        if lo is not None and hi is not None and lo < hi:
            out[entity_key] = {"min": lo, "max": hi}
    return out


def _compute_next_mow(set_list: Any, now: Any):
    """Next scheduled mow as a ``datetime`` (the caller formats it).

    Returned as a datetime rather than a string because the poll loop needs to
    know how far away it is, not just how to print it.

    Reads the *live* plan via :func:`_schedule_source` (``workPlanV2``, NOT the
    dead legacy ``plan`` field). Each entry is ``{day:1-7 (1=Sun), open:0/1,
    period:[{start_time,end_time,...}|[start,end]]}`` where start/end are
    15-minute slot indices from 00:00 (19 -> 04:45). Returns the soonest upcoming
    open day+start relative to ``now`` (searching a full week including today),
    or ``None`` if nothing is scheduled.
    """
    # The weekly plan has a master on/off (startPlan): with it off the plan is
    # still stored but never runs, so promising a next mow would be misleading.
    if _as_bool(_find(set_list, "startPlan", "start_plan")) is False:
        return None
    plan = _schedule_source(set_list)
    if not isinstance(plan, list):
        return None
    day_starts: dict[int, list[int]] = {}
    for entry in plan:
        if not isinstance(entry, dict) or not _as_bool(entry.get("open")):
            continue
        day = _as_int(entry.get("day"))
        if day is None:
            continue
        for period in entry.get("period") or []:
            start = None
            if isinstance(period, (list, tuple)) and period:
                start = _as_int(period[0])
            elif isinstance(period, dict):
                start = _as_int(period.get("start_time"))
            if start is not None:
                day_starts.setdefault(day, []).append(start)
    if not day_starts:
        return None
    now_day = (now.weekday() + 1) % 7 + 1  # py Mon=0..Sun=6 -> Navimow 1=Sun..7=Sat
    now_slot = (now.hour * 60 + now.minute) / 15.0
    for offset in range(0, 8):
        day = ((now_day - 1 + offset) % 7) + 1
        for start in sorted(day_starts.get(day, [])):
            if offset == 0 and start <= now_slot:
                continue
            hh, mm = divmod(start * 15, 60)
            if hh > 23:
                continue
            return (now + timedelta(days=offset)).replace(
                hour=hh, minute=mm, second=0, microsecond=0
            )
    return None


class NavimowCoordinator(DataUpdateCoordinator[dict]):
    """Aggregates one mower's state for all platforms."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name="navimow_pro",
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        )
        self.entry = entry
        data = entry.data
        region = data.get(CONF_REGION) or DEFAULT_REGION
        self.client = NavimowCloudClient(
            device_id=data[CONF_DEVICE_ID],
            tokens=Tokens(
                access_token=data.get(CONF_ACCESS_TOKEN, ""),
                refresh_token=data.get(CONF_REFRESH_TOKEN, ""),
                region=region,
            ),
            uid=data.get(CONF_UID, ""),
            region=region,
            language=data.get(CONF_LANGUAGE, DEFAULT_LANGUAGE),
            # Resolved at setup; older entries have none -> derived from region.
            host=data.get(CONF_MOWER_HOST) or None,
        )
        self.sn: str = data[CONF_VEHICLE_SN]
        self.vehicle_type: int = int(data.get(CONF_VEHICLE_TYPE, 0) or 0)
        self._cycle = 0
        # Set after a command so the next poll also re-reads the settings group.
        # Without it a written setting appears to bounce back: the write lands,
        # but the entity keeps showing the cached set_list until the slow cycle
        # comes round -- up to 12 minutes once idle polling slowed to 120 s.
        self._force_slow = False
        self._setting_write_lock = asyncio.Lock()
        self._setting_checks: dict[str, asyncio.Task] = {}
        self.setting_writes: dict[str, dict[str, Any]] = {}
        self._settings_read_generation = 0
        self._settings_read_success = False
        # Next scheduled mow, kept from the last parse so the poll loop can tell
        # when to stop idling (see _poll_interval).
        self._next_mow_at: Any = None
        self._raw_cache: dict[str, Any] = {}
        # Parsed map geometry, cached across cycles (the map rarely changes).
        self._map_geometry: dict | None = None
        self._map_cache_key: tuple | None = None
        # Mowed-trail reconstruction, one trail per zone (see _update_trail).
        # Mutated in the executor thread, so it is guarded by a lock against an
        # overlapping command-triggered refresh.
        self._trail_zones: dict[int, list[list[float]]] = {}
        self._trail_lock = threading.Lock()
        self._prev_state_code: str | None = None
        # The last sample kept, whatever its zone: the next must move from it.
        self._trail_tail: tuple[float, float] | None = None
        # Each zone's coverage as last seen: a fall is the cloud starting it over.
        self._zone_pct: dict[int, int] = {}
        # When each zone was last mowed and last completed (see _zone_times),
        # persisted with the trail.
        self._zone_times: dict[int, dict] = {}
        # Where each zone's trail stood when the mower last left the dock: what
        # comes after belongs to the job now running and survives its reset.
        self._trail_marks: dict[int, int] = {}
        # The zone last reported as being worked, for samples that come without.
        self._trail_last_zone: int | None = None
        # A trail saved by an older version, as one list: shared among the zones
        # once their outlines are known.
        self._trail_split_pending = False
        # For mowers with no per-zone coverage: polls still allowed for the
        # working zone's progress to say whether a mow is a new job (#15).
        self._trail_decide_polls = 0
        # Persist the trail across restarts (loaded in async_load_trail, saved
        # debounced from _async_update_data only when _trail_dirty is set).
        self._trail_store: Store = trail_store(hass, entry.entry_id)
        self._trail_dirty = False
        self._last_trail_save = 0.0  # time.monotonic() of the last real write
        # The mower's own path (beta): per zone as last read, and where our own
        # trail for that zone stood then -- what came after is the live tail.
        options = getattr(entry, "options", None) or {}
        self._path_enabled = bool(options.get(OPT_MOWER_PATH, True))
        self.blade_gaps = bool(options.get(OPT_BLADE_GAPS, True))
        self._paths: dict[int, dict] = {}
        self._path_marks: dict[int, int] = {}
        self._path_read = 0.0
        self._path_primed = False
        self._path_was_docked: bool | None = None
        self._path_status = "off" if not self._path_enabled else "not read yet"
        # The message feed (#28): the state at the last poll, until when to keep
        # reading it after a return / dock / fault, and when it was last read.
        self._messages_state: str | None = None
        self._messages_until = 0.0
        self._messages_read = 0.0
        # The mowing reports and the weather hold: when each is next read, and
        # the month the reports were read for (a new month reads them at once).
        self._reports_next = 0.0
        self._reports_month: str | None = None
        self._weather_next = 0.0
        # The real-scene overlay (opt-in): the parsed terrain, the
        # version it is for, and when to look again.
        self._real_scene = bool(options.get(OPT_REAL_SCENE, False))
        self._terrain: dict | None = None
        self._terrain_version: Any = None
        self._terrain_next = 0.0
        # A fault, and how many polls in a row have since reported nothing. The
        # fault is held over a short run of quiet polls (see _hold_error).
        self._error_held: tuple[str | None, list[str]] | None = None
        self._error_quiet_polls = 0
        # User's pending zone choice for the native lawn_mower "mow" button.
        # The zone select only STORES this (does not start); the mower's
        # start_mowing reads it. Empty list = all zones. In-memory (resets on
        # restart to "all").
        self.selected_zone_ids: list[int] = []
        # Firmware version for the device page (#33): when to read it next, the
        # version last read, and the one last written to the device registry.
        self._firmware_next = 0.0
        self.sw_version: str | None = None
        self._sw_version_applied: str | None = None

    def _hold_error(
        self, has_error: bool, text: str | None, codes: list[str]
    ) -> tuple[bool, str | None, list[str]]:
        """Keep a reported fault alive across a short run of quiet polls.

        The fault endpoint does not always repeat itself while the mower is still
        stopped, so believing the first empty answer made the Problem sensor drop
        and come back -- an automation waiting on it fired twice for one fault.

        Deliberately a debounce and not a permanent latch: this runs on data we
        cannot re-check, and a Problem sensor stuck on for a fault that really did
        clear is its own kind of wrong. A genuine clear is reported a few seconds
        later than before; a flap is not reported at all.
        """
        if has_error:
            self._error_held = (text, codes)
            self._error_quiet_polls = 0
            return True, text, codes
        held = self._error_held
        if held is None:
            return False, None, []
        self._error_quiet_polls += 1
        if self._error_quiet_polls < ERROR_CLEAR_POLLS:
            held_text, held_codes = held
            return True, held_text, held_codes
        self._error_held = None
        self._error_quiet_polls = 0
        return False, None, []

    async def async_load_trail(self) -> None:
        """Restore the persisted mowed trail (call before the first refresh).

        SN-guarded: ignore data saved for a different mower (e.g. after a backup
        restore). Restores each zone's last coverage too, so a zone the cloud
        started over while HA was off is still seen to have fallen, and
        ``_prev_state_code`` for mowers that rely on the leaving-the-dock rule.
        A trail saved as one list by an older version is kept, and shared among
        the zones once the map is known. Never raises -- persistence must not
        block setup.
        """
        try:
            data = await self._trail_store.async_load()
        except Exception:  # noqa: BLE001 - never block setup over persistence
            _LOGGER.debug("trail: restore failed", exc_info=True)
            return
        if not isinstance(data, dict) or data.get("sn") != self.sn:
            return

        def points(raw: Any) -> list[list[float]]:
            out: list[list[float]] = []
            for p in raw if isinstance(raw, list) else []:
                if isinstance(p, (list, tuple)) and len(p) >= 2:
                    try:
                        out.append([float(p[0]), float(p[1])])
                    except (TypeError, ValueError):
                        continue
            return out[-TRAIL_MAX_POINTS:]

        zones: dict[int, list[list[float]]] = {}
        split = False
        if isinstance(data.get("zones"), dict):
            for key, raw in data["zones"].items():
                zid = _as_int(key)
                pts = points(raw)
                if zid is not None and pts:
                    zones[zid] = pts
        elif isinstance(data.get("trail"), list):
            # Saved before trails were kept per zone: one list for the lawn.
            pts = points(data["trail"])
            if pts:
                zones[0] = pts
                split = True
        zone_pct: dict[int, int] = {}
        if isinstance(data.get("zone_pct"), dict):
            for key, pct in data["zone_pct"].items():
                zid, val = _as_int(key), _as_int(pct)
                if zid is not None and val is not None:
                    zone_pct[zid] = val
        zone_times: dict[int, dict] = {}
        if isinstance(data.get("zone_times"), dict):
            for key, row in data["zone_times"].items():
                zid = _as_int(key)
                if zid is None or not isinstance(row, dict):
                    continue
                zone_times[zid] = {
                    "name": row.get("name") if isinstance(row.get("name"), str) else None,
                    "mowed": _as_float(row.get("mowed")),
                    "completed": _as_float(row.get("completed")),
                    "finished": _as_float(row.get("finished")),
                    "pct": _as_int(row.get("pct")),
                }
        with self._trail_lock:
            self._trail_zones = zones
            self._trail_split_pending = split
            self._zone_pct = zone_pct
            self._zone_times = zone_times
            prev = data.get("prev_state_code")
            self._prev_state_code = prev if isinstance(prev, str) else None
        _LOGGER.debug(
            "trail: restored %d points in %d zones",
            sum(len(p) for p in zones.values()), len(zones),
        )

    def _trail_store_data(self) -> dict:
        """Snapshot of the trail for the persistent store (read at write time)."""
        with self._trail_lock:
            return {
                "sn": self.sn,
                "prev_state_code": self._prev_state_code,
                "zones": {str(z): list(p) for z, p in self._trail_zones.items() if p},
                "zone_pct": {str(z): v for z, v in self._zone_pct.items()},
                "zone_times": {str(z): dict(v) for z, v in self._zone_times.items()},
            }

    # ------------------------------------------------------------------ poll
    async def _async_update_data(self) -> dict:
        try:
            # A poll must not observe a device write before its cloud save.
            async with self._setting_write_lock:
                snapshot = await self.hass.async_add_executor_job(self._fetch_blocking)
        except NavimowAuthError as err:
            # Back the poll off so a dead session isn't retried every 3 s.
            self.update_interval = timedelta(seconds=DEFAULT_SCAN_INTERVAL)
            if is_auth_error(err.code):
                # The code really means the session/token is no longer valid
                # (token expired/empty, wrong user, kicked from another device).
                # Only then trigger the HA reauth flow (user re-enters the
                # password) -- it is the one recovery, since the password isn't
                # stored.
                raise ConfigEntryAuthFailed(str(err)) from err
            # A transient failure that only surfaced as an auth error: a cloud
            # communication blip giving "no uid" (e.g. 4101), or a passport
            # refresh that failed for a non-session reason (e.g. 90060). Keep
            # retrying with the normal backoff instead of stranding the user in a
            # manual reauth for a problem that clears on its own (#36).
            raise UpdateFailed(f"auth error, retrying: {err}") from err
        except NavimowError as err:
            # Don't keep hammering the cloud every 3 s through an outage.
            self.update_interval = timedelta(seconds=DEFAULT_SCAN_INTERVAL)
            raise UpdateFailed(f"API error: {err}") from err

        self._persist_session()
        # Persist the trail only when it changed. async_delay_save is a
        # trailing-edge debounce (each call resets its timer), so during a
        # continuous mow -- polled every few seconds -- it would never fire;
        # throttle a real checkpoint every _TRAIL_SAVE_DELAY seconds and use the
        # delayed save for the final flush after the trail stops changing (also
        # flushed on a graceful restart via HA's final-write listener). Writes
        # stay bounded (~1 per 30 s while mowing, none while docked/idle) to
        # spare the SD card. Best-effort: never let persistence break a poll.
        if self._trail_dirty:
            self._trail_dirty = False
            try:
                now = time.monotonic()
                if now - self._last_trail_save >= _TRAIL_SAVE_DELAY:
                    self._last_trail_save = now
                    await self._trail_store.async_save(self._trail_store_data())
                else:
                    self._trail_store.async_delay_save(
                        self._trail_store_data, _TRAIL_SAVE_DELAY
                    )
            except Exception:  # noqa: BLE001 - persistence must not break polling
                _LOGGER.debug("trail: save failed", exc_info=True)
        self._sync_sw_version()
        self.update_interval = timedelta(seconds=self._poll_interval(snapshot))
        return snapshot

    def _poll_interval(self, snapshot: dict) -> int:
        """How long to wait before the next poll.

        Cut-time is sampled densely because that is what reconstructs the mowed
        path on the map -- the cloud never exposes the actual stripes, so the
        trail is only as good as the sampling. Everything else is as slow as it
        can be without the integration feeling dead:

        * mowing        -- dense, the map depends on it
        * returning     -- fast, the position still moves
        * faulted       -- attentive, a stuck mower is what people want to see
        * mow due soon  -- attentive, so a job's start is never missed
        * idle in dock  -- slow; nothing changes but the battery
        """
        code = snapshot["state_code"]
        if code == STATE_MOWING:
            return MOW_SCAN_INTERVAL
        if code in ACTIVE_STATES:
            return FAST_SCAN_INTERVAL
        if snapshot.get("error") or code not in KNOWN_STATES:
            return DEFAULT_SCAN_INTERVAL

        when = self._next_mow_at
        if when is not None:
            due_in = (when - dt_util.now()).total_seconds()
            if 0 <= due_in <= MOW_SOON_WINDOW:
                return DEFAULT_SCAN_INTERVAL
        return IDLE_SCAN_INTERVAL

    @property
    def map_inventory(self) -> dict[str, Any] | None:
        """Names and counts of what the map blob carries (read-only; diagnostics).

        Only key names, element type names and how many of each -- no geometry
        and no coordinates. It answers "is the thing I want even in there, and
        what is it called?" without anyone having to send a raw map.
        """
        return (self._map_geometry or {}).get("inventory")

    @property
    def raw_payloads(self) -> dict[str, Any]:
        """Last raw cloud responses, keyed by endpoint (read-only; diagnostics).

        What a given model does or does not report is the first thing to check
        when a field shows up empty, so the dump exposes these alongside the
        parsed snapshot.
        """
        return dict(self._raw_cache)

    def _fetch_blocking(self) -> dict:
        """Runs in an executor thread. Fetches + parses one snapshot."""
        self._settings_read_success = False
        sn, vtype = self.sn, self.vehicle_type
        raw = self._raw_cache

        # One-time static info (model, area limits).
        if "device_info" not in raw:
            try:
                raw["device_info"] = self.client.device_info(sn)
            except NavimowAuthError:
                raise
            except NavimowError:
                raw["device_info"] = {}

        self._maybe_fetch_firmware()

        # Which group this cycle fetches. Decided up front because auth-list
        # below only wants refreshing on a slow one.
        self._cycle = (self._cycle + 1) % SLOW_REFRESH_EVERY
        slow = self._cycle == 1 or "set_list" not in raw or self._force_slow
        self._force_slow = False

        # Fast, every cycle.
        raw["index2"] = self.client.index2(sn)
        # auth-list carries the mower name and model -- both static -- plus a
        # fallback for the state and battery, so asking for it every cycle was a
        # wasted request (#6). Refresh it on the slow cycle, and immediately,
        # whatever the cycle, when this firmware's index2 did NOT carry a field
        # auth-list backstops: the fallback then stays as fresh as it ever was,
        # and nobody loses it silently. The two conditions mirror the fallbacks
        # in _parse exactly (falsy state, absent soc).
        index2 = raw.get("index2") or {}
        if (
            slow
            or "auth_list" not in raw
            or not index2.get("vehicle_state")
            or index2.get("soc") is None
        ):
            raw["auth_list"] = self.client.auth_list()
        try:
            raw["location"] = self.client.location(sn, vtype)
        except NavimowAuthError:
            raise  # unrecoverable auth failure -> reauth (never swallow)
        except NavimowError:
            raw.setdefault("location", {})
        # Per-zone coverage (cheap; persists for the last session even when docked).
        try:
            raw["path_info_time"] = self.client.path_info_time(sn)
        except NavimowAuthError:
            raise
        except NavimowError:
            raw.setdefault("path_info_time", [])

        # Fault detail: only worth a request when something looks wrong, so the
        # normal polling loop stays as light as it is today. index2's inline array
        # is empty even while the mower sits stopped with a fault, so an unfamiliar
        # state code is the trigger that matters.
        state_code = _state_code(raw.get("index2") or {})
        if (raw.get("index2") or {}).get("error_data") or (
            state_code and state_code not in KNOWN_STATES
        ):
            try:
                raw["errors"] = self.client.errors(sn, vtype)
                _LOGGER.debug("fault payload (state %s): %s", state_code, raw["errors"])
            except NavimowAuthError:
                raise
            except NavimowError:
                raw.setdefault("errors", {})
        else:
            raw["errors"] = {}

        # The app's message feed (#28): on the slow cycle, and for a few minutes
        # after the mower heads home, docks or stops on a fault -- the message
        # explaining why can land a little after the state does.
        now = time.monotonic()
        prev_state, self._messages_state = self._messages_state, state_code
        if (
            prev_state is not None
            and state_code != prev_state
            and (
                state_code == STATE_RETURNING
                or is_docked(state_code)
                or (state_code and state_code not in KNOWN_STATES)
            )
        ):
            self._messages_until = now + _MESSAGES_FOLLOWUP_S
        if (
            slow
            or "messages" not in raw
            or (now < self._messages_until and now - self._messages_read >= _MESSAGES_GAP_S)
        ):
            self._messages_read = now
            try:
                raw["messages"] = self.client.messages(sn)
            except NavimowAuthError:
                raise
            except NavimowError:
                raw.setdefault("messages", {})

        self._maybe_fetch_path(raw, state_code)
        self._maybe_fetch_reports(raw)
        self._maybe_fetch_weather(raw)
        self._maybe_fetch_terrain()

        # Slow, only every N cycles (or on the first successful fetch).
        if slow:
            getters = {
                "set_list": lambda: self.client.set_list(sn),
                "maintenance": lambda: self.client.maintenance(sn),
                "today_plan": lambda: self.client.today_plan(sn, vtype),
                "map_list": lambda: self.client.map_list(sn),
            }
            for key, getter in getters.items():
                try:
                    raw[key] = getter()
                    if key == "set_list":
                        self._settings_read_generation += 1
                        self._settings_read_success = True
                except NavimowAuthError:
                    raise
                except NavimowError:
                    raw.setdefault(key, {})
            # Map geometry: fetch + decode on the slow cycle, cached by map
            # id/edit-time so the 2 KB blob is only downloaded when it changes.
            self._maybe_fetch_map(raw)
        return self._parse(raw)

    def _maybe_fetch_firmware(self) -> None:
        """Read the firmware version at startup, then twice a day (#33)."""
        now = time.monotonic()
        if now < self._firmware_next:
            return
        try:
            version = firmware_version(
                self.client.firmware_list(self.sn, self.vehicle_type)
            )
        except NavimowAuthError:
            raise
        except NavimowError:
            self._firmware_next = now + _FIRMWARE_RETRY_S
            return
        self._firmware_next = now + _FIRMWARE_REFRESH_S
        if version:
            self.sw_version = version

    def _maybe_fetch_terrain(self) -> None:
        """Read the real-scene package when enabled, only as its version changes.

        A mower without one answers with no URL, so the overlay
        simply never appears -- the option gates the request, the data gates
        the drawing.
        """
        if not self._real_scene:
            return
        now = time.monotonic()
        if now < self._terrain_next:
            return
        try:
            info = self.client.iot_file(self.sn)
        except NavimowAuthError:
            raise
        except NavimowError:
            self._terrain_next = now + _TERRAIN_RETRY_S
            return
        self._terrain_next = now + _TERRAIN_REFRESH_S
        url = (info or {}).get("url")
        version = (info or {}).get("version")
        if not url:
            self._terrain = None
            return
        if version is not None and version == self._terrain_version and self._terrain:
            return
        terrain = _fetch_terrain(url)
        if terrain:
            self._terrain = terrain
            self._terrain_version = version

    def _maybe_fetch_reports(self, raw: dict) -> None:
        """Read the app's mowing reports hourly, and at once when a month begins.

        A month's figure must not outlive its month, so it is dropped when the
        month changes, before the new one is asked for.
        """
        now = time.monotonic()
        today = dt_util.now().date()
        month = f"{today.year}-{today.month}"
        if now < self._reports_next and month == self._reports_month:
            return
        if month != self._reports_month:
            raw.pop("report_month", None)
        self._reports_month = month
        query_time = f"{today.year}-{today.month}-{today.day}"
        answered = False
        for key, getter in (
            ("report_total", lambda: self.client.report_total(self.sn)),
            ("report_month", lambda: self.client.report_month(self.sn, query_time)),
        ):
            try:
                raw[key] = getter()
                answered = True
            except NavimowAuthError:
                raise
            except NavimowError:
                raw.setdefault(key, {})
        self._reports_next = now + (_REPORTS_REFRESH_S if answered else _REPORTS_RETRY_S)

    def _maybe_fetch_weather(self, raw: dict) -> None:
        """Read the weather hold every few minutes, every minute while one lasts."""
        now = time.monotonic()
        if now < self._weather_next:
            return
        try:
            raw["weather"] = self.client.weather(self.sn)
        except NavimowAuthError:
            raise
        except NavimowError:
            raw.setdefault("weather", {})
        hold = (_parse_weather(raw.get("weather")) or {}).get("state")
        self._weather_next = now + (_WEATHER_HOLD_S if hold not in (None, "none") else _WEATHER_IDLE_S)

    def _sync_sw_version(self) -> None:
        """Put a firmware version read after startup on the device page.

        Entities hand over their device info only when they are added, so a
        version that turns up or changes later -- an update, or a first read
        that failed -- has to be written to the device registry.
        """
        version = self.sw_version
        if not version or version == self._sw_version_applied:
            return
        try:
            registry = dr.async_get(self.hass)
            # A newer Home Assistant keeps identifiers unique per config entry
            # and deprecates the lookup across all of them (it stops working
            # in 2027.8); an older one has only that lookup.
            by_identifier = getattr(registry, "async_get_device_by_identifier", None)
            if by_identifier is not None:
                device = by_identifier((DOMAIN, self.sn), self.entry.entry_id)
            else:
                device = registry.async_get_device(identifiers={(DOMAIN, self.sn)})
            if device is None:
                return  # not registered yet: the entities' device info carries it
            if device.sw_version != version:
                registry.async_update_device(device.id, sw_version=version)
            self._sw_version_applied = version
        except Exception:  # noqa: BLE001 - the device page must not break a poll
            _LOGGER.debug("firmware: device registry update failed", exc_info=True)

    def _maybe_fetch_path(self, raw: dict, state_code: str) -> None:
        """Read the mower's own path when it is worth it (beta).

        Once after a restart for every zone with progress; every _PATH_MOWING_S
        for the zone being cut; once for the job's zones when the mower docks.
        Never for a zone at 0 % -- what the cloud keeps there belongs to an
        earlier job -- and a zone's path is dropped when its coverage falls to 0
        or a new cycle starts on it. A failure keeps what was read before; a
        host that cannot decode the answer stops asking.
        """
        if not self._path_enabled or self._path_status == "no zstd decoder":
            return
        cov: dict[int, tuple[int, int | None]] = {}
        for item in raw.get("path_info_time") or []:
            if isinstance(item, dict):
                zid = _as_int(item.get("partitionId"))
                if zid:
                    cov[zid] = (_as_int(item.get("partitionPercentage")) or 0, _as_int(item.get("startTime")))
        with self._trail_lock:
            for zid in list(self._paths):
                pct, start = cov.get(zid, (0, None))
                old = self._paths[zid].get("start")
                if not pct or (start and old and start != old):
                    del self._paths[zid]
                    self._path_marks.pop(zid, None)

        now = time.monotonic()
        docked = is_docked(state_code)
        with_progress = sorted(z for z, (p, _) in cov.items() if p)
        want: list[int] = []
        if not self._path_primed:
            want = with_progress
        elif state_code == STATE_MOWING:
            location = raw.get("location") or {}
            index2 = raw.get("index2") or {}
            active_id, _ = _parse_work_position(
                location.get("map_work_position") or index2.get("map_work_position")
            )
            if active_id in with_progress and now - self._path_read >= _PATH_MOWING_S:
                want = [active_id]
        elif docked and self._path_was_docked is False:
            want = with_progress
        self._path_was_docked = docked
        if not cov:
            return
        self._path_primed = True
        if not want:
            return
        self._path_read = now
        try:
            payload = self.client.path_data(self.sn, want)
        except NavimowAuthError:
            raise
        except NavimowError as err:
            self._path_status = f"error {err.code}"
            return
        rows = _decode_path_data(payload)
        if rows is None:
            self._path_status = "no zstd decoder" if not _zstd_available() else "unreadable answer"
            return
        with self._trail_lock:
            for row in rows:
                parsed = _parse_path_row(row)
                if parsed and parsed["zone"] in want and parsed["points"]:
                    self._paths[parsed["zone"]] = parsed
                    self._path_marks[parsed["zone"]] = len(self._trail_zones.get(parsed["zone"]) or [])
        self._path_status = "ok"

    def _path_snapshot(self, trail_zones: dict) -> tuple[dict, dict]:
        """What the map draws from the mower's path, and a summary for diagnostics."""
        if not self._path_enabled:
            return {}, {"state": "off"}
        draw: dict[int, list] = {}
        zones: dict[int, dict] = {}
        with self._trail_lock:
            for zid, path in self._paths.items():
                own = trail_zones.get(zid) or []
                tail = own[min(self._path_marks.get(zid, len(own)), len(own)):]
                draw[zid] = _path_runs(path["points"], self.blade_gaps, tail)
                zones[zid] = {
                    "points": len(path["points"]),
                    "blade_off": path["blade_off"],
                    "left_out": path.get("left_out"),
                    "tail": len(tail),
                    "summary": path.get("summary"),
                }
        return draw, {"state": self._path_status, "blade_gaps": self.blade_gaps, "zones": zones}

    def _maybe_fetch_map(self, raw: dict) -> None:
        """Fetch + decode the map once, then only when the map version changes."""
        location = raw.get("location") or {}
        map_id = location.get("map_id")
        map_base_id = location.get("map_base_id")
        edit_time = location.get("map_edit_time")
        # Fall back to map-list when get-location has no usable ids. A
        # first-generation H mower reports them as 0, and 0 was taken for a real
        # id: position and trail worked, the map never loaded (#22; found on an
        # H1500 by vahesoo).
        if not (_valid_map_id(map_id) and _valid_map_id(map_base_id)):
            map_list = raw.get("map_list")
            for item in map_list if isinstance(map_list, list) else []:
                if (
                    isinstance(item, dict)
                    and _valid_map_id(item.get("map_id"))
                    and _valid_map_id(item.get("map_base_id"))
                ):
                    map_id, map_base_id = item["map_id"], item["map_base_id"]
                    edit_time = item.get("edittime")
                    break
            else:
                return

        key = (str(map_id), str(map_base_id), str(edit_time))
        if self._map_geometry is not None and self._map_cache_key == key:
            return  # cached geometry is still current.

        # Prefer the UNCOMPRESSED map-detail (plain JSON, no zstd dependency);
        # fall back to the zstd-compressed variant only if plain fails/empty.
        geometry: dict | None = None
        try:
            plain = self.client.map_detail_plain(self.sn, str(map_id), str(map_base_id))
            geometry = _parse_map_detail_plain(plain)
        except NavimowError:
            geometry = None
        if geometry is None:
            try:
                blob = self.client.map_detail(self.sn, str(map_id), str(map_base_id))
                geometry = _parse_map_detail(blob)
            except NavimowError:
                return
        if geometry is None:
            return

        # Optional dock/approach path (a different, docking-local frame -> we do
        # NOT render it, but keep it available for debugging / future overlays).
        try:
            station_raw = self.client.station_map(self.sn, str(map_id), str(map_base_id))
            pts = _points_xy((station_raw or {}).get("points"))
            if pts:
                geometry["station_map"] = {
                    "points": pts,
                    "start_from_pile": bool((station_raw or {}).get("start_from_pile")),
                }
        except NavimowError:
            pass

        self._map_geometry = geometry
        self._map_cache_key = key

    # ------------------------------------------------------------- persist
    def _persist_session(self) -> None:
        state = self.client.session_state()
        merged = {
            **self.entry.data,
            CONF_ACCESS_TOKEN: state["access_token"],
            CONF_REFRESH_TOKEN: state["refresh_token"],
            CONF_UID: state["uid"],
            CONF_REGION: state["region"],
        }
        if merged != dict(self.entry.data):
            self.hass.config_entries.async_update_entry(self.entry, data=merged)

    # --------------------------------------------------------------- parsing
    def _auth_item(self, auth_list: Any) -> dict:
        if isinstance(auth_list, list):
            for it in auth_list:
                if isinstance(it, dict) and str(it.get("vehicle_sn")) == self.sn:
                    return it
            if auth_list and isinstance(auth_list[0], dict):
                return auth_list[0]
        return {}

    def _resolve_zones(self, current_ids: list[int]) -> list[dict]:
        """Available-zone list. Priority: real map zones > Options > current.

        The primary source is the decoded map geometry (``sub_maps``), which
        gives the real partition ids and names (e.g. id 1 "Zone 1", id 5
        "Zone 2"). The Options-flow ``id:name`` mapping is only a last-resort
        fallback for when the map cannot be decoded.
        """
        zones: list[dict] = []
        # 1) Real zones from the decoded map (sub_maps).
        for z in (self._map_geometry or {}).get("zones") or []:
            zid = z.get("id")
            if zid is None:
                continue
            zones.append({"id": zid, "name": z.get("name") or f"Zone {zid}", "area": z.get("area")})
        # 2) Fallback: user-configured mapping via the Options flow.
        if not zones:
            zones = _parse_zone_options(self.entry.options.get(OPT_ZONES))
        # 3) Last resort: whatever region is currently selected/mowing.
        if not zones and current_ids:
            zones = [{"id": rid, "name": f"Zone {rid}"} for rid in current_ids]

        # Attach the encoded command payloads.
        for z in zones:
            z["partition_ids_hex"] = encode_partition_ids([z["id"]])
        return zones

    def _parse(self, raw: dict) -> dict:
        index2 = raw.get("index2") or {}
        auth = self._auth_item(raw.get("auth_list"))
        location = raw.get("location") or {}
        set_list = raw.get("set_list") or {}
        maintenance = raw.get("maintenance") or {}
        today_plan = raw.get("today_plan") or {}

        # Kept on the instance as well as in the snapshot: the poll loop uses the
        # distance to it to decide when to come back to the attentive rate.
        next_mow_at = _compute_next_mow(set_list, dt_util.now())
        self._next_mow_at = next_mow_at

        state_code = str(index2.get("vehicle_state") or auth.get("vehicle_state") or "")
        battery = _as_int(index2.get("soc") if index2.get("soc") is not None else auth.get("soc"))
        mowing_progress = _as_int(
            _find(location, "mowing_percentage", "mowingPercentage", "progress")
        )
        network_status = _as_int(index2.get("network_status"))
        online = network_status == 1 if network_status is not None else None

        # Error detection from index2's inline error array (the hint-error
        # endpoint returns a compressed blob we intentionally do not decode).
        error_list = index2.get("error_data") or _find(index2, "errorData", "error_list") or []
        # Two flags on purpose. The HELD one drives the Problem sensor, so a
        # fault that stutters does not flap it. The RAW one drives activity: a
        # mower that has genuinely recovered should read mowing again at once,
        # not stay stuck on Error for the length of the debounce.
        raw_error, raw_text, raw_codes = _parse_errors(raw.get("errors"), error_list)
        has_error, error_text, error_codes = self._hold_error(
            raw_error, raw_text, raw_codes
        )

        # index2.partitionIdList (big-endian) is the zone SELECTION for the job,
        # not where the mower is now: mowing "all zones" lists every one of them.
        # get-location carries the zone actually being cut, so prefer that and
        # keep the selection as an attribute.
        selected_ids = decode_partition_id_list(str(index2.get("partitionIdList") or ""))
        zones = self._resolve_zones(selected_ids)
        zone_names = {z["id"]: z["name"] for z in zones}
        selected_zones = (
            [zone_names.get(i, f"Zone {i}") for i in selected_ids] if selected_ids else ["All"]
        )
        # The zone actually being cut lives in map_work_position (present in both
        # location and index2); None while docked or between zones.
        active_id, active_pct = _parse_work_position(
            location.get("map_work_position") or index2.get("map_work_position")
        )
        if active_id:
            current_zone = zone_names.get(active_id, f"Zone {active_id}")
        elif selected_ids:
            current_zone = ", ".join(selected_zones)
        else:
            current_zone = "All"
        map_geom = self._map_geometry or {}

        # Coverage (per-zone %) + reconstructed mowed trail (accumulated position).
        position = self._parse_position(location)
        coverage = _parse_coverage(raw.get("path_info_time"), zone_names)
        trail_zones = self._update_trail(
            position, state_code, active_id, active_pct, coverage, map_geom.get("zones")
        )
        zone_times = self._update_zone_times(
            coverage,
            state_activity(state_code, VEHICLE_STATE_TO_ACTIVITY) == ACTIVITY_MOWING,
            active_id or None,
        )
        path_zones, path_status = self._path_snapshot(trail_zones)

        activity = state_activity(state_code, VEHICLE_STATE_TO_ACTIVITY)
        if raw_error:
            activity = ACTIVITY_ERROR

        # --- settings (snake_case when read, camelCase when written)
        night_mow = _as_bool(_find(set_list, "night_mow_switch", "nightMowSwitch"))
        rain_sensor = _as_bool(_find(set_list, "rainSensor", "rain_sensor"))
        rain_detection = _as_bool(_find(set_list, "rainDetectionSwitch", "rain_detection_switch"))
        sound = _as_bool(_find(set_list, "soundSwitch", "sound_switch"))
        power_saving = _as_bool(_find(set_list, "lowPowerSet", "low_power_set"))
        child_lock = _as_bool(_find(set_list, "childLock", "child_lock"))
        # "modern" settings toggles (write via save-set-data + iot_set;
        # feature-detected downstream -- entity created only when the key is
        # actually reported, so other models only see what they have).
        lift_alarm = _as_bool(_find(set_list, "liftSwitch", "lift_switch"))
        mowing_cycle = _as_bool(_find(set_list, "mowingCycle", "mowing_cycle"))
        frost_delay = _as_bool(_find(set_list, "frostSwitch", "frost_switch"))
        snow_delay = _as_bool(_find(set_list, "snowSwitch", "snow_switch"))
        storm_delay = _as_bool(_find(set_list, "stormSwitch", "storm_switch"))
        high_temp_delay = _as_bool(_find(set_list, "highTempSwitch", "high_temp_switch"))
        # vision / advanced: slamSwitch=EFLS (camera positioning),
        # cptSwitch=obstacle avoidance, tractionControl=traction. animalProtection
        # and lightSwitch are write-only (not reported) -> no read here.
        efls = _as_bool(_find(set_list, "slamSwitch", "slam_switch"))
        obstacle_avoid = _as_bool(_find(set_list, "cptSwitch", "cpt_switch"))
        traction = _as_bool(_find(set_list, "tractionControl", "traction_control"))
        night_light_level = _as_int(_find(set_list, "nightLightLevel", "night_light_level"))
        # Master on/off for the weekly plan (startPlan
        # flips 1 -> 0 with the app's schedule toggle; written as a string).
        schedule_enabled = _as_bool(_find(set_list, "startPlan", "start_plan"))
        # rain / weather-forecast zone (distinct from the physical
        # rainSensor/rainDetectionSwitch above): weatherSwitch=master on/off,
        # weatherSensitivity=drizzle 0/light 1/moderate 2, delayedPileSwitch=
        # continue(0)/delay(1), delayedPileSet=delay time (wire = hours*4).
        weather_switch = _as_bool(_find(set_list, "weatherSwitch", "weather_switch"))
        weather_sensitivity = _as_int(_find(set_list, "weatherSensitivity", "weather_sensitivity"))
        rain_behavior = _as_bool(_find(set_list, "delayedPileSwitch", "delayed_pile_switch"))
        # delayedPileSet: the raw wire value, read as hex (number.py divides by
        # the per-entity scale to show hours).
        rain_delay_wire = _rain_delay_wire(
            _find(set_list, "delayedPileSet", "delayed_pile_set")
        )

        settings = {
            "night_mow": night_mow,
            "rain_sensor": rain_sensor,
            "rain_detection": rain_detection,
            "sound": sound,
            "power_saving": power_saving,
            "child_lock": child_lock,
            "lift_alarm": lift_alarm,
            "mowing_cycle": mowing_cycle,
            "frost_delay": frost_delay,
            "snow_delay": snow_delay,
            "storm_delay": storm_delay,
            "high_temp_delay": high_temp_delay,
            "efls": efls,
            "obstacle_avoid": obstacle_avoid,
            "traction": traction,
            "night_light_level": night_light_level,
            # Long treated as write-only. Some mowers do report them (an i215
            # reports both), and where they do the switch can show the real
            # state instead of the "state unknown" pair of buttons.
            "animal_protection": _as_bool(_find(set_list, "animalProtection")),
            "night_light": _as_bool(_find(set_list, "lightSwitch")),
            "schedule_enabled": schedule_enabled,
            "cut_height": _as_int(_find(set_list, "height")),
            # set-list reports these percentages as DECIMAL (10 / 100). Only the
            # app's internal bean and the device (s:mower) write use hex -- the
            # number entities write hex to the robot, decimal to the cloud.
            "return_battery_level": _as_int(_find(set_list, "returnBatteryLevel")),
            "charging_limit": _as_int(_find(set_list, "chargingLimit")),
            # rain / weather-forecast zone
            "weather_switch": weather_switch,
            "weather_sensitivity": weather_sensitivity,
            "rain_behavior": rain_behavior,
            "rain_delay_wire": rain_delay_wire,
        }

        # --- maintenance (blades / chassis) -- field names are firmware-specific
        maint = self._parse_maintenance(maintenance)

        snapshot: dict[str, Any] = {
            # identity / static
            "vehicle_sn": self.sn,
            "vehicle_type": self.vehicle_type,
            "model": str(auth.get("subType") or _find(raw.get("device_info"), "model") or ""),
            "name": str(auth.get("selfDefinedName") or auth.get("vehicle_name") or "Navimow"),
            # core state
            "battery": battery,
            "state_code": state_code,
            "state": _state_label(
                state_code,
                mowing_progress,
                battery,
                _as_int(_find(set_list, "chargingLimit")),
            ),
            "activity": activity,
            "online": online,
            "docked": is_docked(state_code),
            "error": has_error,
            "error_text": error_text,
            # Raw codes, so an automation can match a number instead of prose.
            "error_codes": error_codes,
            # progress / areas
            "mowing_progress": mowing_progress,
            "session_area": _as_float(location.get("subtotal_area")),
            "weekly_area": _as_float(location.get("mowing_week_area")),
            "total_area": (
                map_geom.get("area")
                if map_geom.get("area") is not None
                else _as_float(_find(raw.get("device_info"), "map_area_limit"))
            ),
            "next_mow": next_mow_at.strftime("%a %H:%M") if next_mow_at else None,
            # zones
            "zones": zones,
            "current_zone": current_zone,
            # What the job covers, as opposed to where the mower is right now.
            "selected_zones": selected_zones,
            "current_zone_progress": active_pct,
            "current_zone_ids": selected_ids,
            # weekly mowing schedule (days -> periods -> zones)
            "schedule": _parse_schedule(set_list, zone_names),
            # connectivity
            "signal": _as_int(index2.get("network_signal") or auth.get("network_signal")),
            "signal_wifi": _as_int(index2.get("network_signal_wifi") or auth.get("network_signal_wifi")),
            "signal_4g": _as_int(index2.get("network_signal_4G") or auth.get("network_signal_4G")),
            "network_type": _as_int(index2.get("networkType") or auth.get("networkType")),
            # location / map
            # last_latitude/last_longitude are the ONLY coordinate names this
            # repository has ever seen in a real payload (two user diagnostics,
            # b118344). _find takes the first exact match at a level, so the
            # unprefixed names still win wherever they exist.
            "latitude": _as_float(_find(location, "latitude", "lat", "last_latitude")),
            "longitude": _as_float(
                _find(location, "longitude", "lng", "lon", "last_longitude")
            ),
            "position": position,
            "path": self._parse_path(location),
            # per-zone coverage (%) + reconstructed mowed trail: per zone
            # ({zone id: [[x,y],...]}, 0 = no zone reported) and all of it as one
            # list, for anything that wants the whole lawn.
            "coverage": coverage,
            # when each zone was last mowed and last completed: {id: {name,
            # mowed, completed}}, Unix seconds or None
            "zone_times": zone_times,
            # the app's messages, newest first (None: the feed did not answer)
            "messages": _parse_messages(raw.get("messages")),
            # the app's mowing reports: in all and this month (values None when
            # not answered), and whether the mower holds for the weather
            "reports": _parse_reports(raw.get("report_total"), raw.get("report_month")),
            "weather": _parse_weather(raw.get("weather")),
            # the real-scene orthophoto under the map (opt-in):
            # {bounds:{minX,maxX,minY,maxY}, image:<webp data URI>} or None
            "real_scene": self._terrain if self._real_scene else None,
            # the mower's own path where known (beta): {zone id: [[[x,y],...], ...]}
            "path_zones": path_zones,
            "path_status": path_status,
            "trail_zones": trail_zones,
            "trail": [p for pts in trail_zones.values() for p in pts],
            # decoded map geometry (None until the map is fetched/decoded)
            "map": (
                {
                    "area": map_geom.get("area"),
                    "zones": map_geom.get("zones") or [],
                    "obstacles": map_geom.get("obstacles") or [],
                    "vision_off": map_geom.get("vision_off") or [],
                    "station": map_geom.get("station"),
                    "station_map": map_geom.get("station_map"),
                    "tunnels": map_geom.get("tunnels") or [],
                }
                if map_geom
                else None
            ),
            # groups
            "settings": settings,
            "maintenance": maint,
            # What THIS mower says it can do, straight from device-info, so the
            # cutting-height control is only built for models that have a motor
            # for it and is bounded by the steps the machine itself offers
            # instead of a range copied off a spec sheet.
            "cut_height_supported": _as_int(_find(raw.get("device_info"), "isCutterHeight")) == 1,
            "cut_height_options": [
                h
                for h in (_find(raw.get("device_info"), "mowingHeightList") or [])
                if _as_int(h) is not None
            ],
            # Same idea for the two battery percentages: the mower publishes the
            # range it will accept, and the values hardcoded here were wrong for
            # it (we offered a return level up to 50 where it stops at 20, and a
            # charge ceiling down to 50 where it starts at 70). Absent on some
            # models -- then the descriptor's own bounds stand.
            "number_limits": _number_limits(raw.get("device_info")),
            # The mower states its real cutting width (mm). The map's mowed trail
            # was drawn at a guessed 0.25 m, so on a machine that cuts 0.40 m the
            # covered ground looked far patchier than it was.
            "swath_width_m": _swath_width_m(raw.get("device_info")),
            # raw (for entity extra attributes / debugging)
            "raw": {
                "index2": index2,
                "auth_item": auth,
                "location": location,
                "set_list": set_list,
                "maintenance": maintenance,
                "today_plan": today_plan,
            },
        }
        snapshot["cut_height_control"] = cut_height_control(
            settings.get("cut_height"),
            snapshot["cut_height_supported"],
            snapshot["cut_height_options"],
            remote=not model_lacks(snapshot["model"], "cut_height_remote"),
        )
        return snapshot

    @staticmethod
    def _parse_maintenance(maintenance: Any) -> dict:
        """Blades/chassis life from get-component-maintenance.

        The endpoint returns ``{knife:{setTime,usedTime}, chassis:{...}, ...}``.
        Interpretation (best-effort, documented): ``setTime`` is the user's
        maintenance-reminder interval in HOURS, ``usedTime`` the component
        runtime in MINUTES, so::

            life% = clamp(100 * (1 - usedTime / (setTime * 60)), 0, 100)

        e.g. knife 80h/749min -> 84%, chassis 200h/749min -> 94%. The raw
        setTime/usedTime are surfaced as sensor attributes.
        """
        result = {
            "blades_pct": None,
            "blades_set_hours": None,
            "blades_used_min": None,
            "chassis_pct": None,
            "chassis_set_hours": None,
            "chassis_used_min": None,
        }
        if not isinstance(maintenance, dict):
            return result

        def life(component: Any) -> tuple[int | None, int | None, int | None]:
            if not isinstance(component, dict):
                return None, None, None
            set_hours = _as_float(component.get("setTime"))
            used_min = _as_float(component.get("usedTime"))
            pct = None
            if set_hours is not None and used_min is not None and set_hours > 0:
                pct = 100.0 * (1.0 - used_min / (set_hours * 60.0))
                pct = round(max(0.0, min(100.0, pct)))
            return pct, _as_int(set_hours), _as_int(used_min)

        result["blades_pct"], result["blades_set_hours"], result["blades_used_min"] = life(
            maintenance.get("knife")
        )
        result["chassis_pct"], result["chassis_set_hours"], result["chassis_used_min"] = life(
            maintenance.get("chassis")
        )
        return result

    def _update_zone_times(
        self, coverage: dict | None, mowing: bool = False, working: int | None = None
    ) -> dict[int, dict]:
        """Bring each zone's last mow and completion up to date (see _zone_times).

        With no coverage answer the last known times stand. Persisted with the
        trail whenever a time changes.
        """
        with self._trail_lock:
            zones = (coverage or {}).get("zones") or []
            if zones:
                times = _zone_times(self._zone_times, zones, time.time(), mowing, working)
                if any(
                    (times.get(z) or {}).get(k) != (self._zone_times.get(z) or {}).get(k)
                    for z in set(times) | set(self._zone_times)
                    for k in ("mowed", "completed", "name")
                ):
                    self._trail_dirty = True
                self._zone_times = times
            return {
                zid: {"name": row.get("name"), "mowed": row.get("mowed"),
                      "completed": row.get("completed")}
                for zid, row in self._zone_times.items()
            }

    def _update_trail(
        self,
        position: dict | None,
        state_code: str,
        active_id: int | None = None,
        zone_progress: float | None = None,
        coverage: dict | None = None,
        zone_shapes: list | None = None,
    ) -> dict[int, list[list[float]]]:
        """Accumulate the mowed path from position samples, one trail per zone.

        One trail for the whole lawn, capped at TRAIL_MAX_POINTS, lost the start
        of a job that ran over several days: by the time the mower reached its
        last zones, the first had been cut off the far end (#15). Each zone now
        keeps its own trail under its own cap. A sample goes to the zone the
        mower says it is working, not the one it happens to be over, so a trip
        across one zone to reach another is not kept as a pass on the first; with
        none reported it goes to the last zone that was, and failing that to 0.

        A zone's trail ends when the cloud starts that zone over -- its coverage
        falls to 0, or by ZONE_RESET_DROP points or more. That is the mower's own
        answer to "is this a new job", zone by zone, where the old rule guessed
        it from leaving the dock and took a rain hold's resume for a fresh start.
        What was drawn since the mower last left the dock is kept, since it
        belongs to the job that has just begun. Zone 0 goes with any reset.

        A zone at 0 % keeps only that part too, even if it was never seen higher:
        a trail carried over from an older version, or from a job that ended
        while HA was off, otherwise stayed drawn on a zone the app shows uncut
        (#22).

        Mowers that report no per-zone coverage keep the old rule: a mow leaving
        the dock with the working zone at 0 % is a new job, the question held
        open for TRAIL_DECIDE_POLLS because the progress can lag by a poll or two,
        and "new job" if it never comes.

        While cutting, a sample is kept if it moved at least TRAIL_MIN_STEP_M
        (drops jitter), rounded to the centimetre. Guarded by a lock because it
        runs in an executor thread and a command-triggered refresh may overlap
        the poll.
        """
        with self._trail_lock:
            zones = self._trail_zones
            was_docked = is_docked(self._prev_state_code or "")
            if is_docked(state_code):
                # In the dock there is no job under way to keep points for: a
                # zone started over now loses its whole trail.
                self._trail_marks = {}
            elif was_docked:
                self._trail_marks = {z: len(p) for z, p in zones.items()}
                self._trail_last_zone = None
            if state_code == STATE_MOWING and was_docked:
                self._trail_decide_polls = TRAIL_DECIDE_POLLS
            self._prev_state_code = state_code

            if self._trail_split_pending and zone_shapes:
                self._split_old_trail(zone_shapes)

            pcts = {
                z["id"]: z["pct"]
                for z in (coverage or {}).get("zones") or []
                if z.get("id") is not None and z.get("pct") is not None
            }
            if pcts:
                self._trail_decide_polls = 0
                restarted = False
                for zid, pct in pcts.items():
                    before = self._zone_pct.get(zid)
                    if before is not None and pct < before and (
                        pct == 0 or before - pct >= ZONE_RESET_DROP
                    ):
                        self._restart_zone(zid)
                        restarted = True
                    elif pct == 0:
                        self._restart_zone(zid)
                if restarted:
                    self._restart_zone(0)
                if any(self._zone_pct.get(z) != v for z, v in pcts.items()):
                    self._zone_pct.update(pcts)
                    self._trail_dirty = True
            elif self._trail_decide_polls:
                if state_code != STATE_MOWING:
                    # Back to the dock before it told us anything: no new job to
                    # judge, so leave the trail as it is.
                    self._trail_decide_polls = 0
                else:
                    self._trail_decide_polls -= 1
                    if zone_progress is not None or not self._trail_decide_polls:
                        if not zone_progress:
                            for zid in list(zones):
                                self._restart_zone(zid)
                        self._trail_decide_polls = 0

            if active_id:
                self._trail_last_zone = active_id
            if state_code == STATE_MOWING and position:
                x, y = position.get("x"), position.get("y")
                if x is not None and y is not None:
                    x, y = round(x, 2), round(y, 2)
                    tail = self._trail_tail
                    if tail is None or (x - tail[0]) ** 2 + (y - tail[1]) ** 2 >= TRAIL_MIN_STEP_M ** 2:
                        zid = active_id or self._trail_last_zone or 0
                        pts = zones.setdefault(zid, [])
                        pts.append([x, y])
                        self._trail_tail = (x, y)
                        over = len(pts) - TRAIL_MAX_POINTS
                        if over > 0:
                            del pts[:over]
                            if zid in self._trail_marks:
                                self._trail_marks[zid] = max(0, self._trail_marks[zid] - over)
                        self._trail_dirty = True
            return {z: list(p) for z, p in zones.items() if p}

    def _restart_zone(self, zid: int) -> None:
        """The cloud started this zone over: keep only this job's part of its trail."""
        pts = self._trail_zones.get(zid)
        if pts:
            keep = pts[self._trail_marks.get(zid, len(pts)) :]
            if len(keep) != len(pts):
                self._trail_zones[zid] = keep
                self._trail_dirty = True
        # From here on, whatever the zone gathers belongs to the job under way --
        # also when it had nothing yet, or its next sample would not count.
        self._trail_marks[zid] = 0

    def _split_old_trail(self, zone_shapes: list) -> None:
        """Share a trail saved as one list among the zones it lies in.

        Points in no zone stay in zone 0 until the next reset -- they would be
        clipped from the map anyway.
        """
        self._trail_split_pending = False
        old = self._trail_zones.get(0) or []
        shapes = []
        for z in zone_shapes:
            poly = z.get("polygon") or []
            zid = _as_int(z.get("id"))
            if zid and len(poly) >= 3:
                xs, ys = [p[0] for p in poly], [p[1] for p in poly]
                shapes.append((zid, poly, min(xs), max(xs), min(ys), max(ys)))
        if not old or not shapes:
            return
        moved: dict[int, list[list[float]]] = {}
        rest: list[list[float]] = []
        for x, y in old:
            for zid, poly, x0, x1, y0, y1 in shapes:
                if x0 <= x <= x1 and y0 <= y <= y1 and _point_in(x, y, poly):
                    moved.setdefault(zid, []).append([x, y])
                    break
            else:
                rest.append([x, y])
        for zid, pts in moved.items():
            self._trail_zones[zid] = (pts + self._trail_zones.get(zid, []))[-TRAIL_MAX_POINTS:]
        self._trail_zones[0] = rest
        self._trail_dirty = True

    @staticmethod
    def _parse_position(location: Any) -> dict | None:
        x = _as_float(_find(location, "posture_x", "postureX", "last_posture_x", "x"))
        y = _as_float(_find(location, "posture_y", "postureY", "last_posture_y", "y"))
        # posture_theta is the real heading field (radians); keep older guesses.
        heading = _as_float(
            _find(location, "posture_theta", "last_posture_theta", "posture_yaw", "yaw", "heading", "angle")
        )
        if x is None and y is None:
            return None
        return {"x": x, "y": y, "heading": heading}

    @staticmethod
    def _parse_path(location: Any) -> list | None:
        points = _find(location, "points", "path", "trail")
        if isinstance(points, list) and points:
            return points
        return None

    # -------------------------------------------------------------- commands
    async def async_write_setting(self, key: str, on: bool, operations: list) -> None:
        """Submit both setting stages before refreshing; verify without retrying."""
        async with self._setting_write_lock:
            if previous := self._setting_checks.pop(key, None):
                previous.cancel()
            record = {"requested": on, "submission": "pending", "completed_stages": 0}
            self.setting_writes[key] = record
            results = []

            def write():
                for func, *args in operations:
                    results.append(func(*args))

            try:
                await self.hass.async_add_executor_job(write)
            except Exception:
                record["submission"] = "partial_failure" if results else "failed"
                raise
            else:
                record["submission"] = "submitted"
            finally:
                record["completed_stages"] = len(results)
                self._persist_session()
                self._force_slow = True
                _LOGGER.debug("Setting %s: %s", key, record)
                # Even a failed second stage may have changed the mower. Read
                # it back, but never resubmit a command automatically.
                cmd_num = self.client.cmd_num_of(results[0]) if results else ""
                self._setting_checks[key] = self.hass.async_create_background_task(
                    self._async_check_setting(key, record, cmd_num),
                    f"Navimow setting check: {key}",
                )
        await self.async_request_refresh()

    async def _async_check_setting(self, key: str, record: dict, cmd_num: str) -> None:
        """Keep queue acknowledgement separate from fresh settings readback."""
        try:
            previous_delay = 0
            for delay in (15, 75):
                await asyncio.sleep(delay - previous_delay)
                previous_delay = delay
                if cmd_num:
                    try:
                        reply = await self.hass.async_add_executor_job(
                            self.client.command_status, self.sn, cmd_num
                        )
                        status = reply.get("status") if isinstance(reply, dict) else None
                        # Do not log arbitrary response payloads or command IDs.
                        record["command_status"] = (
                            int(status) if str(status).isdigit() and len(str(status)) < 3
                            else "unknown"
                        )
                    except NavimowError:
                        record["command_status"] = "unavailable"
                generation = self._settings_read_generation
                await self.async_refresh_settings()
                record["check_after_seconds"] = delay
                if (not self.last_update_success
                        or not self._settings_read_success
                        or self._settings_read_generation == generation):
                    record["readback"] = "unavailable"
                    record.pop("observed", None)
                else:
                    value = (self.data or {}).get("settings", {}).get(key)
                    record["observed"] = value
                    record["readback"] = (
                        "unavailable" if value is None else
                        "matched" if value == record["requested"] else "mismatch"
                    )
                _LOGGER.debug("Setting %s: %s", key, record)
        except Exception:
            record["readback"] = "unavailable"
            _LOGGER.debug("Setting %s: follow-up unavailable", key)
        finally:
            if self._setting_checks.get(key) is asyncio.current_task():
                self._setting_checks.pop(key, None)

    async def async_cancel_setting_checks(self) -> None:
        """Stop follow-ups before closing the client on unload."""
        tasks = list(self._setting_checks.values())
        self._setting_checks.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def async_send(self, func, *args) -> Any:
        """Run a client command in the executor then request a quick refresh."""
        result = await self.hass.async_add_executor_job(func, *args)
        self._persist_session()
        # Settings live in the slow group, so a plain refresh would re-read
        # everything EXCEPT the thing just written. Raised for motion commands
        # too: four extra calls on a deliberate user action is a cheaper price
        # than any caller forgetting to ask for it.
        self._force_slow = True
        await self.async_request_refresh()
        return result

    async def async_refresh_settings(self) -> None:
        """Re-read the settings group now, and wait for it.

        Unlike async_send's request, this awaits the refresh, so a caller that
        wants to compare against fresh settings can do so the moment it returns.
        """
        self._force_slow = True
        await self.async_refresh()

    async def async_await_command(
        self, cmd_num: str, *, timeout: float = 8.0, interval: float = 0.5
    ) -> dict:
        """Poll /vehicle/set/response until the mower answers, or time out.

        Returns the last status seen. Does not raise: the caller decides what an
        unanswered command means for it. A probe that fails is not an answer
        either way, so polling carries on through it until the deadline; only a
        dead session stops it.
        """
        deadline = self.hass.loop.time() + timeout
        last: dict = {}
        while True:
            try:
                status = await self.hass.async_add_executor_job(
                    self.client.command_status, self.sn, cmd_num
                )
            except NavimowAuthError:
                raise
            except NavimowError as err:
                _LOGGER.debug("command %s: status probe failed: %s", cmd_num, err)
            else:
                last = status if isinstance(status, dict) else {}
                if last.get("status") == CMD_STATUS_ANSWERED:
                    return last
            if self.hass.loop.time() >= deadline:
                return last
            await asyncio.sleep(interval)

    async def async_send_confirmed(self, func, *args, timeout: float = 8.0) -> dict:
        """Send a command AND wait for the mower to acknowledge it.

        /vehicle/set/send only reports that the *cloud* queued the command, so a
        command the mower cannot parse used to look exactly like a successful
        one: the service call returned in well under a second, raised nothing,
        and the mower never moved. Anything the mower does answer comes back
        within ~1 s, so a short wait separates the two cleanly.

        Raises NavimowCommandError if no acknowledgement arrives.
        """
        result = await self.hass.async_add_executor_job(func, *args)
        cmd_num = self.client.cmd_num_of(result)
        try:
            if not cmd_num:
                # No command id to track -- nothing to confirm, report as before.
                return result if isinstance(result, dict) else {}
            status = await self.async_await_command(cmd_num, timeout=timeout)
            # Only the two states measured as "not answered" count. A shape
            # never seen -- another firmware, or no probe that got through --
            # proves nothing, and raising on it would call every command on a
            # working mower a failure.
            if status.get("status") in (CMD_STATUS_QUEUED, CMD_STATUS_PENDING):
                raise NavimowCommandError(cmd_num, status)
            if status.get("status") != CMD_STATUS_ANSWERED:
                _LOGGER.debug("command %s: no usable status (%s)", cmd_num, status)
                return status
            _LOGGER.debug(
                "command %s acknowledged: %s",
                cmd_num,
                self.client.resp_data_of(status),
            )
            return status
        finally:
            self._persist_session()
            self._force_slow = True
            await self.async_request_refresh()
