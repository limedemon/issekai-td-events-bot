"""Roblox Open Cloud DataStore poller + 1:1 UTC Weekend Schedule for Issekai Tower Defense."""
from __future__ import annotations

import datetime as dt
import json
import logging
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

import requests

from formatter import EVENT_META
from storage import EventStateStore

log = logging.getLogger("issekai_events_bot.monitor")


# Exact 1:1 mirror of ReplicatedStorage.Shared.GlobalEventSchedule.POOL (total weight = 1000)
RANDOM_EVENT_POOL: List[Dict[str, Any]] = [
    {"kind": "xp",    "mult": 2,  "weight": 220, "durations_min": [30, 40, 50, 60]},  # 22.0%
    {"kind": "coins", "mult": 2,  "weight": 220, "durations_min": [30, 40, 50, 60]},  # 22.0%
    {"kind": "luck",  "mult": 2,  "weight": 180, "durations_min": [10, 20, 30]},      # 18.0%
    {"kind": "xp",    "mult": 3,  "weight": 90,  "durations_min": [10, 20, 30]},      #  9.0%
    {"kind": "coins", "mult": 3,  "weight": 90,  "durations_min": [10, 20, 30]},      #  9.0%
    {"kind": "luck",  "mult": 3,  "weight": 70,  "durations_min": [5, 10, 15]},       #  7.0%
    {"kind": "xp",    "mult": 5,  "weight": 35,  "durations_min": [10, 15]},          #  3.5%
    {"kind": "coins", "mult": 5,  "weight": 35,  "durations_min": [5, 10]},           #  3.5%
    {"kind": "luck",  "mult": 5,  "weight": 30,  "durations_min": [1, 2, 3]},         #  3.0%
    {"kind": "xp",    "mult": 10, "weight": 12,  "durations_min": [5, 10]},           #  1.2%
    {"kind": "coins", "mult": 10, "weight": 11,  "durations_min": [5]},               #  1.1%
    {"kind": "luck",  "mult": 10, "weight": 7,   "durations_min": [1, 2]},            #  0.7%
]
_RANDOM_TOTAL_WEIGHT = 1000
_LCG_MULT = 48271
_LCG_MOD = 2147483647


def get_day_auto_events(day_index: int) -> List[Dict[str, Any]]:
    """Exact 1:1 mirror of Shared.GlobalEventSchedule.GetDayEvents(dayIndex).
    - Saturday UTC (dow == 6): x2 Global Coins all day
    - Sunday UTC   (dow == 0): x2 Global Luck all day
    - Weekdays Mon–Fri (dow 1..5): 4 random global boosts in 4 x 6h windows (>= 90m gap between any two events!)
    """
    day_start = day_index * 86400
    dow = (day_index + 4) % 7  # 0=Sun, 1=Mon..5=Fri, 6=Sat

    if dow == 6:
        return [{"kind": "coins", "mult": 2.0, "start_time": day_start, "end_time": day_start + 86400, "source": "weekend"}]
    if dow == 0:
        return [{"kind": "luck", "mult": 2.0, "start_time": day_start, "end_time": day_start + 86400, "source": "weekend"}]

    state = ((day_index * 2654435761 + 73856093) % (_LCG_MOD - 1)) + 1

    def next_int() -> int:
        nonlocal state
        state = (state * _LCG_MULT) % _LCG_MOD
        return state

    next_int(); next_int(); next_int()

    events: List[Dict[str, Any]] = []
    for slot in range(4):
        win_start = day_start + slot * 21600
        start_off_min = 30 + (next_int() % 211)  # 30..240 min into each 6h window
        roll = next_int() % _RANDOM_TOTAL_WEIGHT
        acc = 0
        picked = RANDOM_EVENT_POOL[0]
        for entry in RANDOM_EVENT_POOL:
            acc += int(entry["weight"])
            if roll < acc:
                picked = entry
                break
        durs = picked["durations_min"]
        dur_min = int(durs[next_int() % len(durs)])
        start_ts = win_start + start_off_min * 60
        end_ts = start_ts + dur_min * 60
        events.append({
            "kind": str(picked["kind"]),
            "mult": float(picked["mult"]),
            "start_time": start_ts,
            "end_time": end_ts,
            "source": "random",
        })
    return events


