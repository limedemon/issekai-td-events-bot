"""Compact bold HTML formatters with custom Telegram emojis & live H:MM:SS countdown."""
from __future__ import annotations

import datetime as dt
import html
import re
from typing import Any, Dict, List, Optional, Tuple

# Custom Telegram Emoji IDs provided by creator
EMOJI_LUCK_ID = "5330032540067573338"
EMOJI_COINS_ID = "5224257782013769471"
EMOJI_XP_ID = "5256239066277500042"
EMOJI_TIME_ID = "5458640241915084025"
EMOJI_GAME_ID = "5453921696354419743"
EMOJI_PEOPLE_ID = "5323307196807653127"
EMOJI_FIRE_ID = "5256047523620995497"
EMOJI_ROCKET_ID = "5386587930686939199"

EVENT_META: Dict[str, Dict[str, str]] = {
    "luck": {
        "emoji_id": EMOJI_LUCK_ID,
        "fallback": "🍀",
        "genitive": "УДАЧИ",
        "short_ru": "Удача",
        "datastore_key": "LuckBoostEvent",
    },
    "coins": {
        "emoji_id": EMOJI_COINS_ID,
        "fallback": "🪙",
        "genitive": "МОНЕТ",
        "short_ru": "Монеты",
        "datastore_key": "CoinBoostEvent",
    },
    "xp": {
        "emoji_id": EMOJI_XP_ID,
        "fallback": "⚡",
        "genitive": "ОПЫТА",
        "short_ru": "Опыт",
        "datastore_key": "XpBoostEvent",
    },
}


def tg_emoji(emoji_id: str, fallback: str, use_custom: bool = True) -> str:
    if use_custom and emoji_id:
        return f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji>'
    return fallback


def fmt_mult_ru(mult: float) -> str:
    if abs(mult - round(mult)) < 1e-6:
        return f"Х{int(round(mult))}"
    return f"Х{mult:g}"


def fmt_hms(seconds: int) -> str:
    """Formats remaining seconds as H:MM:SS (e.g. 2:10:30, 0:05:12)."""
    sec = max(0, int(seconds))
    hours, rem = divmod(sec, 3600)
    mins, secs = divmod(rem, 60)
    return f"{hours}:{mins:02d}:{secs:02d}"


def _ru_plural(n: int, form1: str, form2: str, form5: str) -> str:
    n_abs = abs(int(n))
    n100 = n_abs % 100
    n10 = n_abs % 10
    if 11 <= n100 <= 19:
        return form5
    if n10 == 1:
        return form1
    if 2 <= n10 <= 4:
        return form2
    return form5


def fmt_players_ru(count: Optional[int]) -> str:
    if count is None:
        return "—"
    c = max(0, int(count))
    num_s = f"{c:,}".replace(",", " ")
    return f"{num_s} {_ru_plural(c, 'игрок', 'игрока', 'игроков')}"


def fmt_countdown_ru(seconds: int) -> str:
    """Formats countdown in natural Russian: `1 день и 4 часа`, `5 часов и 20 минут`, `12 минут`."""
    sec = max(0, int(seconds))
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60

    parts: List[str] = []
    if days > 0:
        parts.append(f"{days} {_ru_plural(days, 'день', 'дня', 'дней')}")
        if hours > 0:
            parts.append(f"{hours} {_ru_plural(hours, 'час', 'часа', 'часов')}")
        elif mins > 0:
            parts.append(f"{mins} {_ru_plural(mins, 'минута', 'минуты', 'минут')}")
    elif hours > 0:
        parts.append(f"{hours} {_ru_plural(hours, 'час', 'часа', 'часов')}")
        if mins > 0:
            parts.append(f"{mins} {_ru_plural(mins, 'минута', 'минуты', 'минут')}")
    elif mins > 0:
        parts.append(f"{mins} {_ru_plural(mins, 'минута', 'минуты', 'минут')}")
    else:
        parts.append("меньше минуты")

    if len(parts) == 2:
        return f"{parts[0]} и {parts[1]}"
    return parts[0]


