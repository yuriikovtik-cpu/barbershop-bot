import html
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
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State
from sqlalchemy.ext.asyncio import AsyncSession

from filters import IsAdmin
from crud import (
    BLOCK_SERVICE_ID,
    get_all_appointments_for_date,
    get_active_masters,
    get_all_services,
    add_service_to_db,
    delete_service_from_db,
    get_master_appointments_for_date,
    create_appointment,
    admin_cancel_appointment,
    get_masters_statistics,
    clear_statistics_in_db,
    soft_delete_master_in_db,
    restore_master_in_db,
    add_master_to_db,
    get_free_masters_for_time,
    get_user_by_username,
    create_invite_token,
    check_slot_available,
)
from utils import KYIV_TZ, escape_html, get_available_slots, to_kyiv
from tasks import scheduler, auto_finalize_master, cancel_appointment_reminders

admin_router = Router()
admin_router.message.filter(IsAdmin())
admin_router.callback_query.filter(IsAdmin())

admin_main_kb = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="Записи на сьогодні"), KeyboardButton(text="Статистика")],
        [KeyboardButton(text="Заблокувати час"), KeyboardButton(text="Майстри")],
        [KeyboardButton(text="Послуги"), KeyboardButton(text="Додати адміна")],
        [KeyboardButton(text="Режим клієнта")],
    ],
    resize_keyboard=True,
    is_persistent=True,
)

admin_cancel_inline_kb = InlineKeyboardMarkup(
    inline_keyboard=[[InlineKeyboardButton(text="✖️ Скасувати дію", callback_data="admin_fsm_cancel")]]
)


class AdminBlockFlow(StatesGroup):
    choosing_master = State()
    choosing_date = State()
    choosing_time = State()


class AdminMasterFlow(StatesGroup):
    waiting_for_name = State()
    waiting_for_photo = State()
    waiting_for_description = State()


class AdminInviteFlow(StatesGroup):
    waiting_for_username = State()


class AdminServiceFlow(StatesGroup):
    waiting_for_name = State()
    waiting_for_price = State()
    waiting_for_duration = State()


