"""Formatting and draft reconciliation shared by both schedule editors."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import time as dt_time
import logging
from typing import TYPE_CHECKING

from homeassistant.exceptions import ServiceValidationError

from .const import DOMAIN

if TYPE_CHECKING:
    from .battery_schedule_editor import BatteryScheduleFormState, BatteryScheduleRecord
    from .coordinator import EnphaseCoordinator
    from .evse_schedule_editor import EvseScheduleFormState, EvseScheduleRecord

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class ScheduleCreation[T]:
    """A save callback can confirm only the draft it was created for."""

    confirmed: T | None = None

    def confirm(self, value: T) -> None:
        self.confirmed = value


@dataclass(slots=True)
class _ScheduleValues:
    start: str
    end: str
    limit: int
    days: dict[str, bool]

    def has_edits(self, old: _ScheduleValues, sent: _ScheduleValues | None) -> bool:
        """A pending submission does not confirm changes to the previous record."""
        return self != old or (sent is not None and self != sent)

    @classmethod
    def from_form(
        cls, form: BatteryScheduleFormState | EvseScheduleFormState
    ) -> _ScheduleValues:
        return cls(form.start_time, form.end_time, form.limit, dict(form.days))

    @classmethod
    def from_record(
        cls,
        record: BatteryScheduleRecord | EvseScheduleRecord,
        day_order: list[tuple[str, int]],
    ) -> _ScheduleValues:
        return cls(
            record.start_time,
            record.end_time,
            record.editor_limit,
            {key: index in record.days for key, index in day_order},
        )


@dataclass(slots=True, kw_only=True)
class ScheduleTracking[Record, Confirmation]:
    """Track writes for one form without sharing the schedule family defaults."""

    saving: bool = field(default=False, repr=False)
    submitted: _ScheduleValues | None = field(default=None, repr=False)
    missing_record: Record | None = None
    creation: ScheduleCreation[Confirmation] = field(
        default_factory=ScheduleCreation, compare=False, repr=False
    )

    def reset_tracking(self) -> None:
        """Detach the previous selection from outstanding acknowledgements."""
        self.creation = ScheduleCreation()
        self.submitted = None
        self.missing_record = None


@contextmanager
def schedule_submission(
    form: BatteryScheduleFormState | EvseScheduleFormState,
    coordinator: EnphaseCoordinator,
    serial: str | None = None,
) -> Iterator[None]:
    """Track sent values until readback, including edits made during the request."""
    if form.saving:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="control_change_pending"
        )
    # Reject overlapping requests before replacing a prior pending readback.
    updates = getattr(coordinator, "control_updates", None)
    if updates is not None:
        group = "battery_settings" if serial is None else "evse_schedule"
        updates.require_write_idle(group, serial)
    form.submitted = None if form.create_mode else _ScheduleValues.from_form(form)
    form.saving = True
    accepted = False
    try:
        yield
        accepted = True
    finally:
        form.saving = False
        if not accepted:
            form.submitted = None


def retain_missing_schedule(
    form: BatteryScheduleFormState | EvseScheduleFormState,
    previous: BatteryScheduleRecord | EvseScheduleRecord | None,
    day_order: list[tuple[str, int]],
) -> bool:
    """Keep an edited draft attached to its original ID if the row disappears."""
    if previous is not None and _ScheduleValues.from_form(form).has_edits(
        _ScheduleValues.from_record(previous, day_order), form.submitted
    ):
        _LOGGER.warning(
            "The edited schedule disappeared from Enphase. Keeping the unsaved draft until it returns or another schedule is selected"
        )
        form.missing_record = previous
    return form.missing_record is not None


def merge_schedule_edits(
    form: BatteryScheduleFormState | EvseScheduleFormState,
    previous: BatteryScheduleRecord | EvseScheduleRecord | None,
    current: BatteryScheduleRecord | EvseScheduleRecord,
    day_order: list[tuple[str, int]],
) -> None:
    """Refresh untouched fields and warn about concurrent edits, excluding echoes."""
    previous = previous or form.missing_record
    form.missing_record = None
    if previous is None or previous == current:
        return
    old = _ScheduleValues.from_record(previous, day_order)
    new = _ScheduleValues.from_record(current, day_order)
    sent = form.submitted or old
    draft = _ScheduleValues.from_form(form)
    external_change = (
        previous.enabled != current.enabled
        or previous.schedule_type != current.schedule_type
        or getattr(previous, "timezone", None) != getattr(current, "timezone", None)
    )
    pending = _ScheduleValues.from_record(current, day_order)

    def merge[T](value: T, before: T, after: T, requested: T) -> tuple[T, T]:
        nonlocal external_change
        if after != before and after != requested:
            external_change = True
        # Advance untouched fields with each refresh. Keep only outstanding
        # changes pinned until the matching readback, even if the user reverts.
        if requested == before:
            return (after if value == before else value), after
        return value, requested

    form.start_time, pending.start = merge(
        draft.start, old.start, new.start, sent.start
    )
    form.end_time, pending.end = merge(draft.end, old.end, new.end, sent.end)
    form.limit, pending.limit = merge(draft.limit, old.limit, new.limit, sent.limit)
    for key, value in draft.days.items():
        form.days[key], pending.days[key] = merge(
            value, old.days[key], new.days[key], sent.days[key]
        )
    form.submitted = None if pending == new else pending
    if external_change and draft.has_edits(old, sent) and draft != new:
        _LOGGER.warning(
            "Enphase changed the schedule during editing. Keeping the unsaved values"
        )


def time_to_text(value: object, *, default: str = "00:00") -> str:
    if isinstance(value, dt_time):
        return value.strftime("%H:%M")
    if value is None:
        return default
    if isinstance(value, (int, float)):
        total_minutes = int(value)
        return f"{(total_minutes // 60) % 24:02d}:{total_minutes % 60:02d}"
    text = str(value).strip()
    if len(text) >= 5 and text[2] == ":":
        return text[:5]
    return default


def normalize_days(raw: object) -> list[int]:
    if not isinstance(raw, list):
        return []
    days: list[int] = []
    for value in raw:
        try:
            day = int(value)
        except (TypeError, ValueError):
            continue
        if 1 <= day <= 7 and day not in days:
            days.append(day)
    return sorted(days)
