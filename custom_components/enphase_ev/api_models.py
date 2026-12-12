"""Typed API boundary models for the Enphase EV client."""

from dataclasses import dataclass
from datetime import datetime

type CookieJar = dict[str, str]
type HeaderMap = dict[str, str]

# Map stable entity keys to the fields used by the capture response.
LIVE_STATUS_FIELDS = {
    "current_production_power": "solar_w",
    "site_consumption_power": "home_w",
    "grid_power": "grid_w",
    "battery_power": "battery_w",
    "battery_overall_charge": "battery_charge_pct",
}
# Battery watts and charge are required together on battery sites.
ALL_LIVE_FIELDS = frozenset(LIVE_STATUS_FIELDS.values())


@dataclass(slots=True)
class AuthTokens:
    """Container for Enlighten authentication state."""

    cookie: str
    session_id: str | None = None
    access_token: str | None = None
    token_expires_at: int | None = None
    raw_cookies: CookieJar | None = None


@dataclass(slots=True)
class SiteInfo:
    """Basic representation of an Enlighten site."""

    site_id: str
    name: str | None = None


@dataclass(slots=True)
class ChargerInfo:
    """Metadata about a charger discovered for a site."""

    serial: str
    name: str | None = None


@dataclass(slots=True, frozen=True)
class TextResponse:
    """Raw text response returned by browser-compatible endpoints."""

    status: int
    text: str
    url: str
    headers: HeaderMap
    location: str | None = None


@dataclass(slots=True, frozen=True)
class GridProfileApplyAcknowledgement:
    """An accepted Grid Profile write that requests deferred readback."""

    retry_after_s: float


@dataclass(frozen=True, slots=True)
class LiveStatusPowerMatch:
    """PowerMatch state and battery microinverter counts from one frame."""

    enabled: bool
    active_microinverters: int
    total_microinverters: int

    def as_dict(self) -> dict[str, bool | int]:
        return {
            "enabled": self.enabled,
            "active_microinverters": self.active_microinverters,
            "total_microinverters": self.total_microinverters,
        }


@dataclass(frozen=True, slots=True)
class LiveStatusFrame:
    """Measurements from one complete frame, with local UTC receipt time."""

    solar_w: float
    home_w: float | None
    grid_w: float | None
    battery_w: float | None
    battery_charge_pct: int | None
    received_at: datetime
    grid_relay: str | None = None
    power_match: LiveStatusPowerMatch | None = None
    gateway_battery_mode: str | None = None
    generator_relay_status: str | None = None

    def as_dict(self) -> dict[str, object]:
        """Return measurements without authorizer or gateway identifiers."""
        return {
            "solar_w": self.solar_w,
            "home_w": self.home_w,
            "grid_w": self.grid_w,
            "battery_w": self.battery_w,
            "battery_charge_pct": self.battery_charge_pct,
            "grid_relay": self.grid_relay,
            "gateway_battery_mode": self.gateway_battery_mode,
            "generator_relay_status": self.generator_relay_status,
            "power_match": self.power_match.as_dict() if self.power_match else None,
            "received_at_utc": self.received_at.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class LiveStatusFrameRejection:
    """Safe capture evidence for an incomplete or malformed meter sample."""

    received_at: datetime
    missing_fields: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, object]:
        return {
            "received_at_utc": self.received_at.isoformat(),
            "reason": "missing_fields" if self.missing_fields else "invalid_frame",
            "missing_fields": list(self.missing_fields),
        }


type LiveStatusObservation = LiveStatusFrame | LiveStatusFrameRejection


@dataclass(frozen=True, slots=True)
class LiveChargerPower:
    """One charger charging-power publication, independent of the site frame."""

    serial: str
    watts: float
    received_at: datetime


type LivePowerReading = LiveStatusFrame | LiveChargerPower


@dataclass(frozen=True, slots=True)
class LivePowerSample:
    """The site and charger measurements collected during one scheduled read."""

    site: LiveStatusFrame | None
    chargers: tuple[LiveChargerPower, ...]
