import asyncio
import json
import re
from datetime import date, datetime
from typing import Literal

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from loadpilot.ai import PROVIDERS, AIError, build_prompt, list_models, load_ai_config, suggest_model
from loadpilot.auth import hash_api_token, new_api_token
from loadpilot.mailer import MailError, build_message, mail_config, send
from loadpilot.templating import alert_response, templates
from loadpilot.tracking import (
    TrackingError,
    check_connection,
    connected_profile,
    connection,
    finance_app_name,
)

router = APIRouter(prefix="/settings", tags=["Settings"])

Section = Literal["company", "ai", "bank", "email"]

# Which settings keys the simple cards edit (the AI card has its own handler)
SECTION_FIELDS = {
    "company": (
        "company_name",
        "street_address",
        "city_state_zip",
        "mc_number",
        "dot_number",
        "company_phone",
        "company_email",
    ),
    "bank": ("payment_terms_days", "bank_name", "account_number", "routing_number"),
}
TOGGLES = frozenset({"show_address_on_invoice", "show_bank_on_invoice"})

# Carriers type these as "MC-123456" or "USDOT 1234567"; keep just the number, the invoice adds the label
ID_PREFIXES = {
    "mc_number": re.compile(r"^MC\s*[#:-]?\s*", re.I),
    "dot_number": re.compile(r"^(US)?\s*DOT\s*[#:-]?\s*", re.I),
}


async def section_context(request: Request, section: str, editing: bool, provider: str | None = None) -> dict:
    db = request.app.state.db
    settings = await db.get_all_settings()
    return {
        "section": section,
        "settings": settings,
        "mail": mail_config(settings),
        "editing": editing,
        "ai": await load_ai_config(db, provider),
        "providers": PROVIDERS,
        "builtin_prompt": build_prompt(),
    }


async def render_section(request: Request, section: str, editing: bool, provider: str | None = None):
    context = await section_context(request, section, editing, provider)
    return templates.TemplateResponse(request=request, name="partials/settings_section.html", context=context)


@router.get("", response_class=HTMLResponse)
async def settings_page(request: Request):
    context = await section_context(request, "company", editing=False)
    context["token"] = api_token_on_file(context["settings"])
    context["export_years"] = await request.app.state.db.get_load_years()
    context["tracking"] = await tracking_context(request)
    return templates.TemplateResponse(request=request, name="settings.html", context=context)


# -----------------------------------------
# API TOKEN
# -----------------------------------------
def api_token_on_file(settings: dict) -> dict | None:
    """What the API Access card shows about the current token: never the token, which isn't stored."""
    if not settings.get("api_token_hash"):
        return None
    created = settings.get("api_token_created")
    return {"hint": settings.get("api_token_hint", ""), "created": date.fromisoformat(created) if created else None}


def render_api_token(request: Request, token: dict | None, new_token: str | None = None):
    context = {"token": token, "new_token": new_token}
    return templates.TemplateResponse(request=request, name="partials/api_token.html", context=context)


@router.post("/api-token", response_class=HTMLResponse)
async def create_api_token(request: Request):
    """Creates the API token, replacing any earlier one, and shows it this once."""
    db = request.app.state.db
    token = new_api_token()
    await db.save_setting("api_token_hash", hash_api_token(token))
    await db.save_setting("api_token_hint", "…" + token[-4:])
    await db.save_setting("api_token_created", date.today().isoformat())
    return render_api_token(request, api_token_on_file(await db.get_all_settings()), new_token=token)


@router.post("/api-token/revoke", response_class=HTMLResponse)
async def revoke_api_token(request: Request):
    db = request.app.state.db
    for key in ("api_token_hash", "api_token_hint", "api_token_created"):
        await db.save_setting(key, "")
    return render_api_token(request, None)


# -----------------------------------------
# PAYMENT TRACKING (docs/payment-tracking.md)
# -----------------------------------------
WEB_ADDRESS = re.compile(r"^https?://[^/\s]+")
TRACKING_KEYS = (
    "tracking_url",
    "tracking_token",
    "tracking_name",
    "tracking_self_url",
    "tracking_enabled",
    "tracking_me",
    "tracking_since",
    "tracking_refused",
    "tracking_last_run",
    "tracking_last_error",
)


