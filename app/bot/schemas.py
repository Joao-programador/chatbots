"""Pydantic schemas for structured LLM responses and lead data."""

from typing import Literal

from pydantic import BaseModel, Field


class LeadFields(BaseModel):
    """Fields collected progressively during patient qualification."""

    name: str | None = Field(
        default=None,
        description="Patient's name if identified during the conversation.",
    )
    phone: str | None = Field(
        default=None,
        description="Patient's WhatsApp phone number.",
    )
    phone_confirmed: bool = Field(
        default=False,
        description="Whether the patient confirmed their contact phone number.",
    )
    desired_service: str | None = Field(
        default=None,
        description="Specific service, procedure, or treatment the patient wants.",
    )


class BookingRequest(BaseModel):
    """Structured scheduling request emitted by the LLM when a patient picks or changes a verified slot."""

    action: Literal["none", "pre_book", "reschedule", "cancel"] = Field(
        default="none",
        description="Scheduling action requested by the patient in this turn.",
    )
    selected_slot_iso: str | None = Field(
        default=None,
        description="Exact ISO-8601 slot timestamp copied verbatim from HORÁRIOS REAIS DISPONÍVEIS NA AGENDA.",
    )
    service_name: str | None = Field(
        default=None,
        description="Exact service/procedure name being booked or rescheduled.",
    )
    notes: str | None = Field(
        default=None,
        description="Optional short booking note from the patient.",
    )


class BotResponse(BaseModel):
    """Structured, validated response returned by the LLM."""

    reply: str = Field(
        description="Short, cordial message in Brazilian Portuguese sent to the user on WhatsApp.",
    )
    intent: Literal[
        "greeting",
        "faq",
        "lead_qualification",
        "scheduling",
        "handoff",
        "opt_out",
        "other",
    ] = Field(
        description="Primary intent of the patient detected in this interaction.",
    )
    lead_fields: LeadFields = Field(
        default_factory=LeadFields,
        description="Updated lead qualification fields extracted so far.",
    )
    booking_request: BookingRequest = Field(
        default_factory=BookingRequest,
        description="Optional scheduling action with an exact verified slot ISO from the calendar.",
    )
    handoff: bool = Field(
        default=False,
        description="True if human intervention is required, silencing the bot for this contact.",
    )
    handoff_reason: str | None = Field(
        default=None,
        description="Reason for human handoff (e.g. human_requested, health_urgency, complaint, price_negotiation, out_of_scope).",
    )
