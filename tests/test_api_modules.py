from datetime import datetime, timedelta, timezone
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


class _FakeCursor:
    def __init__(self, docs):
        self._docs = list(docs)

    def sort(self, field, direction=-1):
        if isinstance(field, list) and field:
            field, direction = field[0]
        self._docs.sort(key=lambda d: str(d.get(field, "")), reverse=(direction < 0))
        return self

    def skip(self, n):
        self._docs = self._docs[n:]
        return self

    def limit(self, n):
        self._docs = self._docs[:n]
        return self

    async def to_list(self, length=100):
        return self._docs[:length]


def _match(doc, q):
    for k, v in q.items():
        if k == "$and":
            if not all(_match(doc, sub) for sub in v):
                return False
        elif k == "$or":
            if not any(_match(doc, sub) for sub in v):
                return False
        elif isinstance(v, dict):
            if "$regex" in v:
                import re as _re
                flags = _re.IGNORECASE if "i" in str(v.get("$options", "")) else 0
                if not _re.search(v["$regex"], str(doc.get(k, "")), flags):
                    return False
            if "$in" in v and doc.get(k) not in v["$in"]:
                return False
            if "$nin" in v and doc.get(k) in v["$nin"]:
                return False
            if "$ne" in v and doc.get(k) == v["$ne"]:
                return False
        else:
            if doc.get(k) != v:
                return False
    return True


class _FakeCollection:
    def __init__(self, initial=None):
        self.docs = list(initial or [])

    async def find_one(self, q, *args, **kwargs):
        for d in self.docs:
            if _match(d, q):
                return d
        return None

    def find(self, q=None, *args, **kwargs):
        q = q or {}
        return _FakeCursor([d for d in self.docs if _match(d, q)])

    async def count_documents(self, q=None):
        q = q or {}
        return len([d for d in self.docs if _match(d, q)])

    async def insert_one(self, doc):
        d = dict(doc)
        d.setdefault("_id", f"oid_{len(self.docs) + 1}")
        self.docs.append(d)
        return type("Res", (), {"inserted_id": d["_id"]})()

    async def update_one(self, q, upd, upsert=False):
        d = await self.find_one(q)
        if d:
            if "$set" in upd:
                d.update(upd["$set"])
            if "$inc" in upd:
                for k, v in upd["$inc"].items():
                    d[k] = d.get(k, 0) + v
        elif upsert:
            nd = dict(q)
            if "$set" in upd:
                nd.update(upd["$set"])
            if "$inc" in upd:
                for k, v in upd["$inc"].items():
                    nd[k] = v
            self.docs.append(nd)

    async def find_one_and_update(self, q, upd, upsert=False, return_document=None, **kwargs):
        d = await self.find_one(q)
        if not d and upsert:
            d = dict(q)
            self.docs.append(d)
        if not d:
            return None
        if "$set" in upd:
            d.update(upd["$set"])
        if "$inc" in upd:
            for k, v in upd["$inc"].items():
                d[k] = d.get(k, 0) + v
        return d

    async def update_many(self, q, upd):
        cnt = 0
        for d in self.docs:
            if _match(d, q):
                if "$set" in upd:
                    d.update(upd["$set"])
                cnt += 1
        return type("Res", (), {"modified_count": cnt})()

    async def delete_one(self, q):
        for i, d in enumerate(self.docs):
            if _match(d, q):
                self.docs.pop(i)
                return type("Res", (), {"deleted_count": 1})()
        return type("Res", (), {"deleted_count": 0})()


