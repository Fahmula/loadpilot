"""Payment tracking: sends invoices to a finance app and marks loads paid when it reports them paid.

The finance app (Kash, or any app with the same receivables API) sees the bank deposits, matches them to the
invoices and asks its user when it isn't sure. LoadPilot only follows what it reports, and never sees bank
data. Optional: with nothing connected, nothing here runs. See docs/payment-tracking.md.
"""

import asyncio
import contextlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from urllib.parse import quote

import httpx

from loadpilot.analytics import broker_days_to_pay, payment_terms
from loadpilot.brokers import broker_key
from loadpilot.models import Load, LoadStatus, TrackedInvoice

logger = logging.getLogger("loadpilot.tracking")

RUN_EVERY = 15 * 60  # seconds: the finance app's bank data only changes when it syncs, a few times a day
TIMEOUT = httpx.Timeout(10.0)
SCOPE = "receivables"
# The API's external ids are 1 to 200 of these characters; "~" is kept for reissues, INV-1032~2
NOT_ID_CHARACTERS = re.compile(r"[^A-Za-z0-9._:-]")
DEFAULT_NAME = "your finance app"


class TrackingError(Exception):
    """A request to the finance app failed. The message is written to be shown in LoadPilot."""

    def __init__(self, message: str, status: int | None = None, code: str | None = None):
        super().__init__(message)
        self.status = status
        self.code = code


