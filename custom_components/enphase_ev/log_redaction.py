"""Redact Enphase identifiers and credentials before logging."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

_EMAIL_RE = re.compile(r"(?i)\b[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}\b")
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_IPV6_RE = re.compile(
    r"(?i)(?<![\w:])(?=[0-9a-f:.]*::|(?:[0-9a-f]{1,4}:){7})"
    r"(?:[0-9a-f]{0,4}:){1,7}(?:(?:\d{1,3}\.){3}\d{1,3}|[0-9a-f]{0,4})"
    r"(?:%[\w.-]+)?(?![\w:])"
)
_MAC_RE = re.compile(r"(?i)\b(?:[0-9A-F]{2}[:-]){5}[0-9A-F]{2}\b")
_DEBUG_KV_RE = re.compile(
    r"(?P<key>[A-Za-z][A-Za-z0-9_\-]*)(?P<sep>\s*[=:]\s*)(?P<value>[^,&\s)]+)"
)
_QUOTED_KV_RE = re.compile(
    r"(?P<key>[A-Za-z][A-Za-z0-9_\-]*)(?P<sep>[\"']?\s*[=:]\s*)"
    r"(?P<value>\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^,&\s)]+)"
)
_MQTT_RESPONSE_TOPIC_RE = re.compile(r"v1/server/response-stream/[^\"',\s}]+")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*")
_SITE_URL_PATH_RE = re.compile(
    r"(?P<prefix>/(?:systems|sites|hems|app-api|fwDetails)/)"
    r"(?P<site>\d+)(?=$|[/?#\s])"
    r"|(?P<service_prefix>/service/(?:enho_historical_events_ms"
    r"|batteryConfig/api/v1/(?:siteSettings|profile|batterySettings|mqttSignedUrl)"
    r"|batteryConfig/api/v1/device/battery/preference"
    r"|batteryConfig/api/v1/batterySettings/acceptDisclaimer"
    r"|batteryConfig/api/v1/(?:acceptDisclaimer|cancel/profile)"
    r"|batteryConfig/api/v1/stormGuard(?:/toggle)?"
    r"|batteryConfig/api/v1/battery/sites)/)"
    r"(?P<service_site>\d+)(?=$|[/?#\s])"
    r"|(?P<evse_prefix>/evse_controller/(?:api/v[12]/)?)"
    r"(?P<evse_site>\d+)(?=$|[/?#\s])"
    r"|(?P<scheduler_prefix>/service/evse_scheduler/api/v1/[^/]+/"
    r"charging-mode/(?:GREEN_CHARGING/|SCHEDULED_CHARGING/)?)"
    r"(?P<scheduler_site>\d+)(?=$|[/?#\s])"
    r"|(?P<pv_settings_prefix>/pv/settings/)"
    r"(?P<pv_settings_site>\d+)(?=$|[/?#\s])"
)


def truncate_identifier(value: object) -> str | None:
    """Return a short, non-reversible identifier for logs."""

    if value is None:
        return None
    try:
        text = str(value).strip()
    except Exception:  # noqa: BLE001
        return None
    if not text:
        return None
    if len(text) <= 2:
        return "[redacted]"
    if len(text) <= 8:
        return f"{text[:1]}...{text[-1:]}"
    return f"{text[:4]}...{text[-4:]}"


def redact_identifier(value: object) -> str:
    """Return a redacted log-safe identifier."""

    return truncate_identifier(value) or "[redacted]"


def redact_site_id(value: object) -> str:
    """Return a stable site marker for logs."""

    return "[site]"


def _key_kind(key: object) -> str:
    try:
        key_text = str(key).strip().lower()
    except Exception:  # noqa: BLE001
        return "text"
    compact = "".join(ch for ch in key_text if ch.isalnum())
    if not compact:
        return "text"
    if compact in {"site", "siteid", "sitename"}:
        return "site"
    if compact in {"entityid"}:
        # Entity IDs are user-visible Home Assistant names, not Enphase secrets.
        return "text"
    if compact in {"cursor", "next", "awsdigest", "awsiotendpoint"}:
        return "redact"
    if any(
        token in compact
        for token in ("token", "auth", "cookie", "email", "user", "pass", "secret")
    ):
        return "redact"
    if any(
        token in compact
        for token in (
            "ip",
            "mac",
            "host",
            "hostname",
            "apn",
            "imei",
            "imsi",
            "iccid",
            "devicelink",
        )
    ):
        return "redact"
    if any(
        token in compact
        for token in ("serial", "deviceuid", "uid", "uuid", "hemsdeviceid")
    ):
        return "truncate"
    if compact.endswith(("id", "ids")):
        return "truncate"
    return "text"


def _redact_kv_match(match: re.Match[str]) -> str:
    key = match.group("key")
    sep = match.group("sep")
    value = match.group("value")
    kind = _key_kind(key)
    if kind == "site":
        safe_value = "[site]"
    elif kind == "redact":
        safe_value = "[redacted]"
    elif kind == "truncate":
        safe_value = redact_identifier(value)
    else:
        safe_value = value
    return f"{key}{sep}{safe_value}"


def _redact_quoted_match(match: re.Match[str]) -> str:
    """Redact quoted sensitive fields while retaining their string delimiters."""
    kind = _key_kind(match.group("key"))
    if kind == "text":
        return match.group(0)
    value = match.group("value")
    quote = value[0] if value[0] in {'"', "'"} else ""
    value = value[1:-1] if quote else value
    if kind == "site":
        safe_value = "[site]"
    elif kind == "truncate":
        safe_value = (
            value
            if "..." in value or value in {"[redacted]", "**REDACTED**"}
            else redact_identifier(value)
        )
    else:
        safe_value = "[redacted]"
    safe_value = f"{quote}{safe_value}{quote}"
    return f"{match.group('key')}{match.group('sep')}{safe_value}"


def _redact_site_path_match(match: re.Match[str]) -> str:
    prefix = (
        match.group("prefix")
        or match.group("service_prefix")
        or match.group("evse_prefix")
        or match.group("scheduler_prefix")
        or match.group("pv_settings_prefix")
        or ""
    )
    return f"{prefix}[site]"


def _normalize_iterable(values: Iterable[object] | None) -> list[str]:
    normalized: list[str] = []
    for value in values or ():
        try:
            text = str(value).strip()
        except Exception:  # noqa: BLE001
            continue
        if text:
            normalized.append(text)
    return normalized


@dataclass(slots=True)
class _IdentifierPrefix:
    children: dict[str, _IdentifierPrefix] = field(default_factory=dict)
    mask: str | None = None


def prepare_identifier_redaction(
    identifiers: Iterable[object],
) -> Callable[[str], str]:
    """Prepare exact serial replacements for repeated use on one payload."""
    root = _IdentifierPrefix()
    for identifier in dict.fromkeys(_normalize_iterable(identifiers)):
        prefix = root
        for char in identifier:
            child = prefix.children.get(char)
            if child is None:
                child = prefix.children[char] = _IdentifierPrefix()
            prefix = child
        prefix.mask = redact_identifier(identifier)
    if not root.children:
        return str

    def replace(text: str) -> str:
        chunks: list[str] = []
        masked = ""
        end = 0
        for start, initial in enumerate(text):
            prefix: _IdentifierPrefix | None = root.children.get(initial)
            if prefix is None:
                continue
            matches: list[tuple[int, str]] = []
            stop = start + 1
            while prefix is not None:
                if prefix.mask is not None:
                    matches.append((stop, prefix.mask))
                if stop == len(text):
                    break
                prefix = prefix.children.get(text[stop])
                stop += 1
            for stop, replacement in reversed(matches):
                if start >= end:
                    chunks.extend((masked, text[end:start]))
                    masked = replacement
                    end = stop
                elif stop > end or text[start:stop] in masked:
                    # A truncated suffix could otherwise reveal an overlapping ID.
                    masked = "[redacted]"
                    end = max(end, stop)
        if not chunks:
            return text
        chunks.extend((masked, text[end:]))
        return "".join(chunks)

    return replace


def redact_text(
    value: object,
    *,
    site_ids: Iterable[object] | None = None,
    identifiers: Iterable[object] | None = None,
    replace_identifiers: Callable[[str], str] | None = None,
    max_length: int = 512,
) -> str:
    """Return compact text with common Enphase identifiers removed."""

    # Apply caller-provided replacements before generic regex passes so exact
    # site IDs and serials are removed even when they are embedded in URLs.
    try:
        text = " ".join(str(value or "").split()).strip()
    except Exception:  # noqa: BLE001
        return ""
    if not text:
        return ""

    if replace_identifiers is not None:
        text = replace_identifiers(text)
    for identifier in _normalize_iterable(identifiers):
        text = text.replace(identifier, redact_identifier(identifier))

    for site_id in _normalize_iterable(site_ids):
        text = text.replace(site_id, "[site]")

    text = _MQTT_RESPONSE_TOPIC_RE.sub("[redacted]", text)
    text = _SITE_URL_PATH_RE.sub(_redact_site_path_match, text)
    text = _EMAIL_RE.sub("[redacted]", text)
    text = _IPV6_RE.sub("[redacted]", text)
    text = _IPV4_RE.sub("[redacted]", text)
    text = _MAC_RE.sub("[redacted]", text)
    text = _BEARER_RE.sub("Bearer [redacted]", text)
    text = _QUOTED_KV_RE.sub(_redact_quoted_match, text)
    text = _DEBUG_KV_RE.sub(_redact_kv_match, text)
    if len(text) > max_length:
        text = f"{text[:max_length]}..."
    return text
