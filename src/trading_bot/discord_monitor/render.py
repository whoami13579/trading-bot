"""Embeds as plain dicts (``discord.Embed.from_dict`` format), within Discord's limits.

Every embed names its environment in the title: ``[LIVE]`` (real money) or ``[DEMO]``,
so the two are never confused. Times are shown with Discord timestamp markup, which
each reader sees in their own time zone, and the embed timestamp is the read time.
Values from the store are already sanitized (``management.schema``); they are also
escaped here so that they cannot format or mention anything.
"""

from datetime import datetime, timezone

from trading_bot.management import schema

# Discord embed limits.
TITLE_LIMIT = 256
DESCRIPTION_LIMIT = 4096
FIELD_NAME_LIMIT = 256
FIELD_VALUE_LIMIT = 1024
FIELD_COUNT_LIMIT = 25
FOOTER_LIMIT = 2048
EMBED_TOTAL_LIMIT = 6000
EMBEDS_PER_MESSAGE = 10

COLORS = {
    "info": 0x3498DB,
    "success": 0x2ECC71,
    "warning": 0xF1C40F,
    "error": 0xE67E22,
    "critical": 0xE74C3C,
    "unknown": 0x95A5A6,
}
SEVERITIES = tuple(COLORS)

_MARKDOWN = str.maketrans({ch: "\\" + ch for ch in "\\*_~`|>[]"})


def environment_tag(environment) -> str:
    return {"live": "[LIVE]", "demo": "[DEMO]"}.get(environment, "[UNKNOWN ENVIRONMENT]")


def environment_text(environment) -> str:
    return {"live": "LIVE (real money)", "demo": "DEMO (simulated money)"}.get(
        environment, "unknown")


def literal(value) -> str:
    """A store value as inert display text: escaped markdown, no mentions."""
    if value is None:
        return "-"
    text = str(value) if isinstance(value, (bool, int, float)) else schema.text(str(value), 200)
    if not text:
        return "-"
    return text.translate(_MARKDOWN).replace("@", "@\u200b")


def when(value) -> str:
    """Discord timestamp markup for a stored ISO time, or ``unknown``."""
    moment = schema.parse_time(value) if not isinstance(value, datetime) else value
    if moment is None:
        return "unknown"
    epoch = int(moment.timestamp())
    return f"<t:{epoch}:f> (<t:{epoch}:R>)"


def age(seconds) -> str:
    if not isinstance(seconds, (int, float)):
        return "unknown"
    seconds = int(seconds)
    if seconds < 120:
        return f"{seconds} s"
    if seconds < 7200:
        return f"{seconds // 60} min"
    return f"{seconds // 3600} h"


def _clip(text, limit) -> str:
    text = str(text)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def embed(title, description=None, *, severity="info", fields=(), footer=None,
          timestamp=None) -> dict:
    """One embed within Discord's per-field and total limits."""
    body = {"title": _clip(title, TITLE_LIMIT), "color": COLORS.get(severity, COLORS["unknown"])}
    if description:
        body["description"] = _clip(description, DESCRIPTION_LIMIT)
    body["fields"] = [{"name": _clip(name, FIELD_NAME_LIMIT),
                       "value": _clip(value if value not in (None, "") else "-", FIELD_VALUE_LIMIT),
                       "inline": inline}
                      for name, value, inline in list(fields)[:FIELD_COUNT_LIMIT]]
    if footer:
        body["footer"] = {"text": _clip(footer, FOOTER_LIMIT)}
    moment = timestamp if isinstance(timestamp, datetime) else schema.parse_time(timestamp)
    if moment is not None:
        body["timestamp"] = moment.astimezone(timezone.utc).isoformat()
    return _within_total(body)


def size(body) -> int:
    return (len(body.get("title", "")) + len(body.get("description", ""))
            + len((body.get("footer") or {}).get("text", ""))
            + sum(len(item["name"]) + len(item["value"]) for item in body.get("fields", [])))


def _within_total(body) -> dict:
    while size(body) > EMBED_TOTAL_LIMIT and body["fields"]:
        body["fields"].pop()
    if size(body) > EMBED_TOTAL_LIMIT and "description" in body:
        excess = size(body) - EMBED_TOTAL_LIMIT
        body["description"] = _clip(body["description"], max(1, len(body["description"]) - excess))
    return body


def messages(embeds) -> list:
    """Split embeds into messages of at most ten embeds and 6000 characters each."""
    batches, current, total = [], [], 0
    for body in embeds:
        length = size(body)
        if current and (len(current) == EMBEDS_PER_MESSAGE or total + length > EMBED_TOTAL_LIMIT):
            batches.append(current)
            current, total = [], 0
        current.append(body)
        total += length
    if current:
        batches.append(current)
    return batches


def title(environment, instance_id, text) -> str:
    return f"{environment_tag(environment)} {literal(instance_id or 'unknown instance')} · {text}"


AVAILABILITY_TEXT = {
    "current": "Current",
    "stopped": "Stopped (last recorded state)",
    "stale": "STALE: the trading process is not reporting; values may be out of date",
    "unknown": "UNKNOWN: no status recorded",
}


def availability(assessment) -> str:
    assessment = assessment or {}
    state = assessment.get("availability", "unknown")
    text = AVAILABILITY_TEXT.get(state, AVAILABILITY_TEXT["unknown"])
    if state == "stale" and assessment.get("heartbeat_age_seconds") is not None:
        text += f" (last heartbeat {age(assessment['heartbeat_age_seconds'])} ago)"
    return text


def health_severity(assessment) -> str:
    return {"healthy": "success", "attention": "warning", "stopped": "info"}.get(
        (assessment or {}).get("health"), "unknown")
