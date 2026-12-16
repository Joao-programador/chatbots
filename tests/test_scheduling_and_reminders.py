"""Automated tests for Phase 15: real calendar slots, Google Calendar, reception confirmation, and 24h/2h reminders."""

import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main as main_module
from app.bot.clinic_config import ClinicConfig, ClinicInfo, ServiceItem, default_schedule_grid
from app.bot.orchestrator import ConversationOrchestrator
from app.bot.schemas import BookingRequest, BotResponse, LeadFields
from app.calendar.base import BusyInterval, CalendarProviderError
from app.calendar.google_provider import GoogleCalendarProvider
from app.calendar.slot_engine import (
    compute_available_slots,
    extract_patient_name_from_calendar_event,
    extract_phone_from_calendar_event,
    resolve_service_duration,
)
from app.config import settings
from app.db.database import init_db
from app.db.models import AppointmentModel, AppointmentReminderModel, Base, ensure_utc
from app.db.repository import ChatbotRepository, TenantScope
from app.llm.base import LLMMessage, LLMProvider
from app.services.lead_service import PendingNotification
from app.services.reminder_service import ReminderService
from app.services.scheduling_service import SchedulingService
from app.whatsapp.evolution import MockWhatsAppGateway
from tests.conftest import build_isolated_auth_app, login_as_test_user


class _QueuedScriptLLMProvider(LLMProvider):
    """Deterministic LLM stub returning queued BotResponse JSON payloads."""

    def __init__(self, responses: list[BotResponse]):
        self._responses = list(responses)

    def generate_response(self, system_instruction: str, messages: list[LLMMessage], response_schema=None) -> str:
        if not self._responses:
            return BotResponse(reply="Ok!", intent="faq").model_dump_json()
        item = self._responses.pop(0)
        return item.model_dump_json()

    def transcribe_audio(self, audio_bytes: bytes, mime_type: str = "audio/ogg") -> str:
        return "Transcrição teste"


def _make_clinic_config(
    *,
    calendar_provider: str = "internal",
    google_calendar_id: str = "",
    reminders_enabled: bool = True,
    reminder_scope: str = "all_calendar_events",
    reminder_24h_enabled: bool = True,
    reminder_2h_enabled: bool = True,
) -> ClinicConfig:
    grid = default_schedule_grid()
    return ClinicConfig(
        clinic=ClinicInfo(
            name="Clínica Agenda Teste",
            address="Av. Brasil, 500 - São Paulo",
            phone="5511999990000",
            notification_phone="5511999991111",
            business_hours="Segunda a Sexta das 08h às 18h.",
            tone_of_voice="Cordial e profissional.",
            cancellation_policy="Avisar com 24h de antecedência.",
            calendar_provider=calendar_provider,
            google_calendar_id=google_calendar_id,
            default_slot_duration_minutes=60,
            min_booking_notice_minutes=60,
            booking_horizon_days=7,
            schedule_grid=grid,
            reminders_enabled=reminders_enabled,
            reminder_scope=reminder_scope,
            reminder_24h_enabled=reminder_24h_enabled,
            reminder_2h_enabled=reminder_2h_enabled,
            reminder_use_template_always=True,
        ),
        services=[
            ServiceItem(
                name="Limpeza Dental",
                description="Profilaxia completa",
                price=180.0,
                duration_minutes=30,
            ),
            ServiceItem(
                name="Implante Dentário",
                description="Avaliação para implante",
                price=None,
                duration_minutes=90,
            ),
        ],
        prohibited_topics=["Diagnósticos médicos"],
    )


def _new_memory_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    return engine, sessionmaker(autocommit=False, autoflush=False, bind=engine)


def test_slot_engine_respects_grid_lunch_duration_notice_and_busy():
    """Slot calculation skips lunch, respects per-service duration, notice period, and busy intervals."""
    cfg = _make_clinic_config()
    assert resolve_service_duration(cfg, "Limpeza Dental") == 30
    assert resolve_service_duration(cfg, "Outro Serviço") == 60

    tz = ZoneInfo("America/Sao_Paulo")
    # Wednesday 2026-12-16 10:15 local -> notice 60m => earliest 11:15 -> first 30-min slot at 11:30, then 12:00-13:00 is lunch!
    now_local = datetime(2026, 12, 16, 10, 15, tzinfo=tz)
    busy_1330 = BusyInterval(
        start=datetime(2026, 12, 16, 13, 30, tzinfo=tz).astimezone(timezone.utc),
        end=datetime(2026, 12, 16, 14, 0, tzinfo=tz).astimezone(timezone.utc),
    )
    slots = compute_available_slots(
        cfg,
        [busy_1330],
        service_name="Limpeza Dental",
        now_utc=now_local.astimezone(timezone.utc),
        max_slots=6,
    )
    iso_keys = [s.iso_key for s in slots]
    assert iso_keys[0] == "2026-12-16T11:30-03:00"
    assert all("12:00" not in k and "12:30" not in k for k in iso_keys)
    assert "2026-12-16T13:00-03:00" in iso_keys
    assert "2026-12-16T13:30-03:00" not in iso_keys  # Busy
    assert all(s.duration_minutes == 30 for s in slots)


