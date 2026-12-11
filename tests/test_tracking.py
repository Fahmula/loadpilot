"""Payment tracking (docs/payment-tracking.md), against a fake finance app with Kash's receivables API."""

import asyncio
from datetime import date, datetime

import pytest

from loadpilot.database import DatabaseManager
from loadpilot.models import Charge, LoadStatus
from loadpilot.tracking import PaymentTracker, next_external_id

from .conftest import make_load
from .fake_finance_app import TOKEN, FakeFinanceApp

CONNECTED = {
    "tracking_url": "https://kash.test",
    "tracking_token": TOKEN,
    "tracking_name": "Kash",
    "tracking_self_url": "https://loadpilot.test",
    "tracking_enabled": "true",
}


@pytest.fixture
def finance():
    return FakeFinanceApp()


@pytest.fixture
async def tracker(db, finance):
    for key, value in CONNECTED.items():
        await db.save_setting(key, value)
    return PaymentTracker(db, finance.transport)


async def invoiced(db, **overrides):
    """An invoiced load, as Generate Invoice leaves it: INV-1001 for load 1."""
    fields = {"status": LoadStatus.INVOICED, "invoiced_at": datetime(2026, 12, 5, 9, 30), **overrides}
    load = await db.add_load(make_load(**fields))
    return await db.update_load(load.id, {"invoice_number": f"INV-{1000 + load.id}"})


async def mark_paid_by_hand(db, load, amount=2500.0):
    return await db.update_load(
        load.id, {"status": LoadStatus.PAID, "paid_at": date(2026, 12, 20), "amount_paid": amount}
    )


# -----------------------------------------
# Sending
# -----------------------------------------
async def test_invoiced_loads_are_sent(db, tracker, finance):
    load = await invoiced(db, charges=[Charge(description="Detention", amount=150)])
    await db.add_load(make_load())  # Active: not invoiced, not sent

    assert await tracker.run() is None

    assert list(finance.receivables) == ["INV-1001"]
    sent = finance.receivables["INV-1001"]
    assert sent["customer"] == {"name": "Acme Logistics", "id": "acmelogistics"}
    assert sent["amount"] == "2650.00"
    assert (sent["issued_on"], sent["due_on"]) == ("2026-12-05", "2027-01-04")  # net 30
    assert sent["expected_on"] is None  # no payment history for this broker yet
    assert sent["reference"] == "INV-1001"
    assert sent["source_url"] == f"https://loadpilot.test/loads/{load.id}"
    tracked = await db.get_tracked_invoice(load.id)
    assert (tracked.external_id, tracked.status, tracked.error) == ("INV-1001", "open", None)
    assert await db.get_setting("tracking_last_error") == ""


async def test_an_invoice_is_sent_again_only_when_it_changes(db, tracker, finance):
    load = await invoiced(db)
    await tracker.run()
    await tracker.run()
    assert len(finance.calls("PUT")) == 1

    await db.update_load(load.id, {"charges": [Charge(description="Lumper", amount=75)]})
    await tracker.run()

    assert len(finance.calls("PUT")) == 2
    assert finance.receivables["INV-1001"]["amount"] == "2575.00"


async def test_expected_date_comes_from_the_brokers_history(db, tracker, finance):
    for invoiced_on, paid_on in [(1, 11), (2, 14), (3, 23)]:  # 10, 12 and 20 days
        await db.add_load(
            make_load(
                broker_name="Acme Logistics, Inc.",
                status=LoadStatus.PAID,
                invoiced_at=datetime(2026, 11, invoiced_on),
                paid_at=date(2026, 11, paid_on),
                amount_paid=2500,
            )
        )
    await invoiced(db)

    await tracker.run()

    assert finance.receivables["INV-1004"]["expected_on"] == "2026-12-17"  # Dec 5 + the median, 12 days


async def test_nothing_happens_while_tracking_is_off(db, tracker, finance):
    await db.save_setting("tracking_enabled", "false")
    await invoiced(db)

    await tracker.run()

    assert finance.requests == []


# -----------------------------------------
# Following what the finance app says
# -----------------------------------------
async def test_a_payment_there_marks_the_load_paid(db, tracker, finance):
    load = await invoiced(db)
    await tracker.run()
    finance.pay("INV-1001", paid_on="2026-12-29", amount="2425.00")  # a quick-pay fee

    await tracker.run()

    paid = await db.get_load(load.id)
    assert (paid.status, paid.paid_at, paid.amount_paid) == (LoadStatus.PAID, date(2026, 12, 29), 2425.0)
    tracked = await db.get_tracked_invoice(load.id)
    assert tracked.followed and tracked.payment["matched_by"] == "auto"