@admin_router.message(Command("admin"))
async def cmd_admin_mode(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("<b>Режим адміністратора увімкнено.</b>", reply_markup=admin_main_kb, parse_mode="HTML")


@admin_router.callback_query(F.data == "admin_fsm_cancel")
async def admin_fsm_cancel_cb(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.answer("Скасовано")
    try:
        await callback.message.edit_text("Дію скасовано.")
    except TelegramBadRequest:
        pass


@admin_router.message(Command("cancel"), StateFilter(AdminBlockFlow, AdminMasterFlow, AdminInviteFlow, AdminServiceFlow))
@admin_router.message(F.text.casefold() == "скасувати", StateFilter(AdminBlockFlow, AdminMasterFlow, AdminInviteFlow, AdminServiceFlow))
async def admin_fsm_cancel_msg(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Дію скасовано.", reply_markup=admin_main_kb)


# --- ПОСЛУГИ (ПЕРЕГЛЯД, ДОДАВАННЯ, ВИДАЛЕННЯ) ---
@admin_router.message(F.text == "Послуги")
async def manage_services(message: Message, session: AsyncSession):
    services = [s for s in await get_all_services(session) if s.id != BLOCK_SERVICE_ID]
    kb = [
        [
            InlineKeyboardButton(
                text=f"Видалити: {s.name} ({s.price} грн / {s.duration} хв)",
                callback_data=f"del_service_{s.id}",
            )
        ]
        for s in services
    ] + [[InlineKeyboardButton(text="➕ Додати послугу", callback_data="add_service")]]
    text = "<b>Керування послугами</b>"
    if not services:
        text += "\n<i>Список послуг поки порожній.</i>"
    await message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=kb), parse_mode="HTML")


@admin_router.callback_query(F.data == "add_service")
async def add_service_start(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await callback.message.edit_text("Введіть назву послуги (наприклад, <code>Стрижка бороди</code>):", reply_markup=admin_cancel_inline_kb, parse_mode="HTML")
    await state.set_state(AdminServiceFlow.waiting_for_name)


@admin_router.message(AdminServiceFlow.waiting_for_name, F.text)
async def add_service_name(message: Message, state: FSMContext):
    name = message.text.strip()
    if len(name) < 2:
        return await message.answer("Назва занадто коротка. Спробуйте ще раз:", reply_markup=admin_cancel_inline_kb)
    await state.update_data(service_name=name)
    await message.answer("Введіть ціну в грн (лише число, наприклад <code>450</code>):", reply_markup=admin_cancel_inline_kb, parse_mode="HTML")
    await state.set_state(AdminServiceFlow.waiting_for_price)


@admin_router.message(AdminServiceFlow.waiting_for_price, F.text)
async def add_service_price(message: Message, state: FSMContext):
    raw = message.text.strip()
    if not raw.isdigit() or int(raw) <= 0:
        return await message.answer("Введіть додатне ціле число (грн):", reply_markup=admin_cancel_inline_kb)
    await state.update_data(service_price=int(raw))
    await message.answer("Введіть тривалість у хвилинах (наприклад <code>30</code>, <code>45</code> або <code>60</code>):", reply_markup=admin_cancel_inline_kb, parse_mode="HTML")
    await state.set_state(AdminServiceFlow.waiting_for_duration)


@admin_router.message(AdminServiceFlow.waiting_for_duration, F.text)
async def add_service_duration(message: Message, state: FSMContext, session: AsyncSession):
    raw = message.text.strip()
    if not raw.isdigit() or int(raw) < 10 or int(raw) > 480:
        return await message.answer("Введіть тривалість від 10 до 480 хвилин:", reply_markup=admin_cancel_inline_kb)
    d = await state.get_data()
    service = await add_service_to_db(session, d["service_name"], d["service_price"], int(raw))
    await message.answer(
        f"Послугу <b>{escape_html(service.name)}</b> ({service.price} грн / {service.duration} хв) додано!",
        reply_markup=admin_main_kb,
        parse_mode="HTML",
    )
    await state.clear()


@admin_router.callback_query(F.data.startswith("del_service_"))
async def del_service_cb(callback: CallbackQuery, session: AsyncSession):
    service_id = int(callback.data.split("_")[2])
    ok, msg = await delete_service_from_db(session, service_id)
    await callback.answer(msg, show_alert=not ok)
    if ok:
        try:
            await callback.message.edit_text(escape_html(msg), parse_mode="HTML")
        except TelegramBadRequest:
            pass


# --- ЗАПРОШЕННЯ АДМІНА ТА БАРБЕРА (DEEP LINK + @USERNAME) ---
@admin_router.message(F.text == "Додати адміна")
async def invite_admin_menu(message: Message):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Одноразове посилання (24 год)", callback_data="inv_link_admin_0")],
        [InlineKeyboardButton(text="Запросити за @username", callback_data="inv_user_admin_0")],
    ])
    await message.answer("Як ви хочете додати нового адміністратора?", reply_markup=kb)


@admin_router.callback_query(F.data == "inv_pick_barber")
async def invite_barber_pick_master(callback: CallbackQuery, session: AsyncSession):
    masters = await get_active_masters(session)
    if not masters:
        return await callback.answer("Спочатку створіть профіль майстра.", show_alert=True)
    kb = [
        [
            InlineKeyboardButton(
                text=f"{'[TG]' if m.tg_id else '[вільний]'} {m.name}",
                callback_data=f"inv_barber_m_{m.id}",
            )
        ]
        for m in masters
    ]
    await callback.answer()
    await callback.message.edit_text(
        "Оберіть профіль майстра для прив'язки акаунту:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=kb),
    )


@admin_router.callback_query(F.data.startswith("inv_barber_m_"))
async def invite_barber_method(callback: CallbackQuery):
    master_id = int(callback.data.split("_")[3])
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Одноразове посилання (24 год)", callback_data=f"inv_link_barber_{master_id}")],
        [InlineKeyboardButton(text="Запросити за @username", callback_data=f"inv_user_barber_{master_id}")],
    ])
    await callback.answer()
    await callback.message.edit_text("Оберіть спосіб запрошення барбера:", reply_markup=kb)


