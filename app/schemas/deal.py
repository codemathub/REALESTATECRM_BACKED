from datetime import datetime
from typing import Dict, List, Literal, Optional
from pydantic import BaseModel, Field, field_validator
from backend.app.services.property_service import validate_real_mobile


class TokenChecklist(BaseModel):
    token_received: bool = False
    token_receipt_shared: bool = False


class DocChecklist(BaseModel):
    aadhaar_first_party: bool = False
    aadhaar_second_party: bool = False
    pan_or_id: bool = False
    rent_agreement_signed: bool = False
    police_verification: bool = False
    society_noc_move_in: bool = False


class DealCloseRequest(BaseModel):
    property_id: str = Field(..., description="Property ID closed for this enquiry (e.g. ABCDE123) or 'OTHER'")
    conversion_type: Literal["direct_property", "broker_outer"] = "direct_property"
    external_property_info: Optional[str] = None
    deal_date: Optional[datetime] = None
    responsible_executive_id: Optional[str] = None
    deal_amount: Optional[float] = Field(None, ge=0)
    owner_ask: Optional[float] = Field(None, ge=0)
    customer_says: Optional[str] = None
    final_price: Optional[float] = Field(None, ge=0)
    broker_other_details: Optional[Dict[str, Optional[str]]] = None
    token_amount: Optional[float] = Field(None, ge=0)
    token_date: Optional[datetime] = None
    final_payment_amount: Optional[float] = Field(None, ge=0)
    final_payment_date: Optional[datetime] = None
    token_checklist: Optional[TokenChecklist] = None
    first_party_name: Optional[str] = None
    first_party_phone: Optional[str] = None
    second_party_name: Optional[str] = None
    second_party_phone: Optional[str] = None
    tenure_months: Optional[int] = Field(None, ge=0)
    lock_in_months: Optional[int] = Field(None, ge=0)
    final_remarks: Optional[str] = None
    visit_id: Optional[str] = Field(None, description="Linked visit ID if closed from visit")
    meeting_id: Optional[str] = Field(None, description="Linked meeting ID if closed from meeting")

    @field_validator("first_party_phone", "second_party_phone")
    @classmethod
    def validate_party_phones(cls, v: Optional[str]) -> Optional[str]:
        if v is None or not v.strip():
            return None
        return validate_real_mobile(v, field_name="Agreement party mobile number")


class DealChecklistUpdateRequest(BaseModel):
    token_checklist: Optional[TokenChecklist] = None
    doc_checklist: Optional[DocChecklist] = None
    token_amount: Optional[float] = Field(None, ge=0)
    token_date: Optional[datetime] = None
    final_payment_amount: Optional[float] = Field(None, ge=0)
    final_payment_date: Optional[datetime] = None
    first_party_name: Optional[str] = None
    first_party_phone: Optional[str] = None
    second_party_name: Optional[str] = None
    second_party_phone: Optional[str] = None
    tenure_months: Optional[int] = Field(None, ge=0)
    lock_in_months: Optional[int] = Field(None, ge=0)
    agreement_start_date: Optional[datetime] = None
    final_remarks: Optional[str] = None

    @field_validator("first_party_phone", "second_party_phone")
    @classmethod
    def validate_opt_party_phones(cls, v: Optional[str]) -> Optional[str]:
        if v is None or not v.strip():
            return None
        return validate_real_mobile(v, field_name="Agreement party mobile number")


class DealVoidTenureRequest(BaseModel):
    reason: str = Field(..., min_length=2)
    void_type: Literal["before_lock_in", "after_lock_in"] = "before_lock_in"
    relog_enquiry: bool = True


class DealAbortRequest(BaseModel):
    reason: str = Field(..., min_length=3, description="Mandatory abort request reason")


class DealAbortDecision(BaseModel):
    approve: bool = True
    admin_notes: Optional[str] = None


class EnquiryAbortRequest(BaseModel):
    reason: str = Field(..., min_length=2, description="Mandatory abort reason")
    final_remarks: Optional[str] = None
    visit_id: Optional[str] = Field(None, description="Linked visit ID if aborted from visit")


class DealResponse(BaseModel):
    id: str
    deal_id: str = Field(..., description="e.g. DEA00001")
    enquiry_id: str
    customer_id: Optional[str] = None
    customer_name: str
    customer_phone: Optional[str] = None
    property_id: str
    property_society: Optional[str] = None
    property_location: Optional[str] = None
    property_bhk: Optional[str] = None
    transaction_type: Literal["rent", "sale"]
    conversion_type: str = "direct_property"
    external_property_info: Optional[str] = None
    deal_stage: str = "closing"
    deal_amount: float
    owner_ask: Optional[float] = None
    customer_says: Optional[str] = None
    final_price: Optional[float] = None
    broker_other_details: Optional[Dict[str, Optional[str]]] = None
    deal_date: datetime
    token_amount: Optional[float] = None
    token_date: Optional[datetime] = None
    final_payment_amount: Optional[float] = None
    final_payment_date: Optional[datetime] = None
    token_checklist: Dict[str, bool] = Field(default_factory=lambda: {"token_received": False, "token_receipt_shared": False})
    doc_checklist: Dict[str, bool] = Field(
        default_factory=lambda: {
            "aadhaar_first_party": False,
            "aadhaar_second_party": False,
            "pan_or_id": False,
            "rent_agreement_signed": False,
            "police_verification": False,
            "society_noc_move_in": False,
        }
    )
    first_party_name: Optional[str] = None
    first_party_phone: Optional[str] = None
    second_party_name: Optional[str] = None
    second_party_phone: Optional[str] = None
    tenure_months: Optional[int] = None
    lock_in_months: Optional[int] = None
    agreement_start_date: Optional[datetime] = None
    void_reason: Optional[str] = None
    void_type: Optional[str] = None
    abort_request_status: Optional[str] = None
    abort_request_reason: Optional[str] = None
    voided_at: Optional[datetime] = None
    responsible_executive_id: str
    responsible_executive_name: str
    final_remarks: Optional[str] = None
    created_at: datetime
    updated_at: Optional[datetime] = None


class DealListResponse(BaseModel):
    items: List[DealResponse]
    total: int
    page: int
    limit: int
    pages: int