def get_weekend_event_schedule(now_ts: int) -> Dict[str, Tuple[float, int]]:
    """Exact 1:1 mirror of Shared.GlobalEventSchedule.GetActiveAt(nowSec):
    - Saturday UTC: x2 Global Coins | Sunday UTC: x2 Global Luck
    - Weekdays Mon–Fri UTC: 4 daily random boosts (>= 1.5h gap)
    """
    day_index = int(now_ts) // 86400
    out: Dict[str, Tuple[float, int]] = {
        "coins": (1.0, 0),
        "luck": (1.0, 0),
        "xp": (1.0, 0),
    }
    for ev in get_day_auto_events(day_index):
        if ev["start_time"] <= now_ts < ev["end_time"]:
            out[ev["kind"]] = (float(ev["mult"]), int(ev["end_time"]))
    return out


def merge_event(
    man_mult: float,
    man_end: int,
    wk_mult: float,
    wk_end: int,
    now_ts: int,
) -> Tuple[float, int, str]:
    """Exact 1:1 mirror of InventoryServer.lua mergeEvent + source tracking."""
    m_active = man_mult > 1.0 and man_end > now_ts
    w_active = wk_mult > 1.0 and wk_end > now_ts
    if m_active and w_active:
        if man_mult > wk_mult:
            return man_mult, man_end, "manual"
        if wk_mult > man_mult:
            return wk_mult, wk_end, "weekend"
        if man_end >= wk_end:
            return man_mult, man_end, "manual"
        return wk_mult, wk_end, "weekend"
    if m_active:
        return man_mult, man_end, "manual"
    if w_active:
        return wk_mult, wk_end, "weekend"
    return 1.0, 0, "none"


class RobloxDataStoreClient:
    """Reads IssekaiTD_GlobalEvents_v1 entries via Roblox Open Cloud DataStore API (v1 with v2 fallback)."""

    def __init__(self, api_key: str, universe_id: str, datastore_name: str) -> None:
        self.api_key = (api_key or "").strip()
        self.universe_id = str(universe_id).strip()
        self.datastore_name = str(datastore_name).strip()
        self._session = requests.Session()
        self._session.headers.update({"x-api-key": self.api_key})
        self._use_v2 = False
        self._last_err_log = 0.0
        self.last_status: str = "Not polled yet"
        self.last_error: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.api_key and not self.api_key.startswith("PUT_YOUR_"))

    def _parse_entry_payload(self, raw: Any) -> Tuple[float, int]:
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except Exception:
                return 1.0, 0
        if isinstance(raw, dict):
            # Cloud v2 wraps payload in {"value": {...}}
            if "value" in raw and isinstance(raw["value"], dict):
                raw = raw["value"]
            try:
                mult = float(raw.get("mult", 1) or 1)
            except (TypeError, ValueError):
                mult = 1.0
            try:
                end_time = int(float(raw.get("endTime", 0) or 0))
            except (TypeError, ValueError):
                end_time = 0
            return mult, end_time
        return 1.0, 0

    def _fetch_v1(self, entry_key: str) -> Tuple[Optional[Tuple[float, int]], int]:
        url = (
            f"https://apis.roblox.com/datastores/v1/universes/{self.universe_id}"
            f"/standard-datastores/datastore/entries/entry"
        )
        r = self._session.get(
            url,
            params={"datastoreName": self.datastore_name, "entryKey": entry_key},
            timeout=12,
        )
        if r.status_code == 200:
            try:
                return self._parse_entry_payload(r.json()), 200
            except Exception:
                return self._parse_entry_payload(r.text), 200
        if r.status_code == 404:
            return (1.0, 0), 404
        return None, r.status_code

    def _fetch_v2(self, entry_key: str) -> Tuple[Optional[Tuple[float, int]], int]:
        ds_enc = urllib.parse.quote(self.datastore_name, safe="")
        key_enc = urllib.parse.quote(entry_key, safe="")
        url = (
            f"https://apis.roblox.com/cloud/v2/universes/{self.universe_id}"
            f"/data-stores/{ds_enc}/entries/{key_enc}"
        )
        r = self._session.get(url, timeout=12)
        if r.status_code == 200:
            try:
                return self._parse_entry_payload(r.json()), 200
            except Exception:
                return (1.0, 0), 200
        if r.status_code == 404:
            return (1.0, 0), 404
        return None, r.status_code

    def read_entry(self, entry_key: str) -> Optional[Tuple[float, int]]:
        if not self.configured:
            self.last_status = "ROBLOX_API_KEY not set"
            return (1.0, 0)
        try:
            if not self._use_v2:
                val, code = self._fetch_v1(entry_key)
                if val is not None:
                    self.last_status = f"OK (v1 HTTP {code})"
                    self.last_error = ""
                    return val
                if code in (401, 403):
                    # Try Cloud v2 endpoint automatically in case API key uses v2 scopes
                    val2, code2 = self._fetch_v2(entry_key)
                    if val2 is not None:
                        self._use_v2 = True
                        self.last_status = f"OK (v2 HTTP {code2})"
                        self.last_error = ""
                        log.info("Switched to Roblox Open Cloud DataStore v2 API")
                        return val2
                    err = f"Auth error on {entry_key}: v1={code}, v2={code2}"
                    self.last_status = err
                    self.last_error = err
                    self._log_throttled("Roblox Open Cloud " + err)
                    return None
                err = f"DataStore v1 HTTP {code} on {entry_key}"
                self.last_status = err
                self.last_error = err
                self._log_throttled("Roblox " + err)
                return None
            else:
                val2, code2 = self._fetch_v2(entry_key)
                if val2 is not None:
                    self.last_status = f"OK (v2 HTTP {code2})"
                    self.last_error = ""
                    return val2
                err = f"DataStore v2 HTTP {code2} on {entry_key}"
                self.last_status = err
                self.last_error = err
                self._log_throttled("Roblox " + err)
                return None
        except Exception as e:
            err = f"Request failed ({entry_key}): {e}"
            self.last_status = err
            self.last_error = err
            self._log_throttled("Roblox DataStore " + err)
            return None

    def _log_throttled(self, msg: str) -> None:
        now = time.time()
        if now - self._last_err_log >= 60.0:
            self._last_err_log = now
            log.warning(msg)


