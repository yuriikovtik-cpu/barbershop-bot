from datetime import datetime, timedelta
from aiogram import Router, F, Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ReplyKeyboardMarkup,
    KeyboardButton,
)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State
from aiogram.filters import Command, CommandStart, CommandObject, StateFilter
from sqlalchemy import select
from sqlalchemy.orm import joinedload
from sqlalchemy.ext.asyncio import AsyncSession

from models import Appointment
from crud import (
    BLOCK_SERVICE_ID,
    get_or_create_user,
    get_all_admin_tg_ids,
    get_active_masters,
    get_all_services,
    get_master_appointments_for_date,
    create_appointment,
    get_active_user_appointments,
    cancel_appointment_in_db,
    get_user_history,
    get_free_masters_for_time,
    use_invite_token,
    check_slot_available,
)
from utils import KYIV_TZ, escape_html, get_available_slots, normalize_phone, to_kyiv
from tasks import cancel_appointment_reminders, schedule_appointment_reminders
from barber_router import barber_main_kb

router = Router()
WEEKDAYS_UA = {0: "Пн", 1: "Вв", 2: "Ср", 3: "Чт", 4: "Пт", 5: "Сб", 6: "Нд"}


async def _notify_admins(bot: Bot, session: AsyncSession, text: str) -> list[int]:
    admin_ids = await get_all_admin_tg_ids(session)
    for aid in admin_ids:
        try:
            await bot.send_message(chat_id=aid, text=text, parse_mode="HTML")
        except Exception:
            pass
    return admin_ids


def get_dates_keyboard() -> InlineKeyboardMarkup:
    today = datetime.now(KYIV_TZ).date()
    buttons = []
    for i in range(7):
        d = today + timedelta(days=i)
        btn_text = (
            f"Сьогодні ({d.strftime('%d.%m')})"
            if i == 0
            else f"Завтра ({d.strftime('%d.%m')})"
            if i == 1
            else f"{WEEKDAYS_UA[d.weekday()]} ({d.strftime('%d.%m')})"
        )
        buttons.append(InlineKeyboardButton(text=btn_text, callback_data=f"date_{d}"))
    kb_layout = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    kb_layout.append([InlineKeyboardButton(text="🔙 Назад до послуг", callback_data="back_to_service")])
    return InlineKeyboardMarkup(inline_keyboard=kb_layout)


main_menu_kb = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="Записатися"), KeyboardButton(text="Мої записи")],
        [KeyboardButton(text="Інформація про майстрів")],
        [KeyboardButton(text="Історія візитів"), KeyboardButton(text="Допомога")],
    ],
    resize_keyboard=True,
    is_persistent=True,
)


class BookingFlow(StatesGroup):
    choosing_master = State()
    choosing_service = State()
    choosing_date = State()
    choosing_time = State()
    asking_name = State()
    sharing_phone = State()


async def _show_services_for_master(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    master_id: int,
) -> None:
    masters = await get_active_masters(session)
    master = next((m for m in masters if m.id == master_id), None)
    if not master:
        await state.clear()
        return await callback.message.edit_text("На жаль, цього майстра більше немає в списку.")

    services = [s for s in await get_all_services(session) if s.id != BLOCK_SERVICE_ID]
    if not services:
        await state.clear()
        return await callback.message.edit_text("На жаль, список послуг поки порожній.")

    await state.update_data(master_id=master.id, master_name=master.name)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"{s.name} ({s.price} грн)", callback_data=f"service_{s.id}_{s.duration}")]
            for s in services
        ]
        + [[InlineKeyboardButton(text="🔙 Назад", callback_data="back_to_master")]]
    )
    await callback.message.edit_text(f"Майстер: <b>{escape_html(master.name)}</b>\nОберіть послугу:", reply_markup=kb, parse_mode="HTML")
    await state.set_state(BookingFlow.choosing_service)


@router.message(Command("cancel"))
@router.message(F.text.casefold() == "скасувати", StateFilter(BookingFlow))
async def cmd_cancel_any(message: Message, state: FSMContext):
    current = await state.get_state()
    await state.clear()
    if current:
        await message.answer("Дію скасовано. Повертаю в головне меню.", reply_markup=main_menu_kb)
    else:
        await message.answer("Немає активної дії для скасування.", reply_markup=main_menu_kb)