async def tracking_context(request: Request, editing: bool = False, **extra) -> dict:
    """What the Payment Tracking card shows. Never the token: only whether one is saved."""
    db = request.app.state.db
    settings = await db.get_all_settings()
    tracked = [invoice for invoice in await db.get_tracked_invoices() if invoice.load_id is not None]
    last_run = settings.get("tracking_last_run")
    return {
        "connected": connection(settings) is not None,
        "enabled": settings.get("tracking_enabled") is True,
        "editing": editing,
        "address": settings.get("tracking_url") or "",
        "has_token": bool(settings.get("tracking_token")),
        "name": settings.get("tracking_name") or "",
        "app_name": finance_app_name(settings),
        # Links back to loads: the address this page was opened at, until one is saved
        "self_url": settings.get("tracking_self_url") or str(request.base_url).rstrip("/"),
        "profile": connected_profile(settings),
        "last_run": datetime.fromisoformat(last_run) if last_run else None,
        "last_error": settings.get("tracking_last_error") or "",
        "open_count": sum(invoice.status in ("open", "needs_review") for invoice in tracked),
        "review_count": sum(invoice.status == "needs_review" for invoice in tracked),
        **extra,
    }


async def render_tracking(request: Request, editing: bool = False, **extra):
    context = {"tracking": await tracking_context(request, editing, **extra)}
    return templates.TemplateResponse(request=request, name="partials/payment_tracking.html", context=context)


@router.get("/tracking", response_class=HTMLResponse)
async def tracking_card(request: Request, edit: bool = False):
    return await render_tracking(request, editing=edit)


@router.post("/tracking", response_class=HTMLResponse)
async def connect_tracking(
    request: Request,
    address: str = Form(...),
    token: str = Form(""),
    name: str = Form(""),
    self_url: str = Form(""),
):
    """Checks the address and token with the finance app, saves them and sends the open invoices."""
    db = request.app.state.db
    settings = await db.get_all_settings()
    address, token, name, self_url = address.strip().rstrip("/"), token.strip(), name.strip(), self_url.strip()
    typed = {"form": {"address": address, "token": token, "name": name, "self_url": self_url}}
    token = token or settings.get("tracking_token") or ""
    problem = None
    if not WEB_ADDRESS.match(address):
        problem = "Enter the address you open the finance app at, starting with https://."
    elif self_url and not WEB_ADDRESS.match(self_url):
        problem = "Enter LoadPilot's address starting with https://, or leave it blank."
    elif not token:
        problem = "Paste the token the finance app showed you."
    if problem:
        return await render_tracking(request, editing=True, error=problem, **typed)

    tracker = request.app.state.tracker
    try:
        async with tracker.client(address, token) as client:
            me = await check_connection(client)
    except TrackingError as e:
        return await render_tracking(request, editing=True, error=str(e), **typed)

    # Another finance app, or other books in it, knows none of the invoices sent so far: start over
    before = (settings.get("tracking_url"), connected_profile(settings).get("profile"))
    if before != (address, me.get("profile")):
        await db.clear_tracked_invoices()
        await db.save_setting("tracking_since", "")
    for key, value in {
        "tracking_url": address,
        "tracking_token": token,
        "tracking_name": name,
        "tracking_self_url": self_url,
        "tracking_me": json.dumps(me),
        "tracking_enabled": "true",
        "tracking_refused": "false",
    }.items():
        await db.save_setting(key, value)
    await tracker.run()
    return await render_tracking(request, connected_now=True, was_connected=bool(before[0]))


@router.post("/tracking/sync", response_class=HTMLResponse)
async def sync_tracking(request: Request):
    await request.app.state.tracker.run()
    return await render_tracking(request, synced_now=True)


@router.post("/tracking/enabled", response_class=HTMLResponse)
async def toggle_tracking(request: Request):
    form = await request.form()
    enabled = form.get("enabled") == "true"
    await request.app.state.db.save_setting("tracking_enabled", "true" if enabled else "false")
    if enabled:
        await request.app.state.tracker.run()
    return await render_tracking(request)


@router.post("/tracking/disconnect", response_class=HTMLResponse)
async def disconnect_tracking(request: Request):
    """Forgets the finance app and what was sent to it. Its invoices stay there, and loads stay as they are."""
    db = request.app.state.db
    for key in TRACKING_KEYS:
        await db.save_setting(key, "")
    await db.clear_tracked_invoices()
    return await render_tracking(request)


