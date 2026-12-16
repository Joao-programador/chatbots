"""Scheduling service coordinating real-time slot queries, pre-bookings, reception confirmation, and WhatsApp alerts."""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy.orm import Session

from app.bot.clinic_config import ClinicConfig
from app.calendar.base import BusyInterval, CalendarProvider, CalendarProviderError, SlotOption
from app.calendar.factory import get_calendar_provider
from app.calendar.internal_provider import InternalCalendarProvider
from app.calendar.slot_engine import (
    compute_available_slots,
    format_slot_label_pt,
    is_slot_still_free,
    resolve_service_duration,
)
from app.db.models import AppointmentModel, AppointmentReminderModel, ensure_utc, utc_now
from app.db.repository import ChatbotRepository
from app.services.lead_service import NotificationService, PendingNotification, mask_phone
from app.whatsapp.base import WhatsAppGateway, sanitize_template_parameter

logger = logging.getLogger(__name__)


@dataclass
class AppointmentConfirmResult:
    """Result returned after reception confirms an appointment."""

    appointment: AppointmentModel
    whatsapp_sent: bool
    whatsapp_mode: str  # "text" | "template" | "template_fallback" | "sandbox_simulated" | "failed"
    whatsapp_error: str | None = None


def format_appointment_datetime_pt(starts_at: datetime, timezone_name: str = "America/Sao_Paulo") -> tuple[str, str, str]:
    """Convert UTC appointment timestamp to localized Brazilian (DD/MM/YYYY, HH:MM, friendly_label)."""
    tz = ZoneInfo(timezone_name or "America/Sao_Paulo")
    local_dt = (ensure_utc(starts_at) or starts_at).astimezone(tz)
    return (
        local_dt.strftime("%d/%m/%Y"),
        local_dt.strftime("%H:%M"),
        format_slot_label_pt(local_dt),
    )