async def test_a_payment_undone_there_is_undone_here(db, tracker, finance):
    load = await invoiced(db)
    await tracker.run()
    finance.pay("INV-1001")
    await tracker.run()

    finance.undo("INV-1001")
    await tracker.run()

    unpaid = await db.get_load(load.id)
    assert (unpaid.status, unpaid.paid_at, unpaid.amount_paid) == (LoadStatus.INVOICED, None, None)
    assert not (await db.get_tracked_invoice(load.id)).followed


async def test_a_payment_entered_here_wins(db, tracker, finance):
    load = await invoiced(db)
    await tracker.run()
    finance.pay("INV-1001", paid_on="2026-12-29")
    await mark_paid_by_hand(db, load, amount=2400.0)  # before LoadPilot heard about it

    await tracker.run()
    finance.undo("INV-1001")
    await tracker.run()

    kept = await db.get_load(load.id)
    assert (kept.status, kept.paid_at, kept.amount_paid) == (LoadStatus.PAID, date(2026, 12, 20), 2400.0)


async def test_a_likely_payment_waits_for_review_there(db, tracker, finance):
    load = await invoiced(db)
    await tracker.run()
    finance.suggest("INV-1001", score=85)

    await tracker.run()

    tracked = await db.get_tracked_invoice(load.id)
    assert (tracked.status, tracked.review["score"]) == ("needs_review", 85)
    assert (await db.get_load(load.id)).status == LoadStatus.INVOICED


async def test_mark_unpaid_leaves_that_payment_behind(db, tracker, finance):
    load = await invoiced(db)
    await tracker.run()
    finance.pay("INV-1001", paid_on="2026-12-29")
    await tracker.run()
    # What Mark unpaid does to a load the finance app paid
    tracked = await db.get_tracked_invoice(load.id)
    tracked.followed, tracked.ignored_payment = False, tracked.payment
    await db.save_tracked_invoice(tracked)
    await db.update_load(load.id, {"status": LoadStatus.INVOICED, "paid_at": None, "amount_paid": None})

    await tracker.run()
    assert (await db.get_load(load.id)).status == LoadStatus.INVOICED
    assert finance.calls("PUT") and len(finance.calls("PUT")) == 1  # not re-sent while it's paid there

    finance.undo("INV-1001")
    finance.pay("INV-1001", paid_on="2027-01-02")  # a different deposit this time
    await tracker.run()
    assert (await db.get_load(load.id)).paid_at == date(2027, 1, 2)


async def test_changes_are_read_from_where_the_last_read_stopped(db, tracker, finance):
    finance.page_size = 1
    await invoiced(db)
    await invoiced(db)
    await tracker.run()  # sends them
    await tracker.run()  # reads them back
    since = await db.get_setting("tracking_since")
    finance.pay("INV-1001")
    finance.pay("INV-1002")
    read_before = len(finance.calls("GET", "/receivables"))

    await tracker.run()

    assert all(load.status == LoadStatus.PAID for load in await db.get_all_loads())
    first_page, second_page = finance.calls("GET", "/receivables")[read_before:]
    assert first_page.url.params["updated_since"] == since
    assert second_page.url.params["cursor"] == "1"
    assert await db.get_setting("tracking_since") == finance.receivables["INV-1002"]["updated_at"]


# -----------------------------------------
# Voids
# -----------------------------------------
async def test_paid_by_hand_is_voided_there_and_sent_anew_if_unpaid(db, tracker, finance):
    load = await invoiced(db)
    await tracker.run()

    await mark_paid_by_hand(db, load)
    await tracker.run()
    assert finance.receivables["INV-1001"]["void"]["reason"] == "paid_elsewhere"
    assert (await db.get_load(load.id)).status == LoadStatus.PAID

    await db.update_load(load.id, {"status": LoadStatus.INVOICED, "paid_at": None, "amount_paid": None})
    await tracker.run()

    assert finance.receivables["INV-1001~2"]["status"] == "open"
    assert finance.receivables["INV-1001~2"]["reference"] == "INV-1001"
    assert (await db.get_tracked_invoice(load.id)).external_id == "INV-1001~2"