@router.get("/section/{section}", response_class=HTMLResponse)
async def settings_section(request: Request, section: Section, edit: bool = False, provider: str | None = None):
    return await render_section(request, section, editing=edit, provider=provider)


@router.post("/section/ai", response_class=HTMLResponse)
async def save_ai_settings(
    request: Request,
    provider: str = Form(...),
    api_key: str = Form(""),
    model: str = Form(""),
    extra_instructions: str = Form(""),
):
    if provider not in PROVIDERS:
        raise HTTPException(status_code=422, detail="Unknown AI provider")
    db = request.app.state.db
    await db.save_setting("ai_provider", provider)
    # A blank key field means "keep the current key", since a saved key is never shown again
    if api_key.strip():
        await db.save_setting(f"ai_api_key_{provider}", api_key.strip())
    await db.save_setting(f"ai_model_{provider}", model.strip())
    await db.save_setting("ai_extra_instructions", extra_instructions.strip())
    return await render_section(request, "ai", editing=False)


@router.post("/section/email", response_class=HTMLResponse)
async def save_email_settings(
    request: Request,
    smtp_host: str = Form(""),
    smtp_port: str = Form("587"),
    smtp_username: str = Form(""),
    smtp_password: str = Form(""),
    smtp_from: str = Form(""),
):
    db = request.app.state.db
    await db.save_setting("smtp_host", smtp_host.strip())
    await db.save_setting("smtp_port", smtp_port.strip() or "587")
    await db.save_setting("smtp_username", smtp_username.strip())
    await db.save_setting("smtp_from", smtp_from.strip())
    # Like the AI key: a blank field keeps the saved password, which is never shown again
    if smtp_password:
        await db.save_setting("smtp_password", smtp_password)
    return await render_section(request, "email", editing=False)


@router.post("/email/test", response_class=HTMLResponse)
async def send_test_email(request: Request):
    """Sends a test message to the From address, to check the email settings before an invoice depends on them."""
    config = mail_config(await request.app.state.db.get_all_settings())
    if not config:
        return alert_response("Add an email server and From address first.")
    message = build_message(
        config,
        to=config.sender,
        subject="LoadPilot test email",
        body="This is a test from LoadPilot. Your email settings work, so invoices can be emailed to brokers.",
    )
    try:
        await asyncio.to_thread(send, config, message)
    except MailError as e:
        return alert_response(str(e))
    return alert_response(f"Test email sent to {config.sender}. Check that inbox.", "success")


@router.post("/section/{section}", response_class=HTMLResponse)
async def save_settings_section(request: Request, section: Literal["company", "bank"]):
    db = request.app.state.db
    form = await request.form()
    for key in SECTION_FIELDS[section]:
        value = str(form.get(key, "")).strip()
        if key in ID_PREFIXES:
            value = ID_PREFIXES[key].sub("", value)
        await db.save_setting(key, value)
    return await render_section(request, section, editing=False)


@router.post("/ai/models", response_class=HTMLResponse)
async def ai_models(request: Request, provider: str = Form(...), api_key: str = Form("")):
    """Model picker for the AI card, loaded live with the typed key or the saved one."""
    if provider not in PROVIDERS:
        raise HTTPException(status_code=422, detail="Unknown AI provider")
    ai = await load_ai_config(request.app.state.db, provider)
    context = {"ai": ai, "models": [], "suggested": None, "selected": ai.model, "error": None}
    try:
        models = await asyncio.to_thread(list_models, ai.provider, api_key.strip() or ai.api_key)
        context["models"] = models
        context["suggested"] = suggest_model(ai.provider, models)
        if ai.model not in {m.id for m in models}:
            context["selected"] = context["suggested"]
    except AIError as e:
        context["error"] = str(e)
    return templates.TemplateResponse(request=request, name="partials/ai_models.html", context=context)


@router.post("/toggle/{key}")
async def save_toggle(request: Request, key: str):
    if key not in TOGGLES:
        raise HTTPException(status_code=404, detail="Unknown setting")
    form = await request.form()
    await request.app.state.db.save_setting(key, "true" if form.get("enabled") == "true" else "false")
    return Response(status_code=204)