def test_manual_calendar_phone_and_name_extraction():
    """Extract Brazilian phone numbers and names cleanly from manual Google Calendar descriptions."""
    assert extract_phone_from_calendar_event("Botox - Maria", "Tel: (11) 98765-4321") == "5511987654321"
    assert extract_phone_from_calendar_event("Consulta WhatsApp +55 21 99988-7766", "") == "5521999887766"
    assert extract_phone_from_calendar_event("Reunião interna", "Sem telefone aqui 123") is None
    assert extract_patient_name_from_calendar_event("[Confirmado] Limpeza - João Pedro", "Tel: 11999991111") == "João Pedro"
    assert extract_patient_name_from_calendar_event("Avaliação", "Paciente: Ana Clara\nTel: 11999991111") == "Ana Clara"


def test_google_calendar_provider_with_mock_transport():
    """GoogleCalendarProvider reads freeBusy, lists timed events, creates, marks, and cancels via REST v3."""
    requests_seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append((request.method, str(request.url)))
        if request.method == "POST" and request.url.path == "/calendar/v3/freeBusy":
            return httpx.Response(
                200,
                json={
                    "calendars": {
                        "clinica@example.com": {
                            "busy": [{"start": "2026-12-17T12:00:00Z", "end": "2026-12-17T13:00:00Z"}]
                        }
                    }
                },
            )
        if request.method == "GET" and request.url.path.endswith("/events"):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "ev_manual_1",
                            "status": "confirmed",
                            "summary": "Limpeza - Carla Souza",
                            "description": "Tel: 11977776666",
                            "start": {"dateTime": "2026-12-17T15:00:00Z"},
                            "end": {"dateTime": "2026-12-17T15:30:00Z"},
                        },
                        {
                            "id": "ev_all_day",
                            "status": "confirmed",
                            "summary": "Feriado",
                            "start": {"date": "2026-12-25"},
                            "end": {"date": "2026-12-26"},
                        },
                    ]
                },
            )
        if request.method == "POST" and request.url.path.endswith("/events"):
            return httpx.Response(
                200,
                json={"id": "ev_created_99", "summary": "Limpeza - Lucas", "status": "confirmed"},
            )
        if request.method == "GET" and request.url.path.endswith("/events/ev_created_99"):
            return httpx.Response(200, json={"id": "ev_created_99", "summary": "[Bot] Limpeza - Lucas", "status": "confirmed"})
        if request.method == "PATCH" and request.url.path.endswith("/events/ev_created_99"):
            body = json.loads(request.content.decode("utf-8"))
            assert body["summary"] == "[Confirmado] Limpeza - Lucas"
            return httpx.Response(200, json={"id": "ev_created_99", "summary": body["summary"]})
        if request.method == "DELETE" and request.url.path.endswith("/events/ev_created_99"):
            return httpx.Response(204)
        if request.method == "GET" and request.url.path.endswith("/events/ev_missing"):
            return httpx.Response(404, json={"error": {"message": "Not Found"}})
        return httpx.Response(500, text="Unexpected request")

    provider = GoogleCalendarProvider(
        calendar_id="clinica@example.com",
        token_provider=lambda: "fake-oauth-token",
        transport=httpx.MockTransport(handler),
    )

    now = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)
    busy = provider.list_busy_intervals(now, now + timedelta(days=2))
    assert len(busy) == 1
    assert busy[0].start == datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)

    upcoming = provider.list_upcoming_events(now, now + timedelta(days=2))
    assert len(upcoming) == 1  # All-day event skipped
    assert upcoming[0].event_id == "ev_manual_1"

    created = provider.create_event(
        summary="Limpeza - Lucas",
        description="Tel: 11988880000",
        starts_at=now + timedelta(hours=3),
        ends_at=now + timedelta(hours=4),
        timezone_name="America/Sao_Paulo",
    )
    assert created.event_id == "ev_created_99"
    assert provider.update_event_status_marker("ev_created_99", "[Confirmado]") is True
    assert provider.event_exists("ev_created_99") is True
    assert provider.event_exists("ev_missing") is False
    assert provider.cancel_event("ev_created_99") is True

    # Verify calendar_id URL encoding and failure behavior
    fail_provider = GoogleCalendarProvider(
        calendar_id="bad@example.com",
        token_provider=lambda: "tok",
        transport=httpx.MockTransport(lambda req: httpx.Response(403, text="Forbidden")),
    )
    with pytest.raises(CalendarProviderError):
        fail_provider.list_busy_intervals(now, now + timedelta(days=1))