class GlobalEventTracker:
    """Computes effective global events (Coins / Luck / XP) and emits deduplicated start/update/end events."""

    def __init__(
        self,
        state_store: EventStateStore,
        ds_client: Optional[RobloxDataStoreClient],
        enable_weekend_schedule: bool = True,
        announce_on_startup: bool = True,
    ) -> None:
        self.state_store = state_store
        self.ds_client = ds_client
        self.enable_weekend_schedule = enable_weekend_schedule
        self.announce_on_startup = announce_on_startup
        self._manual_cache: Dict[str, Tuple[float, int]] = {
            "coins": (1.0, 0),
            "luck": (1.0, 0),
            "xp": (1.0, 0),
        }
        self._first_poll_done = False

    def ingest_manual_push(self, kind: str, mult: float, end_time: int) -> None:
        if kind not in EVENT_META:
            return
        self._manual_cache[kind] = (float(mult), int(end_time))

    def poll_datastore(self) -> None:
        if not self.ds_client or not self.ds_client.configured:
            return
        for kind, meta in EVENT_META.items():
            res = self.ds_client.read_entry(meta["datastore_key"])
            if res is not None:
                self._manual_cache[kind] = res

    def get_effective_map(self, now_ts: Optional[int] = None) -> Dict[str, Dict[str, Any]]:
        now = int(now_ts if now_ts is not None else time.time())
        wk = get_weekend_event_schedule(now) if self.enable_weekend_schedule else {
            "coins": (1.0, 0),
            "luck": (1.0, 0),
            "xp": (1.0, 0),
        }
        out: Dict[str, Dict[str, Any]] = {}
        for kind in ("coins", "luck", "xp"):
            man_m, man_e = self._manual_cache.get(kind, (1.0, 0))
            wk_m, wk_e = wk.get(kind, (1.0, 0))
            eff_m, eff_e, src = merge_event(man_m, man_e, wk_m, wk_e, now)
            out[kind] = {
                "kind": kind,
                "mult": eff_m,
                "end_time": eff_e,
                "active": bool(eff_m > 1.0 and eff_e > now),
                "source": src,
            }
        return out

    def evaluate_transitions(
        self, now_ts: Optional[int] = None
    ) -> Tuple[List[Dict[str, Any]], List[str], Dict[str, Dict[str, Any]]]:
        """Returns (started_or_updated_events, ended_event_kinds, current_effective_map)."""
        now = int(now_ts if now_ts is not None else time.time())
        current = self.get_effective_map(now)
        started_or_updated: List[Dict[str, Any]] = []
        ended_kinds: List[str] = []

        for kind in ("coins", "luck", "xp"):
            cur = current[kind]
            prev = self.state_store.get_event(kind)
            prev_active = bool(prev.get("active", False))
            prev_mult = float(prev.get("mult", 1.0) or 1.0)
            prev_end = int(prev.get("end_time", 0) or 0)
            prev_announced = bool(prev.get("announced", False))

            if cur["active"]:
                should_announce = False
                change_kind = "started"

                if not prev_active or not prev_announced:
                    # Active now, wasn't announced yet
                    if self._first_poll_done or self.announce_on_startup:
                        should_announce = True
                        change_kind = "started"
                else:
                    if abs(cur["mult"] - prev_mult) > 1e-6:
                        should_announce = True
                        change_kind = "upgraded" if cur["mult"] > prev_mult else "started"
                    elif (cur["end_time"] - prev_end) > 120:
                        should_announce = True
                        change_kind = "extended"

                self.state_store.set_event(
                    kind,
                    {
                        "active": True,
                        "mult": cur["mult"],
                        "end_time": cur["end_time"],
                        "source": cur["source"],
                        "announced": True,
                        "updated_at": now,
                    },
                )
                if should_announce:
                    ev = dict(cur)
                    ev["change"] = change_kind
                    started_or_updated.append(ev)
            else:
                if prev_active:
                    ended_kinds.append(kind)
                    self.state_store.set_event(
                        kind,
                        {
                            "active": False,
                            "mult": 1.0,
                            "end_time": 0,
                            "source": "none",
                            "announced": False,
                            "updated_at": now,
                        },
                    )

        self._first_poll_done = True
        return started_or_updated, ended_kinds, current


