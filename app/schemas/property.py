from datetime import datetime
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field, model_validator, field_validator
from backend.app.services.property_service import validate_real_mobile


class AdditionalCharge(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    amount: float = Field(..., ge=0)
    frequency: Literal["one_time", "monthly"] = "monthly"


class PropertyBase(BaseModel):
    transaction_type: Literal["rent", "sale"] = "rent"
    property_type: str = Field(..., min_length=1, description="e.g. 2 BHK, 3 BHK, Villa")
    property_types: List[str] = Field(default_factory=list)
    bhk: Optional[str] = None
    floor: Optional[str] = None
    tower: Optional[str] = None
    additional_rooms: List[str] = Field(default_factory=list)
    society_id: str = Field(..., min_length=1, description="Unique Society ID e.g. SOC0001")
    location: str = Field(..., min_length=1)
    
    # Pricing
    expected_amount: float = Field(..., ge=0, description="Numeric amount in INR")
    currency: str = "INR"
    negotiable: bool = False
    security_deposit: Optional[float] = Field(None, ge=0)
    maintenance_mode: Literal["included", "extra"] = "included"
    maintenance_amount: Optional[float] = Field(None, ge=0)
    additional_charges: List[AdditionalCharge] = Field(default_factory=list)
    
    # Contacts (optional for external broker properties until deal close)
    is_external: bool = False
    unavailable_reason: Optional[str] = None
    owner_name: Optional[str] = Field(default="", max_length=120)
    owner_phone: Optional[str] = Field(default="", max_length=20)
    owner_alt_phone: Optional[str] = Field(default=None, max_length=20)
    agent_name: Optional[str] = None
    agent_phone: Optional[str] = None
    tenant_type: Optional[str] = None
    
    # Status & Notes
    status: Literal["available", "rented", "sold", "reserved", "under_negotiation", "archived"] = "available"
    notes: Optional[str] = None

    # Physical Specs, Furnishing, Source & Brokerage
    area_sqft: Optional[float] = Field(None, ge=0)
    furnishing: Optional[str] = None
    furnishing_options: List[str] = Field(default_factory=list)
    referred_by: Optional[str] = None
    generated_via: Optional[str] = None
    generated_via_other: Optional[Dict[str, Optional[str]]] = None
    owner_giving_brokerage: bool = True
    allow_owner_mobile: bool = True

    # Verification & Media
    property_images: List[str] = Field(default_factory=list)
    live_video_recorded: bool = False
    live_video_url: Optional[str] = None
    is_verified: bool = False
    verification_checklist: Dict[str, Any] = Field(default_factory=dict)

    # Priority & 15-Day Guarantee Policy
    priority_status: Literal["normal", "high", "top_priority"] = "normal"
    policy_plan: Literal["none", "7_days", "15_days"] = "none"
    policy_agreement_signed: bool = False
    policy_token_amount: Optional[float] = Field(None, ge=0)
    policy_token_status: Literal["none", "collected_refundable", "refunded", "forfeited_client_fault"] = "none"
    policy_start_date: Optional[datetime] = None

    @model_validator(mode="after")
    def validate_owner_for_internal(self):
        clean_name = (self.owner_name or "").strip()
        clean_phone = (self.owner_phone or "").strip()
        if not self.is_external:
            if len(clean_name) < 2:
                raise ValueError("Property owner name is compulsory and must be at least 2 characters.")
            if not clean_phone:
                raise ValueError("Property owner mobile number is compulsory.")
            self.owner_phone = validate_real_mobile(clean_phone, field_name="Property owner mobile number")
        else:
            if clean_name and len(clean_name) < 2:
                raise ValueError("Property owner name must be at least 2 characters.")
            self.owner_name = clean_name
            self.owner_phone = validate_real_mobile(clean_phone, field_name="Property owner mobile number") if clean_phone else ""
        self.owner_name = clean_name
        return self

    @field_validator("agent_phone")
    @classmethod
    def validate_agent_phone(cls, v: Optional[str]) -> Optional[str]:
        if not v or not str(v).strip():
            return None
        return validate_real_mobile(v, field_name="Agent mobile number")


class PropertyCreate(PropertyBase):
    pass


class PropertyUpdate(BaseModel):
    transaction_type: Optional[Literal["rent", "sale"]] = None
    property_type: Optional[str] = None
    property_types: Optional[List[str]] = None
    bhk: Optional[str] = None
    floor: Optional[str] = None
    tower: Optional[str] = None
    additional_rooms: Optional[List[str]] = None
    society_id: Optional[str] = None
    location: Optional[str] = None
    expected_amount: Optional[float] = Field(None, ge=0)
    negotiable: Optional[bool] = None
    security_deposit: Optional[float] = Field(None, ge=0)
    maintenance_mode: Optional[Literal["included", "extra"]] = None
    maintenance_amount: Optional[float] = Field(None, ge=0)
    additional_charges: Optional[List[AdditionalCharge]] = None
    owner_name: Optional[str] = None
    owner_phone: Optional[str] = None
    owner_alt_phone: Optional[str] = None
    agent_name: Optional[str] = None
    agent_phone: Optional[str] = None
    tenant_type: Optional[str] = None
    status: Optional[Literal["available", "rented", "sold", "reserved", "under_negotiation", "archived"]] = None
    notes: Optional[str] = None
    area_sqft: Optional[float] = Field(None, ge=0)
    furnishing: Optional[str] = None
    furnishing_options: Optional[List[str]] = None
    referred_by: Optional[str] = None
    generated_via: Optional[str] = None
    generated_via_other: Optional[Dict[str, Optional[str]]] = None
    owner_giving_brokerage: Optional[bool] = None
    property_images: Optional[List[str]] = None
    live_video_recorded: Optional[bool] = None
    live_video_url: Optional[str] = None
    is_verified: Optional[bool] = None
    verification_checklist: Optional[Dict[str, Any]] = None
    priority_status: Optional[Literal["normal", "high", "top_priority"]] = None
    is_external: Optional[bool] = None
    unavailable_reason: Optional[str] = None
    policy_plan: Optional[Literal["none", "7_days", "15_days"]] = None
    policy_agreement_signed: Optional[bool] = None
    policy_token_amount: Optional[float] = Field(None, ge=0)
    policy_token_status: Optional[Literal["none", "collected_refundable", "refunded", "forfeited_client_fault"]] = None
    allow_owner_mobile: Optional[bool] = None
    policy_start_date: Optional[datetime] = None

    @field_validator("owner_name")
    @classmethod
    def validate_opt_owner_name(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        clean = v.strip()
        if len(clean) < 2:
            raise ValueError("Property owner name must be at least 2 characters.")
        return clean

    @field_validator("owner_phone")
    @classmethod
    def validate_opt_owner_phone(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        return validate_real_mobile(v, field_name="Property owner mobile number")

    @field_validator("agent_phone")
    @classmethod
    def validate_opt_agent_phone(cls, v: Optional[str]) -> Optional[str]:
        if not v or not str(v).strip():
            return None
        return validate_real_mobile(v, field_name="Agent mobile number")


class PropertyResponse(PropertyBase):
    id: str
    property_id: str = Field(..., description="5 uppercase letters + 3 digits, e.g. ABCDE123")
    display_prop_id: Optional[str] = None
    society_name: str
    owner_phone_normalized: Optional[str] = ""
    agent_phone_normalized: Optional[str] = None
    verified_by: Optional[str] = None
    verified_by_name: Optional[str] = None
    verified_at: Optional[datetime] = None
    verification_links: Optional[dict] = None
    created_by: str
    created_by_name: Optional[str] = None
    updated_by: Optional[str] = None
    created_at: datetime
    updated_at: datetime
    archived_at: Optional[datetime] = None
    archived_by: Optional[str] = None


class PropertyListResponse(BaseModel):
    items: List[PropertyResponse]
    total: int
    page: int
    limit: int
    pages: int