async def test_a_deleted_load_is_cancelled_there_even_if_it_was_down(db, tracker, finance):
    load = await invoiced(db)
    await tracker.run()
    await db.delete_load(load.id)

    finance.down = 502
    assert "answered 502" in await tracker.run()
    finance.down = None
    await tracker.run()

    assert finance.receivables["INV-1001"]["void"]["reason"] == "cancelled"
    (tracked,) = await db.get_tracked_invoices()
    assert (tracked.load_id, tracked.pending_void, tracked.voided_here) == (None, None, True)


async def test_a_void_there_waits_for_send_again(db, tracker, finance):
    load = await invoiced(db)
    await tracker.run()
    finance.void("INV-1001")

    await tracker.run()
    await tracker.run()

    tracked = await db.get_tracked_invoice(load.id)
    assert (tracked.status, tracked.voided_here) == ("void", False)
    assert len(finance.calls("PUT")) == 1
    assert (await db.get_load(load.id)).status == LoadStatus.INVOICED

    await tracker.detach(tracked)  # Send Again
    await tracker.run()
    assert finance.receivables["INV-1001~2"]["status"] == "open"


async def test_a_void_refused_because_it_was_paid_there_reads_the_payment(db, tracker, finance):
    load = await invoiced(db)
    await tracker.run()
    finance.pay("INV-1001")
    finance.hide_changes = True  # paid there after LoadPilot's read
    await mark_paid_by_hand(db, load, amount=2400.0)

    assert await tracker.run() is None

    tracked = await db.get_tracked_invoice(load.id)
    assert (tracked.status, tracked.followed) == ("paid", False)
    assert (await db.get_load(load.id)).amount_paid == 2400.0


# -----------------------------------------
# Errors
# -----------------------------------------
async def test_a_refused_token_stops_the_timer_until_someone_retries(db, tracker, finance):
    await db.save_setting("tracking_token", "kash_wrong")
    await invoiced(db)

    assert "token was refused" in await tracker.run(scheduled=True)
    tried = len(finance.requests)
    assert await tracker.run(scheduled=True) is None
    assert len(finance.requests) == tried  # the timer doesn't knock again

    await db.save_setting("tracking_token", TOKEN)
    assert await tracker.run() is None  # Sync now
    assert "INV-1001" in finance.receivables


async def test_one_refused_invoice_doesnt_hold_up_the_others(db, tracker, finance):
    first = await invoiced(db)
    await invoiced(db)
    finance.refuse_put["INV-1001"] = (422, "invalid_field", "amount must be more than zero.")

    assert await tracker.run() is None

    assert (await db.get_tracked_invoice(first.id)).error == "amount must be more than zero."
    assert list(finance.receivables) == ["INV-1002"]

    del finance.refuse_put["INV-1001"]
    await tracker.run()
    assert (await db.get_tracked_invoice(first.id)).error is None


async def test_an_answer_unlike_the_apis_is_an_error_not_a_crash(db, tracker, finance):
    await invoiced(db)
    await tracker.run()
    finance.receivables["INV-1001"].update(status="paid", payment={"amount": "2500.00"})  # no paid_on

    assert "couldn't read" in await tracker.run()


def test_external_ids_fit_the_api_and_never_repeat():
    assert next_external_id("INV-1001", set()) == "INV-1001"
    assert next_external_id("INV 1001/A", set()) == "INV-1001-A"
    assert next_external_id("INV-1001", {"INV-1001"}) == "INV-1001~2"
    assert next_external_id("INV-1001", {"INV-1001", "INV-1001~2"}) == "INV-1001~3"


# -----------------------------------------
# Settings, load page and dashboard
# -----------------------------------------
@pytest.fixture
def finance_client(client, finance):
    client.app.state.tracker.transport = finance.transport
    return client


def run_tracker(client):
    return asyncio.run(client.app.state.tracker.run())


def seed_invoiced(db_path, **overrides):
    return asyncio.run(invoiced(DatabaseManager(db_path=str(db_path)), **overrides))


def connect(client, **overrides):
    form = {"address": "https://kash.test/", "token": TOKEN, "name": "Kash", "self_url": "https://lp.test"}
    return client.post("/settings/tracking", data={**form, **overrides})


