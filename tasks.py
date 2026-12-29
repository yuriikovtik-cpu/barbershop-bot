import html
import logging
from datetime import datetime, timedelta
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from database import async_session_maker
from utils import KYIV_TZ, to_kyiv

logger = logging.getLogger(__name__)
scheduler = AsyncIOScheduler(timezone="Europe/Kyiv")


def cancel_appointment_reminders(appt_id: int) -> None:
    for job_id in (f"reminder_{appt_id}", f"reminder_24h_{appt_id}"):
        if scheduler.get_job(job_id):
            scheduler.remove_job(job_id)


def schedule_appointment_reminders(
    bot: Bot,
    appt_id: int,
    user_tg_id: int,
    start_dt: datetime,
    master_name: str,
) -> None:
    cancel_appointment_reminders(appt_id)
    local_dt = to_kyiv(start_dt)
    now = datetime.now(KYIV_TZ)

    rem_24h = local_dt - timedelta(hours=24)
    if rem_24h > now:
        scheduler.add_job(
            send_reminder,
            trigger="date",
            run_date=rem_24h,
            kwargs={
                "bot": bot,
                "user_tg_id": user_tg_id,
                "time_str": local_dt.strftime("%d.%m о %H:%M"),
                "master_name": master_name,
            },
            id=f"reminder_24h_{appt_id}",
            replace_existing=True,
        )

    rem_2h = local_dt - timedelta(hours=2)
    if rem_2h > now:
        scheduler.add_job(
            send_reminder,
            trigger="date",
            run_date=rem_2h,
            kwargs={
                "bot": bot,
                "user_tg_id": user_tg_id,
                "time_str": local_dt.strftime("%H:%M"),
                "master_name": master_name,
            },
            id=f"reminder_{appt_id}",
            replace_existing=True,
        )


async def send_reminder(bot: Bot, user_tg_id: int, time_str: str, master_name: str):
    try:
        msg = (
            f"<b>Нагадування!</b>\n\n"
            f"Ви записані до майстра <b>{html.escape(master_name)}</b> на <b>{html.escape(time_str)}</b>."
        )
        await bot.send_message(chat_id=user_tg_id, text=msg, parse_mode="HTML")
    except Exception as e:
        logger.warning("Помилка відправки нагадування %s: %s", user_tg_id, e)


async def auto_finalize_master(bot: Bot, master_id: int):
    async with async_session_maker() as session:
        from crud import get_future_appointments_for_master, admin_cancel_appointment, get_free_masters_for_time

        future_appts = await get_future_appointments_for_master(session, master_id)
        for appt in future_appts:
            cancelled_appt = await admin_cancel_appointment(session, appt.id)
            if not cancelled_appt:
                continue

            cancel_appointment_reminders(cancelled_appt.id)
            duration = cancelled_appt.service.duration if cancelled_appt.service else 60
            free_masters = await get_free_masters_for_time(
                session, cancelled_appt.datetime_start, master_id, duration_mins=duration
            )
            local_time = to_kyiv(cancelled_appt.datetime_start)
            safe_master = html.escape(cancelled_appt.master.name)

            if free_masters:
                msg = (
                    f"Майстер <b>{safe_master}</b> більше не працює.\n"
                    f"Ваш запис на {local_time.strftime('%d.%m о %H:%M')} скасовано.\n\n"
                    f"Але на цей час є вільні майстри! Бажаєте перезаписатися?"
                )
                kb_b = [
                    [
                        InlineKeyboardButton(
                            text=f"До {m.name} ({local_time.strftime('%H:%M')})",
                            callback_data=f"rebook_{cancelled_appt.id}_{m.id}",
                        )
                    ]
                    for m in free_masters
                ]
                kb_b.append([InlineKeyboardButton(text="Обрати інший час", callback_data="rebook_new")])
            else:
                msg = (
                    f"Майстер <b>{safe_master}</b> більше не працює.\n"
                    f"На жаль, на {local_time.strftime('%d.%m о %H:%M')} немає вільних майстрів."
                )
                kb_b = [[InlineKeyboardButton(text="Обрати новий час", callback_data="rebook_new")]]

            try:
                await bot.send_message(
                    chat_id=cancelled_appt.user.tg_id,
                    text=msg,
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_b),
                    parse_mode="HTML",
                )
            except Exception as e:
                logger.warning("Failed to notify user %s: %s", cancelled_appt.user.tg_id, e)
