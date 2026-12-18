from datetime import datetime
from typing import List, Literal, Optional
from pydantic import BaseModel, Field

MeetingStatus = Literal["scheduled", "rescheduled", "meeting_followup", "deal_closed", "meeting_fail", "cancelled"]


class MeetingCreate(BaseModel):
    enquiry_id: str = Field(..., min_length=1)
    property_id: str = Field(..., min_length=1)
    scheduled_at: datetime
    location: Optional[str] = None
    notes: Optional[str] = None
    visit_id: Optional[str] = None
    responsible_user_id: Optional[str] = None
    responsible_user_name: Optional[str] = None


class MeetingRescheduleRequest(BaseModel):
    scheduled_at: datetime
    reason: str = Field(..., min_length=2)


class MeetingCompleteRequest(BaseModel):
    outcome: Literal["deal_closed", "meeting_fail", "meeting_followup"]
    reason: Optional[str] = None
    notes: Optional[str] = None
    token_amount: Optional[float] = Field(None, ge=0)
    token_notes: Optional[str] = None


class MeetingFieldNotifyRequest(BaseModel):
    notes: str = Field(..., min_length=3)


class MeetingAssignRequest(BaseModel):
    responsible_user_id: str = Field(..., min_length=1)
    notes: Optional[str] = None


class MeetingResponse(BaseModel):
    id: str
    enquiry_id: str
    customer_id: Optional[str] = None
    customer_name: Optional[str] = None
    customer_phone: Optional[str] = None
    property_id: str
    property_label: Optional[str] = None
    visit_id: Optional[str] = None
    scheduled_at: datetime
    location: Optional[str] = None
    notes: Optional[str] = None
    status: str
    outcome_reason: Optional[str] = None
    token_amount: Optional[float] = None
    token_notes: Optional[str] = None
    reschedule_reason: Optional[str] = None
    rescheduled_count: int = 0
    scheduled_by_id: str
    scheduled_by_name: str
    responsible_user_id: Optional[str] = None
    responsible_user_name: Optional[str] = None
    completed_by_id: Optional[str] = None
    completed_by_name: Optional[str] = None
    completed_at: Optional[datetime] = None
    field_notes: Optional[str] = None
    field_notified_by_id: Optional[str] = None
    field_notified_by_name: Optional[str] = None
    field_notified_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime


class MeetingListResponse(BaseModel):
    items: List[MeetingResponse]
    total: int