class ReceivablesClient:
    """Version 1 of the receivables API, as Kash documents it in its docs/API.md."""

    def __init__(self, address: str, token: str, transport: httpx.AsyncBaseTransport | None = None):
        self.address = address
        self.http = httpx.AsyncClient(
            base_url=address.rstrip("/") + "/api/v1",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            timeout=TIMEOUT,
            transport=transport,
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        await self.http.aclose()

    async def me(self) -> dict:
        return await self._request("GET", "/me")

    async def put(self, external_id: str, body: dict) -> dict:
        return await self._request("PUT", self._path(external_id), json=body)

    async def get(self, external_id: str) -> dict:
        return await self._request("GET", self._path(external_id))

    async def void(self, external_id: str, reason: str) -> dict:
        return await self._request("POST", self._path(external_id) + "/void", json={"reason": reason})

    async def changes(self, since: str | None) -> list[dict]:
        """Receivables changed at or after since (every one LoadPilot sent, without it), oldest change first."""
        params: dict[str, str | int] = {"limit": 500}
        if since:
            params["updated_since"] = since
        receivables = []
        while True:
            page = await self._request("GET", "/receivables", params=params)
            receivables.extend(page.get("receivables") or [])
            if not page.get("next_cursor"):
                return receivables
            params["cursor"] = page["next_cursor"]

    @staticmethod
    def _path(external_id: str) -> str:
        return "/receivables/" + quote(external_id, safe="")

    async def _request(self, method: str, path: str, **kwargs) -> dict:
        try:
            response = await self.http.request(method, path, **kwargs)
        except httpx.HTTPError as e:
            raise TrackingError(f"Couldn't reach {self.address} ({e.__class__.__name__}).") from e
        try:
            data = response.json()
        except ValueError:
            data = None
        if response.is_success and isinstance(data, dict):
            return data
        if response.is_success:
            raise TrackingError(f"{self.address} didn't answer like a receivables API. Check the address.")

        error = data.get("error") if isinstance(data, dict) else None
        code = error.get("code") if isinstance(error, dict) else None
        message = error.get("message") if isinstance(error, dict) else None
        status = response.status_code
        if status == 401:
            message = "The token was refused. Make a new one in the finance app and paste it here."
        elif status == 403:
            message = "This token isn't allowed to send invoices. Allow receivables for it in the finance app."
        elif status == 429:
            message = "The finance app asked LoadPilot to slow down. It tries again later."
        elif not code:
            # Not the API's own error, so likely the wrong address or the app being down
            message = f"{self.address} answered {status} at /api/v1. Check the address, or try again later."
        raise TrackingError(message or f"The finance app refused it ({status}).", status, code)


@dataclass(frozen=True)
class Connection:
    address: str
    token: str
    name: str


def connection(settings: dict) -> Connection | None:
    """The finance app LoadPilot is connected to, if any (on or off)."""
    address, token = settings.get("tracking_url"), settings.get("tracking_token")
    if not address or not token:
        return None
    return Connection(address, token, settings.get("tracking_name") or DEFAULT_NAME)


def finance_app_name(settings: dict) -> str:
    return settings.get("tracking_name") or DEFAULT_NAME


def tracking_on(settings: dict) -> bool:
    return connection(settings) is not None and settings.get("tracking_enabled") is True


def connected_profile(settings: dict) -> dict:
    """What the finance app said about the connection when it was made: app, profile, match_threshold."""
    try:
        me = json.loads(settings.get("tracking_me") or "{}")
    except ValueError:
        return {}
    return me if isinstance(me, dict) else {}


def receivable_body(load: Load, terms: int, days_to_pay: int | None, own_address: str) -> dict:
    """What LoadPilot sends for an invoiced load. Every field is sent each time: a PUT replaces the last one."""
    issued = load.invoiced_at.date() if load.invoiced_at else (load.actual_delivery_date or load.delivery_date)
    body: dict = {
        "customer": {"name": load.broker_name[:255]},
        "amount": f"{load.total_amount:.2f}",
        "issued_on": issued.isoformat(),
        "due_on": (issued + timedelta(days=terms)).isoformat(),
        "reference": (load.invoice_number or "")[:100],
    }
    # Keyed by broker_key, the payer names the finance app learns survive a rename, and "TQL, Inc." is "TQL"
    if key := broker_key(load.broker_name):
        body["customer"]["id"] = key[:200]
    if days_to_pay is not None:
        body["expected_on"] = (issued + timedelta(days=days_to_pay)).isoformat()
    if own_address:
        body["source_url"] = f"{own_address.rstrip('/')}/loads/{load.id}"
    return body


def next_external_id(invoice_number: str, taken: set[str]) -> str:
    """The invoice number, or INV-1032~2 and so on once that id was used: a void is final for its id."""
    base = NOT_ID_CHARACTERS.sub("-", invoice_number)[:190] or "invoice"
    if base not in taken:
        return base
    n = 2
    while f"{base}~{n}" in taken:
        n += 1
    return f"{base}~{n}"


async def check_connection(client: ReceivablesClient) -> dict:
    """Asks the finance app who this token is for; refuses a token that can't send invoices."""
    me = await client.me()
    if SCOPE not in (me.get("scopes") or []):
        raise TrackingError("This token isn't allowed to send invoices. Allow receivables for it in the finance app.")
    return me


class PaymentTracker:
    """Runs payment tracking every RUN_EVERY seconds, and soon after a change the finance app should hear about.

    A run reads what changed in the finance app and follows it, then sends what changed here. It works out
    what to send from the loads each time, rather than from the edits that led there, so a send that failed
    (the finance app down, no network) goes again on the next run, and the finance app ignores a repeat.
    """

    def __init__(self, db, transport: httpx.AsyncBaseTransport | None = None):
        self.db = db
        self.transport = transport  # tests swap in a fake finance app
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None

    def client(self, address: str, token: str) -> ReceivablesClient:
        return ReceivablesClient(address, token, self.transport)

    def start(self):
        self._task = asyncio.create_task(self._loop())

    async def stop(self):
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    def kick(self):
        """Runs soon, in the background, so a change reaches the finance app without waiting for the timer."""
        self._wake.set()

    async def _loop(self):
        scheduled = True
        while True:
            try:
                await self.run(scheduled=scheduled)
            except Exception:
                logger.exception("Payment tracking run failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), RUN_EVERY)
            scheduled = not self._wake.is_set()
            self._wake.clear()

    async def run(self, scheduled: bool = False) -> str | None:
        """One sync, if tracking is on. Returns the error that stopped it, if one did.

        Once the token is refused, only a person (Sync now, saving the card) tries again: the timer doesn't.
        """
        async with self._lock:
            settings = await self.db.get_all_settings()
            linked = connection(settings)
            if not linked or settings.get("tracking_enabled") is not True:
                return None
            if scheduled and settings.get("tracking_refused") is True:
                return None
            error, refused = None, False
            try:
                async with self.client(linked.address, linked.token) as client:
                    await self._read(client, settings)
                    await self._send(client, settings)
            except TrackingError as e:
                error, refused = str(e), e.status == 401
                logger.warning(f"Payment tracking stopped: {e}")
            except KeyError, TypeError, ValueError:
                # An answer shaped unlike the API's: say so in Settings rather than fail the page that asked
                logger.exception("Payment tracking couldn't read the finance app's answer")
                error = f"{linked.address} sent something LoadPilot couldn't read. Check the address."
            await self.db.save_setting("tracking_refused", "true" if refused else "false")
            await self.db.save_setting("tracking_last_run", datetime.now().replace(microsecond=0).isoformat())
            await self.db.save_setting("tracking_last_error", error or "")
            return error

    # -----------------------------------------
    # READING: what changed in the finance app
    # -----------------------------------------
    async def _read(self, client: ReceivablesClient, settings: dict):
        since = settings.get("tracking_since") or None
        newest = since
        for receivable in await client.changes(since):
            tracked = await self.db.get_tracked_by_external_id(receivable.get("external_id", ""))
            if tracked:
                await self._apply(tracked, receivable)
            # Kash's timestamps are all RFC 3339 UTC with microseconds, so they sort as text
            newest = max(newest or "", receivable.get("updated_at") or "")
        # Only the feed moves the mark: a send's answer is newer than changes this read hasn't seen
        if newest and newest != since:
            await self.db.save_setting("tracking_since", newest)

    async def _apply(self, tracked: TrackedInvoice, receivable: dict):
        """Saves what the finance app says about an invoice, and brings its load in line."""
        tracked.status = receivable.get("status")
        tracked.remote_updated_at = receivable.get("updated_at")
        tracked.review = receivable.get("review")
        tracked.payment = receivable.get("payment")
        tracked.void = receivable.get("void")
        load = await self.db.get_load(tracked.load_id) if tracked.load_id is not None else None
        if load:
            await self._follow(tracked, load)
        await self.db.save_tracked_invoice(tracked)

    async def _follow(self, tracked: TrackedInvoice, load: Load):
        """Marks the load paid or unpaid as the finance app says. A payment a person entered here always wins."""
        payment = tracked.payment if tracked.status == "paid" else None
        if payment is None:
            # Undone there (or never paid): only a payment LoadPilot took from there is undone here
            if tracked.followed and load.status == LoadStatus.PAID:
                unpaid = {"status": LoadStatus.INVOICED, "paid_at": None, "amount_paid": None}
                await self.db.update_load(load.id, unpaid)
            tracked.followed = False
            tracked.ignored_payment = None
            return
        if payment == tracked.ignored_payment:
            return  # Mark unpaid left this payment behind
        if load.status == LoadStatus.INVOICED or (tracked.followed and load.status == LoadStatus.PAID):
            paid = {
                "status": LoadStatus.PAID,
                "paid_at": date.fromisoformat(payment["paid_on"]),
                "amount_paid": float(payment["amount"]),
            }
            await self.db.update_load(load.id, paid)
            tracked.followed = True
            tracked.ignored_payment = None

    # -----------------------------------------
    # SENDING: what changed in LoadPilot
    # -----------------------------------------
    async def _send(self, client: ReceivablesClient, settings: dict):
        terms = payment_terms(settings)
        usual = broker_days_to_pay(await self.db.get_paid_loads())
        own_address = settings.get("tracking_self_url") or ""
        tracked = await self.db.get_tracked_invoices()
        taken = {invoice.external_id for invoice in tracked}
        by_load = {invoice.load_id: invoice for invoice in tracked if invoice.load_id is not None}

        for invoice in tracked:
            if invoice.load_id is None and invoice.pending_void:
                await self._void(client, invoice, invoice.pending_void)  # its load was deleted

        for load in await self.db.get_all_loads():
            invoice = by_load.get(load.id)
            if load.status == LoadStatus.INVOICED:
                if invoice and invoice.status == "void" and invoice.voided_here:
                    # Voided when it was paid by hand or moved back, and awaiting payment again: send it anew
                    await self.detach(invoice)
                    invoice = None
                if (invoice and invoice.status in ("void", "paid")) or not load.invoice_number:
                    continue  # waiting on Send again, or on an undo in the finance app
                body = receivable_body(load, terms, usual.get(broker_key(load.broker_name)), own_address)
                if invoice is None:
                    invoice = TrackedInvoice(load_id=load.id, external_id=next_external_id(load.invoice_number, taken))
                    taken.add(invoice.external_id)
                if body != invoice.sent:
                    await self._put(client, invoice, body)
            elif invoice and invoice.status not in ("void", "paid"):
                if load.status != LoadStatus.PAID:
                    await self._void(client, invoice, "cancelled")  # moved back from Invoiced
                elif not invoice.followed:
                    await self._void(client, invoice, "paid_elsewhere")  # marked paid here, by hand or the API

    async def detach(self, invoice: TrackedInvoice):
        """Retires a void invoice so its load can be sent again under a new id."""
        invoice.load_id = None
        await self.db.save_tracked_invoice(invoice)

    async def _put(self, client: ReceivablesClient, invoice: TrackedInvoice, body: dict):
        try:
            receivable = await client.put(invoice.external_id, body)
        except TrackingError as e:
            if e.code in ("receivable_paid", "receivable_void"):
                receivable = await client.get(invoice.external_id)  # paid or voided there since the last read
            elif e.status in (404, 409, 413, 422):
                invoice.error = str(e)  # this invoice only: the others carry on
                await self.db.save_tracked_invoice(invoice)
                return
            else:
                raise
        else:
            invoice.sent, invoice.sent_at, invoice.error = body, datetime.now().replace(microsecond=0), None
        await self._apply(invoice, receivable)

    async def _void(self, client: ReceivablesClient, invoice: TrackedInvoice, reason: str):
        try:
            receivable = await client.void(invoice.external_id, reason)
        except TrackingError as e:
            if e.code == "receivable_paid":
                receivable = await client.get(invoice.external_id)  # matched there first: handled as paid
            elif e.status == 404:
                receivable = None  # it never arrived there
            else:
                raise
        invoice.pending_void = None
        if receivable is None:
            invoice.status, invoice.voided_here = "void", True
            await self.db.save_tracked_invoice(invoice)
            return
        invoice.voided_here = receivable.get("status") == "void"
        await self._apply(invoice, receivable)