def test_orchestrator_blocks_hallucinated_slot_and_creates_real_pre_booking():
    """Orchestrator rejects LLM-invented slot ISO and creates pre-booking when a real slot is picked."""
    _, SessionFactory = _new_memory_session()
    cfg = _make_clinic_config()

    # Determine an actual real free slot for the clinic
    with SessionFactory() as db:
        slots = SchedulingService().get_available_slots(
            db=db,
            clinic_config=cfg,
            clinic_id=None,
            service_name="Limpeza Dental",
        )
    assert slots
    real_slot = slots[0]

    # Turn 1: LLM hallucinates an unverified slot -> rejected!
    # Turn 2: LLM picks real_slot.iso_key -> creates pre-booking + notification!
    llm = _QueuedScriptLLMProvider(
        [
            BotResponse(
                reply="Agendei para você às 03:15 da madrugada!",
                intent="scheduling",
                lead_fields=LeadFields(name="Maria", phone="5511999998888", phone_confirmed=True, desired_service="Limpeza Dental"),
                booking_request=BookingRequest(
                    action="pre_book",
                    selected_slot_iso="2099-01-01T03:15-03:00",
                    service_name="Limpeza Dental",
                ),
            ),
            BotResponse(
                reply=f"Perfeito! Enviei seu pré-agendamento para {real_slot.label} à recepção.",
                intent="scheduling",
                lead_fields=LeadFields(name="Maria", phone="5511999998888", phone_confirmed=True, desired_service="Limpeza Dental"),
                booking_request=BookingRequest(
                    action="pre_book",
                    selected_slot_iso=real_slot.iso_key,
                    service_name="Limpeza Dental",
                ),
            ),
        ]
    )

    orch = ConversationOrchestrator(clinic_config=cfg, llm_provider=llm, session_factory=SessionFactory)

    # Turn 1 (hallucinated slot)
    notifs_1: list[PendingNotification] = []
    resp1 = orch.process_message(
        "Quero limpeza às 3h da manhã",
        session_id="clinica_teste:5511999998888",
        user_phone="5511999998888",
        pending_notifications=notifs_1,
    )
    assert resp1.booking_request.action == "none"
    assert "não está disponível" in resp1.reply
    assert not any(n.event_type == "booking_request" for n in notifs_1)

    with SessionFactory() as db:
        assert db.query(AppointmentModel).count() == 0

    # Turn 2 (verified slot)
    notifs_2: list[PendingNotification] = []
    booking_events: list[dict] = []
    resp2 = orch.process_message(
        f"Pode ser {real_slot.label}",
        session_id="clinica_teste:5511999998888",
        user_phone="5511999998888",
        pending_notifications=notifs_2,
        booking_events=booking_events,
    )
    assert resp2.booking_request.action == "pre_book"
    assert len(booking_events) == 1
    assert any(n.event_type == "booking_request" for n in notifs_2)

    with SessionFactory() as db:
        appts = db.query(AppointmentModel).all()
        assert len(appts) == 1
        assert appts[0].status == "pending_confirmation"
        assert appts[0].is_sandbox is False
        assert ensure_utc(appts[0].starts_at) == ensure_utc(real_slot.starts_at)