class _FakeDB:
    def __init__(self):
        now = datetime.now(timezone.utc)
        self.counters = _FakeCollection()
        self.users = _FakeCollection([
            {"_id": "u_exec_a", "full_name": "Exec A", "email": "a@crm.com", "role": "executive", "account_status": "active"},
            {"_id": "u_exec_b", "full_name": "Exec B", "email": "b@crm.com", "role": "executive", "account_status": "active"},
            {"_id": "u_field", "full_name": "Field Agent", "email": "f@crm.com", "role": "field_executive", "account_status": "active"},
            {"_id": "u_admin", "full_name": "Admin", "email": "admin@crm.com", "role": "admin", "account_status": "active"},
        ])
        self.properties = _FakeCollection([
            {
                "_id": "p1",
                "property_id": "PROP0001",
                "society_id": "SOC001",
                "society_name": "Pali Hill Crest",
                "unit_number": "A-101",
                "location": "Bandra",
                "transaction_type": "rent",
                "property_type": "3 BHK",
                "expected_amount": 100000,
                "owner_name": "Rajeshwar Singhania",
                "owner_phone": "9820055110",
                "status": "available",
                "created_at": now,
                "updated_at": now,
            },
            {
                "_id": "p2",
                "property_id": "PROP0002",
                "society_id": "SOC001",
                "society_name": "Pali Hill Crest",
                "unit_number": "B-202",
                "location": "Bandra",
                "transaction_type": "rent",
                "property_type": "2 BHK",
                "expected_amount": 75000,
                "owner_name": "Rohan Mehta",
                "owner_phone": "9820055111",
                "status": "rented",
                "created_at": now,
                "updated_at": now,
            },
        ])
        self.customers = _FakeCollection([
            {"_id": "c1", "customer_id": "CUST0001", "name": "Siddharth Kapoor", "primary_phone": "9820144320", "created_at": now, "updated_at": now}
        ])
        self.enquiries = _FakeCollection([
            {
                "_id": "e1",
                "enquiry_id": "ENQ00001",
                "customer_id": "CUST0001",
                "customer_name": "Siddharth Kapoor",
                "customer_phone": "9820144320",
                "transaction_type": "rent",
                "looking_for": "3 BHK",
                "status": "new",
                "claimed_by": "u_exec_a",
                "created_at": now,
                "updated_at": now,
            }
        ])
        self.visits = _FakeCollection()
        self.meetings = _FakeCollection()
        self.deals = _FakeCollection([
            {
                "_id": "d1",
                "deal_id": "DEAL0001",
                "enquiry_id": "ENQ00001",
                "customer_id": "CUST0001",
                "customer_name": "Siddharth Kapoor",
                "property_id": "PROP0001",
                "property_society": "Pali Hill Crest",
                "transaction_type": "rent",
                "deal_stage": "draft",
                "deal_amount": 100000,
                "responsible_executive_id": "u_exec_a",
                "responsible_executive_name": "Exec A",
                "doc_checklist": {
                    "aadhaar_first_party": True,
                    "aadhaar_second_party": False,
                    "pan_or_id": True,
                    "rent_agreement_signed": True,
                    "police_verification": False,
                    "society_noc_move_in": True,
                },
                "created_at": now,
                "updated_at": now,
            }
        ])
        self.activity_logs = _FakeCollection()
        self.notifications = _FakeCollection()
        self.followups = _FakeCollection()

    def __getattr__(self, name):
        col = _FakeCollection()
        setattr(self, name, col)
        return col


def test_openapi_routes_and_schemas():
    schema = app.openapi()
    assert len(schema["paths"]) >= 110
    PropertyCreate(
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
        policy_plan="15_days",
        policy_agreement_signed=True,
    )
    CustomerCreate(name="Siddharth", primary_phone="9820144320", priority="immediate")
    EnquiryCreate(customer_id="CUST001", transaction_type="rent", looking_for="4 BHK", budget_min=80000, budget_max=120000, priority="urgent")
    VisitCreate(enquiry_id="ENQ00001", property_id="OTHER", scheduled_at=datetime.now(timezone.utc), visit_mode="self")
    MeetingCreate(enquiry_id="ENQ00001", property_id="OTHER", scheduled_at=datetime.now(timezone.utc))
    DealCloseRequest(property_id="PROP001", final_price=118000)
    FollowUpCreate(entity_type="enquiry", entity_id="ENQ00001", scheduled_at=datetime.now(timezone.utc), notes="Test")