class RobloxGameStatsClient:
    """Fetches public live player count and scheduled Roblox Experience Events (Virtual Events) with caching."""

    def __init__(
        self,
        universe_id: str,
        online_cache_ttl: int = 30,
        events_cache_ttl: int = 60,
    ) -> None:
        self.universe_id = str(universe_id).strip()
        self.online_cache_ttl = max(10, int(online_cache_ttl))
        self.events_cache_ttl = max(15, int(events_cache_ttl))
        self._session = requests.Session()
        self._online_cache: Dict[str, Any] = {"ok": False, "playing": None, "visits": None, "fetched_at": 0.0}
        self._event_cache: Dict[str, Any] = {"event": None, "fetched_at": 0.0}
        self._thumb_cache: Dict[str, Any] = {"url": None, "fetched_at": 0.0}
        self.thumb_cache_ttl = 900  # 15 min cache for live Roblox game thumbnail

    def get_game_thumbnail_url(self, force: bool = False) -> Optional[str]:
        """Fetches the live primary 16:9 game thumbnail URL directly from Roblox Thumbnails API (with icon fallback)."""
        now = time.time()
        cached_url = self._thumb_cache.get("url")
        if not force and cached_url and (now - float(self._thumb_cache.get("fetched_at", 0.0))) < self.thumb_cache_ttl:
            return str(cached_url)

        found_url: Optional[str] = None
        try:
            r = self._session.get(
                "https://thumbnails.roblox.com/v1/games/multiget/thumbnails",
                params={
                    "universeIds": self.universe_id,
                    "countPerUniverse": 1,
                    "defaults": "true",
                    "size": "768x432",
                    "format": "Png",
                    "isCircular": "false",
                },
                timeout=8,
            )
            if r.status_code == 200:
                data = (r.json() or {}).get("data") or []
                if isinstance(data, list) and data:
                    thumbs = data[0].get("thumbnails") or []
                    for th in thumbs:
                        if isinstance(th, dict) and th.get("state") == "Completed" and th.get("imageUrl"):
                            found_url = str(th["imageUrl"]).strip()
                            break
        except Exception as e:
            log.debug("Failed fetching Roblox game thumbnail: %s", e)

        if not found_url:
            try:
                r2 = self._session.get(
                    "https://thumbnails.roblox.com/v1/games/icons",
                    params={
                        "universeIds": self.universe_id,
                        "returnPolicy": "PlaceHolder",
                        "size": "512x512",
                        "format": "Png",
                        "isCircular": "false",
                    },
                    timeout=8,
                )
                if r2.status_code == 200:
                    data2 = (r2.json() or {}).get("data") or []
                    if isinstance(data2, list) and data2 and data2[0].get("imageUrl"):
                        found_url = str(data2[0]["imageUrl"]).strip()
            except Exception as e:
                log.debug("Failed fetching Roblox game icon fallback: %s", e)

        if found_url:
            self._thumb_cache = {"url": found_url, "fetched_at": now}
            return found_url
        return str(cached_url) if cached_url else None

    def get_online_stats(self, force: bool = False) -> Dict[str, Any]:
        now = time.time()
        if not force and (now - float(self._online_cache.get("fetched_at", 0.0))) < self.online_cache_ttl:
            return dict(self._online_cache)
        try:
            r = self._session.get(
                "https://games.roblox.com/v1/games",
                params={"universeIds": self.universe_id},
                timeout=8,
            )
            if r.status_code == 200:
                payload = r.json()
                data = payload.get("data") if isinstance(payload, dict) else None
                if isinstance(data, list) and data:
                    item = data[0]
                    self._online_cache = {
                        "ok": True,
                        "playing": int(item.get("playing", 0) or 0),
                        "visits": int(item.get("visits", 0) or 0),
                        "favorites": int(item.get("favoritedCount", 0) or 0),
                        "name": str(item.get("name") or "Issekai Tower Defense"),
                        "fetched_at": now,
                    }
                    return dict(self._online_cache)
        except Exception as e:
            log.debug("Failed fetching Roblox online count: %s", e)
        # Keep last known value if we had one, just bump fetched_at slightly to avoid hammering on outage
        self._online_cache["fetched_at"] = now - (self.online_cache_ttl - 10)
        return dict(self._online_cache)

    @staticmethod
    def _parse_iso_utc(raw: Any) -> Optional[int]:
        if not isinstance(raw, str) or not raw.strip():
            return None
        try:
            parsed = dt.datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            return int(parsed.timestamp())
        except Exception:
            return None

    @classmethod
    def extract_roblox_events(cls, items: List[Dict[str, Any]], now_ts: int) -> List[Dict[str, Any]]:
        """Extracts ALL active and upcoming published Roblox Experience Events sorted chronologically."""
        upcoming: List[Dict[str, Any]] = []
        active_now: List[Dict[str, Any]] = []

        for item in items:
            if not isinstance(item, dict):
                continue
            status = str(item.get("eventStatus") or "").strip().lower()
            if status in ("cancelled", "deleted", "unpublished", "draft", "rejected"):
                continue

            ev_time = item.get("eventTime") if isinstance(item.get("eventTime"), dict) else {}
            start_ts = cls._parse_iso_utc(ev_time.get("startUtc") or item.get("startUtc") or item.get("startTime"))
            end_ts = cls._parse_iso_utc(ev_time.get("endUtc") or item.get("endUtc") or item.get("endTime"))
            if start_ts is None:
                continue

            title = str(item.get("displayTitle") or item.get("title") or "").strip()
            ev_id = str(item.get("id") or "").strip()

            if start_ts > now_ts:
                upcoming.append({
                    "end_time": start_ts,
                    "event_end_time": end_ts or 0,
                    "title": title,
                    "event_id": ev_id,
                    "state": "upcoming",
                    "source": "roblox",
                })
            elif end_ts is not None and end_ts > now_ts:
                active_now.append({
                    "end_time": end_ts,
                    "event_start_time": start_ts,
                    "title": title,
                    "event_id": ev_id,
                    "state": "active",
                    "source": "roblox",
                })

        active_now.sort(key=lambda e: int(e["end_time"]))
        upcoming.sort(key=lambda e: int(e["end_time"]))
        return active_now + upcoming

    @classmethod
    def pick_best_roblox_event(cls, items: List[Dict[str, Any]], now_ts: int) -> Optional[Dict[str, Any]]:
        events = cls.extract_roblox_events(items, now_ts)
        return events[0] if events else None

    def get_roblox_events(self, force: bool = False) -> List[Dict[str, Any]]:
        now = time.time()
        if not force and (now - float(self._event_cache.get("fetched_at", 0.0))) < self.events_cache_ttl:
            cached = self._event_cache.get("events")
            return [dict(e) for e in cached] if isinstance(cached, list) else []

        found: List[Dict[str, Any]] = []
        url = f"https://apis.roblox.com/virtual-events/v1/universes/{self.universe_id}/virtual-events"
        from_utc = dt.datetime.fromtimestamp(int(now) - 3600, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        try:
            r = self._session.get(url, params={"fromUtc": from_utc, "limit": 25}, timeout=10)
            if r.status_code == 400:
                r = self._session.get(url, params={"limit": 25}, timeout=10)
            if r.status_code == 200:
                payload = r.json()
                items = payload.get("data") if isinstance(payload, dict) else None
                if isinstance(items, list):
                    found = self.extract_roblox_events(items, int(now))
            else:
                log.warning("Roblox virtual-events HTTP %s for universe %s", r.status_code, self.universe_id)
        except Exception as e:
            log.warning("Roblox virtual-events fetch failed: %s", e)

        self._event_cache = {
            "events": found,
            "event": found[0] if found else None,
            "fetched_at": now,
        }
        return [dict(e) for e in found]

    def get_next_roblox_event(self, force: bool = False) -> Optional[Dict[str, Any]]:
        events = self.get_roblox_events(force=force)
        return events[0] if events else None