@pytest.mark.anyio
async def test_reception_confirm_revalidates_conflict_and_falls_back_131047():
    """Confirming a pre-booking checks conflicts, writes event, schedules reminders, and handles 131047 fallback."""
    _, SessionFactory = _new_memory_session()
    cfg = _make_clinic_config()
    svc = SchedulingService()
    starts = datetime.now(timezone.utc) + timedelta(hours=30)
    ends = starts + timedelta(minutes=30)

    with SessionFactory() as db:
        repo = ChatbotRepository(db)
        appt = repo.create_appointment(
            clinic_id=1,
            clinic_name=cfg.clinic.name,
            patient_name="Carla Mendes",
            patient_phone="5511988887777",
            service_name="Limpeza Dental",
            duration_minutes=30,
            starts_at=starts,
            ends_at=ends,
            status="pending_confirmation",
            source="bot",
            is_sandbox=False,
        )

        # Simulate Meta 131047 when patient hasn't messaged within 24h
        mock_gw = MockWhatsAppGateway(simulate_131047_on_text=True)
        res = await svc.confirm_appointment(
            db=db,
            repo=repo,
            appointment_id=appt.id,
            clinic_config=cfg,
            gateway=mock_gw,
            confirmed_by_user_id=1,
        )
        assert res.appointment.status == "confirmed"
        assert res.appointment.external_event_id is not None
        assert res.whatsapp_sent is True
        assert res.whatsapp_mode == "template_fallback"
        assert len(mock_gw.sent_templates) == 1
        assert mock_gw.sent_templates[0]["template_name"] == "confirmacao_agendamento_clinica"

        # 24h and 2h reminders scheduled
        reminders = db.query(AppointmentReminderModel).filter(AppointmentReminderModel.appointment_id == appt.id).all()
        assert {r.reminder_type for r in reminders} == {"24h", "2h"}

        # A second pending pre-booking at the exact same overlapping time MUST fail conflict revalidation!
        conflict_appt = repo.create_appointment(
            clinic_id=1,
            clinic_name=cfg.clinic.name,
            patient_name="Outro Paciente",
            patient_phone="5511977776666",
            service_name="Limpeza Dental",
            duration_minutes=30,
            starts_at=starts,
            ends_at=ends,
            status="pending_confirmation",
            source="bot",
            is_sandbox=False,
        )
        with pytest.raises(ValueError, match="ocupado"):
            await svc.confirm_appointment(
                db=db,
                repo=repo,
                appointment_id=conflict_appt.id,
                clinic_config=cfg,
                gateway=mock_gw,
            )


