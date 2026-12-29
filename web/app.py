from __future__ import annotations

import html
import logging
import os
import re
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from crud import (
    BLOCK_SERVICE_ID,
    check_slot_available,
    create_appointment,
    get_active_masters,
    get_all_admin_tg_ids,
    get_all_services,
    get_master_appointments_for_date,
    get_or_create_user,
)
from database import async_session_maker, init_db
from utils import KYIV_TZ, get_available_slots, normalize_phone

logger = logging.getLogger(__name__)
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

WORK_START = time(10, 0)
WORK_END = time(20, 0)
DIGITS_RE = re.compile(r"\D+")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    yield


app = FastAPI(title="Barbershop — Online Booking", lifespan=lifespan)


async def get_session():
    async with async_session_maker() as session:
        yield session


class WebBookingRequest(BaseModel):
    master_id: int
    service_id: int
    date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    time: str = Field(pattern=r"^\d{2}:\d{2}$")
    name: str = Field(min_length=2, max_length=100)
    phone: str = Field(min_length=9, max_length=25)


def _web_tg_id_from_phone(phone: str) -> int:
    digits = DIGITS_RE.sub("", phone)
    return -int(digits[-14:])


async def _notify_telegram(chat_ids: list[int], text: str) -> None:
    token = os.getenv("BOT_TOKEN")
    if not token or not chat_ids:
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    async with httpx.AsyncClient(timeout=8.0) as client:
        for cid in chat_ids:
            if cid <= 0:
                continue
            try:
                await client.post(url, json={"chat_id": cid, "text": text, "parse_mode": "HTML"})
            except Exception as exc:
                logger.warning("Failed to send Telegram alert to %s: %s", cid, exc)


@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def index(request: Request, session: AsyncSession = Depends(get_session)):
    masters = await get_active_masters(session)
    services = [s for s in await get_all_services(session) if s.id != BLOCK_SERVICE_ID]
    today = datetime.now(KYIV_TZ).date()
    dates = [
        {
            "value": (today + timedelta(days=i)).isoformat(),
            "label": "Сьогодні" if i == 0 else "Завтра" if i == 1 else (today + timedelta(days=i)).strftime("%d.%m"),
        }
        for i in range(7)
    ]
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "masters": masters,
            "services": services,
            "dates": dates,
        },
    )


@app.get("/api/slots")
async def api_slots(
    master_id: int = Query(...),
    service_id: int = Query(...),
    target_date: str = Query(..., alias="date", pattern=r"^\d{4}-\d{2}-\d{2}$"),
    session: AsyncSession = Depends(get_session),
):
    services = await get_all_services(session)
    service = next((s for s in services if s.id == service_id and s.id != BLOCK_SERVICE_ID), None)
    if not service:
        raise HTTPException(status_code=404, detail="Послугу не знайдено.")

    parsed_date = date.fromisoformat(target_date)
    existing = await get_master_appointments_for_date(session, master_id, parsed_date)
    slots = get_available_slots(parsed_date, WORK_START, WORK_END, service.duration, existing)
    return {"slots": slots}


@app.post("/api/book")
async def api_book(payload: WebBookingRequest, session: AsyncSession = Depends(get_session)):
    clean_phone = normalize_phone(payload.phone)
    if not clean_phone:
        raise HTTPException(status_code=400, detail="Введіть коректний номер телефону (9–15 цифр).")

    masters = await get_active_masters(session)
    master = next((m for m in masters if m.id == payload.master_id), None)
    if not master:
        raise HTTPException(status_code=404, detail="Майстра не знайдено.")

    services = await get_all_services(session)
    service = next((s for s in services if s.id == payload.service_id and s.id != BLOCK_SERVICE_ID), None)
    if not service:
        raise HTTPException(status_code=404, detail="Послугу не знайдено.")

    try:
        dt_start = KYIV_TZ.localize(datetime.strptime(f"{payload.date} {payload.time}", "%Y-%m-%d %H:%M"))
    except ValueError:
        raise HTTPException(status_code=400, detail="Некоректна дата або час.")

    if dt_start <= datetime.now(KYIV_TZ):
        raise HTTPException(status_code=400, detail="Обраний час уже минув.")

    if not await check_slot_available(session, master.id, dt_start, duration_mins=service.duration):
        raise HTTPException(status_code=409, detail="На жаль, цей час щойно зайняли. Оберіть інший слот.")

    clean_name = payload.name.strip()
    synthetic_tg_id = _web_tg_id_from_phone(clean_phone)
    await get_or_create_user(session, synthetic_tg_id, clean_name, phone=clean_phone)
    appt = await create_appointment(
        session,
        synthetic_tg_id,
        master.id,
        service.id,
        dt_start,
        fallback_name=clean_name,
    )

    time_label = dt_start.strftime("%d.%m о %H:%M")
    alert_text = (
        f"<b>Новий запис із САЙТУ</b>\n"
        f"Клієнт: {html.escape(clean_name)}\n"
        f"Телефон: <code>{html.escape(clean_phone)}</code>\n"
        f"Послуга: {html.escape(service.name)} ({service.price} грн)\n"
        f"Час: <b>{time_label}</b>\n"
        f"Майстер: {html.escape(master.name)}"
    )
    admin_ids = await get_all_admin_tg_ids(session)
    recipients = list(admin_ids)
    if master.tg_id and master.tg_id not in recipients:
        recipients.append(master.tg_id)
    await _notify_telegram(recipients, alert_text)

    return {
        "ok": True,
        "appointment_id": appt.id,
        "master": master.name,
        "service": service.name,
        "price": service.price,
        "datetime": dt_start.strftime("%d.%m.%Y о %H:%M"),
    }


@app.get("/health")
async def health():
    return {"status": "ok"}

from fastapi.responses import PlainTextResponse, Response


@app.get("/robots.txt", response_class=PlainTextResponse)
async def robots():
    return (
        "User-agent: *\n"
        "Allow: /\n"
        "Sitemap: https://fangbarbershop.pp.ua/sitemap.xml\n"
    )


@app.get("/sitemap.xml")
async def sitemap():
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url>
    <loc>https://fangbarbershop.pp.ua/</loc>
  </url>
</urlset>"""
    return Response(content=xml, media_type="application/xml")