def test_connecting_checks_the_token_and_sends_open_invoices(finance_client, finance, db_path):
    seed_invoiced(db_path)

    response = connect(finance_client)

    assert response.status_code == 200
    assert "Connected. Kash is tracking 1 open invoice." in response.text
    assert "Northwind Trucking LLC" in response.text
    assert "at a score of 90 or more" in response.text
    assert TOKEN not in response.text
    assert finance.receivables["INV-1001"]["source_url"] == "https://lp.test/loads/1"
    page = finance_client.get("/settings")
    assert "Payment Tracking" in page.text and TOKEN not in page.text


def test_connecting_refuses_a_bad_token_or_scope(finance_client, db_path):
    assert "token was refused" in connect(finance_client, token="kash_wrong").text
    assert "Paste the token" in connect(finance_client, token="").text
    assert "starting with https://" in connect(finance_client, address="kash.test").text
    finance_client.app.state.tracker.transport = FakeFinanceApp(scopes=("reports",)).transport
    assert "allowed to send invoices" in connect(finance_client).text

    settings = asyncio.run(DatabaseManager(db_path=str(db_path)).get_all_settings())
    assert not settings.get("tracking_token")


def test_turning_off_and_disconnecting(finance_client, finance, db_path):
    seed_invoiced(db_path)
    connect(finance_client)

    off = finance_client.post("/settings/tracking/enabled", data={})
    assert "Off. LoadPilot isn't sending invoices" in off.text
    finance_client.post("/settings/tracking/disconnect")

    db = DatabaseManager(db_path=str(db_path))
    settings = asyncio.run(db.get_all_settings())
    assert not settings.get("tracking_token") and not settings.get("tracking_url")
    assert asyncio.run(db.get_tracked_invoices()) == []
    assert "INV-1001" in finance.receivables  # nothing is taken back from the finance app


def test_the_load_page_and_dashboard_say_what_the_finance_app_said(finance_client, finance, db_path):
    load = seed_invoiced(db_path)
    connect(finance_client)
    finance.suggest("INV-1001", score=85)
    run_tracker(finance_client)

    page = finance_client.get(f"/loads/{load.id}").text
    assert "Kash found a likely payment (85)." in page
    assert "Arrived 12 days before the expected date" in page
    assert "1 payment to confirm in Kash" in finance_client.get("/").text

    finance.pay("INV-1001", matched_by="confirmed", score=85)
    run_tracker(finance_client)
    page = finance_client.get(f"/loads/{load.id}").text
    assert "Confirmed in Kash (85)" in page
    assert "Kash still has it paid" in page  # Undo paid's warning


def test_mark_unpaid_on_a_load_the_finance_app_paid(finance_client, finance, db_path):
    load = seed_invoiced(db_path)
    connect(finance_client)
    finance.pay("INV-1001", paid_on="2026-12-29")
    run_tracker(finance_client)

    finance_client.post(f"/loads/{load.id}/unpaid", follow_redirects=False)
    run_tracker(finance_client)

    page = finance_client.get(f"/loads/{load.id}").text
    assert "Kash still shows INV-1001 paid by a deposit on Dec 29, 2026. Undo it in Kash too." in page
    db = DatabaseManager(db_path=str(db_path))
    assert asyncio.run(db.get_load(load.id)).status == LoadStatus.INVOICED


def test_send_again_after_a_void_there(finance_client, finance, db_path):
    load = seed_invoiced(db_path)
    connect(finance_client)
    finance.void("INV-1001", reason="written_off")
    run_tracker(finance_client)
    assert "Kash stopped tracking this invoice (written off)." in finance_client.get(f"/loads/{load.id}").text

    response = finance_client.post(f"/loads/{load.id}/tracking/resend", follow_redirects=False)

    assert response.status_code == 303
    assert finance.receivables["INV-1001~2"]["status"] == "open"
    assert "Tracked by Kash." in finance_client.get(f"/loads/{load.id}").text


def test_load_page_shows_when_the_broker_usually_pays(client, db_path):
    for day in (1, 2, 3):
        asyncio.run(
            DatabaseManager(db_path=str(db_path)).add_load(
                make_load(
                    status=LoadStatus.PAID,
                    invoiced_at=datetime(2026, 11, day),
                    paid_at=date(2026, 11, day + 18),
                    amount_paid=2500,
                )
            )
        )
    load = seed_invoiced(db_path, invoiced_at=datetime.now())

    page = client.get(f"/loads/{load.id}").text

    assert "Acme Logistics usually pays in 18 days, so expect it around" in page