@pytest.mark.anyio
async def test_reminder_sync_customization_dispatch_and_patient_replies(monkeypatch):
    """Reminders sync manual Google events, respect clinic scope/toggles, are idempotent, and handle 1/2/cancel."""
    _, SessionFactory = _new_memory_session()
    monkeypatch.setattr(settings, "meta_waba_id", "")

    now = datetime(2026, 12, 16, 15, 0, tzinfo=timezone.utc)
    manual_start = now + timedelta(hours=23)  # Due for 24h reminder right away!
    manual_end = manual_start + timedelta(minutes=30)

    marker_updates: list[tuple[str, str]] = []
    deleted_events: list[str] = []

    def google_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/events") and "/events/" not in request.url.path:
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "g_manual_1",
                            "status": "confirmed",
                            "summary": "Limpeza - Bruno Dias",
                            "description": "Tel: 11966665555",
                            "start": {"dateTime": manual_start.isoformat()},
                            "end": {"dateTime": manual_end.isoformat()},
                        },
                        {
                            "id": "g_no_phone",
                            "status": "confirmed",
                            "summary": "Reunião Equipe",
                            "description": "Sem telefone",
                            "start": {"dateTime": manual_start.isoformat()},
                            "end": {"dateTime": manual_end.isoformat()},
                        },
                    ]
                },
            )
        if request.method == "GET" and "/events/g_manual_1" in request.url.path:
            return httpx.Response(
                200,
                json={"id": "g_manual_1", "status": "confirmed", "summary": "Limpeza - Bruno Dias"},
            )
        if request.method == "PATCH" and "/events/g_manual_1" in request.url.path:
            body = json.loads(request.content.decode("utf-8"))
            marker_updates.append(("g_manual_1", body["summary"]))
            return httpx.Response(200, json={"id": "g_manual_1", "summary": body["summary"]})
        if request.method == "DELETE" and "/events/g_manual_1" in request.url.path:
            deleted_events.append("g_manual_1")
            return httpx.Response(204)
        if request.method == "POST" and request.url.path == "/calendar/v3/freeBusy":
            return httpx.Response(200, json={"calendars": {"clinica@example.com": {"busy": []}}})
        return httpx.Response(404)

    transport = httpx.MockTransport(google_handler)
    g_provider = GoogleCalendarProvider(
        calendar_id="clinica@example.com",
        token_provider=lambda: "tok",
        transport=transport,
    )

    with SessionFactory() as db:
        repo = ChatbotRepository(db)
        clinic_cfg = _make_clinic_config(
            calendar_provider="google_calendar",
            google_calendar_id="clinica@example.com",
            reminders_enabled=True,
            reminder_scope="all_calendar_events",
            reminder_24h_enabled=True,
            reminder_2h_enabled=True,
        )
        clinic_rec = repo.create_clinic(slug="clinica_google", config=clinic_cfg, is_default=True)

        # Manual sync creates appointment + 2h reminder (24h is already >5m past since start is 23h away -> not spammed)
        mock_gw = MockWhatsAppGateway()
        rem_svc = ReminderService()
        summary1 = await rem_svc.run_due_reminders(
            db=db,
            gateway_resolver=lambda _: mock_gw,
            now_utc=now,
            calendar_provider_override=g_provider,
            google_transport=transport,
        )
        assert summary1["synced_imported"] == 1
        assert summary1["synced_skipped_no_phone"] == 1
        assert summary1["sent"] == 0
        # Advancing to 2h before manual_start fires the 2h reminder
        summary1_2h = await rem_svc.run_due_reminders(
            db=db,
            gateway_resolver=lambda _: mock_gw,
            now_utc=manual_start - timedelta(hours=1, minutes=50),
            sync_external=False,
            calendar_provider_override=g_provider,
        )
        assert summary1_2h["sent"] == 1
        assert len(mock_gw.sent_templates) == 1

    # Test deterministic due reminder at exact scheduled window + idempotency + patient reply 1 / 2 / cancel
    _, SessionFactory2 = _new_memory_session()
    with SessionFactory2() as db:
        repo = ChatbotRepository(db)
        clinic_cfg = _make_clinic_config(
            calendar_provider="google_calendar",
            google_calendar_id="clinica@example.com",
            reminders_enabled=True,
            reminder_scope="all_calendar_events",
        )
        clinic_rec = repo.create_clinic(slug="clinica_g2", config=clinic_cfg, is_default=True)

        future_start = now + timedelta(hours=24, minutes=2)
        future_end = future_start + timedelta(minutes=30)

        def g_handler_exact(request: httpx.Request) -> httpx.Response:
            if request.method == "GET" and request.url.path.endswith("/events") and "/events/" not in request.url.path:
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "id": "g_manual_1",
                                "status": "confirmed",
                                "summary": "Limpeza - Bruno Dias",
                                "description": "Tel: 11966665555",
                                "start": {"dateTime": future_start.isoformat()},
                                "end": {"dateTime": future_end.isoformat()},
                            }
                        ]
                    },
                )
            return google_handler(request)

        g_prov_exact = GoogleCalendarProvider(
            calendar_id="clinica@example.com",
            token_provider=lambda: "tok",
            transport=httpx.MockTransport(g_handler_exact),
        )
        rem_svc = ReminderService()
        mock_gw = MockWhatsAppGateway()

        # Sync at `now`: creates 24h reminder scheduled at now + 2m (pending) and 2h reminder at now + 22h2m
        sync_stats = rem_svc.sync_clinic_calendar_events(
            db=db,
            clinic_record=clinic_rec,
            now_utc=now,
            calendar_provider=g_prov_exact,
        )
        assert sync_stats["imported"] == 1

        # Run due reminders at now + 5m -> 24h reminder fires ONCE
        res1 = await rem_svc.run_due_reminders(
            db=db,
            gateway_resolver=lambda _: mock_gw,
            now_utc=now + timedelta(minutes=5),
            sync_external=False,
            calendar_provider_override=g_prov_exact,
        )
        assert res1["sent"] == 1
        assert len(mock_gw.sent_templates) == 1
        assert mock_gw.sent_templates[0]["template_name"] == "lembrete_consulta_clinica"

        # Running again is idempotent (0 sent!)
        res2 = await rem_svc.run_due_reminders(
            db=db,
            gateway_resolver=lambda _: mock_gw,
            now_utc=now + timedelta(minutes=6),
            sync_external=False,
            calendar_provider_override=g_prov_exact,
        )
        assert res2["sent"] == 0

        # Meta delivery callback updates reminder status
        rem_row = db.query(AppointmentReminderModel).filter(AppointmentReminderModel.reminder_type == "24h").first()
        assert rem_row is not None and rem_row.meta_message_id == "mock_tpl_1"
        await rem_svc.notification_service.process_meta_status_callbacks(
            [{"id": "mock_tpl_1", "status": "delivered", "recipient_id": "5511966665555"}],
            db=db,
            gateway_resolver=lambda _: mock_gw,
        )
        db.refresh(rem_row)
        assert rem_row.status == "delivered"

        # Patient replies "1" -> confirmed_by_patient + Google Calendar marker [Confirmado]
        orch = ConversationOrchestrator(
            clinic_config=clinic_cfg,
            llm_provider=_QueuedScriptLLMProvider([]),
            session_factory=SessionFactory2,
            calendar_provider=g_prov_exact,
        )
        resp_confirm = orch.process_message(
            "1",
            session_id="clinica_g2:5511966665555",
            user_phone="5511966665555",
            clinic_config=clinic_cfg,
            clinic_id=clinic_rec.id,
        )
        assert resp_confirm.intent == "scheduling"
        assert "Presença confirmada" in resp_confirm.reply
        appt = db.query(AppointmentModel).filter(AppointmentModel.external_event_id == "g_manual_1").first()
        db.refresh(appt)
        assert appt.status == "confirmed_by_patient"
        assert any(m[1].startswith("[Confirmado]") for m in marker_updates)

        # Now send 2h reminder at future_start - 1h55m, patient replies "cancelar" -> cancels appointment WITHOUT opted_out!
        res_2h = await rem_svc.run_due_reminders(
            db=db,
            gateway_resolver=lambda _: mock_gw,
            now_utc=future_start - timedelta(hours=1, minutes=55),
            sync_external=False,
            calendar_provider_override=g_prov_exact,
        )
        assert res_2h["sent"] == 1

        notifs_cancel: list[PendingNotification] = []
        resp_cancel = orch.process_message(
            "cancelar",
            session_id="clinica_g2:5511966665555",
            user_phone="5511966665555",
            clinic_config=clinic_cfg,
            clinic_id=clinic_rec.id,
            pending_notifications=notifs_cancel,
        )
        assert resp_cancel.intent == "scheduling"
        assert "cancelado" in resp_cancel.reply.lower()
        assert "24h de antecedência" in resp_cancel.reply
        assert any(n.event_type == "booking_request" for n in notifs_cancel)
        assert "g_manual_1" in deleted_events
        db.refresh(appt)
        assert appt.status == "cancelled_by_patient"
        conv = repo.get_conversation_by_session("clinica_g2:5511966665555")
        assert conv.status == "bot"  # Did NOT falsely opt-out!

        # Verify clinic personalization: reminder_scope="bot_only" skips manual events
        clinic_rec.reminder_scope = "bot_only"
        db.commit()
        bot_only_stats = rem_svc.sync_clinic_calendar_events(
            db=db,
            clinic_record=clinic_rec,
            now_utc=now,
            calendar_provider=g_prov_exact,
        )
        assert bot_only_stats["imported"] == 0

        # Also test reschedule flow: active appointment -> patient replies "2" -> picks new slot -> reception confirms!
        resched_start = now + timedelta(days=2)
        orig_appt = repo.create_appointment(
            clinic_id=clinic_rec.id,
            clinic_name=clinic_rec.name,
            patient_name="Patrícia Lima",
            patient_phone="5511955554444",
            service_name="Limpeza Dental",
            duration_minutes=30,
            starts_at=resched_start,
            ends_at=resched_start + timedelta(minutes=30),
            status="confirmed",
            source="bot",
            external_event_id="g_manual_1",
        )
        repo.create_or_get_reminder(
            appointment_id=orig_appt.id,
            clinic_id=clinic_rec.id,
            clinic_name=clinic_rec.name,
            reminder_type="24h",
            scheduled_for=now,
            status="sent",
        )
        new_slots = SchedulingService().get_available_slots(
            db=db,
            clinic_config=clinic_cfg,
            clinic_id=clinic_rec.id,
            service_name="Limpeza Dental",
            calendar_provider=g_prov_exact,
        )
        assert new_slots
        chosen_slot = new_slots[0]
        resched_llm = _QueuedScriptLLMProvider(
            [
                BotResponse(
                    reply=f"Enviei seu pedido de remarcação para {chosen_slot.label}!",
                    intent="scheduling",
                    lead_fields=LeadFields(
                        name="Patrícia Lima",
                        phone="5511955554444",
                        phone_confirmed=True,
                        desired_service="Limpeza Dental",
                    ),
                    booking_request=BookingRequest(
                        action="reschedule",
                        selected_slot_iso=chosen_slot.iso_key,
                        service_name="Limpeza Dental",
                    ),
                )
            ]
        )
        orch_resched = ConversationOrchestrator(
            clinic_config=clinic_cfg,
            llm_provider=resched_llm,
            session_factory=SessionFactory2,
            calendar_provider=g_prov_exact,
        )
        r_step1 = orch_resched.process_message(
            "2",
            session_id="clinica_g2:5511955554444",
            user_phone="5511955554444",
            clinic_config=clinic_cfg,
            clinic_id=clinic_rec.id,
        )
        assert r_step1.intent == "scheduling"
        db.refresh(orig_appt)
        assert orig_appt.status == "reschedule_requested"

        r_step2 = orch_resched.process_message(
            f"Quero {chosen_slot.label}",
            session_id="clinica_g2:5511955554444",
            user_phone="5511955554444",
            clinic_config=clinic_cfg,
            clinic_id=clinic_rec.id,
        )
        assert r_step2.booking_request.action == "reschedule"
        new_pre = (
            db.query(AppointmentModel)
            .filter(AppointmentModel.rescheduled_from_id == orig_appt.id)
            .first()
        )
        assert new_pre is not None and new_pre.status == "pending_confirmation"


