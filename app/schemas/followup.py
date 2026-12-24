from datetime import datetime
from typing import List, Literal, Optional
from pydantic import BaseModel, Field


class FollowUpCreate(BaseModel):
    entity_type: Literal["enquiry", "property"] = "enquiry"
    enquiry_id: Optional[str] = Field(None, description="Target Enquiry ID (e.g. ENQ00001)")
    property_id: Optional[str] = Field(None, description="Target Property ID (e.g. PROP00001)")
    scheduled_at: Optional[datetime] = Field(None, description="Optional scheduled follow-up date and time")
    responsible_employee: Optional[str] = Field(None, description="Employee user ID responsible (defaults to current user)")
    notes: str = Field(..., min_length=2, max_length=1000, description="Follow-up agenda or call objective")


class FollowUpComplete(BaseModel):
    outcome: str = Field(..., min_length=2, max_length=200, description="Outcome of follow-up (e.g. Client requested callback / budget adjustment)")
    remarks: Optional[str] = Field(None, max_length=1000, description="Detailed call remarks")
    notes: Optional[str] = Field(None, max_length=1000, description="Alias for remarks")
    next_followup_at: Optional[datetime] = Field(None, description="Optional next scheduled follow-up datetime")
    next_followup_notes: Optional[str] = Field(None, max_length=1000, description="Notes for the next follow-up if scheduling")


class FollowUpReschedule(BaseModel):
    new_scheduled_at: datetime = Field(..., description="Updated scheduled date and time")
    reason: str = Field(..., min_length=3, max_length=500, description="Reason for rescheduling")


class FollowUpCancel(BaseModel):
    reason: str = Field(..., min_length=3, max_length=500, description="Reason for cancellation")


class FollowUpUpdate(BaseModel):
    notes: Optional[str] = Field(None, min_length=2, max_length=2000, description="Updated follow-up notes")
    scheduled_at: Optional[datetime] = Field(None, description="Updated scheduled date/time")
    remarks: Optional[str] = Field(None, max_length=1000, description="Updated remarks")
    outcome: Optional[str] = Field(None, max_length=200, description="Updated outcome")


class FollowUpResponse(BaseModel):
    id: str
    followup_id: str
    entity_type: str = "enquiry"
    customer_id: Optional[str] = None
    customer_name: Optional[str] = None
    customer_phone: Optional[str] = None
    enquiry_id: Optional[str] = None
    enquiry_requirement: Optional[str] = None
    property_id: Optional[str] = None
    property_label: Optional[str] = None
    scheduled_at: Optional[datetime] = None
    responsible_employee: str
    responsible_name: Optional[str] = None
    notes: str
    status: Literal["scheduled", "due", "completed", "missed", "cancelled"]
    outcome: Optional[str] = None
    remarks: Optional[str] = None
    completed_at: Optional[datetime] = None
    reschedule_reason: Optional[str] = None
    cancellation_reason: Optional[str] = None
    created_by: str
    created_at: datetime
    updated_at: datetime


class FollowUpsListResponse(BaseModel):
    items: List[FollowUpResponse]
    total: int
    overdue_count: int
    today_count: int
    upcoming_count: int


class CalendarAgendaItem(BaseModel):
    date: str
    total_count: int
    followups: List[FollowUpResponse]