def parse_update_timer_input(
    raw_text: str,
    now_ts: int,
    default_tz_offset_hours: int = 3,
) -> Tuple[Optional[int], str, Optional[str]]:
    """Parses creator input for the update countdown timer.

    Supported formats:
      - `off` / `сброс` / `удалить` / `0` -> clears timer `(0, "", None)`
      - `31.12.2026 18:00` or `31.12 18:00` or `2026-12-31 18:00`
      - Optional timezone suffix: `UTC+5`, `UTC+0`, `+5`, `МСК` (defaults to UTC+3 МСК)
      - Relative duration: `2д 5ч 30м`, `48ч`, `2d 12h`, `90m`
      - Optional update title separated by ` - ` or ` | ` or newline:
        e.g. `31.12 18:00 - Новогодний Рейд`
    Returns `(target_unix_ts, title, error_msg)`.
    """
    text = (raw_text or "").strip()
    if not text:
        return None, "", "Пустое сообщение."

    if text.lower() in ("off", "clear", "none", "0", "сброс", "удалить", "убрать", "нет"):
        return 0, "", None

    # Split optional update title (` - `, ` — `, ` | `, or second line)
    time_part = text
    title = ""
    if "\n" in text:
        first_line, rest = text.split("\n", 1)
        time_part = first_line.strip()
        title = rest.strip()
    else:
        for sep in (" - ", " — ", " | "):
            if sep in text:
                left, right = text.split(sep, 1)
                time_part = left.strip()
                title = right.strip()
                break

    # 1) Relative duration: e.g. "2д 5ч 30м", "48h", "3d 12h"
    rel_matches = list(
        re.finditer(
            r"(\d+)\s*(дн\.?|д|d|days?|ч\.?|h|hours?|мин\.?|м|m|mins?|сек\.?|с|s)",
            time_part.lower(),
        )
    )
    if rel_matches:
        consumed = re.sub(
            r"(\d+)\s*(дн\.?|д|d|days?|ч\.?|h|hours?|мин\.?|м|m|mins?|сек\.?|с|s)",
            "",
            time_part.lower(),
        ).strip(" ,.;:")
        if not consumed:
            total_sec = 0
            for m in rel_matches:
                val = int(m.group(1))
                unit = m.group(2)
                if unit.startswith(("д", "d")):
                    total_sec += val * 86400
                elif unit.startswith(("ч", "h")):
                    total_sec += val * 3600
                elif unit.startswith(("м", "m")):
                    total_sec += val * 60
                else:
                    total_sec += val
            if total_sec <= 0:
                return None, "", "Длительность должна быть больше 0."
            return int(now_ts) + total_sec, title, None

    # 2) Absolute date/time with optional timezone offset
    tz_offset = int(default_tz_offset_hours)
    tz_match = re.search(r"(?:utc|gmt)?\s*([+-]\d{1,2})\s*$", time_part, flags=re.IGNORECASE)
    if tz_match:
        tz_offset = max(-12, min(14, int(tz_match.group(1))))
        time_part = time_part[: tz_match.start()].strip()
    elif re.search(r"\b(utc|gmt)\s*$", time_part, flags=re.IGNORECASE):
        tz_offset = 0
        time_part = re.sub(r"\b(utc|gmt)\s*$", "", time_part, flags=re.IGNORECASE).strip()
    elif re.search(r"\b(мск|msk)\s*$", time_part, flags=re.IGNORECASE):
        tz_offset = 3
        time_part = re.sub(r"\b(мск|msk)\s*$", "", time_part, flags=re.IGNORECASE).strip()

    tz = dt.timezone(dt.timedelta(hours=tz_offset))
    now_local = dt.datetime.fromtimestamp(now_ts, tz=tz)

    parsed_dt: Optional[dt.datetime] = None
    # DD.MM.YYYY HH:MM[:SS] or DD.MM HH:MM
    m_ru = re.fullmatch(
        r"(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?\s+(\d{1,2}):(\d{2})(?::(\d{2}))?",
        time_part,
    )
    if m_ru:
        day = int(m_ru.group(1))
        month = int(m_ru.group(2))
        yr_raw = m_ru.group(3)
        hour = int(m_ru.group(4))
        minute = int(m_ru.group(5))
        second = int(m_ru.group(6) or 0)
        year = now_local.year
        if yr_raw:
            year = int(yr_raw)
            if year < 100:
                year += 2000
        try:
            parsed_dt = dt.datetime(year, month, day, hour, minute, second, tzinfo=tz)
            if not yr_raw and int(parsed_dt.timestamp()) <= now_ts:
                parsed_dt = dt.datetime(year + 1, month, day, hour, minute, second, tzinfo=tz)
        except ValueError:
            return None, "", "Некорректная дата или время."

    if parsed_dt is None:
        m_iso = re.fullmatch(
            r"(\d{4})-(\d{1,2})-(\d{1,2})[ T](\d{1,2}):(\d{2})(?::(\d{2}))?",
            time_part,
        )
        if m_iso:
            try:
                parsed_dt = dt.datetime(
                    int(m_iso.group(1)),
                    int(m_iso.group(2)),
                    int(m_iso.group(3)),
                    int(m_iso.group(4)),
                    int(m_iso.group(5)),
                    int(m_iso.group(6) or 0),
                    tzinfo=tz,
                )
            except ValueError:
                return None, "", "Некорректная дата или время."

    if parsed_dt is None:
        return (
            None,
            "",
            "Не удалось распознать дату.\nПримеры: <code>31.12.2026 18:00</code>, <code>31.12 18:00 - Обнова</code>, <code>2д 5ч</code> или <code>сброс</code>.",
        )

    target_ts = int(parsed_dt.timestamp())
    if target_ts <= now_ts:
        return None, "", "Указанная дата уже в прошлом. Укажите будущее время."
    return target_ts, title, None