def test_sandbox_isolation_appointments_tab_security_tenancy_and_lgpd(monkeypatch):
    """Test /dashboard/appointments UI, sandbox test-calendar isolation, tenant 404/403, CSRF, cron token, and LGPD."""
    client, TestingSession, orch = build_isolated_auth_app(monkeypatch, role="agency_admin")
    mock_gw = MockWhatsAppGateway()
    monkeypatch.setattr(main_module, "whatsapp_gateway", mock_gw)

    with TestingSession() as db:
        repo = ChatbotRepository(db)
        c1 = repo.create_clinic(slug="clinica_alpha", config=_make_clinic_config(), is_default=True)
        c2_cfg = _make_clinic_config()
        c2_cfg.clinic.name = "Clínica Beta"
        c2 = repo.create_clinic(slug="clinica_beta", config=c2_cfg)

        old_appt = repo.create_appointment(
            clinic_id=c1.id,
            clinic_name=c1.name,
            patient_name="Paciente Antigo",
            patient_phone="5511911110000",
            service_name="Limpeza",
            starts_at=datetime.now(timezone.utc) - timedelta(days=120),
            ends_at=datetime.now(timezone.utc) - timedelta(days=120) + timedelta(minutes=30),
            status="confirmed",
            is_sandbox=False,
        )
        old_appt.created_at = datetime.now(timezone.utc) - timedelta(days=120)
        db.commit()

        appt_c1 = repo.create_appointment(
            clinic_id=c1.id,
            clinic_name=c1.name,
            patient_name="Paciente Alpha",
            patient_phone="5511922223333",
            service_name="Limpeza Dental",
            starts_at=datetime.now(timezone.utc) + timedelta(days=2),
            ends_at=datetime.now(timezone.utc) + timedelta(days=2, minutes=30),
            status="pending_confirmation",
            is_sandbox=False,
        )
        appt_c2 = repo.create_appointment(
            clinic_id=c2.id,
            clinic_name=c2.name,
            patient_name="Paciente Beta",
            patient_phone="5511944445555",
            service_name="Implante Dentário",
            starts_at=datetime.now(timezone.utc) + timedelta(days=3),
            ends_at=datetime.now(timezone.utc) + timedelta(days=3, minutes=90),
            status="pending_confirmation",
            is_sandbox=False,
        )
        c1_id = c1.id
        appt_c1_id, appt_c2_id = appt_c1.id, appt_c2.id
        old_appt_id = old_appt.id

    # Admin sees Appointments tab and can create/clear Test Calendar blocks
    page = client.get("/dashboard/appointments?mode=real")
    assert page.status_code == 200
    assert "Paciente Alpha" in page.text

    block_resp = client.post(
        "/dashboard/appointments/test-block",
        data={
            "clinic_slug": "clinica_alpha",
            "starts_at_local": "2026-12-20T10:00",
            "duration_minutes": "60",
            "service_name": "Bloqueio Teste",
        },
    )
    assert block_resp.status_code == 200
    assert "Agenda de Testes" in block_resp.text

    # Confirming appointment via UI route succeeds and sends WhatsApp
    confirm_resp = client.post(f"/dashboard/appointments/{appt_c1_id}/confirm", data={"mode": "real"})
    assert confirm_resp.status_code == 200
    assert "confirmado na agenda" in confirm_resp.text.lower()
    assert len(mock_gw.sent_messages) == 1

    # Admin can persist schedule grid + duration + reminder settings via /dashboard/clinics/{slug}
    update_resp = client.post(
        "/dashboard/clinics/clinica_alpha",
        data={
            "name": "Clínica Alpha Atualizada",
            "address": "Av. Paulista, 100",
            "phone": "5511999990000",
            "notification_phone": "5511999991111",
            "business_hours": "Seg a Sex 08-18",
            "tone_of_voice": "Cordial",
            "cancellation_policy": "24h",
            "service_name": ["Limpeza Dental"],
            "service_description": ["Profilaxia completa"],
            "service_price_mode": ["fixed"],
            "service_price": ["200.00"],
            "service_duration_minutes": ["45"],
            "scheduling_form_submitted": "1",
            "calendar_provider": "internal",
            "timezone": "America/Sao_Paulo",
            "default_slot_duration_minutes": "60",
            "min_booking_notice_minutes": "90",
            "booking_horizon_days": "10",
            "schedule_enabled_mon": "true",
            "schedule_start_mon": "09:00",
            "schedule_end_mon": "17:00",
            "schedule_break_start_mon": "12:00",
            "schedule_break_end_mon": "13:00",
            "reminders_enabled": "true",
            "reminder_scope": "bot_only",
            "reminder_24h_enabled": "true",
            "reminder_24h_hours_before": "24",
            "reminder_2h_hours_before": "2",
        },
    )
    assert update_resp.status_code == 200
    with TestingSession() as db:
        updated_rec = ChatbotRepository(db).get_clinic_by_slug("clinica_alpha")
        assert updated_rec.services[0]["duration_minutes"] == 45
        assert updated_rec.reminder_scope == "bot_only"
        assert updated_rec.reminder_2h_enabled is False
        assert updated_rec.schedule_grid["mon"]["start"] == "09:00"
        assert updated_rec.schedule_grid["tue"]["enabled"] is False

    # Cron endpoint security: rejects invalid token, allows valid X-Admin-Token
    monkeypatch.setattr(settings, "admin_debug_token", "cron-secret-123")
    bad_cron = TestClient(main_module.app).post("/admin/reminders/run", headers={"X-Admin-Token": "wrong"})
    assert bad_cron.status_code == 401
    ok_cron = TestClient(main_module.app).post("/admin/reminders/run", headers={"X-Admin-Token": "cron-secret-123"})
    assert ok_cron.status_code == 200
    assert ok_cron.json()["status"] == "ok"

    # CSRF required on appointment confirmation
    no_csrf_client = TestClient(main_module.app)
    no_csrf_client.cookies.update(client.cookies)
    assert no_csrf_client.post(f"/dashboard/appointments/{appt_c2_id}/confirm").status_code == 403

    # Tenant isolation: operator of clinic 1 cannot view or confirm clinic 2 appointment
    op_client = TestClient(main_module.app)
    with TestingSession() as db:
        login_as_test_user(op_client, db, username="op_alpha", role="clinic_operator", clinic_id=c1_id)

    op_list = op_client.get("/dashboard/appointments?mode=real")
    assert op_list.status_code == 200
    assert "Paciente Beta" not in op_list.text

    cross_confirm = op_client.post(f"/dashboard/appointments/{appt_c2_id}/confirm")
    assert cross_confirm.status_code == 404

    cross_test_block = op_client.post(
        "/dashboard/appointments/test-block",
        data={"clinic_slug": "clinica_beta", "starts_at_local": "2026-12-20T10:00"},
    )
    assert cross_test_block.status_code == 403

    # LGPD cleanup deletes old appointments & reminders
    with TestingSession() as db:
        repo = ChatbotRepository(db, scope=TenantScope(role="agency_admin"))
        repo.delete_data_older_than(90)
        remaining_ids = [r.id for r in db.query(AppointmentModel).all()]
        assert old_appt_id not in remaining_ids


