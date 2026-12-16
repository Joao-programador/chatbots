"""Appointment reminder sync (bot + manual Google Calendar events) and 24h/2h Meta dispatch engine."""

import logging
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy.orm import Session

from app.bot.clinic_config import clinic_record_to_config
from app.calendar.base import CalendarProvider, CalendarProviderError
from app.calendar.factory import get_calendar_provider
from app.calendar.slot_engine import (
    extract_patient_name_from_calendar_event,
    extract_phone_from_calendar_event,
)
from app.db.models import ClinicModel, ensure_utc, utc_now
from app.db.repository import ChatbotRepository
from app.services.lead_service import NotificationService, mask_phone
from app.services.scheduling_service import SchedulingService, format_appointment_datetime_pt
from app.whatsapp.base import WhatsAppGateway, sanitize_template_parameter

logger = logging.getLogger(__name__)


class ReminderService:
    """Syncs manual calendar appointments and dispatches due 24h/2h reminders via Meta Cloud API."""

    def __init__(
        self,
        notification_service: NotificationService | None = None,
        scheduling_service: SchedulingService | None = None,
    ):
        self.notification_service = notification_service or NotificationService()
        self.scheduling_service = scheduling_service or SchedulingService(self.notification_service)

    def sync_clinic_calendar_events(
        self,
        *,
        db: Session,
        clinic_record: ClinicModel,
        now_utc: datetime | None = None,
        calendar_provider: CalendarProvider | None = None,
        google_transport: httpx.BaseTransport | None = None,
    ) -> dict[str, int]:
        """Import upcoming manual Google Calendar events (with patient phone) into appointments + reminders."""
        stats = {"imported": 0, "updated": 0, "skipped_no_phone": 0, "errors": 0}
        clinic_config = clinic_record_to_config(clinic_record)
        if not clinic_config.clinic.reminders_enabled:
            return stats
        if clinic_config.clinic.reminder_scope != "all_calendar_events":
            return stats

        provider = calendar_provider or get_calendar_provider(
            clinic_config,
            db=db,
            clinic_id=clinic_record.id,
            clinic_name=clinic_record.name,
            is_sandbox=False,
            google_transport=google_transport,
            strict_google=False,
        )
        if provider.provider_name == "internal":
            # Internal calendar entries already live in the appointments table
            return stats

        current_utc = ensure_utc(now_utc) or utc_now()
        max_hours = max(
            clinic_config.clinic.reminder_24h_hours_before if clinic_config.clinic.reminder_24h_enabled else 0,
            clinic_config.clinic.reminder_2h_hours_before if clinic_config.clinic.reminder_2h_enabled else 0,
            48,
        )
        end_utc = current_utc + timedelta(hours=max_hours + 6)

        try:
            events = provider.list_upcoming_events(current_utc, end_utc)
        except CalendarProviderError as err:
            logger.warning("Erro ao sincronizar agenda da clínica '%s': %s", clinic_record.slug, err)
            stats["errors"] += 1
            return stats

        repo = ChatbotRepository(db)
        for ev in events:
            existing = repo.get_appointment_by_external_event(
                clinic_id=clinic_record.id,
                clinic_name=clinic_record.name,
                external_event_id=ev.event_id,
            )
            if existing is not None:
                # Keep starts_at/ends_at synchronized if reception moved the event directly in Google Calendar
                if ensure_utc(existing.starts_at) != ensure_utc(ev.starts_at) or ensure_utc(existing.ends_at) != ensure_utc(ev.ends_at):
                    repo.update_appointment(
                        existing.id,
                        starts_at=ev.starts_at,
                        ends_at=ev.ends_at,
                        duration_minutes=max(10, int((ev.ends_at - ev.starts_at).total_seconds() // 60)),
                    )
                    stats["updated"] += 1
                self.scheduling_service.schedule_reminders_for_appointment(
                    repo=repo,
                    clinic_config=clinic_config,
                    appt=existing,
                    now_utc=current_utc,
                )
                continue

            patient_phone = extract_phone_from_calendar_event(ev.summary, ev.description)
            if not patient_phone:
                stats["skipped_no_phone"] += 1
                continue

            patient_name = extract_patient_name_from_calendar_event(ev.summary, ev.description)
            duration_mins = max(10, int((ev.ends_at - ev.starts_at).total_seconds() // 60))
            appt = repo.create_appointment(
                clinic_id=clinic_record.id,
                clinic_name=clinic_record.name,
                patient_name=patient_name,
                patient_phone=patient_phone,
                service_name=(ev.summary or "Consulta").strip()[:180],
                duration_minutes=duration_mins,
                starts_at=ev.starts_at,
                ends_at=ev.ends_at,
                status="confirmed",
                source="manual_calendar",
                is_sandbox=False,
                calendar_provider=provider.provider_name,
                external_calendar_id=ev.calendar_id,
                external_event_id=ev.event_id,
                notes=ev.description or None,
            )
            self.scheduling_service.schedule_reminders_for_appointment(
                repo=repo,
                clinic_config=clinic_config,
                appt=appt,
                now_utc=current_utc,
            )
            stats["imported"] += 1

        return stats

    async def run_due_reminders(
        self,
        *,
        db: Session,
        gateway_resolver: Callable[[str | None], WhatsAppGateway],
        now_utc: datetime | None = None,
        sync_external: bool = True,
        calendar_provider_override: CalendarProvider | None = None,
        google_transport: httpx.BaseTransport | None = None,
    ) -> dict[str, int]:
        """Sync manual events (optional) and dispatch all due 24h/2h appointment reminders idempotently."""
        current_utc = ensure_utc(now_utc) or datetime.now(timezone.utc)
        summary = {
            "synced_imported": 0,
            "synced_updated": 0,
            "synced_skipped_no_phone": 0,
            "sync_errors": 0,
            "due_checked": 0,
            "sent": 0,
            "skipped": 0,
            "failed": 0,
        }

        if sync_external:
            active_clinics = db.query(ClinicModel).filter(ClinicModel.is_active.is_(True)).all()
            for clinic_rec in active_clinics:
                sync_res = self.sync_clinic_calendar_events(
                    db=db,
                    clinic_record=clinic_rec,
                    now_utc=current_utc,
                    calendar_provider=calendar_provider_override,
                    google_transport=google_transport,
                )
                summary["synced_imported"] += sync_res["imported"]
                summary["synced_updated"] += sync_res["updated"]
                summary["synced_skipped_no_phone"] += sync_res["skipped_no_phone"]
                summary["sync_errors"] += sync_res["errors"]

        repo = ChatbotRepository(db)
        due_rows = repo.list_due_reminders(now_utc=current_utc, limit=100)
        clinics_by_id = {c.id: c for c in db.query(ClinicModel).all()}
        clinics_by_name = {c.name: c for c in clinics_by_id.values()}

        for reminder in due_rows:
            summary["due_checked"] += 1
            appt = reminder.appointment
            if appt is None or appt.is_sandbox:
                repo.update_reminder_status(
                    reminder.id,
                    status="skipped",
                    error_message="sandbox_or_missing_appointment",
                )
                summary["skipped"] += 1
                continue

            if appt.status not in {"confirmed", "confirmed_by_patient"}:
                repo.update_reminder_status(
                    reminder.id,
                    status="skipped",
                    error_message=f"appointment_status_{appt.status}",
                )
                summary["skipped"] += 1
                continue

            starts_utc = ensure_utc(appt.starts_at) or appt.starts_at
            if starts_utc <= current_utc:
                repo.update_reminder_status(
                    reminder.id,
                    status="skipped",
                    error_message="appointment_already_started",
                )
                summary["skipped"] += 1
                continue

            clinic_rec = clinics_by_id.get(appt.clinic_id) or clinics_by_name.get(appt.clinic_name)
            if clinic_rec is None or not clinic_rec.is_active:
                repo.update_reminder_status(
                    reminder.id,
                    status="skipped",
                    error_message="clinic_inactive_or_missing",
                )
                summary["skipped"] += 1
                continue

            clinic_cfg = clinic_record_to_config(clinic_rec)
            if not clinic_cfg.clinic.reminders_enabled:
                repo.update_reminder_status(reminder.id, status="skipped", error_message="reminders_disabled")
                summary["skipped"] += 1
                continue
            if clinic_cfg.clinic.reminder_scope == "bot_only" and appt.source == "manual_calendar":
                repo.update_reminder_status(reminder.id, status="skipped", error_message="scope_bot_only")
                summary["skipped"] += 1
                continue
            if reminder.reminder_type == "24h" and not clinic_cfg.clinic.reminder_24h_enabled:
                repo.update_reminder_status(reminder.id, status="skipped", error_message="24h_disabled")
                summary["skipped"] += 1
                continue
            if reminder.reminder_type == "2h" and not clinic_cfg.clinic.reminder_2h_enabled:
                repo.update_reminder_status(reminder.id, status="skipped", error_message="2h_disabled")
                summary["skipped"] += 1
                continue

            # Verify external event wasn't manually deleted from Google Calendar
            if appt.external_event_id and appt.calendar_provider == "google_calendar":
                try:
                    provider = calendar_provider_override or get_calendar_provider(
                        clinic_cfg,
                        db=db,
                        clinic_id=clinic_rec.id,
                        clinic_name=clinic_rec.name,
                        is_sandbox=False,
                        google_transport=google_transport,
                    )
                    if not provider.event_exists(appt.external_event_id):
                        repo.update_appointment(appt.id, status="cancelled_by_clinic")
                        repo.skip_pending_reminders_for_appointment(appt.id, reason="external_event_deleted")
                        summary["skipped"] += 1
                        continue
                except Exception as err:
                    logger.warning("Erro ao checar existência de evento #%d antes do lembrete: %s", appt.id, err)

            date_str, time_str, _ = format_appointment_datetime_pt(starts_utc, clinic_cfg.clinic.timezone)
            patient_display = appt.patient_name or "paciente"
            text_msg = (
                f"Olá, {patient_display}! ⏰ Lembrando da sua consulta de *{appt.service_name}* na "
                f"*{clinic_cfg.clinic.name}* em *{date_str} às {time_str}*.\n\n"
                f"Responda *1* para confirmar presença ou *2* se precisar remarcar/cancelar."
            )
            event_type = "reminder_24h" if reminder.reminder_type == "24h" else "reminder_2h"
            tpl_name, tpl_lang = self.notification_service.resolve_template_config(clinic_cfg, event_type)
            tpl_params = [
                sanitize_template_parameter(patient_display, fallback="paciente"),
                sanitize_template_parameter(appt.service_name, fallback="Consulta"),
                sanitize_template_parameter(clinic_cfg.clinic.name, fallback="Clínica"),
                sanitize_template_parameter(date_str, fallback=date_str),
                sanitize_template_parameter(time_str, fallback=time_str),
            ]
            gateway = gateway_resolver(clinic_rec.meta_phone_number_id)
            dispatch_res = await self.notification_service.dispatch_patient_message(
                repo=repo,
                gateway=gateway,
                clinic_config=clinic_cfg,
                clinic_id=appt.clinic_id,
                conversation_id=appt.conversation_id,
                lead_id=appt.lead_id,
                patient_phone=appt.patient_phone,
                event_type=event_type,
                text_message=text_msg,
                template_name=tpl_name,
                template_language=tpl_lang,
                template_params=tpl_params,
                force_template=bool(clinic_cfg.clinic.reminder_use_template_always),
                meta_phone_number_id=clinic_rec.meta_phone_number_id,
                trigger_source="whatsapp",
            )

            if dispatch_res.success:
                summary["sent"] += 1
                repo.update_reminder_status(
                    reminder.id,
                    status="sent",
                    sent_at=utc_now(),
                    delivery_mode="template" if dispatch_res.delivery_mode != "text" else "text",
                    template_name=tpl_name,
                    meta_message_id=dispatch_res.message_id,
                    error_code=None,
                    error_message=None,
                )
                logger.info(
                    "Lembrete %s enviado para %s (appt=%d, mode=%s).",
                    reminder.reminder_type,
                    mask_phone(appt.patient_phone),
                    appt.id,
                    dispatch_res.delivery_mode,
                )
            else:
                summary["failed"] += 1
                repo.update_reminder_status(
                    reminder.id,
                    status="failed",
                    delivery_mode="template" if clinic_cfg.clinic.reminder_use_template_always else "text",
                    template_name=tpl_name,
                    error_code=dispatch_res.error_code,
                    error_message=dispatch_res.error_message,
                )
                logger.warning(
                    "Falha ao enviar lembrete %s para %s (appt=%d): %s",
                    reminder.reminder_type,
                    mask_phone(appt.patient_phone),
                    appt.id,
                    dispatch_res.error_message,
                )

        return summary