@admin_router.callback_query(F.data.startswith("inv_link_"))
async def generate_invite_link(callback: CallbackQuery, session: AsyncSession, bot: Bot):
    parts = callback.data.split("_")
    role = parts[2]
    master_id = int(parts[3]) if int(parts[3]) != 0 else None

    token = await create_invite_token(session, role=role, master_id=master_id, ttl_hours=24)
    bot_info = await bot.get_me()
    link = f"https://t.me/{bot_info.username}?start=inv_{token}"

    role_label = "адміністратора" if role == "admin" else "барбера"
    await callback.answer()
    await callback.message.edit_text(
        f"<b>Одноразове посилання для {role_label} (діє 24 години):</b>\n\n"
        f"<code>{link}</code>\n\n"
        f"Перешліть це посилання людині. Щойно вона перейде за ним і натисне <b>Start</b>, доступ активується автоматично.",
        parse_mode="HTML",
    )


@admin_router.callback_query(F.data.startswith("inv_user_"))
async def ask_invite_username(callback: CallbackQuery, state: FSMContext):
    parts = callback.data.split("_")
    role = parts[2]
    master_id = int(parts[3]) if int(parts[3]) != 0 else None

    await state.update_data(invite_role=role, invite_master_id=master_id)
    await state.set_state(AdminInviteFlow.waiting_for_username)
    await callback.answer()
    await callback.message.edit_text(
        "Введіть <b>@username</b> користувача (наприклад, <code>@ivan_barber</code>):\n\n"
        "<i>Примітка: користувач уже має хоча б раз натиснути /start у цьому боті.</i>",
        reply_markup=admin_cancel_inline_kb,
        parse_mode="HTML",
    )


@admin_router.message(AdminInviteFlow.waiting_for_username, F.text)
async def process_invite_username(message: Message, state: FSMContext, session: AsyncSession, bot: Bot):
    raw_username = message.text.strip()
    if len(raw_username.lstrip("@")) < 3 or " " in raw_username:
        return await message.answer(
            "Схоже на некоректний <code>@username</code>. Спробуйте ще раз або натисніть «Скасувати дію».",
            reply_markup=admin_cancel_inline_kb,
            parse_mode="HTML",
        )

    target_user = await get_user_by_username(session, raw_username)
    if not target_user:
        return await message.answer(
            "Користувача з таким <code>@username</code> не знайдено в базі бота.\n"
            "Попросіть його спочатку відкрити бота та натиснути <b>/start</b>, або скористайтеся одноразовим посиланням.",
            reply_markup=admin_cancel_inline_kb,
            parse_mode="HTML",
        )

    data = await state.get_data()
    role = data["invite_role"]
    master_id = data["invite_master_id"]
    token = await create_invite_token(
        session,
        role=role,
        master_id=master_id,
        target_tg_id=target_user.tg_id,
        ttl_hours=24,
    )

    if role == "admin":
        invite_text = "Вас запрошують стати <b>адміністратором</b> бота барбершопу. Підтверджуєте?"
    else:
        masters = await get_active_masters(session)
        m_name = next((m.name for m in masters if m.id == master_id), "Майстер")
        invite_text = f"Вас запрошують стати барбером <b>{escape_html(m_name)}</b>. Підтверджуєте?"

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Підтвердити", callback_data=f"accept_invite_{token}")],
        [InlineKeyboardButton(text="Відхилити", callback_data=f"decline_invite_{token}")],
    ])

    try:
        await bot.send_message(chat_id=target_user.tg_id, text=invite_text, reply_markup=kb, parse_mode="HTML")
        await message.answer(
            f"Запит на підтвердження надіслано користувачу <b>@{escape_html(target_user.username)}</b>!",
            reply_markup=admin_main_kb,
            parse_mode="HTML",
        )
    except Exception:
        await message.answer(
            "Не вдалося надіслати повідомлення (можливо, користувач заблокував бота). Спробуйте через одноразове посилання.",
            reply_markup=admin_main_kb,
        )

    await state.clear()