def build_play_keyboard(
    game_url: str,
    use_custom_emoji: bool = True,
    include_refresh: bool = False,
    play_label: str = "Зайти в игру",
) -> Optional[Dict[str, Any]]:
    rows: List[List[Dict[str, Any]]] = []
    if game_url:
        if use_custom_emoji:
            # Telegram Bot API 9.4+: icon_custom_emoji_id + primary blue button style
            rows.append(
                [
                    {
                        "text": play_label,
                        "url": game_url,
                        "icon_custom_emoji_id": EMOJI_GAME_ID,
                        "style": "primary",
                    }
                ]
            )
        else:
            rows.append([{"text": f"🎮 {play_label}", "url": game_url}])
    if include_refresh:
        rows.append([{"text": "🔄 Обновить", "callback_data": "player:refresh"}])
    if not rows:
        return None
    return {"inline_keyboard": rows}


def format_event_post(
    kind: str,
    mult: float,
    end_time: int,
    now_ts: int,
    use_custom_emoji: bool = True,
) -> str:
    """Exact bold 2-line format:
    <emoji> ЭВЕНТ Х2 УДАЧИ ЗАПУЩЕН <emoji>
    <time_emoji> истекает через: 2:10:30
    """
    meta = EVENT_META[kind]
    em = tg_emoji(meta["emoji_id"], meta["fallback"], use_custom_emoji)
    tm = tg_emoji(EMOJI_TIME_ID, "⏳", use_custom_emoji)
    mult_s = fmt_mult_ru(mult)
    rem = max(0, int(end_time) - int(now_ts))
    if rem <= 0:
        return f"<b>{em} ЭВЕНТ {mult_s} {meta['genitive']} ЗАВЕРШЁН {em}</b>"
    return (
        f"<b>{em} ЭВЕНТ {mult_s} {meta['genitive']} ЗАПУЩЕН {em}\n"
        f"{tm} истекает через: {fmt_hms(rem)}</b>"
    )


def format_status_message(
    active_map: Dict[str, Dict[str, Any]],
    now_ts: int,
    weekend_enabled: bool,
    use_custom_emoji: bool = True,
) -> str:
    tm = tg_emoji(EMOJI_TIME_ID, "⏳", use_custom_emoji)
    gm = tg_emoji(EMOJI_GAME_ID, "⚔️", use_custom_emoji)
    fire = tg_emoji(EMOJI_FIRE_ID, "🔥", use_custom_emoji)

    lines: List[str] = [f"<b>{gm} Issekai Tower Defense</b>"]

    active_rows: List[str] = []
    for kind in ("luck", "coins", "xp"):
        meta = EVENT_META[kind]
        em = tg_emoji(meta["emoji_id"], meta["fallback"], use_custom_emoji)
        ev = active_map.get(kind, {})
        mult = float(ev.get("mult", 1.0))
        end_ts = int(ev.get("end_time", 0))
        if mult > 1.0 and end_ts > now_ts:
            rem = end_ts - now_ts
            active_rows.append(
                f"{em} <b>{fmt_mult_ru(mult)} {meta['genitive']}</b> — {tm} <b>{fmt_hms(rem)}</b>"
            )

    if active_rows:
        lines.append("")
        lines.append(f"<blockquote><b>{fire} Активные события</b>\n" + "\n".join(active_rows) + "</blockquote>")
    else:
        lines.append(f"{fire} Активных событий сейчас нет")

    if weekend_enabled:
        em_c = tg_emoji(EMOJI_COINS_ID, "🪙", use_custom_emoji)
        em_l = tg_emoji(EMOJI_LUCK_ID, "🍀", use_custom_emoji)
        lines.append("")
        lines.append(
            "<blockquote><b>Расписание выходных (UTC+0)</b>\n"
            f"{em_c} Суббота — <b>Х2 Монеты</b>\n"
            f"{em_l} Воскресенье — <b>Х2 Удача</b></blockquote>"
        )
    return "\n".join(lines)


