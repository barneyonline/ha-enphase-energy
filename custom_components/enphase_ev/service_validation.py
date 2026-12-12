from __future__ import annotations

import voluptuous as vol

from homeassistant.exceptions import ServiceValidationError

MIN_START_AMPS = 6
MAX_START_AMPS = 40
CHARGING_LEVEL_SCHEMA = vol.All(int, vol.Range(min=MIN_START_AMPS, max=MAX_START_AMPS))


def raise_translated_service_validation(
    *,
    translation_domain: str,
    translation_key: str,
    translation_placeholders: dict[str, object] | None = None,
    message: str | None = None,
) -> None:
    """Raise a translated service validation error."""

    kwargs: dict[str, object] = {
        "translation_domain": translation_domain,
        "translation_key": translation_key,
        "translation_placeholders": translation_placeholders,
    }
    if message is None:
        raise ServiceValidationError(**kwargs)
    raise ServiceValidationError(message, **kwargs)