@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, state: FSMContext, session: AsyncSession):
    await state.clear()
    # Якщо перехід за інвайт-посиланням (?start=inv_...)
    if command.args and command.args.startswith("inv_"):
        token = command.args[4:]
        ok, info = await use_invite_token(
            session, token, message.from_user.id, message.from_user.full_name, message.from_user.username
        )
        if not ok:
            return await message.answer(f"{escape_html(info)}", reply_markup=main_menu_kb)

        if info == "admin":
            from admin_router import admin_main_kb
            return await message.answer(
                "<b>Вам надано права адміністратора.</b>",
                reply_markup=admin_main_kb,
                parse_mode="HTML",
            )
        return await message.answer(
            f"<b>Вам надано права майстра: {escape_html(info)}.</b>\n"
            f"Тепер ви отримуватимете сповіщення про записи клієнтів і можете переглядати свій графік.",
            reply_markup=barber_main_kb,
            parse_mode="HTML",
        )

    await get_or_create_user(
        session, message.from_user.id, message.from_user.full_name, username=message.from_user.username
    )
    safe_name = escape_html(message.from_user.first_name)
    await message.answer(f"Вітаю, {safe_name}!\n\nЦе бот барбершопу.\nОберіть дію:", reply_markup=main_menu_kb)


@router.message(F.text == "Режим клієнта")
async def switch_to_client_mode(message: Message, state: FSMContext, session: AsyncSession):
    await state.clear()
    await get_or_create_user(
        session, message.from_user.id, message.from_user.full_name, username=message.from_user.username
    )
    await message.answer("Режим клієнта активовано.", reply_markup=main_menu_kb)


# --- ПІДТВЕРДЖЕННЯ ІНВАЙТУ ЗА @USERNAME ---
@router.callback_query(F.data.startswith("accept_invite_"))
async def accept_invite_callback(callback: CallbackQuery, session: AsyncSession):
    token = callback.data.split("accept_invite_", 1)[1]
    ok, info = await use_invite_token(
        session, token, callback.from_user.id, callback.from_user.full_name, callback.from_user.username
    )
    await callback.answer()
    if not ok:
        return await callback.message.edit_text(f"{escape_html(info)}")

    try:
        await callback.message.delete()
    except TelegramBadRequest:
        pass
    if info == "admin":
        from admin_router import admin_main_kb
        await callback.message.answer(
            "<b>Запрошення прийнято.</b> Вам надано права адміністратора.",
            reply_markup=admin_main_kb,
            parse_mode="HTML",
        )
    else:
        await callback.message.answer(
            f"<b>Запрошення прийнято.</b> Вам надано права майстра: <b>{escape_html(info)}</b>.",
            reply_markup=barber_main_kb,
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("decline_invite_"))
async def decline_invite_callback(callback: CallbackQuery):
    await callback.answer("Відхилено")
    await callback.message.edit_text("Запрошення відхилено.")


@router.message(Command("help"))
@router.message(F.text == "Допомога")
async def cmd_help(message: Message):
    text = (
        "<b>Довідка</b>\n\n"
        "м. Івано-Франківськ, вул. Чорновола, 15\n"
        "+38 (099) 123-45-67\n\n"
        "<i>За 24 та 2 години до візиту бот надішле нагадування!</i>\n"
        "<i>Щоб скасувати поточний крок запису — напишіть /cancel.</i>"
    )
    await message.answer(text, reply_markup=main_menu_kb, parse_mode="HTML")


# --- ПРОЦЕС ЗАПИСУ ---
@router.message(F.text == "Записатися")
@router.callback_query(F.data == "rebook_new")
async def start_booking(event: Message | CallbackQuery, state: FSMContext, session: AsyncSession):
    if isinstance(event, CallbackQuery):
        await event.answer()
    masters = await get_active_masters(session)
    if not masters:
        msg = "На жаль, наразі немає доступних майстрів."
        return await event.answer(msg) if isinstance(event, Message) else await event.message.edit_text(msg)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=m.name, callback_data=f"master_{m.id}")] for m in masters]
    )
    if isinstance(event, Message):
        await event.answer("Оберіть майстра:", reply_markup=kb)
    else:
        await event.message.edit_text("Оберіть майстра:", reply_markup=kb)
    await state.set_state(BookingFlow.choosing_master)


@router.callback_query(BookingFlow.choosing_master, F.data.startswith("master_"))
async def process_master(callback: CallbackQuery, state: FSMContext, session: AsyncSession):
    await callback.answer()
    master_id = int(callback.data.split("_")[1])
    await _show_services_for_master(callback, state, session, master_id)


@router.callback_query(F.data == "back_to_master")
async def back_to_master(callback: CallbackQuery, state: FSMContext, session: AsyncSession):
    await start_booking(callback, state, session)