class SchedulingService:
    """Orchestrates slot availability, pre-booking creation, reception confirmation, and cancellations."""

    def __init__(self, notification_service: NotificationService | None = None):
        self.notification_service = notification_service or NotificationService()

    @staticmethod
    def _collect_busy_intervals(
        *,
        db: Session,
        clinic_config: ClinicConfig,
        clinic_id: int | None,
        start_utc: datetime,
        end_utc: datetime,
        is_sandbox: bool = False,
        exclude_appointment_id: int | None = None,
        calendar_provider: CalendarProvider | None = None,
        google_transport: httpx.BaseTransport | None = None,
        strict_google: bool = False,
    ) -> list[BusyInterval]:
        """Combine external/internal calendar busy intervals with internal pending pre-bookings."""
        internal_provider = InternalCalendarProvider(
            db,
            clinic_id=clinic_id,
            clinic_name=clinic_config.clinic.name,
            is_sandbox=is_sandbox,
        )
        busy: list[BusyInterval] = internal_provider.list_busy_intervals(
            start_utc,
            end_utc,
            exclude_appointment_id=exclude_appointment_id,
        )

        if is_sandbox:
            return busy

        provider = calendar_provider or get_calendar_provider(
            clinic_config,
            db=db,
            clinic_id=clinic_id,
            is_sandbox=False,
            google_transport=google_transport,
            strict_google=strict_google,
        )
        if provider.provider_name != "internal":
            try:
                external_busy = provider.list_busy_intervals(
                    start_utc,
                    end_utc,
                    exclude_appointment_id=exclude_appointment_id,
                )
                busy.extend(external_busy)
            except CalendarProviderError as err:
                if strict_google:
                    raise
                logger.warning(
                    "Falha ao consultar agenda externa de '%s' (%s); usando apenas bloqueios locais.",
                    clinic_config.clinic.name,
                    err,
                )
        return busy

    def get_available_slots(
        self,
        *,
        db: Session,
        clinic_config: ClinicConfig,
        clinic_id: int | None,
        service_name: str | None = None,
        is_sandbox: bool = False,
        now_utc: datetime | None = None,
        max_slots: int = 6,
        calendar_provider: CalendarProvider | None = None,
        google_transport: httpx.BaseTransport | None = None,
    ) -> list[SlotOption]:
        """Fetch real busy intervals and compute available slots for the clinic."""
        current_utc = ensure_utc(now_utc) or datetime.now(timezone.utc)
        horizon_days = int(clinic_config.clinic.booking_horizon_days or 14)
        end_utc = current_utc + timedelta(days=horizon_days + 2)

        busy = self._collect_busy_intervals(
            db=db,
            clinic_config=clinic_config,
            clinic_id=clinic_id,
            start_utc=current_utc,
            end_utc=end_utc,
            is_sandbox=is_sandbox,
            calendar_provider=calendar_provider,
            google_transport=google_transport,
            strict_google=False,
        )
        return compute_available_slots(
            clinic_config,
            busy,
            service_name=service_name,
            now_utc=current_utc,
            max_slots=max_slots,
        )

    @staticmethod
    def validate_selected_slot(
        selected_slot_iso: str | None,
        available_slots: list[SlotOption],
        timezone_name: str = "America/Sao_Paulo",
    ) -> SlotOption | None:
        """Verify strictly that the LLM-selected slot timestamp exists in the computed real free slots."""
        raw = (selected_slot_iso or "").strip()
        if not raw or not available_slots:
            return None

        for slot in available_slots:
            if raw == slot.iso_key:
                return slot

        normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError:
            return None

        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=ZoneInfo(timezone_name or "America/Sao_Paulo"))
        target_utc = ensure_utc(parsed)
        for slot in available_slots:
            if ensure_utc(slot.starts_at) == target_utc:
                return slot
        return None

    def create_pre_booking(
        self,
        *,
        repo: ChatbotRepository,
        clinic_config: ClinicConfig,
        clinic_id: int | None,
        conversation_id: int | None,
        lead_id: int | None,
        patient_name: str | None,
        patient_phone: str,
        service_name: str,
        slot: SlotOption,
        is_sandbox: bool = False,
        rescheduled_from_id: int | None = None,
        notes: str | None = None,
        pending_notifications: list[PendingNotification] | None = None,
    ) -> tuple[AppointmentModel, bool]:
        """Create a pre-booking awaiting reception confirmation and queue reception notification."""
        existing = (
            repo.db.query(AppointmentModel)
            .filter(
                AppointmentModel.conversation_id == conversation_id,
                AppointmentModel.starts_at == slot.starts_at,
                AppointmentModel.status == "pending_confirmation",
            )
            .first()
        )
        if existing is not None:
            return existing, False

        duration = resolve_service_duration(clinic_config, service_name)
        provider_label = "test_calendar" if is_sandbox else clinic_config.clinic.calendar_provider
        source_label = "simulator_test" if is_sandbox else "bot"

        appt = repo.create_appointment(
            clinic_id=clinic_id,
            clinic_name=clinic_config.clinic.name,
            conversation_id=conversation_id,
            lead_id=lead_id,
            patient_name=patient_name,
            patient_phone=patient_phone,
            service_name=service_name,
            duration_minutes=duration,
            starts_at=slot.starts_at,
            ends_at=slot.ends_at,
            status="pending_confirmation",
            source=source_label,
            is_sandbox=is_sandbox,
            calendar_provider=provider_label,
            external_calendar_id=(clinic_config.clinic.google_calendar_id or "").strip() or None,
            rescheduled_from_id=rescheduled_from_id,
            notes=notes,
        )

        self.notification_service.notify_booking_request(
            clinic_config,
            patient_name=patient_name,
            user_phone=patient_phone,
            service_name=service_name,
            slot_label=slot.label,
            is_reschedule=rescheduled_from_id is not None,
            clinic_id=appt.clinic_id or clinic_id,
            conversation_id=conversation_id,
            lead_id=lead_id,
            pending_notifications=pending_notifications,
        )
        return appt, True

    @staticmethod
    def schedule_reminders_for_appointment(
        *,
        repo: ChatbotRepository,
        clinic_config: ClinicConfig,
        appt: AppointmentModel,
        now_utc: datetime | None = None,
    ) -> list[AppointmentReminderModel]:
        """Create idempotent 24h and 2h reminder records when enabled for the clinic and appointment source."""
        clinic = clinic_config.clinic
        if not clinic.reminders_enabled:
            return []
        if clinic.reminder_scope == "bot_only" and appt.source == "manual_calendar":
            return []
        if appt.status not in {"confirmed", "confirmed_by_patient"}:
            return []

        current_utc = ensure_utc(now_utc) or utc_now()
        starts_utc = ensure_utc(appt.starts_at) or appt.starts_at
        if starts_utc <= current_utc:
            return []

        created: list[AppointmentReminderModel] = []
        tpl_name, _ = NotificationService.resolve_template_config(clinic_config, "reminder_24h")
        delivery_mode = "template" if clinic.reminder_use_template_always else "text"

        windows = []
        if clinic.reminder_24h_enabled:
            windows.append(("24h", int(clinic.reminder_24h_hours_before or 24)))
        if clinic.reminder_2h_enabled:
            windows.append(("2h", int(clinic.reminder_2h_hours_before or 2)))

        for r_type, hours_before in windows:
            scheduled_for = starts_utc - timedelta(hours=hours_before)
            # Do not fire stale reminders immediately when booking is confirmed inside the reminder window
            if scheduled_for < current_utc - timedelta(minutes=5):
                continue
            row = repo.create_or_get_reminder(
                appointment_id=appt.id,
                clinic_id=appt.clinic_id,
                clinic_name=appt.clinic_name,
                reminder_type=r_type,
                scheduled_for=scheduled_for,
                status="pending",
                delivery_mode=delivery_mode,
                template_name=tpl_name,
            )
            created.append(row)
        return created

    async def confirm_appointment(
        self,
        *,
        db: Session,
        repo: ChatbotRepository,
        appointment_id: int,
        clinic_config: ClinicConfig,
        gateway: WhatsAppGateway,
        confirmed_by_user_id: int | None = None,
        meta_phone_number_id: str | None = None,
        calendar_provider: CalendarProvider | None = None,
        google_transport: httpx.BaseTransport | None = None,
        send_confirmation: bool = True,
    ) -> AppointmentConfirmResult:
        """Revalidate slot freedom, persist calendar event, schedule reminders, and send WhatsApp confirmation."""
        appt = repo.get_appointment(appointment_id)
        if appt is None:
            raise FileNotFoundError("Agendamento não encontrado.")
        if appt.status not in {"pending_confirmation", "reschedule_requested"}:
            raise ValueError(f"Agendamento já está com status '{appt.status}'.")

        starts_utc = ensure_utc(appt.starts_at) or appt.starts_at
        ends_utc = ensure_utc(appt.ends_at) or appt.ends_at

        provider = calendar_provider or get_calendar_provider(
            clinic_config,
            db=db,
            clinic_id=appt.clinic_id,
            clinic_name=appt.clinic_name,
            is_sandbox=appt.is_sandbox,
            google_transport=google_transport,
            strict_google=True,
        )

        # Revalidate slot availability right before creating event
        busy = self._collect_busy_intervals(
            db=db,
            clinic_config=clinic_config,
            clinic_id=appt.clinic_id,
            start_utc=starts_utc,
            end_utc=ends_utc,
            is_sandbox=appt.is_sandbox,
            exclude_appointment_id=appt.id,
            calendar_provider=provider,
            google_transport=google_transport,
            strict_google=True,
        )
        if not is_slot_still_free(starts_utc, ends_utc, busy):
            raise ValueError(
                "Esse horário acabou de ser ocupado na agenda. Recuse este pedido ou peça um novo horário ao paciente."
            )

        summary = f"{appt.service_name} - {appt.patient_name or appt.patient_phone}"
        description = (
            f"Paciente: {appt.patient_name or 'Não informado'}\n"
            f"Tel: {appt.patient_phone}\n"
            f"Serviço: {appt.service_name}\n"
            f"Origem: {appt.source}"
        )
        created_event = provider.create_event(
            summary=summary,
            description=description,
            starts_at=starts_utc,
            ends_at=ends_utc,
            timezone_name=clinic_config.clinic.timezone or "America/Sao_Paulo",
        )

        # Handle previous appointment when confirming a reschedule request
        if appt.rescheduled_from_id:
            prev = repo.get_appointment(appt.rescheduled_from_id)
            if prev is not None and prev.id != appt.id:
                if prev.external_event_id and not prev.is_sandbox:
                    try:
                        prev_provider = calendar_provider or get_calendar_provider(
                            clinic_config,
                            db=db,
                            clinic_id=prev.clinic_id,
                            clinic_name=prev.clinic_name,
                            is_sandbox=prev.is_sandbox,
                            google_transport=google_transport,
                        )
                        prev_provider.cancel_event(prev.external_event_id)
                    except Exception as err:
                        logger.warning("Não foi possível remover evento antigo #%d na remarcação: %s", prev.id, err)
                repo.skip_pending_reminders_for_appointment(prev.id, reason="rescheduled")
                repo.update_appointment(prev.id, status="rescheduled")

        updated = repo.update_appointment(
            appt.id,
            status="confirmed",
            calendar_provider=provider.provider_name,
            external_calendar_id=created_event.calendar_id,
            external_event_id=created_event.event_id,
            confirmed_by_user_id=confirmed_by_user_id,
            confirmed_at=utc_now(),
        )
        assert updated is not None

        self.schedule_reminders_for_appointment(repo=repo, clinic_config=clinic_config, appt=updated)

        if not send_confirmation or updated.is_sandbox:
            return AppointmentConfirmResult(
                appointment=updated,
                whatsapp_sent=False,
                whatsapp_mode="sandbox_simulated" if updated.is_sandbox else "skipped",
            )

        date_str, time_str, _ = format_appointment_datetime_pt(starts_utc, clinic_config.clinic.timezone)
        patient_display = updated.patient_name or "paciente"
        text_msg = (
            f"Olá, {patient_display}! ✅ Seu agendamento de *{updated.service_name}* na "
            f"*{clinic_config.clinic.name}* foi confirmado pela recepção!\n\n"
            f"📅 *Data:* {date_str}\n"
            f"🕒 *Horário:* {time_str}\n"
            f"📍 *Endereço:* {clinic_config.clinic.address}\n\n"
            f"Qualquer imprevisto, responda por aqui ({clinic_config.clinic.cancellation_policy})."
        )
        tpl_name, tpl_lang = self.notification_service.resolve_template_config(clinic_config, "booking_confirmed")
        tpl_params = [
            sanitize_template_parameter(patient_display, fallback="paciente"),
            sanitize_template_parameter(updated.service_name, fallback="Consulta"),
            sanitize_template_parameter(clinic_config.clinic.name, fallback="Clínica"),
            sanitize_template_parameter(date_str, fallback=date_str),
            sanitize_template_parameter(time_str, fallback=time_str),
            sanitize_template_parameter(clinic_config.clinic.address, fallback="Clínica"),
        ]
        dispatch_res = await self.notification_service.dispatch_patient_message(
            repo=repo,
            gateway=gateway,
            clinic_config=clinic_config,
            clinic_id=updated.clinic_id,
            conversation_id=updated.conversation_id,
            lead_id=updated.lead_id,
            patient_phone=updated.patient_phone,
            event_type="booking_confirmed",
            text_message=text_msg,
            template_name=tpl_name,
            template_language=tpl_lang,
            template_params=tpl_params,
            force_template=bool(clinic_config.clinic.notification_use_template_always),
            meta_phone_number_id=meta_phone_number_id,
            trigger_source="whatsapp",
        )
        if not dispatch_res.success:
            logger.warning(
                "Agendamento #%d confirmado na agenda, mas falhou WhatsApp para %s: %s",
                updated.id,
                mask_phone(updated.patient_phone),
                dispatch_res.error_message,
            )
        return AppointmentConfirmResult(
            appointment=updated,
            whatsapp_sent=dispatch_res.success,
            whatsapp_mode=dispatch_res.delivery_mode if dispatch_res.success else "failed",
            whatsapp_error=dispatch_res.error_message,
        )

    async def cancel_or_reject_appointment(
        self,
        *,
        db: Session,
        repo: ChatbotRepository,
        appointment_id: int,
        clinic_config: ClinicConfig,
        new_status: str = "rejected",
        gateway: WhatsAppGateway | None = None,
        meta_phone_number_id: str | None = None,
        calendar_provider: CalendarProvider | None = None,
        google_transport: httpx.BaseTransport | None = None,
        notify_patient: bool = False,
    ) -> AppointmentModel:
        """Reject or cancel an appointment, clean up external calendar event, skip reminders, and optionally notify."""
        appt = repo.get_appointment(appointment_id)
        if appt is None:
            raise FileNotFoundError("Agendamento não encontrado.")

        if appt.external_event_id and not appt.is_sandbox:
            try:
                provider = calendar_provider or get_calendar_provider(
                    clinic_config,
                    db=db,
                    clinic_id=appt.clinic_id,
                    clinic_name=appt.clinic_name,
                    is_sandbox=appt.is_sandbox,
                    google_transport=google_transport,
                )
                provider.cancel_event(appt.external_event_id)
            except Exception as err:
                logger.warning("Falha ao remover evento externo #%d no cancelamento: %s", appt.id, err)

        repo.skip_pending_reminders_for_appointment(appt.id, reason=new_status)
        updated = repo.update_appointment(appt.id, status=new_status)
        assert updated is not None

        if notify_patient and gateway is not None and not updated.is_sandbox:
            date_str, time_str, _ = format_appointment_datetime_pt(
                ensure_utc(updated.starts_at) or updated.starts_at,
                clinic_config.clinic.timezone,
            )
            msg = (
                f"Olá, {updated.patient_name or 'paciente'}. Informamos que o horário solicitado para "
                f"*{updated.service_name}* em *{date_str} às {time_str}* na *{clinic_config.clinic.name}* "
                f"precisou ser cancelado/ajustado pela recepção. Responda por aqui para escolhermos outro horário!"
            )
            try:
                await gateway.send_text_message(to_phone=updated.patient_phone, text=msg)
            except Exception as err:
                logger.warning("Falha ao avisar paciente sobre cancelamento #%d: %s", updated.id, err)

        return updated