# Статистика
@admin_router.message(F.text == "Статистика")
async def show_statistics(message: Message, session: AsyncSession):
    stats = await get_masters_statistics(session)
    text = "<b>Статистика майстрів:</b>\n\n" + (
        "\n".join([f"<b>{escape_html(n)}</b>: {t} кл." for n, t in stats]) if stats else "Записів немає."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🧹 Очистити", callback_data="clear_stats")]])
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@admin_router.callback_query(F.data == "clear_stats")
async def clear_statistics(callback: CallbackQuery, session: AsyncSession):
    await clear_statistics_in_db(session)
    await callback.answer("Статистику очищено")
    try:
        await callback.message.edit_text("Статистику очищено.")
    except TelegramBadRequest:
        pass


# Записи на сьогодні та скасування
@admin_router.message(F.text == "Записи на сьогодні")
async def show_today(message: Message, session: AsyncSession):
    today = datetime.now(KYIV_TZ).date()
    appts = await get_all_appointments_for_date(session, today)
    if not appts:
        return await message.answer("На сьогодні записів немає.")
    for a in appts:
        loc = to_kyiv(a.datetime_start)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="Скасувати", callback_data=f"admin_cancel_{a.id}")]]
        )
        if a.service_id == BLOCK_SERVICE_ID:
            text = f"<b>{loc.strftime('%H:%M')}</b> | {escape_html(a.master.name)}\n<i>Заблокований час</i>"
        else:
            phone = escape_html(a.user.phone, "без телефону")
            text = (
                f"<b>{loc.strftime('%H:%M')}</b> | {escape_html(a.master.name)}\n"
                f"{escape_html(a.user.name)} - <code>{phone}</code>\n"
                f"{escape_html(a.service.name)}"
            )
        await message.answer(text, reply_markup=kb, parse_mode="HTML")


@admin_router.callback_query(F.data.startswith("admin_cancel_"))
async def process_admin_cancel(callback: CallbackQuery, session: AsyncSession, bot: Bot):
    appt_id = int(callback.data.split("_")[2])
    appt = await admin_cancel_appointment(session, appt_id)
    if not appt:
        return await callback.answer("Запис уже скасовано або не знайдено.", show_alert=True)

    cancel_appointment_reminders(appt_id)
    try:
        await callback.message.edit_text(
            f"{callback.message.html_text}\n\n<b>СКАСОВАНО</b>",
            reply_markup=None,
            parse_mode="HTML",
        )
    except TelegramBadRequest:
        pass

    loc = to_kyiv(appt.datetime_start)
    if appt.service_id != BLOCK_SERVICE_ID:
        duration = appt.service.duration if appt.service else 60
        free = await get_free_masters_for_time(session, appt.datetime_start, appt.master_id, duration_mins=duration)
        safe_master = escape_html(appt.master.name)
        if free:
            kb = [
                [InlineKeyboardButton(text=f"До {m.name}", callback_data=f"rebook_{appt.id}_{m.id}")]
                for m in free
            ] + [[InlineKeyboardButton(text="🔄 Інший час", callback_data="rebook_new")]]
            msg = f"Ваш запис до <b>{safe_master}</b> на {loc.strftime('%d.%m о %H:%M')} скасовано.\nАле є вільні майстри! Перезаписатися?"
        else:
            kb = [[InlineKeyboardButton(text="Новий час", callback_data="rebook_new")]]
            msg = f"Ваш запис до <b>{safe_master}</b> на {loc.strftime('%d.%m о %H:%M')} скасовано."
        try:
            await bot.send_message(
                chat_id=appt.user.tg_id,
                text=msg,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=kb),
                parse_mode="HTML",
            )
        except Exception:
            pass

        # Сповіщення барберу
        if appt.master.tg_id:
            try:
                await bot.send_message(
                    chat_id=appt.master.tg_id,
                    text=(
                        f"<b>Адміністратор скасував запис</b>\n"
                        f"Клієнт: {escape_html(appt.user.name)}\n"
                        f"Час: <b>{loc.strftime('%d.%m о %H:%M')}</b>\n"
                        f"Послуга: {escape_html(appt.service.name)}"
                    ),
                    parse_mode="HTML",
                )
            except Exception:
                pass

    await callback.answer("Скасовано!")


# Майстри (видалення і додавання)
@admin_router.message(F.text == "Майстри")
async def manage_masters(message: Message, session: AsyncSession):
    masters = await get_active_masters(session)
    kb = [
        [
            InlineKeyboardButton(
                text=f"Видалити: {m.name} {'(TG)' if m.tg_id else ''}".strip(),
                callback_data=f"del_master_{m.id}",
            )
        ]
        for m in masters
    ] + [
        [InlineKeyboardButton(text="Запросити / прив'язати барбера", callback_data="inv_pick_barber")],
        [InlineKeyboardButton(text="Додати нового", callback_data="add_master")],
    ]
    await message.answer(
        "<b>Керування майстрами</b>\n<i>(TG — акаунт барбера прив'язано)</i>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=kb),
        parse_mode="HTML",
    )