@router.callback_query(BookingFlow.choosing_service, F.data.startswith("service_"))
@router.callback_query(F.data == "back_to_date")
async def process_service(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    if callback.data.startswith("service_"):
        _, service_id, duration = callback.data.split("_")
        await state.update_data(service_id=int(service_id), duration=int(duration))
    await callback.message.edit_text("Оберіть день візиту:", reply_markup=get_dates_keyboard())
    await state.set_state(BookingFlow.choosing_date)


@router.callback_query(F.data == "back_to_service")
async def back_to_service(callback: CallbackQuery, state: FSMContext, session: AsyncSession):
    await callback.answer()
    data = await state.get_data()
    master_id = data.get("master_id")
    if not master_id:
        return await start_booking(callback, state, session)
    await _show_services_for_master(callback, state, session, master_id)


@router.callback_query(BookingFlow.choosing_date, F.data.startswith("date_"))
async def process_date(callback: CallbackQuery, state: FSMContext, session: AsyncSession):
    await callback.answer()
    date_str = callback.data.split("_")[1]
    target_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    await state.update_data(target_date=date_str)
    data = await state.get_data()
    existing = await get_master_appointments_for_date(session, data["master_id"], target_date)
    slots = get_available_slots(
        target_date,
        datetime.strptime("10:00", "%H:%M").time(),
        datetime.strptime("20:00", "%H:%M").time(),
        data["duration"],
        existing,
    )
    if not slots:
        return await callback.message.edit_text(
            "На цей день вікон немає.",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="🔙 Назад", callback_data="back_to_date")]]
            ),
        )
    buttons = [InlineKeyboardButton(text=s, callback_data=f"time_{s}") for s in slots]
    kb = InlineKeyboardMarkup(
        inline_keyboard=[buttons[i:i + 3] for i in range(0, len(buttons), 3)]
        + [[InlineKeyboardButton(text="🔙 Назад", callback_data="back_to_date")]]
    )
    await callback.message.edit_text("Оберіть вільний час:", reply_markup=kb)
    await state.set_state(BookingFlow.choosing_time)


@router.callback_query(BookingFlow.choosing_time, F.data.startswith("time_"))
async def process_time(callback: CallbackQuery, state: FSMContext, session: AsyncSession):
    time_str = callback.data.split("_")[1]
    data = await state.get_data()
    dt_start = KYIV_TZ.localize(datetime.strptime(f"{data['target_date']} {time_str}", "%Y-%m-%d %H:%M"))

    if not await check_slot_available(session, data["master_id"], dt_start, duration_mins=data["duration"]):
        return await callback.answer("На жаль, цей час щойно зайняли. Оберіть інший.", show_alert=True)

    await callback.answer()
    await state.update_data(datetime_start=dt_start)
    try:
        await callback.message.delete()
    except TelegramBadRequest:
        pass
    cancel_kb = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="Скасувати")]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )
    await callback.message.answer("Чудово! Введіть ваше ім'я:", reply_markup=cancel_kb)
    await state.set_state(BookingFlow.asking_name)


@router.message(BookingFlow.asking_name, F.text)
async def process_name(message: Message, state: FSMContext):
    name = message.text.strip()
    if len(name) < 2:
        return await message.answer("Ім'я занадто коротке. Введіть, будь ласка, ще раз:")
    await state.update_data(client_name=name)
    kb = ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Надіслати номер", request_contact=True)],
            [KeyboardButton(text="Скасувати")],
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
    )
    await message.answer("Останній крок: надішліть ваш номер телефону кнопкою нижче або введіть вручну.", reply_markup=kb)
    await state.set_state(BookingFlow.sharing_phone)


