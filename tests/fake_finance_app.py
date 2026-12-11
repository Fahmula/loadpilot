"""An in-memory finance app with Kash's receivables API v1 (Kash's docs/API.md), for payment tracking tests."""

import json
import re
from urllib.parse import unquote

import httpx

TOKEN = "kash_test"
PAYMENT_FIELDS = ("amount", "issued_on", "due_on", "expected_on")


class FakeFinanceApp:
    def __init__(self, threshold: int | None = 90, scopes: tuple[str, ...] = ("receivables",)):
        self.receivables: dict[str, dict] = {}
        self.requests: list[httpx.Request] = []
        self.me = {
            "app": "LoadPilot",
            "profile": "Northwind Trucking LLC",
            "scopes": list(scopes),
            "currency": "USD",
            "match_threshold": threshold,
        }
        self.down: int | None = None  # answer everything with this status, as a broken server would
        self.refuse_put: dict[str, tuple[int, str, str]] = {}  # external id -> (status, code, message)
        self.hide_changes = False  # the change feed shows nothing, as if a change happened after the read
        self.page_size = 500
        self._clock = 0
        self.transport = httpx.MockTransport(self.handle)

    # -----------------------------------------
    # What people do in the finance app
    # -----------------------------------------
    def pay(self, external_id, paid_on="2026-12-29", amount=None, matched_by="auto", score=100, together=()):
        receivable = self.receivables[external_id]
        receivable["status"], receivable["review"] = "paid", None
        receivable["payment"] = {
            "paid_on": paid_on,
            "amount": amount or receivable["amount"],
            "matched_by": matched_by,
            "score": score,
            "reasons": ["Exactly the invoice amount"],
            "paid_together_with": list(together),
        }
        self._touch(receivable)

    def suggest(self, external_id, score=85):
        receivable = self.receivables[external_id]
        receivable["status"] = "needs_review"
        receivable["review"] = {"score": score, "reasons": ["Arrived 12 days before the expected date"]}
        self._touch(receivable)

    def undo(self, external_id):
        receivable = self.receivables[external_id]
        receivable["status"], receivable["payment"], receivable["review"] = "open", None, None
        self._touch(receivable)

    def void(self, external_id, reason="cancelled"):
        receivable = self.receivables[external_id]
        receivable["status"] = "void"
        receivable["void"] = {"reason": reason, "voided_at": self._now()}
        self._touch(receivable)

    def calls(self, method: str, path_start: str = "") -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path.startswith("/api/v1" + path_start)]

    # -----------------------------------------
    # The API
    # -----------------------------------------
    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return self._error(401, "unauthorized", "No valid token.")
        if self.down:
            return httpx.Response(self.down, text="Bad gateway")
        path = request.url.path.removeprefix("/api/v1")
        if path == "/me":
            return httpx.Response(200, json=self.me)
        if path == "/receivables" and request.method == "GET":
            return self._list(request)
        match = re.fullmatch(r"/receivables/([^/]+)(/void)?", path)
        if not match:
            return self._error(404, "not_found", "Not found.")
        external_id = unquote(match[1])
        receivable = self.receivables.get(external_id)
        if match[2]:
            return self._void(receivable, json.loads(request.content or b"{}"))
        if request.method == "PUT":
            return self._put(external_id, receivable, json.loads(request.content))
        return httpx.Response(200, json=receivable) if receivable else self._error(404, "not_found", "Not found.")

    def _list(self, request: httpx.Request) -> httpx.Response:
        since = request.url.params.get("updated_since")
        changed = [r for r in self.receivables.values() if not since or r["updated_at"] >= since]
        changed = [] if self.hide_changes else sorted(changed, key=lambda r: r["updated_at"])
        start = int(request.url.params.get("cursor") or 0)
        page = changed[start : start + self.page_size]
        more = start + self.page_size < len(changed)
        return httpx.Response(
            200, json={"receivables": page, "next_cursor": str(start + self.page_size) if more else None}
        )

    def _put(self, external_id: str, receivable: dict | None, body: dict) -> httpx.Response:
        if external_id in self.refuse_put:
            status, code, message = self.refuse_put[external_id]
            return self._error(status, code, message)
        if receivable and receivable["status"] == "void":
            return self._error(409, "receivable_void", "This receivable is void.")
        if receivable and receivable["status"] == "paid":
            if any(body.get(field) != receivable.get(field) for field in PAYMENT_FIELDS):
                return self._error(409, "receivable_paid", "This receivable is paid.")
        fields = {
            "customer": body["customer"],
            "amount": body["amount"],
            "issued_on": body["issued_on"],
            "due_on": body["due_on"],
            "expected_on": body.get("expected_on"),
            "payer_hints": body.get("payer_hints", []),
            "reference": body.get("reference"),
            "source_url": body.get("source_url"),
        }
        if receivable is None:
            receivable = {"external_id": external_id, "status": "open", "payment": None, "review": None, "void": None}
            receivable.update(fields, created_at=self._now())
            self.receivables[external_id] = receivable
            self._touch(receivable)
            return httpx.Response(201, json=receivable)
        if any(receivable.get(key) != value for key, value in fields.items()):
            receivable.update(fields)
            self._touch(receivable)
        return httpx.Response(200, json=receivable)

    def _void(self, receivable: dict | None, body: dict) -> httpx.Response:
        if receivable is None:
            return self._error(404, "not_found", "Not found.")
        if receivable["status"] == "paid":
            return self._error(409, "receivable_paid", "This receivable is paid.")
        if receivable["status"] != "void":
            self.void(receivable["external_id"], body.get("reason", "cancelled"))
        return httpx.Response(200, json=receivable)

    def _touch(self, receivable: dict):
        receivable["updated_at"] = self._now()

    def _now(self) -> str:
        self._clock += 1
        return f"2026-12-29T14:00:00.{self._clock:06d}Z"

    @staticmethod
    def _error(status: int, code: str, message: str) -> httpx.Response:
        return httpx.Response(status, json={"error": {"code": code, "message": message, "field": None}})
