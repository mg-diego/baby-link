from datetime import date, datetime, timedelta

from core.pagination import fetch_all
from core.timeutils import UTC
from services import event_service as event_service_module
from services.event_service import EventService
from services.home_assistant_service import HomeAssistantService
from services.prediction_service import PredictionService
from tests.fakes import FakeBabyRepository, FakeEventRepository
from tests.synthetic import MADRID, event, local, make_day, make_history


def _service(rows):
    return EventService(FakeEventRepository([{**r, "baby_id": "b"} for r in rows]))


def test_valid_dates_use_local_day():
    # 23:30 UTC del 10 de marzo son las 00:30 del 11 en Madrid
    service = _service([{"category": "bath", "start_time": "2026-03-10T23:30:00+00:00"}])
    assert service.get_valid_event_dates("b", MADRID) == ["2026-03-11"]


def test_last_events_mixed_diaper_counts_as_wet_and_dirty():
    service = _service([
        {"category": "diaper", "start_time": "2026-03-10T08:00:00Z", "metadata": {"condition": "wet"}},
        {"category": "diaper", "start_time": "2026-03-10T10:00:00Z", "metadata": {"condition": "mixed"}},
    ])
    last = service.get_last_events_by_category("b")
    assert last["diaper_wet"] == last["diaper_dirty"] == last["diaper"] == "2026-03-10T10:00:00Z"


def test_last_events_finds_rare_categories_outside_recent_window(monkeypatch):
    monkeypatch.setattr(event_service_module, "RECENT_WINDOW", 3)
    rows = [{"category": "temperature", "start_time": "2026-01-01T08:00:00Z"}]
    rows += [{"category": "bath", "start_time": f"2026-03-0{d}T08:00:00Z"} for d in range(1, 6)]
    last = _service(rows).get_last_events_by_category("b")
    assert last["temperature"] == "2026-01-01T08:00:00Z"
    assert last["bath"] == "2026-03-05T08:00:00Z"


def test_fetch_all_paginates():
    rows = [{"n": i} for i in range(2500)]
    calls = []

    class Query:
        def range(self, start, end):
            calls.append((start, end))
            self.slice = rows[start:end + 1]
            return self

        def execute(self):
            return type("R", (), {"data": self.slice})()

    assert len(fetch_all(Query)) == 2500
    assert calls == [(0, 999), (1000, 1999), (2000, 2999)]


def _ha(rows, now, predictions=False):
    babies = FakeBabyRepository([{"id": "b", "user_id": "u", "name": "Bebé", "dob": "2025-08-01"}])
    events = FakeEventRepository([{**r, "baby_id": "b"} for r in rows])
    prediction_service = PredictionService(events, babies, MADRID, clock=lambda: now) if predictions else None
    return HomeAssistantService(babies, events, MADRID, clock=lambda: now, prediction_service=prediction_service)


def test_home_assistant_counts_night_and_naps_since_midnight():
    today, yesterday = date(2026, 3, 11), date(2026, 3, 10)
    rows = [
        event("bed_time", local(yesterday, 20)),
        event("night_waking", local(today, 3), local(today, 3, 30)),
        event("woke_up", local(today, 7)),
        event("nap", local(today, 9, 30), local(today, 11)),
        event("feed", local(today, 8), metadata={"type": "bottle", "amount_ml": 120}),
        event("diaper", local(today, 8, 5), metadata={"condition": "dirty"}),
    ]
    summary = _ha(rows, local(today, 12)).get_summary("b")
    # 00:00-07:00 (420) - despertar 30 + siesta 90
    assert summary["today_summary"] == {"total_sleep_mins": 480, "total_feeds": 1, "total_diapers": 1}
    assert summary["current_state"]["is_sleeping"] is False
    assert summary["last_events"]["last_feed"]["amount_ml"] == 120


def test_home_assistant_state():
    today = date(2026, 3, 11)
    bed = local(today, 20)
    summary = _ha([event("woke_up", local(today, 7)), event("bed_time", bed)], local(today, 22)).get_summary("b")
    bed_iso = event("bed_time", bed)["start_time"]
    assert summary["current_state"] == {
        "state": "night", "is_sleeping": True, "current_sleep_type": "Noche", "sleeping_since": bed_iso,
        "last_fell_asleep": bed_iso, "last_woke_up": event("woke_up", local(today, 7))["start_time"],
    }

    waking = _ha([event("bed_time", bed), event("night_waking", local(today, 23))], local(today, 23, 10)).get_summary("b")
    assert waking["current_state"]["is_sleeping"] is False
    assert waking["current_state"]["state"] == "night_waking"
    # Un despertar nocturno no es "se despertó": la noche sigue abierta
    assert waking["current_state"]["last_fell_asleep"] == bed_iso
    assert waking["current_state"]["last_woke_up"] is None

    nap = _ha([event("woke_up", local(today, 7)), event("nap", local(today, 10))], local(today, 10, 30)).get_summary("b")
    assert nap["current_state"]["current_sleep_type"] == "Siesta"
    assert nap["current_state"]["state"] == "nap"


def test_home_assistant_awake_keeps_last_sleep_times():
    today = date(2026, 3, 11)
    nap = event("nap", local(today, 9, 30), local(today, 11))
    summary = _ha([event("woke_up", local(today, 7)), nap], local(today, 12)).get_summary("b")
    state = summary["current_state"]
    assert state["state"] == "awake" and state["is_sleeping"] is False
    assert state["sleeping_since"] is None
    assert state["last_fell_asleep"] == nap["start_time"]
    assert state["last_woke_up"] == nap["end_time"]


def test_home_assistant_predictions_come_from_engine():
    today = date(2026, 3, 11)
    rows = make_history(today - timedelta(days=14), 14) + make_day(today)[:2]  # despertar + 1.ª siesta
    now = local(today, 12)
    predictions = _ha(rows, now, predictions=True).get_summary("b")["predictions"]

    bed = datetime.fromisoformat(predictions["next_bedtime"].replace("Z", "+00:00"))
    nap = datetime.fromisoformat(predictions["next_nap"].replace("Z", "+00:00"))
    wake = datetime.fromisoformat(predictions["next_wake"].replace("Z", "+00:00"))
    # Historial sintético: segunda siesta a las 14:00, a dormir a las 19:00, despertar a las 7:00
    assert local(today, 18) <= bed <= local(today, 20)
    assert local(today, 13) <= nap <= local(today, 15)
    assert local(today + timedelta(days=1), 6) <= wake <= local(today + timedelta(days=1), 8)


def test_home_assistant_predictions_never_break_summary():
    class Broken:
        def calculate_predictions(self, baby_id):
            raise RuntimeError("boom")

    today = date(2026, 3, 11)
    service = _ha([event("woke_up", local(today, 7))], local(today, 12))
    empty = {"next_bedtime": None, "next_nap": None, "next_wake": None}
    assert service.get_summary("b")["predictions"] == empty  # sin servicio de predicciones
    service.prediction_service = Broken()
    assert service.get_summary("b")["predictions"] == empty
    # Sin historial suficiente el motor responde insufficient_data: también None
    assert _ha([event("woke_up", local(today, 7))], local(today, 12), predictions=True).get_summary("b")["predictions"] == empty