def test_init_db_additive_migrations_add_phase15_columns_to_legacy_clinics_table():
    """Verify init_db() safely adds Phase 15 scheduling/reminder columns to an existing clinics table."""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE clinics ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "slug VARCHAR(80) UNIQUE NOT NULL, "
                "name VARCHAR(150) NOT NULL, "
                "address VARCHAR(300) NOT NULL, "
                "phone VARCHAR(50) NOT NULL, "
                "notification_phone TEXT NOT NULL, "
                "business_hours VARCHAR(250) NOT NULL, "
                "tone_of_voice VARCHAR(300) NOT NULL, "
                "cancellation_policy VARCHAR(300) NOT NULL, "
                "payment_methods JSON NOT NULL, "
                "services JSON NOT NULL, "
                "prohibited_topics JSON NOT NULL, "
                "meta_phone_number_id VARCHAR(100), "
                "is_active BOOLEAN NOT NULL DEFAULT 1, "
                "is_default BOOLEAN NOT NULL DEFAULT 0)"
            )
        )
    init_db(engine_override=engine)
    inspector = inspect(engine)
    cols = {c["name"] for c in inspector.get_columns("clinics")}
    for required in {
        "timezone",
        "calendar_provider",
        "google_calendar_id",
        "schedule_grid",
        "reminders_enabled",
        "reminder_scope",
        "booking_confirmation_template_name",
        "reminder_template_name",
    }:
        assert required in cols
    tables = set(inspector.get_table_names())
    assert "appointments" in tables
    assert "appointment_reminders" in tables