@router.message(BookingFlow.sharing_phone, F.contact | F.text)
async def process_phone(message: Message, state: FSMContext, session: AsyncSession, bot: Bot):
    raw_phone = message.contact.phone_number if message.contact else message.text
    phone = normalize_phone(raw_phone)
    if not phone:
        return await message.answer("Будь ласка, введіть коректний номер телефону (9–15 цифр) або скористайтеся кнопкою «Надіслати номер».")

    data = await state.get_data()
    if not await check_slot_available(session, data["master_id"], data["datetime_start"], duration_mins=data["duration"]):
        await state.clear()
        return await message.answer(
            "На жаль, обраний час щойно встиг зайняти інший клієнт. Натисніть «Записатися», щоб обрати інше вікно.",
            reply_markup=main_menu_kb,
        )

    client_name = data.get("client_name", message.from_user.full_name)
    await get_or_create_user(
        session, message.from_user.id, client_name, phone, username=message.from_user.username
    )

    appt = await create_appointment(
        session,
        message.from_user.id,
        data["master_id"],
        data["service_id"],
        data["datetime_start"],
        fallback_name=client_name,
        username=message.from_user.username,
    )

    schedule_appointment_reminders(bot, appt.id, message.from_user.id, data["datetime_start"], data["master_name"])

    services = await get_all_services(session)
    service_name = next((s.name for s in services if s.id == data["service_id"]), "Послуга")
    time_formatted = to_kyiv(data["datetime_start"]).strftime("%d.%m о %H:%M")

    admin_text = (
        f"<b>Новий запис</b>\n"
        f"Клієнт: {escape_html(client_name)}\n"
        f"Телефон: <code>{escape_html(phone)}</code>\n"
        f"Послуга: {escape_html(service_name)}\n"
        f"Час: <b>{time_formatted}</b>\n"
        f"Майстер: {escape_html(data['master_name'])}"
    )
    admin_ids = await _notify_admins(bot, session, admin_text)

    # Персональне сповіщення барберу (якщо його профіль прив'язано)
    masters = await get_active_masters(session)
    target_master = next((m for m in masters if m.id == data["master_id"]), None)
    if target_master and target_master.tg_id and target_master.tg_id not in admin_ids:
        try:
            await bot.send_message(
                chat_id=target_master.tg_id,
                text=(
                    f"<b>Новий запис до вас!</b>\n"
                    f"Клієнт: {escape_html(client_name)}\n"
                    f"Телефон: <code>{escape_html(phone)}</code>\n"
                    f"Послуга: {escape_html(service_name)}\n"
                    f"Час: <b>{time_formatted}</b>"
                ),
                parse_mode="HTML",
            )
        except Exception:
            pass

    await message.answer(
        f"Ви успішно записані, {escape_html(client_name)}!\n"
        f"Майстер: <b>{escape_html(data['master_name'])}</b>\n"
        f"Послуга: {escape_html(service_name)}\n"
        f"Чекаємо вас <b>{time_formatted}</b>.",
        reply_markup=main_menu_kb,
        parse_mode="HTML",
    )
    await state.clear()


# Кабінет клієнта
@router.message(F.text == "Мої записи")
async def my_appointments(message: Message, session: AsyncSession):
    appts = await get_active_user_appointments(session, message.from_user.id)
    if not appts:
        return await message.answer("У вас немає активних записів.")
    for a in appts:
        loc = to_kyiv(a.datetime_start)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="Скасувати", callback_data=f"cancel_{a.id}")]]
        )
        await message.answer(
            f"<b>{escape_html(a.service.name)}</b>\n"
            f"{loc.strftime('%d.%m.%Y о %H:%M')}\n"
            f"Майстер: {escape_html(a.master.name)}",
            reply_markup=kb,
            parse_mode="HTML",
        )


@router.message(F.text == "Історія візитів")
async def show_history(message: Message, session: AsyncSession):
    history = await get_user_history(session, message.from_user.id)
    if not history:
        return await message.answer("У вас ще немає історії візитів.")
    text = "<b>Ваша історія візитів:</b>\n\n"
    for a in history:
        loc = to_kyiv(a.datetime_start)
        text += (
            f"- <b>{escape_html(a.service.name)}</b>\n"
            f"   {loc.strftime('%d.%m.%Y о %H:%M')} — {escape_html(a.master.name)}\n\n"
        )
    await message.answer(text, parse_mode="HTML")


@router.callback_query(F.data.startswith("cancel_"))
async def cancel_appointment(callback: CallbackQuery, session: AsyncSession, bot: Bot):
    appt_id = int(callback.data.split("_")[1])
    appt = await cancel_appointment_in_db(session, appt_id, callback.from_user.id)
    if not appt:
        return await callback.answer("Запис уже скасовано або не знайдено.", show_alert=True)

    cancel_appointment_reminders(appt_id)
    await callback.answer("Запис скасовано")
    await callback.message.edit_text("Ваш запис скасовано.")

    loc = to_kyiv(appt.datetime_start)
    cancel_text = (
        f"<b>Клієнт скасував запис</b>\n"
        f"Клієнт: {escape_html(appt.user.name)}\n"
        f"Час: {loc.strftime('%d.%m о %H:%M')}\n"
        f"Майстер: {escape_html(appt.master.name)}"
    )
    admin_ids = await _notify_admins(bot, session, cancel_text)

    if appt.master.tg_id and appt.master.tg_id not in admin_ids:
        try:
            await bot.send_message(chat_id=appt.master.tg_id, text=cancel_text, parse_mode="HTML")
        except Exception:
            pass


