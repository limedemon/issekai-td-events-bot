"""Rich HTML message formatters for Issekai Tower Defense Global Events."""
from __future__ import annotations

import datetime as dt
import html
from typing import Any, Dict, List, Optional

MSK_TZ = dt.timezone(dt.timedelta(hours=3))
UTC_TZ = dt.timezone.utc

EVENT_META: Dict[str, Dict[str, str]] = {
    "coins": {
        "emoji": "🪙",
        "title_ru": "ГЛОБАЛЬНЫЙ ИВЕНТ: МОНЕТЫ",
        "short_ru": "Монеты",
        "desc_ru": "Повышенные награды монет за все матчи и волны!",
        "datastore_key": "CoinBoostEvent",
    },
    "luck": {
        "emoji": "🍀",
        "title_ru": "ГЛОБАЛЬНЫЙ ИВЕНТ: УДАЧА",
        "short_ru": "Удача",
        "desc_ru": "Повышенный шанс выпадения редких юнитов и перков!",
        "datastore_key": "LuckBoostEvent",
    },
    "xp": {
        "emoji": "⚡",
        "title_ru": "ГЛОБАЛЬНЫЙ ИВЕНТ: ОПЫТ",
        "short_ru": "Опыт (XP)",
        "desc_ru": "Ускоренная прокачка уровня игрока за все бои!",
        "datastore_key": "XpBoostEvent",
    },
}


def fmt_mult(mult: float) -> str:
    if abs(mult - round(mult)) < 1e-6:
        return f"x{int(round(mult))}"
    return f"x{mult:g}"


def fmt_duration(seconds: int) -> str:
    sec = max(0, int(seconds))
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    parts: List[str] = []
    if days > 0:
        parts.append(f"{days}д")
    if hours > 0:
        parts.append(f"{hours}ч")
    if mins > 0:
        parts.append(f"{mins}м")
    if not parts:
        parts.append(f"{secs}с")
    return " ".join(parts)


def fmt_end_time(end_ts: int) -> str:
    if end_ts <= 0:
        return "—"
    end_msk = dt.datetime.fromtimestamp(end_ts, tz=MSK_TZ)
    end_utc = dt.datetime.fromtimestamp(end_ts, tz=UTC_TZ)
    return f"{end_msk.strftime('%H:%M МСК')} ({end_utc.strftime('%H:%M UTC')})"


def build_play_keyboard(game_url: str) -> Optional[Dict[str, Any]]:
    if not game_url:
        return None
    return {
        "inline_keyboard": [
            [{"text": "🎮 Играть в Issekai Tower Defense", "url": game_url}]
        ]
    }


def format_event_announcement(events: List[Dict[str, Any]], now_ts: int) -> str:
    """Formats either a single global event start/update or a multi-event combo announcement."""
    if len(events) == 1:
        ev = events[0]
        kind = ev["kind"]
        meta = EVENT_META[kind]
        mult_s = fmt_mult(ev["mult"])
        rem = max(0, int(ev["end_time"]) - now_ts)
        source_tag = "🗓 Ивент выходного дня" if ev.get("source") == "weekend" else "🔥 Глобальный буст на всех серверах"
        if ev.get("change") == "extended":
            header = f"{meta['emoji']} <b>ИВЕНТ ПРОДЛЁН — {mult_s} {meta['short_ru'].upper()}!</b>"
        elif ev.get("change") == "upgraded":
            header = f"{meta['emoji']} <b>ИВЕНТ УСИЛЕН — {mult_s} {meta['short_ru'].upper()}!</b>"
        else:
            header = f"{meta['emoji']} <b>{meta['title_ru']} {mult_s}!</b>"

        lines = [
            header,
            "",
            f"<i>{html.escape(meta['desc_ru'])}</i>",
            "",
            f"• <b>Множитель:</b> <code>{mult_s}</code>",
            f"• <b>Длительность:</b> {fmt_duration(rem)}",
            f"• <b>Действует до:</b> {fmt_end_time(int(ev['end_time']))}",
            f"• <b>Статус:</b> {source_tag}",
            "",
            "⚔️ Залетай в <b>Issekai Tower Defense</b>, пока действует буст!",
        ]
        return "\n".join(lines)

    # Combo announcement (2 or 3 global events started together!)
    icons = "".join(EVENT_META[e["kind"]]["emoji"] for e in events)
    lines = [
        f"{icons} <b>МЕГА-ИВЕНТ В ISSEKAI TOWER DEFENSE!</b>",
        "",
        "На всех серверах одновременно активны глобальные бусты:",
        "",
    ]
    for ev in events:
        meta = EVENT_META[ev["kind"]]
        mult_s = fmt_mult(ev["mult"])
        rem = max(0, int(ev["end_time"]) - now_ts)
        lines.append(
            f"{meta['emoji']} <b>{meta['short_ru']} {mult_s}</b> — {fmt_duration(rem)} (до {fmt_end_time(int(ev['end_time']))})"
        )
    lines.extend([
        "",
        "⚔️ Самое время фармить, крутить юнитов и качать уровень!",
    ])
    return "\n".join(lines)


def format_event_ended(kind: str) -> str:
    meta = EVENT_META[kind]
    return (
        f"⏹ <b>Глобальный ивент «{meta['short_ru']}» завершён.</b>\n"
        f"Следите за каналом — бот сразу сообщит о следующем бусте!"
    )


def format_status_message(active_map: Dict[str, Dict[str, Any]], now_ts: int, weekend_enabled: bool) -> str:
    lines = ["📡 <b>Глобальные ивенты Issekai Tower Defense</b>", ""]
    any_active = False
    for kind in ("coins", "luck", "xp"):
        meta = EVENT_META[kind]
        ev = active_map.get(kind, {})
        mult = float(ev.get("mult", 1))
        end_ts = int(ev.get("end_time", 0))
        if mult > 1 and end_ts > now_ts:
            any_active = True
            rem = end_ts - now_ts
            src = " (выходные)" if ev.get("source") == "weekend" else ""
            lines.append(
                f"{meta['emoji']} <b>{meta['short_ru']}: {fmt_mult(mult)}</b> — осталось <b>{fmt_duration(rem)}</b> (до {fmt_end_time(end_ts)}){src}"
            )
        else:
            lines.append(f"{meta['emoji']} {meta['short_ru']}: <i>не активен</i>")

    if not any_active:
        lines.extend(["", "Сейчас активных глобальных ивентов нет."])

    if weekend_enabled:
        lines.extend([
            "",
            "🗓 <b>Расписание выходных (UTC+0 / МСК+3):</b>",
            "• <b>Суббота:</b> 🪙 x2 Монеты (03:00 Сб — 03:00 Вс МСК)",
            "• <b>Воскресенье:</b> 🍀 x2 Удача (03:00 Вс — 03:00 Пн МСК)",
        ])
    return "\n".join(lines)
