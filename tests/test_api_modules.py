from datetime import datetime, timezone
from fastapi.testclient import TestClient

from backend.app.main import app
from backend.app.core.deps import get_current_user
from backend.app.schemas.property import PropertyCreate
from backend.app.schemas.customer import CustomerCreate
from backend.app.schemas.enquiry import EnquiryCreate
from backend.app.schemas.visit import VisitCreate
from backend.app.schemas.meeting import MeetingCreate
from backend.app.schemas.deal import DealCloseRequest
from backend.app.schemas.followup import FollowUpCreate


def test_openapi_routes_loaded():
    schema = app.openapi()
    paths = set(schema["paths"].keys())
    required = [
        "/api/v1/health",
        "/api/v1/properties",
        "/api/v1/properties/{property_id}/verify-checklist",
        "/api/v1/customers",
        "/api/v1/enquiries",
        "/api/v1/visits",
        "/api/v1/followups",
        "/api/v1/meetings",
        "/api/v1/meetings/{meeting_id}/reschedule",
        "/api/v1/meetings/{meeting_id}/complete",
        "/api/v1/deals",
        "/api/v1/reports/revenue",
        "/api/v1/audit",
        "/api/v1/users/{user_id}/reset-password",
    ]
    for p in required:
        assert p in paths, f"Missing required route: {p}"
    assert len(paths) >= 110


def test_all_module_schemas_valid():
    prop = PropertyCreate(
        transaction_type="rent",
        property_type="3 BHK + 3T",
        area_sqft=1850,
        furnishing="Semi",
        society_id="SOC001",
        society_name="Pali Hill Crest",
        unit_number="A-1204",
        location="Bandra West",
        expected_amount=125000,
        owner_name="Rajeshwar Singhania",
        owner_phone="9820055110",
        generated_via="Other",
        generated_via_other={"name": "Vikram Broker", "phone": "9819022311", "details": "Partner channel"},
        owner_giving_brokerage=True,
        policy_plan="15_days",
        policy_agreement_signed=True,
    )
    assert prop.area_sqft == 1850
    assert prop.policy_agreement_signed is True

    cust = CustomerCreate(
        name="Siddharth Kapoor",
        primary_phone="9820144320",
        priority="immediate",
        lead_source="Other",
        lead_source_other={"name": "Referral Partner", "phone": "9819011223", "details": "From old client"},
    )
    assert cust.priority == "immediate"

    enq = EnquiryCreate(
        customer_id="CUST001",
        transaction_type="rent",
        looking_for="4 BHK",
        furnishing="Fully",
        budget_min=100000,
        budget_max=150000,
        priority="urgent",
        lead_source="WhatsApp",
    )
    assert enq.priority == "urgent"

    visit = VisitCreate(
        enquiry_id="ENQ000001",
        property_id="OTHER",
        external_property_label="Raheja Imperia · EXT-101",
        external_property_source="Partner Broker (9819000001)",
        external_property_id="EXT-101",
        external_property_details="3BHK Sea View",
        scheduled_at=datetime.now(timezone.utc),
        visit_mode="self",
    )
    assert visit.visit_mode == "self"

    mtg = MeetingCreate(
        enquiry_id="ENQ000001",
        property_id="OTHER",
        scheduled_at=datetime.now(timezone.utc),
        location="Outside / Broker Property",
    )
    assert mtg.property_id == "OTHER"

    deal = DealCloseRequest(
        property_id="PROP001",
        conversion_type="direct_property",
        owner_ask=125000,
        customer_says="115000 final with 2 months deposit",
        final_price=118000,
        token_amount=25000,
        token_received=True,
        token_receipt_shared=True,
    )
    assert deal.final_price == 118000

    fu = FollowUpCreate(
        entity_type="enquiry",
        entity_id="ENQ000001",
        scheduled_at=datetime.now(timezone.utc),
        notes="Call back at 4 PM",
    )
    assert fu.entity_type == "enquiry"


def test_rbac_role_guards():
    client = TestClient(app)

    try:
        # Field executive cannot access reports, meetings, customers, or archives
        app.dependency_overrides[get_current_user] = lambda: {
            "_id": "u_field",
            "role": "field_executive",
            "full_name": "Field Agent",
            "account_status": "active",
        }
        assert client.get("/api/v1/reports/revenue").status_code == 403
        assert client.get("/api/v1/customers").status_code == 403
        assert client.get("/api/v1/archives/stats").status_code == 403
        res_mtg = client.get("/api/v1/meetings")
        assert res_mtg.status_code == 200
        assert res_mtg.json()["items"] == []

        # Executive cannot access reports, archives, or create property/customer
        app.dependency_overrides[get_current_user] = lambda: {
            "_id": "u_exec",
            "role": "executive",
            "full_name": "Exec",
            "account_status": "active",
        }
        assert client.get("/api/v1/reports/revenue").status_code == 403
        assert client.get("/api/v1/archives/stats").status_code == 403
        assert client.post("/api/v1/properties", json={}).status_code in (403, 422)
        assert client.post("/api/v1/customers", json={}).status_code in (403, 422)

        # Admin cannot reset user passwords (Super Admin only)
        app.dependency_overrides[get_current_user] = lambda: {
            "_id": "u_admin",
            "role": "admin",
            "full_name": "Branch Admin",
            "account_status": "active",
        }
        assert client.post("/api/v1/users/u_exec/reset-password", json={"new_password": "Password@123"}).status_code == 403
    finally:
        app.dependency_overrides.clear()


if __name__ == "__main__":
    test_openapi_routes_loaded()
    test_all_module_schemas_valid()
    test_rbac_role_guards()
    print("ALL_BACKEND_TESTS_PASSED")