@admin_router.callback_query(F.data == "add_master")
async def add_m_start(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await callback.message.edit_text("Введіть ім'я майстра:", reply_markup=admin_cancel_inline_kb)
    await state.set_state(AdminMasterFlow.waiting_for_name)


@admin_router.message(AdminMasterFlow.waiting_for_name, F.text)
async def add_m_name(message: Message, state: FSMContext):
    name = message.text.strip()
    if len(name) < 2:
        return await message.answer("Ім'я занадто коротке. Спробуйте ще раз:", reply_markup=admin_cancel_inline_kb)
    await state.update_data(master_name=name)
    await message.answer("Надішліть фото майстра (як зображення, не файлом):", reply_markup=admin_cancel_inline_kb)
    await state.set_state(AdminMasterFlow.waiting_for_photo)


@admin_router.message(AdminMasterFlow.waiting_for_photo, F.photo)
async def add_m_photo(message: Message, state: FSMContext):
    await state.update_data(photo_id=message.photo[-1].file_id)
    await message.answer("Введіть опис майстра:", reply_markup=admin_cancel_inline_kb)
    await state.set_state(AdminMasterFlow.waiting_for_description)


@admin_router.message(AdminMasterFlow.waiting_for_photo)
async def add_m_photo_invalid(message: Message):
    await message.answer("Будь ласка, надішліть саме фото (зображення).", reply_markup=admin_cancel_inline_kb)


@admin_router.message(AdminMasterFlow.waiting_for_description, F.text)
async def add_m_desc(message: Message, state: FSMContext, session: AsyncSession):
    d = await state.get_data()
    await add_master_to_db(session, d["master_name"], d["photo_id"], message.text.strip())
    await message.answer(f"Майстра <b>{escape_html(d['master_name'])}</b> додано!", reply_markup=admin_main_kb, parse_mode="HTML")
    await state.clear()


@admin_router.callback_query(F.data.startswith("del_master_"))
async def req_del_master(callback: CallbackQuery, session: AsyncSession):
    m_id = int(callback.data.split("_")[2])
    master = await soft_delete_master_in_db(session, m_id)
    if not master:
        return await callback.answer("Майстра не знайдено.", show_alert=True)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Відновити", callback_data=f"restore_master_{m_id}")],
        [InlineKeyboardButton(text="🗑 Підтвердити", callback_data=f"confirm_del_master_{m_id}")],
    ])
    await callback.answer("Приховано")
    await callback.message.edit_text(
        f"<b>Майстра {escape_html(master.name)} приховано!</b>\nЄ 1 год на відновлення.",
        reply_markup=kb,
        parse_mode="HTML",
    )
    scheduler.add_job(
        auto_finalize_master,
        trigger="date",
        run_date=datetime.now(KYIV_TZ) + timedelta(hours=1),
        kwargs={"bot": callback.bot, "master_id": m_id},
        id=f"auto_delete_master_{m_id}",
        replace_existing=True,
    )


@admin_router.callback_query(F.data.startswith("restore_master_"))
async def restore_master(callback: CallbackQuery, session: AsyncSession):
    m_id = int(callback.data.split("_")[2])
    master = await restore_master_in_db(session, m_id)
    if not master:
        return await callback.answer("Майстра не знайдено.", show_alert=True)
    if scheduler.get_job(f"auto_delete_master_{m_id}"):
        scheduler.remove_job(f"auto_delete_master_{m_id}")
    await callback.answer("Відновлено!")
    await callback.message.edit_text(f"Майстра <b>{escape_html(master.name)}</b> відновлено.", parse_mode="HTML")