# Інформація про майстрів
@router.message(F.text == "Інформація про майстрів")
async def show_masters_info_menu(message: Message, session: AsyncSession):
    masters = await get_active_masters(session)
    if not masters:
        return await message.answer("Немає інформації.")
    kb = [[InlineKeyboardButton(text=m.name, callback_data=f"info_master_{m.id}")] for m in masters] + [
        [InlineKeyboardButton(text="👥 Всі майстри", callback_data="info_master_all")]
    ]
    await message.answer(
        "Про кого з майстрів хочете дізнатися?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=kb),
    )


@router.callback_query(F.data == "info_master_back")
async def back_to_masters_info(callback: CallbackQuery, session: AsyncSession):
    await callback.answer()
    try:
        await callback.message.delete()
    except TelegramBadRequest:
        pass
    await show_masters_info_menu(callback.message, session)


@router.callback_query(F.data.startswith("info_master_"))
async def process_master_info(callback: CallbackQuery, session: AsyncSession):
    action = callback.data.split("_")[2]
    masters = await get_active_masters(session)
    if action == "all":
        selected = masters
    else:
        found = next((x for x in masters if x.id == int(action)), None)
        if not found:
            return await callback.answer("Майстра не знайдено.", show_alert=True)
        selected = [found]

    await callback.answer()
    try:
        await callback.message.delete()
    except TelegramBadRequest:
        pass
    back_kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔙 Назад", callback_data="info_master_back")]]
    )

    for i, m in enumerate(selected):
        caption = f"<b>{escape_html(m.name)}</b>\n\n{escape_html(m.description, 'Опис відсутній.')}"
        rm = back_kb if action != "all" or i == len(selected) - 1 else None
        if m.photo_id:
            await callback.message.answer_photo(photo=m.photo_id, caption=caption, parse_mode="HTML", reply_markup=rm)
        else:
            await callback.message.answer(caption, parse_mode="HTML", reply_markup=rm)


# Перезаписування
@router.callback_query(F.data.startswith("rebook_"))
async def rebook_same_time(callback: CallbackQuery, session: AsyncSession, bot: Bot):
    if callback.data == "rebook_new":
        return
    parts = callback.data.split("_")
    old_id, new_master_id = int(parts[1]), int(parts[2])
    old_appt = (
        await session.execute(
            select(Appointment)
            .options(joinedload(Appointment.service), joinedload(Appointment.user))
            .where(Appointment.id == old_id)
        )
    ).scalar_one_or_none()

    if not old_appt:
        return await callback.answer("Запис не знайдено.", show_alert=True)

    duration = old_appt.service.duration if old_appt.service else 60
    free = await get_free_masters_for_time(session, old_appt.datetime_start, old_appt.master_id, duration_mins=duration)
    if not any(m.id == new_master_id for m in free):
        await callback.answer("Час уже зайнято", show_alert=True)
        return await callback.message.edit_text(
            "Час вже зайнято.",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="Новий час", callback_data="rebook_new")]]
            ),
        )

    new_appt = await create_appointment(
        session,
        callback.from_user.id,
        new_master_id,
        old_appt.service_id,
        old_appt.datetime_start,
        fallback_name=callback.from_user.full_name,
        username=callback.from_user.username,
    )
    new_master = next((m for m in await get_active_masters(session) if m.id == new_master_id), None)
    if not new_master:
        return await callback.answer("Майстра не знайдено.", show_alert=True)

    loc = to_kyiv(new_appt.datetime_start)
    schedule_appointment_reminders(bot, new_appt.id, callback.from_user.id, new_appt.datetime_start, new_master.name)

    await callback.answer("Перезаписано!")
    await callback.message.edit_text(
        f"Перезаписано!\n\nМайстер: <b>{escape_html(new_master.name)}</b>\nЧас: <b>{loc.strftime('%d.%m.%Y о %H:%M')}</b>.",
        parse_mode="HTML",
    )

    rebook_text = (
        f"<b>Перезапис клієнта!</b>\n"
        f"Клієнт: {escape_html(old_appt.user.name)}\n"
        f"Послуга: {escape_html(old_appt.service.name)}\n"
        f"Час: <b>{loc.strftime('%d.%m о %H:%M')}</b>\n"
        f"Новий майстер: {escape_html(new_master.name)}"
    )
    admin_ids = await _notify_admins(bot, session, rebook_text)

    if new_master.tg_id and new_master.tg_id not in admin_ids:
        try:
            await bot.send_message(chat_id=new_master.tg_id, text=rebook_text, parse_mode="HTML")
        except Exception:
            pass