def format_player_dashboard(
    online_playing: Optional[int],
    active_map: Dict[str, Dict[str, Any]],
    now_ts: int,
    update_timer: Any = None,
    use_custom_emoji: bool = True,
) -> str:
    """Sleek native-Telegram player card with custom emojis & <blockquote> update cards."""
    tm = tg_emoji(EMOJI_TIME_ID, "⏳", use_custom_emoji)
    gm = tg_emoji(EMOJI_GAME_ID, "⚔️", use_custom_emoji)
    ppl = tg_emoji(EMOJI_PEOPLE_ID, "👥", use_custom_emoji)
    fire = tg_emoji(EMOJI_FIRE_ID, "🔥", use_custom_emoji)
    rkt = tg_emoji(EMOJI_ROCKET_ID, "🚀", use_custom_emoji)

    lines: List[str] = [
        f"<b>{gm} Issekai Tower Defense</b>",
        f"{ppl} Онлайн: <b>{fmt_players_ru(online_playing)}</b>",
    ]

    active_rows: List[str] = []
    for kind in ("luck", "coins", "xp"):
        meta = EVENT_META[kind]
        em = tg_emoji(meta["emoji_id"], meta["fallback"], use_custom_emoji)
        ev = active_map.get(kind, {})
        mult = float(ev.get("mult", 1.0))
        end_ts = int(ev.get("end_time", 0))
        if mult > 1.0 and end_ts > now_ts:
            rem = end_ts - now_ts
            active_rows.append(f"{em} <b>{fmt_mult_ru(mult)} {meta['short_ru']}</b> — {tm} <b>{fmt_hms(rem)}</b>")

    if active_rows:
        lines.append(f"{fire} <b>Активные события:</b>")
        lines.extend(active_rows)
    else:
        lines.append(f"{fire} Активных событий нет")

    # Normalize update_timer into a list of 0..N Roblox/manual update events
    events_list: List[Dict[str, Any]] = []
    if isinstance(update_timer, list):
        events_list = [e for e in update_timer if isinstance(e, dict) and int(e.get("end_time") or 0) > 0]
    elif isinstance(update_timer, dict) and int(update_timer.get("end_time") or 0) > 0:
        events_list = [update_timer]

    if events_list:
        lines.append("")
        for ev_item in events_list[:5]:
            upd_end = int(ev_item["end_time"])
            upd_title = html.escape(str(ev_item.get("title") or "Обновление").strip())
            upd_state = str(ev_item.get("state") or "upcoming")
            rem_upd = upd_end - now_ts
            if upd_state == "active" and rem_upd > 0:
                sub = f"{tm} Идёт сейчас — до конца <b>{fmt_countdown_ru(rem_upd)}</b>"
            elif rem_upd > 0:
                sub = f"{tm} До обновления — <b>{fmt_countdown_ru(rem_upd)}</b>"
            else:
                sub = f"{tm} <b>Обновление уже вышло!</b>"
            lines.append(f"<blockquote><b>{rkt} {upd_title}</b>\n{sub}</blockquote>")

    return "\n".join(lines)