@admin_router.callback_query(F.data.startswith("confirm_del_master_"))
async def conf_del_master(callback: CallbackQuery, bot: Bot):
    m_id = int(callback.data.split("_")[3])
    if scheduler.get_job(f"auto_delete_master_{m_id}"):
        scheduler.remove_job(f"auto_delete_master_{m_id}")
    await callback.answer("Видаляємо...")
    await callback.message.edit_text("Видаляємо майбутні записи...")
    await auto_finalize_master(bot, m_id)
    await callback.message.edit_text("Остаточно видалено.")


# --- БЛОКУВАННЯ ---
@admin_router.message(F.text == "Заблокувати час")
async def block_m(msg: Message, state: FSMContext, session: AsyncSession):
    masters = await get_active_masters(session)
    if not masters:
        return await msg.answer("Спочатку додайте майстра.")
    kb = [
        [InlineKeyboardButton(text=x.name, callback_data=f"block_master_{x.id}")]
        for x in masters
    ] + [[InlineKeyboardButton(text="✖️ Скасувати дію", callback_data="admin_fsm_cancel")]]
    await msg.answer("Оберіть майстра:", reply_markup=InlineKeyboardMarkup(inline_keyboard=kb))
    await state.set_state(AdminBlockFlow.choosing_master)


@admin_router.callback_query(AdminBlockFlow.choosing_master, F.data.startswith("block_master_"))
async def block_d(cb: CallbackQuery, state: FSMContext):
    await state.update_data(master_id=int(cb.data.split("_")[2]))
    today = datetime.now(KYIV_TZ).date()
    tomorrow = today + timedelta(days=1)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"Сьогодні ({today.strftime('%d.%m')})", callback_data=f"block_date_{today}")],
        [InlineKeyboardButton(text=f"Завтра ({tomorrow.strftime('%d.%m')})", callback_data=f"block_date_{tomorrow}")],
        [InlineKeyboardButton(text="✖️ Скасувати дію", callback_data="admin_fsm_cancel")],
    ])
    await cb.answer()
    await cb.message.edit_text("Оберіть дату:", reply_markup=kb)
    await state.set_state(AdminBlockFlow.choosing_date)


@admin_router.callback_query(AdminBlockFlow.choosing_date, F.data.startswith("block_date_"))
async def block_t(cb: CallbackQuery, state: FSMContext, session: AsyncSession):
    date_str = cb.data.split("_")[2]
    target = datetime.strptime(date_str, "%Y-%m-%d").date()
    await state.update_data(target_date=date_str)
    d = await state.get_data()
    ex = await get_master_appointments_for_date(session, d["master_id"], target)
    slots = get_available_slots(
        target,
        datetime.strptime("10:00", "%H:%M").time(),
        datetime.strptime("20:00", "%H:%M").time(),
        60,
        ex,
    )
    await cb.answer()
    if not slots:
        await state.clear()
        return await cb.message.edit_text("На цю дату немає вільного часу.")
    buttons = [InlineKeyboardButton(text=s, callback_data=f"block_time_{s}") for s in slots]
    kb = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
    kb.append([InlineKeyboardButton(text="✖️ Скасувати дію", callback_data="admin_fsm_cancel")])
    await cb.message.edit_text("Оберіть час для блокування:", reply_markup=InlineKeyboardMarkup(inline_keyboard=kb))
    await state.set_state(AdminBlockFlow.choosing_time)


@admin_router.callback_query(AdminBlockFlow.choosing_time, F.data.startswith("block_time_"))
async def block_f(cb: CallbackQuery, state: FSMContext, session: AsyncSession):
    d = await state.get_data()
    time_str = cb.data.split("_")[2]
    dt = KYIV_TZ.localize(datetime.strptime(f"{d['target_date']} {time_str}", "%Y-%m-%d %H:%M"))

    if not await check_slot_available(session, d["master_id"], dt, duration_mins=60):
        await cb.answer("Цей час уже зайнято!", show_alert=True)
        await state.clear()
        return await cb.message.edit_text("Обраний час уже зайнятий або заблокований.")

    await create_appointment(
        session,
        cb.from_user.id,
        d["master_id"],
        BLOCK_SERVICE_ID,
        dt,
        fallback_name=cb.from_user.full_name,
        username=cb.from_user.username,
    )
    await cb.answer("Час закрито!")
    await cb.message.edit_text(f"Час <b>{dt.strftime('%d.%m о %H:%M')}</b> закрито.", parse_mode="HTML")
    await state.clear()