def test_e2e_guardrails_and_isolation():
    import backend.app.api.v1.endpoints.visits as v_mod
    import backend.app.api.v1.endpoints.meetings as m_mod
    import backend.app.api.v1.endpoints.deals as d_mod
    import backend.app.api.v1.endpoints.properties as p_mod
    import backend.app.api.v1.endpoints.enquiries as e_mod

    fake_db = _FakeDB()
    orig_v, orig_m, orig_d, orig_p, orig_e = v_mod.get_database, m_mod.get_database, d_mod.get_database, p_mod.get_database, e_mod.get_database
    v_mod.get_database = m_mod.get_database = d_mod.get_database = p_mod.get_database = e_mod.get_database = lambda: fake_db

    client = TestClient(app)
    try:
        # 1. Rented property hidden from active properties list
        app.dependency_overrides[get_current_user] = lambda: fake_db.users.docs[0]  # Exec A
        res_props = client.get("/api/v1/properties")
        assert res_props.status_code == 200
        prop_ids = [x["property_id"] for x in res_props.json()["items"]]
        assert "PROP0001" in prop_ids and "PROP0002" not in prop_ids

        # 2. Role isolation: Exec B cannot see Exec A's deals
        app.dependency_overrides[get_current_user] = lambda: fake_db.users.docs[1]  # Exec B
        res_deals_b = client.get("/api/v1/deals")
        assert res_deals_b.status_code == 200 and res_deals_b.json()["total"] == 0

        # 3. Field Executive cannot schedule a visit (403)
        app.dependency_overrides[get_current_user] = lambda: fake_db.users.docs[2]  # Field
        future_iso = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
        assert client.post("/api/v1/visits", json={"enquiry_id": "ENQ00001", "property_id": "PROP0001", "scheduled_at": future_iso}).status_code == 403

        # 4. Exec A schedules visit -> Past visit blocked (400), Duplicate visit blocked (409)
        app.dependency_overrides[get_current_user] = lambda: fake_db.users.docs[0]  # Exec A
        new_past_iso = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
        assert client.post("/api/v1/visits", json={"enquiry_id": "ENQ00001", "property_id": "PROP0001", "scheduled_at": new_past_iso}).status_code == 400
        r_visit = client.post("/api/v1/visits", json={"enquiry_id": "ENQ00001", "property_id": "PROP0001", "scheduled_at": future_iso, "visit_mode": "assign", "assigned_to": "u_field"})
        assert r_visit.status_code == 201
        visit_id = r_visit.json()["visit_id"]
        assert client.post("/api/v1/visits", json={"enquiry_id": "ENQ00001", "property_id": "PROP0001", "scheduled_at": future_iso}).status_code == 409

        # 5. Guard 3: Visit completion blocked before scheduled_at (400)
        app.dependency_overrides[get_current_user] = lambda: fake_db.users.docs[2]  # Field
        assert client.post(f"/api/v1/visits/{visit_id}/complete", json={"outcome": "Interested", "remarks": "Early"}).status_code == 400

        # 6. Addendum: Upcoming visit cannot prematurely close into deal (400)
        app.dependency_overrides[get_current_user] = lambda: fake_db.users.docs[0]  # Exec A
        assert client.post(f"/api/v1/visits/{visit_id}/close-deal", json={}).status_code == 400

        # 7. Guard 4: Meeting blocked while active visit is incomplete (409)
        assert client.post("/api/v1/meetings", json={"enquiry_id": "ENQ00001", "property_id": "PROP0001", "scheduled_at": future_iso}).status_code == 409

        # 8. Reschedule visit succeeds for future date, blocks past date (400), then simulate scheduled time elapsed
        assert client.post(f"/api/v1/visits/{visit_id}/reschedule", json={"new_scheduled_at": new_past_iso, "reason": "Past test"}).status_code == 400
        later_iso = (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat()
        r_resched = client.post(f"/api/v1/visits/{visit_id}/reschedule", json={"new_scheduled_at": later_iso, "reason": "Client shifted time"})
        assert r_resched.status_code == 200
        fake_db.visits.docs[0]["scheduled_at"] = datetime.now(timezone.utc) - timedelta(minutes=10)

        # 9. Addendum: Field Exec completion requires notes (400 without notes), Need Another Unit notifies Exec, Exec schedules OTHER unit
        app.dependency_overrides[get_current_user] = lambda: fake_db.users.docs[2]
        assert client.post(f"/api/v1/visits/{visit_id}/complete", json={"outcome": "Need Another Unit", "remarks": ""}).status_code == 400
        assert client.post(f"/api/v1/visits/{visit_id}/complete", json={"outcome": "Need Another Unit", "remarks": "Wants higher floor"}).status_code == 200
        assert any(n.get("user_id") == "u_exec_a" and "Need Another Unit" in n.get("title", "") for n in fake_db.notifications.docs)

        # Recursive second visit on OTHER outside property -> allowed, then completed
        app.dependency_overrides[get_current_user] = lambda: fake_db.users.docs[0]
        r_visit2 = client.post("/api/v1/visits", json={"enquiry_id": "ENQ00001", "property_id": "OTHER", "scheduled_at": future_iso, "visit_mode": "assign", "assigned_to": "u_field", "external_property_source": "Broker Raj", "external_property_details": "3BHK"})
        assert r_visit2.status_code == 201
        v2_id = r_visit2.json()["visit_id"]
        fake_db.visits.docs[1]["scheduled_at"] = datetime.now(timezone.utc) - timedelta(minutes=10)
        app.dependency_overrides[get_current_user] = lambda: fake_db.users.docs[2]
        assert client.post(f"/api/v1/visits/{v2_id}/complete", json={"outcome": "Ready for Meeting", "remarks": "Client liked outside unit"}).status_code == 200

        # 10. Addendum: Meeting Time Guard + Past Reject + Reschedule + Follow-up -> Notes + Token -> Admin notifies Exec A
        app.dependency_overrides[get_current_user] = lambda: fake_db.users.docs[0]
        assert client.post("/api/v1/meetings", json={"enquiry_id": "ENQ00001", "property_id": "PROP0001", "scheduled_at": new_past_iso}).status_code == 400
        r_mtg = client.post("/api/v1/meetings", json={"enquiry_id": "ENQ00001", "property_id": "PROP0001", "scheduled_at": future_iso})
        assert r_mtg.status_code == 201
        mtg_id = r_mtg.json()["id"]
        assert any(n.get("user_id") == "u_exec_a" and "Scheduled" in n.get("title", "") for n in fake_db.notifications.docs)
        # Cannot complete meeting before scheduled_at (400)
        assert client.post(f"/api/v1/meetings/{mtg_id}/complete", json={"outcome": "meeting_followup", "notes": "Too early"}).status_code == 400
        # Executive reschedules meeting time -> past blocked (400), future succeeds (200), then simulate time elapsed
        assert client.post(f"/api/v1/meetings/{mtg_id}/reschedule", json={"scheduled_at": new_past_iso, "reason": "Past test"}).status_code == 400
        assert client.post(f"/api/v1/meetings/{mtg_id}/reschedule", json={"scheduled_at": later_iso, "reason": "Client shifted time"}).status_code == 200
        fake_db.meetings.docs[0]["scheduled_at"] = datetime.now(timezone.utc) - timedelta(minutes=10)
        assert client.post(f"/api/v1/meetings/{mtg_id}/complete", json={"outcome": "meeting_followup", "notes": "Discussed rent terms, awaiting spouse approval"}).status_code == 200
        assert client.post(f"/api/v1/meetings/{mtg_id}/complete", json={"outcome": "deal_closed", "notes": "Agreed"}).status_code == 400  # Missing token
        app.dependency_overrides[get_current_user] = lambda: fake_db.users.docs[3]  # Admin marks successful -> notifies Exec A
        assert client.post(f"/api/v1/meetings/{mtg_id}/complete", json={"outcome": "deal_closed", "notes": "Token finalized", "token_amount": 25000}).status_code == 200
        assert any(n.get("user_id") == "u_exec_a" and "Closing Deal" in n.get("title", "") for n in fake_db.notifications.docs)

        # 11. Guard 5: Bad phone on deal rejected (422), Deal finalize blocked when docs missing (400), succeeds when all 6 uploaded + notifies Field Exec
        fake_db.deals.docs[0]["deal_stage"] = "closing"
        app.dependency_overrides[get_current_user] = lambda: fake_db.users.docs[0]
        assert client.patch("/api/v1/deals/DEAL0001/checklist", json={"first_party_phone": "abc123"}).status_code == 422
        assert client.post("/api/v1/deals/DEAL0001/abort-request", json={"reason": "Client backing out"}).status_code == 200
        assert client.post("/api/v1/deals/DEAL0001/abort-approve", json={"approve": True}).status_code == 403  # Admin only
        assert client.post("/api/v1/deals/DEAL0001/finalize").status_code == 400
        fake_db.deals.docs[0]["doc_checklist"] = {k: True for k in fake_db.deals.docs[0]["doc_checklist"]}
        assert client.post("/api/v1/deals/DEAL0001/finalize").status_code == 200
        assert fake_db.properties.docs[0]["status"] == "rented"
        assert fake_db.enquiries.docs[0]["status"] == "deal_closed"
        assert any(n.get("user_id") == "u_field" and "Deal Closed on Your Visit" in n.get("title", "") for n in fake_db.notifications.docs)
        r_dtl = client.get("/api/v1/deals/DEAL0001/timeline")
        assert r_dtl.status_code == 200 and len(r_dtl.json()["items"]) >= 1 and r_dtl.json()["items"][0]["actor_name"]
        r_mtl = client.get(f"/api/v1/meetings/{mtg_id}/timeline")
        assert r_mtl.status_code == 200 and len(r_mtl.json()["items"]) >= 1 and r_mtl.json()["items"][0]["actor_name"]

        # 12. Void deal is Admin-only (Exec gets 403) and reopens ONLY Inventory (NOT Enquiry)
        assert client.post("/api/v1/deals/DEAL0001/void-tenure", json={"void_type": "before_lock_in", "reason": "Tenant backed out", "relog_enquiry": True}).status_code == 403
        app.dependency_overrides[get_current_user] = lambda: fake_db.users.docs[3]  # Admin
        r_void = client.post("/api/v1/deals/DEAL0001/void-tenure", json={"void_type": "before_lock_in", "reason": "Tenant backed out", "relog_enquiry": True})
        assert r_void.status_code == 200
        assert fake_db.properties.docs[0]["status"] == "available"
        assert fake_db.enquiries.docs[0]["status"] == "deal_closed"
        assert len(fake_db.enquiries.docs) == 1

        # 13. Addendum: Admin External Brokers & 15-Day Policy Task Tracking (Exec blocked 403)
        assert client.get("/api/v1/properties/external-brokers").status_code == 200
        app.dependency_overrides[get_current_user] = lambda: fake_db.users.docs[0]  # Exec A
        assert client.post("/api/v1/properties/PROP0001/policy-task", json={"action": "assign", "assigned_to": "u_field"}).status_code == 403
        assert client.patch("/api/v1/properties/PROP0001", json={"expected_amount": 99999}).status_code == 403
        # 14. Executive Link-Based Verification (invalid URL -> 400; optional Drive/YT/Insta links + 2 checkboxes -> Verified -> Admin Notified -> Admin Revert)
        assert client.post("/api/v1/properties/PROP0001/verify-checklist", json={"photos_collected": True, "drive_link": "not-a-url"}).status_code == 400
        r_ver = client.post("/api/v1/properties/PROP0001/verify-checklist", json={
            "photos_collected": True,
            "video_collected": True,
            "drive_link": "https://drive.google.com/drive/folders/abc",
            "youtube_link": "https://youtube.com/watch?v=xyz",
            "instagram_link": "",
        })
        assert r_ver.status_code == 200 and r_ver.json()["is_verified"] is True
        assert r_ver.json()["verification_links"]["drive_link"] == "https://drive.google.com/drive/folders/abc"
        assert any("Verified by" in n.get("title", "") for n in fake_db.notifications.docs)
        assert client.post("/api/v1/properties/PROP0001/revert-verification", json={"reason": "Blurry"}).status_code == 403
        app.dependency_overrides[get_current_user] = lambda: fake_db.users.docs[3]  # Admin
        r_rev = client.post("/api/v1/properties/PROP0001/revert-verification", json={"reason": "Blurry photos"})
        assert r_rev.status_code == 200 and r_rev.json()["is_verified"] is False
        assert client.post("/api/v1/properties/PROP0001/policy-task", json={"action": "assign", "assigned_to": "u_field", "notes": "Shoot video"}).json()["policy_task_status"] == "PENDING"
        assert client.post("/api/v1/properties/PROP0001/policy-task", json={"action": "complete", "proof": "Uploaded 3 photos + video"}).json()["policy_task_status"] == "COMPLETED"

        # 15. Field Staff Mobile Visibility Inheritance (True by default; Admin toggles on Enquiry & Inventory hide/show on Field Visits)
        app.dependency_overrides[get_current_user] = lambda: fake_db.users.docs[2]  # Field sees mobiles by default
        v_def = next(x for x in client.get("/api/v1/visits").json()["items"] if x["visit_id"] == visit_id)
        assert v_def["customer_phone"] == "9820144320" and v_def["owner_phone"] == fake_db.properties.docs[0]["owner_phone"]
        app.dependency_overrides[get_current_user] = lambda: fake_db.users.docs[0]  # Exec A blocked (403)
        assert client.patch("/api/v1/enquiries/ENQ00001/mobile-visibility", json={"allow_customer_mobile": False}).status_code == 403
        assert client.patch("/api/v1/properties/PROP0001/mobile-visibility", json={"allow_owner_mobile": False}).status_code == 403
        app.dependency_overrides[get_current_user] = lambda: fake_db.users.docs[3]  # Admin unchecks on Enquiry & Inventory
        assert client.patch("/api/v1/enquiries/ENQ00001/mobile-visibility", json={"allow_customer_mobile": False}).status_code == 200
        assert client.patch("/api/v1/properties/PROP0001/mobile-visibility", json={"allow_owner_mobile": False}).status_code == 200
        app.dependency_overrides[get_current_user] = lambda: fake_db.users.docs[2]  # Field now masked
        v_masked = next(x for x in client.get("/api/v1/visits").json()["items"] if x["visit_id"] == visit_id)
        assert v_masked["customer_phone"] == "" and v_masked["owner_phone"] is None
        app.dependency_overrides[get_current_user] = lambda: fake_db.users.docs[3]  # Admin re-enables
        assert client.patch("/api/v1/enquiries/ENQ00001/mobile-visibility", json={"allow_customer_mobile": True}).status_code == 200
        assert client.patch("/api/v1/properties/PROP0001/mobile-visibility", json={"allow_owner_mobile": True}).status_code == 200

        # 16. Meeting Delete clears Enquiry meeting_scheduled + customer_id removed on not_interested
        fake_db.enquiries.docs[0]["status"] = "meeting_scheduled"
        fake_db.enquiries.docs[0]["customer_id"] = "CUS00001"
        fake_db.deals.docs[0]["deal_stage"] = "aborted"
        for _m in fake_db.meetings.docs:
            if _m.get("status") == "deal_closed":
                _m["status"] = "cancelled"
        r_m2 = client.post("/api/v1/meetings", json={
            "enquiry_id": "ENQ00001",
            "property_id": "PROP0001",
            "scheduled_at": (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat(),
            "notes": "Test delete sync",
        })
        assert r_m2.status_code == 201
        m2_id = r_m2.json()["id"]
        assert client.delete(f"/api/v1/meetings/{m2_id}").status_code == 200
        enq_after_del = client.get("/api/v1/enquiries/ENQ00001").json()
        assert enq_after_del["has_active_meeting"] is False
        assert enq_after_del["status"] != "meeting_scheduled"
        # Marking enquiry not_interested removes customer_id cleanly
        r_ni = client.post("/api/v1/enquiries/ENQ00001/status", json={"status": "not_interested", "reason": "Budget mismatch"})
        assert r_ni.status_code == 200 and r_ni.json()["customer_id"] is None

        # 17. Strict Executive Isolation: Exec B cannot see or reschedule Exec A's meeting or visit (403)
        app.dependency_overrides[get_current_user] = lambda: fake_db.users.docs[0]  # Exec A
        fake_db.enquiries.docs[0]["status"] = "follow_up"
        fake_db.enquiries.docs[0]["claimed_by"] = "u_exec_a"
        fake_db.enquiries.docs[0]["assigned_to"] = "u_exec_a"
        r_ma = client.post("/api/v1/meetings", json={
            "enquiry_id": "ENQ00001",
            "property_id": "PROP0001",
            "scheduled_at": (datetime.now(timezone.utc) + timedelta(hours=6)).isoformat(),
            "notes": "Exec A private meeting",
        })
        assert r_ma.status_code == 201
        ma_id = r_ma.json()["id"]

        app.dependency_overrides[get_current_user] = lambda: fake_db.users.docs[1]  # Exec B (Bhanu)
        exec_b_meetings = client.get("/api/v1/meetings").json()["items"]
        assert all(m["id"] != ma_id for m in exec_b_meetings), "Exec B must not see Exec A's meeting"
        r_resch_m = client.post(f"/api/v1/meetings/{ma_id}/reschedule", json={
            "scheduled_at": (datetime.now(timezone.utc) + timedelta(hours=8)).isoformat(),
            "reason": "Unauthorized reschedule attempt",
        })
        assert r_resch_m.status_code == 403
        r_resch_v = client.post(f"/api/v1/visits/{visit_id}/reschedule", json={
            "new_scheduled_at": (datetime.now(timezone.utc) + timedelta(hours=8)).isoformat(),
            "reason": "Unauthorized visit reschedule attempt",
        })
        assert r_resch_v.status_code == 403
        assert client.get("/api/v1/enquiries/ENQ00001").status_code == 403

        # 18. Audit Log endpoint pagination + admin logs filter + 3-month purge check
        import backend.app.api.v1.endpoints.audit as a_mod
        orig_a = a_mod.get_database
        a_mod.get_database = lambda: fake_db
        try:
            app.dependency_overrides[get_current_user] = lambda: fake_db.users.docs[3]  # Admin
            r_aud = client.get("/api/v1/audit?page=1&limit=25")
            assert r_aud.status_code == 200 and "pages" in r_aud.json()
            r_adm = client.get("/api/v1/audit?category=admin&include_admin=true&page=1&limit=25")
            assert r_adm.status_code == 200
        finally:
            a_mod.get_database = orig_a

        # 19. Forced password change on user creation & after password reset
        import backend.app.api.v1.endpoints.auth as auth_mod
        import backend.app.api.v1.endpoints.users as users_mod
        import backend.app.core.deps as deps_mod
        orig_auth_db, orig_users_db, orig_deps_db = auth_mod.get_database, users_mod.get_database, deps_mod.get_database
        auth_mod.get_database = lambda: fake_db
        users_mod.get_database = lambda: fake_db
        deps_mod.get_database = lambda: fake_db
        try:
            app.dependency_overrides[get_current_user] = lambda: fake_db.users.docs[3]  # Admin
            r_new_u = client.post("/api/v1/users/create", json={
                "full_name": "New Exec",
                "email": "newexec@test.com",
                "mobile": "9999900001",
                "role": "executive",
                "password": "TempPassword123!",
            })
            assert r_new_u.status_code == 201 and r_new_u.json()["must_change_password"] is True
            new_u_doc = next(u for u in fake_db.users.docs if u.get("email") == "newexec@test.com")
            app.dependency_overrides[get_current_user] = lambda: new_u_doc
            assert client.get("/api/v1/auth/me").json()["must_change_password"] is True
            # Same password must be rejected
            assert client.post("/api/v1/auth/change-password", json={"new_password": "TempPassword123!"}).status_code == 400
            # New password clears flag
            r_cp = client.post("/api/v1/auth/change-password", json={"new_password": "MyOwnSecurePass99!"})
            assert r_cp.status_code == 200 and r_cp.json()["must_change_password"] is False
            # Super Admin reset sets must_change_password back to True
            from bson import ObjectId
            oid = ObjectId()
            new_u_doc["_id"] = oid
            app.dependency_overrides[get_current_user] = lambda: {**fake_db.users.docs[3], "role": "super_admin"}
            r_rst = client.post(f"/api/v1/users/{oid}/reset-password", json={"new_password": "AdminResetPass1!"})
            assert r_rst.status_code == 200
            assert new_u_doc["must_change_password"] is True
        finally:
            auth_mod.get_database, users_mod.get_database, deps_mod.get_database = orig_auth_db, orig_users_db, orig_deps_db

        # 20. Follow-up complete accepts both remarks and notes without AttributeError
        import backend.app.api.v1.endpoints.followups as fu_mod
        orig_fu_db = fu_mod.get_database
        fu_mod.get_database = lambda: fake_db
        try:
            app.dependency_overrides[get_current_user] = lambda: fake_db.users.docs[3]  # Admin
            past_dt = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
            r_fc1 = client.post("/api/v1/followups", json={
                "entity_type": "enquiry",
                "enquiry_id": "ENQ00001",
                "scheduled_at": past_dt,
                "notes": "Initial overdue follow-up",
            })
            assert r_fc1.status_code == 201
            fu_id_1 = r_fc1.json()["followup_id"]
            r_comp1 = client.post(f"/api/v1/followups/{fu_id_1}/complete", json={
                "outcome": "Client Interested",
                "remarks": "Completed via remarks",
            })
            assert r_comp1.status_code == 200 and r_comp1.json()["remarks"] == "Completed via remarks"

            past_dt2 = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
            r_fc2 = client.post("/api/v1/followups", json={
                "entity_type": "enquiry",
                "enquiry_id": "ENQ00001",
                "scheduled_at": past_dt2,
                "notes": "Second overdue follow-up",
            })
            assert r_fc2.status_code == 201
            fu_id_2 = r_fc2.json()["followup_id"]
            r_comp2 = client.post(f"/api/v1/followups/{fu_id_2}/complete", json={
                "outcome": "Callback Requested",
                "notes": "Completed via notes alias",
            })
            assert r_comp2.status_code == 200 and r_comp2.json()["remarks"] == "Completed via notes alias"
        finally:
            fu_mod.get_database = orig_fu_db

        # 21. Executive can list active Field Executives, assign a meeting, Field Exec sends notes, and Enquiry timeline stays accessible
        import backend.app.api.v1.endpoints.users as usr_mod
        orig_usr_db = usr_mod.get_database
        usr_mod.get_database = lambda: fake_db
        try:
            from bson import ObjectId
            fe_oid = ObjectId()
            fe_user = {
                "_id": fe_oid,
                "full_name": "Ravi Field",
                "email": "ravi@test.com",
                "role": "field_executive",
                "account_status": "active",
            }
            fake_db.users.docs.append(fe_user)
            app.dependency_overrides[get_current_user] = lambda: fake_db.users.docs[0]  # Exec A
            r_u = client.get("/api/v1/users")
            assert r_u.status_code == 200 and any(u["role"] == "field_executive" for u in r_u.json())

            app.dependency_overrides[get_current_user] = lambda: fake_db.users.docs[3]  # Admin
            r_assign = client.post(f"/api/v1/meetings/{ma_id}/assign", json={
                "responsible_user_id": str(fe_oid),
                "notes": "Please verify keys and meet buyer",
            })
            assert r_assign.status_code == 200 and r_assign.json()["responsible_user_id"] == str(fe_oid)

            app.dependency_overrides[get_current_user] = lambda: fe_user
            r_fe_list = client.get("/api/v1/meetings")
            assert r_fe_list.status_code == 200 and any(m["id"] == ma_id for m in r_fe_list.json()["items"])
            r_fe_notes = client.post(f"/api/v1/meetings/{ma_id}/notify-executive", json={
                "notes": "Client liked the flat and wants token tomorrow",
            })
            assert r_fe_notes.status_code == 200 and "Client liked" in r_fe_notes.json()["field_notes"]

            app.dependency_overrides[get_current_user] = lambda: fake_db.users.docs[3]  # Admin
            r_tl = client.get("/api/v1/enquiries/ENQ00001/timeline")
            assert r_tl.status_code == 200 and len(r_tl.json()["events"]) > 0
        finally:
            usr_mod.get_database = orig_usr_db

        # 22. Standalone single-query enquiries (no customer_id required), same phone creates 2 independent enquiries, dossier surfaces other_active_enquiries
        fake_db.counters.docs.append({"_id": "enquiry_id", "seq": 10})
        app.dependency_overrides[get_current_user] = lambda: fake_db.users.docs[3]  # Admin
        r_sa1 = client.post("/api/v1/enquiries", json={
            "customer_name": "Karan Mehta",
            "customer_phone": "9811122233",
            "customer_type": "tenant",
            "transaction_type": "rent",
            "looking_for": "2 BHK",
            "budget_min": 20000,
            "budget_max": 30000,
            "preferred_locations": ["Techzone 4"],
        })
        assert r_sa1.status_code == 201 and r_sa1.json()["customer_id"] is None
        sa_id_1 = r_sa1.json()["enquiry_id"]

        r_chk = client.get("/api/v1/enquiries/check-phone?phone=9811122233")
        assert r_chk.status_code == 200 and r_chk.json()["active_count"] >= 1

        r_sa2 = client.post("/api/v1/enquiries", json={
            "customer_name": "Karan Mehta",
            "customer_phone": "9811122233",
            "customer_type": "buyer",
            "transaction_type": "sale",
            "looking_for": "3 BHK",
            "budget_min": 7500000,
            "budget_max": 9500000,
        })
        assert r_sa2.status_code == 201
        sa_id_2 = r_sa2.json()["enquiry_id"]
        assert sa_id_1 != sa_id_2

        r_dos = client.get(f"/api/v1/enquiries/{sa_id_1}/dossier")
        assert r_dos.status_code == 200
        dos_data = r_dos.json()
        assert dos_data["enquiry"]["enquiry_id"] == sa_id_1
        assert any(o["enquiry_id"] == sa_id_2 for o in dos_data["other_active_enquiries"])

        # 23. Full standalone lifecycle: Visit -> Complete -> Meeting -> Close Deal -> Finalize (with customer_id=None)
        fake_db.properties.docs.append({
            "_id": "p3",
            "property_id": "PROP0003",
            "society_id": "SOC001",
            "society_name": "Pali Hill Crest",
            "unit_number": "C-303",
            "location": "Bandra",
            "transaction_type": "rent",
            "property_type": "2 BHK",
            "expected_amount": 55000,
            "owner_name": "Amit Sharma",
            "owner_phone": "9820011999",
            "status": "available",
            "created_at": datetime.now(timezone.utc),
            "updated_at": datetime.now(timezone.utc),
        })
        r_sv = client.post("/api/v1/visits", json={
            "enquiry_id": sa_id_1,
            "property_id": "PROP0003",
            "scheduled_at": (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat(),
            "visit_mode": "self",
        })
        assert r_sv.status_code == 201 and r_sv.json()["customer_id"] is None
        sa_vid = r_sv.json()["visit_id"]
        next(v for v in fake_db.visits.docs if v.get("visit_id") == sa_vid)["scheduled_at"] = datetime.now(timezone.utc) - timedelta(minutes=5)
        r_svc = client.post(f"/api/v1/visits/{sa_vid}/complete", json={
            "outcome": "Interested",
            "remarks": "Standalone client liked the flat",
        })
        assert r_svc.status_code == 200

        r_sm = client.post("/api/v1/meetings", json={
            "enquiry_id": sa_id_1,
            "property_id": "PROP0003",
            "scheduled_at": (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat(),
            "notes": "Token discussion",
        })
        assert r_sm.status_code == 201
        sa_mid = r_sm.json()["id"]
        next(m for m in fake_db.meetings.docs if m.get("id") == sa_mid)["scheduled_at"] = datetime.now(timezone.utc) - timedelta(minutes=5)
        r_smc = client.post(f"/api/v1/meetings/{sa_mid}/complete", json={
            "outcome": "deal_closed",
            "notes": "Token agreed",
            "token_amount": 25000,
        })
        assert r_smc.status_code == 200
        # Once a meeting is marked successful (deal_closed), scheduling another visit or meeting on the same enquiry/property is locked (409)
        r_lock_v = client.post("/api/v1/visits", json={
            "enquiry_id": sa_id_1,
            "property_id": "PROP0003",
            "scheduled_at": (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(),
            "visit_mode": "self",
        })
        assert r_lock_v.status_code == 409
        r_lock_m = client.post("/api/v1/meetings", json={
            "enquiry_id": sa_id_1,
            "property_id": "PROP0003",
            "scheduled_at": (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat(),
            "notes": "Should be blocked",
        })
        assert r_lock_m.status_code == 409

        r_sd = client.post(f"/api/v1/enquiries/{sa_id_1}/close-deal", json={
            "property_id": "PROP0003",
            "deal_amount": 25000,
            "final_price": 25000,
            "token_amount": 25000,
            "conversion_type": "direct_property",
        })
        assert r_sd.status_code in (200, 201) and r_sd.json()["customer_id"] is None
        sa_did = r_sd.json()["deal_id"]
        r_chk_d = client.patch(f"/api/v1/deals/{sa_did}/checklist", json={
            "token_checklist": {"token_received": True, "token_receipt_shared": True},
            "doc_checklist": {
                "aadhaar_first_party": True,
                "aadhaar_second_party": True,
                "pan_or_id": True,
                "rent_agreement_signed": True,
                "police_verification": True,
                "society_noc_move_in": True,
            },
            "tenure_months": 11,
            "lock_in_months": 6,
            "agreement_start_date": datetime.now(timezone.utc).isoformat(),
            "first_party_name": "Vikram Malhotra",
            "first_party_phone": "9820011122",
            "second_party_name": "Karan Mehta",
            "second_party_phone": "9811122233",
            "final_payment_amount": 25000,
            "final_payment_date": datetime.now(timezone.utc).isoformat(),
        })
        assert r_chk_d.status_code == 200
        r_fin = client.post(f"/api/v1/deals/{sa_did}/finalize")
        assert r_fin.status_code == 200 and r_fin.json()["deal_stage"] == "closed"
    finally:
        app.dependency_overrides.clear()
        v_mod.get_database, m_mod.get_database, d_mod.get_database, p_mod.get_database, e_mod.get_database = orig_v, orig_m, orig_d, orig_p, orig_e


if __name__ == "__main__":
    test_openapi_routes_and_schemas()
    test_e2e_guardrails_and_isolation()
    print("ALL_E2E_GUARDRAIL_TESTS_PASSED")