def format_admin_panel_text(
    online_playing: Optional[int],
    active_targets_count: int,
    total_targets_count: int,
    live_timers_count: int,
    has_photo: bool,
    active_map: Dict[str, Dict[str, Any]],
    update_timer: Optional[Dict[str, Any]],
    now_ts: int,
    use_custom_emoji: bool = True,
) -> str:
    gm = tg_emoji(EMOJI_GAME_ID, "👑", use_custom_emoji)
    ppl = tg_emoji(EMOJI_PEOPLE_ID, "👥", use_custom_emoji)
    fire = tg_emoji(EMOJI_FIRE_ID, "🔥", use_custom_emoji)
    rkt = tg_emoji(EMOJI_ROCKET_ID, "🚀", use_custom_emoji)
    tm = tg_emoji(EMOJI_TIME_ID, "⏳", use_custom_emoji)

    photo_str = "✅ Установлено" if has_photo else "❌ Не задано"

    if update_timer and int(update_timer.get("end_time") or 0) > 0:
        rem = int(update_timer["end_time"]) - now_ts
        title = html.escape(str(update_timer.get("title") or "").strip())
        upd_state = str(update_timer.get("state") or "upcoming")
        t_suffix = f" ({title})" if title else ""
        src_lbl = " · Roblox" if update_timer.get("source") == "roblox" else " · вручную"
        if upd_state == "active" and rem > 0:
            upd_str = f"идёт сейчас, до конца {fmt_countdown_ru(rem)}{t_suffix}{src_lbl}"
        elif rem > 0:
            upd_str = f"через {fmt_countdown_ru(rem)}{t_suffix}{src_lbl}"
        else:
            upd_str = f"уже вышло{t_suffix}{src_lbl}"
    else:
        upd_str = "нет запланированных"

    active_evs: List[str] = []
    for kind in ("luck", "coins", "xp"):
        ev = active_map.get(kind, {})
        mult = float(ev.get("mult", 1.0))
        end_ts = int(ev.get("end_time", 0))
        if mult > 1.0 and end_ts > now_ts:
            meta = EVENT_META[kind]
            em = tg_emoji(meta["emoji_id"], meta["fallback"], use_custom_emoji)
            active_evs.append(f"{em} {fmt_mult_ru(mult)} {meta['short_ru']} ({fmt_hms(end_ts - now_ts)})")
    ev_str = ", ".join(active_evs) if active_evs else "нет"

    return "\n".join([
        f"<b>{gm} Админ-панель · Issekai TD</b>",
        "",
        "<blockquote>"
        f"{ppl} Онлайн: <b>{fmt_players_ru(online_playing)}</b>\n"
        f"{fire} События: <b>{ev_str}</b>\n"
        f"{rkt} Обнова: <b>{upd_str}</b>\n"
        f"🖼 Фото: <b>{photo_str}</b>\n"
        f"📡 Чаты и ТГК: <b>{active_targets_count}</b> актив. (всего {total_targets_count}) · {tm} <b>{live_timers_count}</b>"
        "</blockquote>",
        "",
        "<i>Перешли сюда любой пост из ТГК — бот сам подключит канал и привязанную группу.</i>",
    ])


def build_admin_panel_keyboard(has_photo: bool, has_manual_timer: bool) -> Dict[str, Any]:
    photo_row: List[Dict[str, Any]] = [
        {"text": "🖼 Изменить фото" if has_photo else "🖼 Добавить фото", "callback_data": "admin:set_photo"}
    ]
    if has_photo:
        photo_row.append({"text": "🗑 Убрать фото", "callback_data": "admin:clear_photo"})

    timer_row: List[Dict[str, Any]] = [
        {"text": "⏰ Таймер до обновы", "callback_data": "admin:set_timer"}
    ]
    if has_manual_timer:
        timer_row.append({"text": "❌ Сбросить таймер", "callback_data": "admin:clear_timer"})

    return {
        "inline_keyboard": [
            photo_row,
            timer_row,
            [
                {"text": "📋 Чаты и ТГК", "callback_data": "admin:chats"},
                {"text": "🔄 Проверить всё", "callback_data": "admin:check"},
            ],
            [
                {"text": "🧪 Тест сюда", "callback_data": "admin:test_menu"},
                {"text": "📣 Тест во все чаты", "callback_data": "admin:broadcast_menu"},
            ],
            [
                {"text": "👁 Вид игрока", "callback_data": "admin:preview_player"},
                {"text": "🔄 Обновить", "callback_data": "admin:home"},
            ],
        ]
    }

