from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    BrevoAuthError,
    BrevoClient,
    BrevoError,
    BrevoIpNotAuthorizedError,
    BrevoSnapshot,
    EmailEvent,
)
from .const import DOMAIN, PROBLEM_EVENT_MAP, TOLERATED_FAILURES

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class BrevoData:
    snapshot: BrevoSnapshot
    values: dict[str, Any]
    new_problems: list[EmailEvent]
    fetched_at: datetime


class BrevoCoordinator(DataUpdateCoordinator[BrevoData]):
    config_entry: ConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, client: BrevoClient, interval_minutes: int
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(minutes=interval_minutes),
        )
        self.client = client
        self._seen: set[str] | None = None
        # Hier ist kein Reauth richtig: Der Schlüssel ist gültig. Bei einem Reauth fragt Home
        # Assistant nicht mehr ab, bis der Benutzer einen neuen Schlüssel eingibt.
        self.ip_block: str | None = None
        self.consecutive_failures = 0

    async def _async_update_data(self) -> BrevoData:
        try:
            snapshot = await self.client.snapshot()
        except BrevoIpNotAuthorizedError as err:
            self.ip_block = str(err) or "IP not authorized"
            raise UpdateFailed(f"Brevo sperrt die öffentliche IP-Adresse: {err}") from err
        except BrevoAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except BrevoError as err:
            return self._bridge_or_fail(err)
        self.ip_block = None
        self.consecutive_failures = 0
        return self._process(snapshot)

    def _bridge_or_fail(self, err: BrevoError) -> BrevoData:
        """Behält bei einem einzelnen vorübergehenden Fehler die letzten Daten.

        Bei einem langen Intervall zeigt sonst jede Zeitüberschreitung einen Ausfall für das ganze
        Intervall. Fehler beim Zugriff (Schlüssel oder gesperrte IP-Adresse) meldet die
        Integration sofort.
        """
        self.consecutive_failures += 1
        if self.data is not None and self.consecutive_failures <= TOLERATED_FAILURES:
            _LOGGER.warning(
                "Der Abruf von Brevo ist fehlgeschlagen (%s). Die letzten Daten bleiben "
                "erhalten. Nächster Versuch in %s",
                err,
                self.update_interval,
            )
            # Die Einträge in new_problems gehören zum früheren Abruf. Sie dürfen kein zweites
            # Ereignis auslösen.
            return replace(self.data, new_problems=[])
        raise UpdateFailed(str(err)) from err

    def _process(self, snapshot: BrevoSnapshot) -> BrevoData:
        account = snapshot.account
        day, week = snapshot.report_24h, snapshot.report_7d

        values: dict[str, Any] = {
            "email_credits": account.email_credits,
            "sms_credits": account.sms_credits,
            "plan_type": account.plan_type,
            "company": account.company,
            "relay_enabled": account.relay_enabled,
            "relay_host": account.relay_host,
            "requests_24h": day.requests,
            "delivered_24h": day.delivered,
            "hard_bounces_24h": day.hard_bounces,
            "soft_bounces_24h": day.soft_bounces,
            "blocked_24h": day.blocked,
            "spam_reports_24h": day.spam_reports,
            "invalid_24h": day.invalid,
            "unsubscribed_24h": day.unsubscribed,
            "opens_24h": day.opens,
            "clicks_24h": day.clicks,
            "problems_24h": day.problems,
            "delivery_rate_24h": day.delivery_rate,
            "requests_7d": week.requests,
            "problems_7d": week.problems,
            "delivery_rate_7d": week.delivery_rate,
        }

        problems = [e for e in snapshot.events if e.event in PROBLEM_EVENT_MAP]
        latest = problems[0] if problems else None
        values["last_problem"] = _parse(latest.date) if latest else None
        values["last_problem_details"] = (
            {
                "event": PROBLEM_EVENT_MAP[latest.event],
                "email": latest.email,
                "subject": latest.subject,
                "reason": latest.reason,
            }
            if latest
            else None
        )

        new_problems: list[EmailEvent] = []
        keys = {event.key for event in problems}
        if self._seen is not None:
            new_problems = [event for event in reversed(problems) if event.key not in self._seen]
        self._seen = keys

        return BrevoData(
            snapshot=snapshot,
            values=values,
            new_problems=new_problems,
            fetched_at=datetime.now(UTC),
        )


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
