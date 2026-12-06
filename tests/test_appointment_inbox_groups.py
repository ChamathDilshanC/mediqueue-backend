"""Contracts the web app's appointment screens rely on.

The staff inbox opens on "Active appointments" and shows the tab counts from
`counts`; the list must therefore use the same status groups, or a tab can say
22 while the list is empty. A patient's payment choice needs a quotation, so
the web app only sends one when the booking has priced services.
"""
import uuid
from datetime import datetime, timedelta, timezone
from test_api import api, onboard, create, token

ACTIVE = {"PENDING", "BOOKED", "CHECKED_IN"}
INVALID = {"REJECTED", "CANCELLED", "NO_SHOW"}


async def _clinic(client, admin, quotation):
    department = await create(client, "departments", admin, {"name": "Medicine"})
    doctor = await create(client, "doctors", admin, {
        "name": "Dr Perera", "department_id": department["id"], "quotation_template": quotation,
    })
    room = await create(client, "rooms", admin, {"name": "Consultation 1"})
    starts = datetime.now(timezone.utc) + timedelta(days=1)
    return await create(client, "schedules", admin, {
        "doctor_id": doctor["id"], "room_id": room["id"], "starts_at": starts.isoformat(),
        "ends_at": (starts + timedelta(hours=2)).isoformat(), "capacity": 20,
    })


async def _request(client, branch, schedule, index):
    headers = {"Authorization": f"Bearer {token(uuid.uuid4())}"}
    profile = await client.post("/v1/patient/profiles", headers=headers, json={
        "branch_id": branch, "full_name": f"Patient {index}", "mobile": f"07712345{index:02d}"})
    assert profile.status_code == 201, profile.text
    booked = await client.post("/v1/patient/appointments", headers=headers, json={"schedule_id": schedule["id"]})
    assert booked.status_code == 201, booked.text
    return headers, booked.json()["id"]


async def test_inbox_status_groups_match_the_tab_counts(api):
    client, _ = api
    _, admin, hospital = await onboard(client)
    branch = hospital["branch"]["id"]
    schedule = await _clinic(client, admin, [])
    # One appointment in every state the inbox distinguishes.
    paths = {
        "PENDING": [],
        "BOOKED": ["BOOKED"],
        "CHECKED_IN": ["BOOKED", "CHECKED_IN"],
        "COMPLETED": ["BOOKED", "CHECKED_IN", "COMPLETED"],
        "NO_SHOW": ["BOOKED", "NO_SHOW"],
        "CANCELLED": ["CANCELLED"],
    }
    for index, steps in enumerate(paths.values(), start=1):
        _, appointment = await _request(client, branch, schedule, index)
        for state in steps:
            result = await client.patch(f"/v1/appointments/{appointment}", headers=admin, json={"status": state})
            assert result.status_code == 200, result.text
    _, rejected = await _request(client, branch, schedule, 7)
    result = await client.patch(f"/v1/appointments/{rejected}", headers=admin,
                                json={"status": "REJECTED", "reason": "Please choose another session"})
    assert result.status_code == 200, result.text

    everything = (await client.get("/v1/appointment-inbox", headers=admin)).json()
    counts = everything["counts"]
    assert everything["total"] == 7 and sum(counts.values()) == 7
    for group, members in (("ACTIVE", ACTIVE), ("INVALID", INVALID)):
        listed = (await client.get(f"/v1/appointment-inbox?status={group}", headers=admin)).json()
        # The tab count (sum of the group's counts) equals what the list returns.
        assert listed["total"] == sum(counts.get(state, 0) for state in members) == 3
        assert {row["status"] for row in listed["items"]} == members
    completed = (await client.get("/v1/appointment-inbox?status=COMPLETED", headers=admin)).json()
    assert completed["total"] == 1 and completed["items"][0]["status"] == "COMPLETED"

    # Paging walks the whole group without repeating or skipping rows.
    pages = [(await client.get(f"/v1/appointment-inbox?status=ACTIVE&limit=2&offset={offset}", headers=admin)).json()
             for offset in (0, 2)]
    ids = [row["id"] for page in pages for row in page["items"]]
    assert [len(page["items"]) for page in pages] == [2, 1] and len(set(ids)) == 3
    assert (await client.get("/v1/appointment-inbox?status=UNKNOWN", headers=admin)).status_code == 422


async def test_payment_choice_requires_a_quotation(api):
    client, _ = api
    _, admin, hospital = await onboard(client)
    branch = hospital["branch"]["id"]
    free = await _clinic(client, admin, [])
    headers, appointment = await _request(client, branch, free, 1)
    choice = await client.post(f"/v1/patient/appointments/{appointment}/payment", headers=headers,
                               json={"method": "PAY_AT_HOSPITAL"})
    assert choice.status_code == 409 and "quotation" in choice.json()["detail"]
    # The booking itself stands: the patient still sees it as a pending request.
    overview = (await client.get("/v1/patient/overview", headers=headers)).json()
    assert [a["status"] for a in overview["appointments"]] == ["PENDING"]

    _, other_admin, other = await onboard(client, "Priced hospital")
    priced = await _clinic(client, other_admin, [{"name": "Consultation fee", "amount": 2500}])
    headers, appointment = await _request(client, other["branch"]["id"], priced, 2)
    choice = await client.post(f"/v1/patient/appointments/{appointment}/payment", headers=headers,
                               json={"method": "PAY_AT_HOSPITAL"})
    assert choice.status_code == 200, choice.text
    assert choice.json() == {"status": "PAY_AT_HOSPITAL", "checkout_url": None}
