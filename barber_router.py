from datetime import datetime, timedelta
from aiogram import Router, F
from aiogram.types import Message, ReplyKeyboardMarkup, KeyboardButton
from aiogram.filters import Command
from sqlalchemy.ext.asyncio import AsyncSession

from filters import IsBarber
from crud import BLOCK_SERVICE_ID, get_master_by_tg_id, get_barber_appointments
from utils import KYIV_TZ, escape_html, to_kyiv

barber_router = Router()
barber_router.message.filter(IsBarber())
barber_router.callback_query.filter(IsBarber())

barber_main_kb = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="Мій розклад на сьогодні"), KeyboardButton(text="Розклад на завтра")],
        [KeyboardButton(text="🗓 Найближчі записи")],
        [KeyboardButton(text="Режим клієнта")],
    ],
    resize_keyboard=True,
    is_persistent=True,
)


def _format_barber_appointments(appts: list, include_date: bool = False) -> list[str]:
    lines: list[str] = []
    for a in appts:
        loc = to_kyiv(a.datetime_start)
        time_label = loc.strftime("%d.%m о %H:%M") if include_date else loc.strftime("%H:%M")
        if a.service_id == BLOCK_SERVICE_ID:
            lines.append(f"<b>{time_label}</b> — Заблокований час")
        else:
            phone = escape_html(a.user.phone, "без телефону")
            lines.append(
                f"<b>{time_label}</b> — {escape_html(a.service.name)}\n"
                f"{escape_html(a.user.name)} (<code>{phone}</code>)"
            )
    return lines


@barber_router.message(Command("barber"))
@barber_router.message(F.text == "Режим барбера")
async def cmd_barber_mode(message: Message, session: AsyncSession):
    master = await get_master_by_tg_id(session, message.from_user.id)
    if not master:
        return await message.answer("Ваш акаунт не прив'язано до активного профілю майстра.")
    await message.answer(
        f"<b>Кабінет барбера ({escape_html(master.name)})</b>\nОберіть дію:",
        reply_markup=barber_main_kb,
        parse_mode="HTML",
    )


@barber_router.message(F.text == "Мій розклад на сьогодні")
async def barber_today_schedule(message: Message, session: AsyncSession):
    master = await get_master_by_tg_id(session, message.from_user.id)
    if not master:
        return await message.answer("Профіль майстра не знайдено.")
    today = datetime.now(KYIV_TZ).date()
    appts = await get_barber_appointments(session, master.id, target_date=today)

    if not appts:
        return await message.answer("На сьогодні у вас записів немає.")

    lines = [f"<b>Ваш розклад на сьогодні ({today.strftime('%d.%m')}):</b>"] + _format_barber_appointments(appts)
    await message.answer("\n\n".join(lines), parse_mode="HTML")


@barber_router.message(F.text == "Розклад на завтра")
async def barber_tomorrow_schedule(message: Message, session: AsyncSession):
    master = await get_master_by_tg_id(session, message.from_user.id)
    if not master:
        return await message.answer("Профіль майстра не знайдено.")
    tomorrow = datetime.now(KYIV_TZ).date() + timedelta(days=1)
    appts = await get_barber_appointments(session, master.id, target_date=tomorrow)

    if not appts:
        return await message.answer(f"На завтра ({tomorrow.strftime('%d.%m')}) записів немає.")

    lines = [f"<b>Ваш розклад на завтра ({tomorrow.strftime('%d.%m')}):</b>"] + _format_barber_appointments(appts)
    await message.answer("\n\n".join(lines), parse_mode="HTML")


@barber_router.message(F.text == "🗓 Найближчі записи")
async def barber_upcoming_schedule(message: Message, session: AsyncSession):
    master = await get_master_by_tg_id(session, message.from_user.id)
    if not master:
        return await message.answer("Профіль майстра не знайдено.")
    appts = await get_barber_appointments(session, master.id, target_date=None)

    if not appts:
        return await message.answer("Найближчих записів немає.")

    lines = ["<b>Ваші найближчі записи:</b>"] + _format_barber_appointments(appts[:15], include_date=True)
    await message.answer("\n\n".join(lines), parse_mode="HTML")
