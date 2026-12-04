import logging
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Optional
from zoneinfo import ZoneInfo

from core.errors import NotFoundError
from core.timeutils import local_midnight_utc, parse_ts, utc_now
from models.event_models import EventCategory
from repositories.baby_repository import BabyRepository
from repositories.event_repository import EventRepository
from services.access_service import resolve_timezone
from services.prediction_service import PredictionService

logger = logging.getLogger(__name__)

NAP = EventCategory.NAP.value
BED = EventCategory.BED_TIME.value
WOKE = EventCategory.WOKE_UP.value
WAKING = EventCategory.NIGHT_WAKING.value
FEED = EventCategory.FEED.value
DIAPER = EventCategory.DIAPER.value

COUNTED_DIAPERS = ("dirty", "mixed", "wet")
# Para saber si duerme desde anoche hay que mirar antes de medianoche
LOOKBACK = timedelta(hours=18)
# Una siesta abierta durante más de esto es un cronómetro olvidado, no una siesta
MAX_OPEN_NAP = timedelta(hours=6)


class HomeAssistantService:
    def __init__(
        self,
        baby_repository: BabyRepository,
        event_repository: EventRepository,
        default_tz: ZoneInfo,
        clock: Callable[[], datetime] = utc_now,
        prediction_service: Optional[PredictionService] = None,
    ):
        self.baby_repository = baby_repository
        self.event_repository = event_repository
        self.default_tz = default_tz
        self.clock = clock
        self.prediction_service = prediction_service

    def get_summary(self, baby_id: str) -> Dict[str, Any]:
        baby = self.baby_repository.get_by_id(baby_id)
        if not baby:
            raise NotFoundError("Bebé no encontrado")

        tz = resolve_timezone(baby.get("timezone"), self.default_tz)
        now = self.clock()
        day_start = local_midnight_utc(now.astimezone(tz).date(), tz)
        events = [
            {**e, "_start": parse_ts(e["start_time"]), "_end": parse_ts(e.get("end_time"))}
            for e in self.event_repository.get_events_since(baby_id, day_start - LOOKBACK)
        ]
        today = [e for e in events if e["_start"] >= day_start]

        return {
            "baby_id": str(baby_id),
            "name": baby.get("name") or "",
            "current_state": self._current_state(events, now),
            "today_summary": {
                "total_sleep_mins": self._sleep_minutes(events, day_start, now),
                "total_feeds": sum(1 for e in today if e["category"] == FEED),
                "total_diapers": sum(
                    1 for e in today
                    if e["category"] == DIAPER
                    and (e.get("metadata") or {}).get("condition") in COUNTED_DIAPERS
                ),
            },
            "last_events": self._last_events(baby_id, events),
            "predictions": self._predictions(baby_id),
        }

    def _current_state(self, events: list[dict], now: datetime) -> dict:
        """Estado actual: `state` es awake | nap | night | night_waking.

        `is_sleeping`, `current_sleep_type` y `sleeping_since` se mantienen para las
        versiones anteriores de la integración. `last_fell_asleep` y `last_woke_up`
        siguen teniendo valor cuando está despierta.
        """
        state = "awake"
        sleeping_since = None
        open_nap = next(
            (e for e in reversed(events)
             if e["category"] == NAP and e["_end"] is None and now - e["_start"] < MAX_OPEN_NAP),
            None,
        )
        if open_nap:
            state, sleeping_since = "nap", open_nap["start_time"]
        else:
            last_marker = next((e for e in reversed(events) if e["category"] in (BED, WOKE)), None)
            if last_marker and last_marker["category"] == BED:
                awake_now = any(e["category"] == WAKING and e["_end"] is None and e["_start"] >= last_marker["_start"]
                                for e in events)
                if awake_now:
                    state = "night_waking"
                else:
                    state, sleeping_since = "night", last_marker["start_time"]

        is_sleeping = state in ("nap", "night")
        return {
            "state": state,
            "is_sleeping": is_sleeping,
            "current_sleep_type": {"nap": "Siesta", "night": "Noche"}.get(state),
            "sleeping_since": sleeping_since,
            "last_fell_asleep": self._last_fell_asleep(events),
            "last_woke_up": self._last_woke_up(events, now),
        }

    @staticmethod
    def _last_fell_asleep(events: list[dict]) -> Optional[str]:
        """Inicio del último sueño registrado (siesta o acostarse)."""
        last = next((e for e in reversed(events) if e["category"] in (NAP, BED)), None)
        return last["start_time"] if last else None

    @staticmethod
    def _last_woke_up(events: list[dict], now: datetime) -> Optional[str]:
        """Último despertar: fin de una siesta o despertar de la mañana. Los despertares
        nocturnos no cuentan, la noche sigue."""
        candidates = [(e["_start"], e["start_time"]) for e in events if e["category"] == WOKE]
        candidates += [(e["_end"], e["end_time"]) for e in events
                       if e["category"] == NAP and e["_end"] is not None and e["_end"] <= now]
        return max(candidates)[1] if candidates else None

    def _predictions(self, baby_id: str) -> dict:
        """Próxima hora de dormir, próxima siesta y despertar previstos, del mismo motor
        que usa la app. Si no hay datos suficientes o el motor falla, van a None: el
        resumen no debe caerse por las predicciones."""
        empty = {"next_bedtime": None, "next_nap": None, "next_wake": None}
        if self.prediction_service is None:
            return empty
        try:
            result = self.prediction_service.calculate_predictions(baby_id)
        except Exception:  # noqa: BLE001
            logger.exception("Predicciones para Home Assistant fallidas (bebé %s)", baby_id)
            return empty
        data = result.get("data") or {}
        schedule = data.get("schedule") or []
        bedtime = next((i for i in schedule if i.get("type") == "bedtime"), None)
        nap = next((i for i in schedule if i.get("type") == "nap" and not i.get("assumed")), None)
        wake = data.get("wake")
        return {
            "next_bedtime": bedtime["start"] if bedtime else None,
            "next_nap": nap["start"] if nap else None,
            "next_wake": wake["start"] if wake else None,
        }

    @staticmethod
    def _sleep_minutes(events: list[dict], day_start: datetime, now: datetime) -> int:
        """Minutos dormidos desde la medianoche local hasta ahora: siestas más noches
        (de bed_time al siguiente woke_up) menos los despertares nocturnos."""
        def clipped(start: datetime, end: datetime) -> float:
            return max(0.0, (min(end, now) - max(start, day_start)).total_seconds() / 60)

        total = 0.0
        for i, e in enumerate(events):
            if e["category"] == NAP:
                end = e["_end"] or (now if now - e["_start"] < MAX_OPEN_NAP else e["_start"])
                total += clipped(e["_start"], end)
            elif e["category"] == BED:
                closing = next((x for x in events[i + 1:] if x["category"] in (WOKE, BED)), None)
                if closing is None:
                    night_end = now  # sigue durmiendo
                elif closing["category"] == WOKE:
                    night_end = closing["_start"]
                else:
                    continue  # dos bed_time seguidos: esa noche no se cerró y no se cuenta
                total += clipped(e["_start"], night_end)
                for w in events[i + 1:]:
                    if w["_start"] >= night_end:
                        break
                    if w["category"] == WAKING:
                        total -= clipped(w["_start"], w["_end"] or now)
        return int(round(max(total, 0)))

    def _last_events(self, baby_id: str, events: list[dict]) -> dict:
        last_feed = next((e for e in reversed(events) if e["category"] == FEED), None)
        last_diaper = next((e for e in reversed(events) if e["category"] == DIAPER), None)
        if last_feed is None or last_diaper is None:
            older = self.event_repository.get_latest(baby_id, limit=200, categories=[FEED, DIAPER])
            last_feed = last_feed or next((e for e in older if e["category"] == FEED), None)
            last_diaper = last_diaper or next((e for e in older if e["category"] == DIAPER), None)

        feed_meta = (last_feed or {}).get("metadata") or {}
        diaper_meta = (last_diaper or {}).get("metadata") or {}
        return {
            "last_feed": {
                "time": last_feed["start_time"] if last_feed else None,
                "type": feed_meta.get("type", "-"),
                "amount_ml": feed_meta.get("amount_ml", 0),
            },
            "last_diaper": {
                "time": last_diaper["start_time"] if last_diaper else None,
                "condition": diaper_meta.get("condition", "clean"),
            },
        }
