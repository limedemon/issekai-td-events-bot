"""Compact bold HTML formatters with custom Telegram emojis & live H:MM:SS countdown."""
from __future__ import annotations

from typing import Any, Dict, Optional

# Custom Telegram Emoji IDs provided by creator
EMOJI_LUCK_ID = "5330032540067573338"
EMOJI_COINS_ID = "5224257782013769471"
EMOJI_XP_ID = "5256239066277500042"
EMOJI_TIME_ID = "5458640241915084025"
EMOJI_GAME_ID = "5453921696354419743"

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


def build_play_keyboard(game_url: str, use_custom_emoji: bool = True) -> Optional[Dict[str, Any]]:
    if not game_url:
        return None
    if use_custom_emoji:
        # Telegram Bot API 9.4+ supports icon_custom_emoji_id on InlineKeyboardButton
        return {
            "inline_keyboard": [
                [
                    {
                        "text": "Зайти в игру",
                        "url": game_url,
                        "icon_custom_emoji_id": EMOJI_GAME_ID,
                    }
                ]
            ]
        }
    return {
        "inline_keyboard": [
            [{"text": "🎮 Зайти в игру 🎮", "url": game_url}]
        ]
    }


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
    lines = ["<b>АКТИВНЫЕ ГЛОБАЛЬНЫЕ ЭВЕНТЫ</b>", ""]
    any_active = False
    for kind in ("luck", "coins", "xp"):
        meta = EVENT_META[kind]
        em = tg_emoji(meta["emoji_id"], meta["fallback"], use_custom_emoji)
        ev = active_map.get(kind, {})
        mult = float(ev.get("mult", 1.0))
        end_ts = int(ev.get("end_time", 0))
        if mult > 1.0 and end_ts > now_ts:
            any_active = True
            rem = end_ts - now_ts
            lines.append(
                f"<b>{em} {fmt_mult_ru(mult)} {meta['genitive']} — {tm} {fmt_hms(rem)}</b>"
            )
        else:
            lines.append(f"<b>{em} {meta['short_ru']}: не активен</b>")

    if not any_active:
        lines.extend(["", "<b>Сейчас активных эвентов нет.</b>"])

    if weekend_enabled:
        em_c = tg_emoji(EMOJI_COINS_ID, "🪙", use_custom_emoji)
        em_l = tg_emoji(EMOJI_LUCK_ID, "🍀", use_custom_emoji)
        lines.extend([
            "",
            "<b>Расписание выходных (UTC+0):</b>",
            f"<b>• Суббота: {em_c} Х2 МОНЕТ</b>",
            f"<b>• Воскресенье: {em_l} Х2 УДАЧИ</b>",
        ])
    return "\n".join(lines)
