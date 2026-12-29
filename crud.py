import secrets
from datetime import date, datetime, timedelta, timezone
from sqlalchemy import select, func, and_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload
from sqlalchemy.ext.asyncio import AsyncSession

from models import User, Master, Service, Appointment, AppointmentStatus, InviteToken
from utils import KYIV_TZ, kyiv_day_bounds, parse_admin_ids, to_kyiv

BLOCK_SERVICE_ID = 999
DEFAULT_INVITE_TTL_HOURS = 24


async def get_or_create_user(
    session: AsyncSession,
    tg_id: int,
    name: str,
    phone: str | None = None,
    username: str | None = None,
) -> User:
    clean_username = username.lstrip("@").lower() if username else None
    result = await session.execute(select(User).where(User.tg_id == tg_id))
    user = result.scalar_one_or_none()
    if not user:
        user = User(tg_id=tg_id, name=name, phone=phone, username=clean_username)
        session.add(user)
    else:
        user.name = name
        if phone:
            user.phone = phone
        if clean_username is not None:
            user.username = clean_username
    await session.commit()
    return user


async def get_all_admin_tg_ids(session: AsyncSession) -> list[int]:
    ids = set(parse_admin_ids())
    res = await session.execute(select(User.tg_id).where(User.is_admin == True))
    for tg_id in res.scalars().all():
        if tg_id:
            ids.add(tg_id)
    return sorted(ids)


async def get_user_by_username(session: AsyncSession, username: str) -> User | None:
    clean_username = username.strip().lstrip("@").lower()
    if not clean_username:
        return None
    result = await session.execute(select(User).where(User.username == clean_username))
    return result.scalar_one_or_none()


async def create_invite_token(
    session: AsyncSession,
    role: str,
    master_id: int | None = None,
    target_tg_id: int | None = None,
    ttl_hours: int = DEFAULT_INVITE_TTL_HOURS,
) -> str:
    token = secrets.token_urlsafe(12)
    expires_at = datetime.now(timezone.utc) + timedelta(hours=ttl_hours)
    invite = InviteToken(
        token=token,
        role=role,
        master_id=master_id,
        target_tg_id=target_tg_id,
        expires_at=expires_at,
    )
    session.add(invite)
    await session.commit()
    return token


async def use_invite_token(
    session: AsyncSession,
    token: str,
    tg_id: int,
    full_name: str,
    username: str | None,
) -> tuple[bool, str]:
    res = await session.execute(
        select(InviteToken).where(InviteToken.token == token, InviteToken.is_used == False)
    )
    invite = res.scalar_one_or_none()
    if not invite:
        return False, "Запрошення недійсне або вже було використане."

    if invite.expires_at is not None:
        expires_utc = invite.expires_at if invite.expires_at.tzinfo else invite.expires_at.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) > expires_utc:
            return False, "Термін дії запрошення вичерпано. Попросіть адміністратора створити нове."

    if invite.target_tg_id is not None and invite.target_tg_id != tg_id:
        return False, "Це запрошення призначено іншому користувачу."

    user = await get_or_create_user(session, tg_id, full_name, username=username)

    if invite.role == "admin":
        user.is_admin = True
        invite.is_used = True
        await session.commit()
        return True, "admin"

    if invite.role == "barber" and invite.master_id:
        master = await session.get(Master, invite.master_id)
        if not master or not master.is_active:
            return False, "Профіль майстра не знайдено або він видалений."
        # Відв'язуємо попередній профіль від цього tg_id, якщо був
        await session.execute(update(Master).where(Master.tg_id == tg_id).values(tg_id=None))
        master.tg_id = tg_id
        invite.is_used = True
        await session.commit()
        return True, master.name

    return False, "Некоректні параметри запрошення."


async def get_master_by_tg_id(session: AsyncSession, tg_id: int) -> Master | None:
    res = await session.execute(
        select(Master).where(Master.tg_id == tg_id, Master.is_active == True)
    )
    return res.scalar_one_or_none()


async def get_barber_appointments(
    session: AsyncSession,
    master_id: int,
    target_date: date | None = None,
) -> list[Appointment]:
    conditions = [
        Appointment.master_id == master_id,
        Appointment.status == AppointmentStatus.ACTIVE,
    ]
    if target_date:
        start_of_day, end_of_day = kyiv_day_bounds(target_date)
        conditions.extend([
            Appointment.datetime_start >= start_of_day,
            Appointment.datetime_start <= end_of_day,
        ])
    else:
        conditions.append(Appointment.datetime_start >= datetime.now(KYIV_TZ))

    result = await session.execute(
        select(Appointment)
        .options(joinedload(Appointment.user), joinedload(Appointment.service))
        .where(*conditions)
        .order_by(Appointment.datetime_start)
    )
    return list(result.scalars().all())


async def get_active_masters(session: AsyncSession) -> list[Master]:
    result = await session.execute(select(Master).where(Master.is_active == True).order_by(Master.id))
    return list(result.scalars().all())


async def get_all_services(session: AsyncSession) -> list[Service]:
    result = await session.execute(select(Service).order_by(Service.id))
    return list(result.scalars().all())


async def add_service_to_db(session: AsyncSession, name: str, price: int, duration: int) -> Service:
    service = Service(name=name, price=price, duration=duration)
    session.add(service)
    await session.commit()
    return service


async def delete_service_from_db(session: AsyncSession, service_id: int) -> tuple[bool, str]:
    if service_id == BLOCK_SERVICE_ID:
        return False, "Системну послугу блокування не можна видалити."
    service = await session.get(Service, service_id)
    if not service:
        return False, "Послугу не знайдено."
    try:
        await session.delete(service)
        await session.commit()
        return True, f"Послугу «{service.name}» видалено."
    except IntegrityError:
        await session.rollback()
        return False, "Неможливо видалити послугу, бо на неї вже є записи в базі."


async def add_master_to_db(session: AsyncSession, name: str, photo_id: str, description: str):
    master = Master(name=name, photo_id=photo_id, description=description, is_active=True)
    session.add(master)
    await session.commit()


async def create_appointment(
    session: AsyncSession,
    tg_id: int,
    master_id: int,
    service_id: int,
    start_time: datetime,
    fallback_name: str = "Користувач",
    username: str | None = None,
) -> Appointment:
    res = await session.execute(select(User.id).where(User.tg_id == tg_id))
    user_db_id = res.scalar_one_or_none()
    if user_db_id is None:
        user = await get_or_create_user(session, tg_id, fallback_name, username=username)
        user_db_id = user.id

    appointment = Appointment(
        user_id=user_db_id,
        master_id=master_id,
        service_id=service_id,
        datetime_start=to_kyiv(start_time),
    )
    session.add(appointment)
    await session.commit()
    return appointment


async def get_master_appointments_for_date(session: AsyncSession, master_id: int, target_date: date) -> list[Appointment]:
    start_of_day, end_of_day = kyiv_day_bounds(target_date)
    result = await session.execute(
        select(Appointment)
        .options(joinedload(Appointment.service))
        .where(
            Appointment.master_id == master_id,
            Appointment.datetime_start >= start_of_day,
            Appointment.datetime_start <= end_of_day,
            Appointment.status == AppointmentStatus.ACTIVE,
        )
        .order_by(Appointment.datetime_start)
    )
    return list(result.scalars().all())


async def check_slot_available(
    session: AsyncSession,
    master_id: int,
    start_time: datetime,
    duration_mins: int,
) -> bool:
    start_local = to_kyiv(start_time)
    end_local = start_local + timedelta(minutes=duration_mins)
    existing = await get_master_appointments_for_date(session, master_id, start_local.date())
    for appt in existing:
        o_start = to_kyiv(appt.datetime_start)
        o_duration = appt.service.duration if appt.service else 60
        o_end = o_start + timedelta(minutes=o_duration)
        if start_local < o_end and end_local > o_start:
            return False
    return True


async def get_all_appointments_for_date(session: AsyncSession, target_date: date) -> list[Appointment]:
    start_of_day, end_of_day = kyiv_day_bounds(target_date)
    result = await session.execute(
        select(Appointment)
        .options(joinedload(Appointment.user), joinedload(Appointment.service), joinedload(Appointment.master))
        .where(
            Appointment.datetime_start >= start_of_day,
            Appointment.datetime_start <= end_of_day,
            Appointment.status == AppointmentStatus.ACTIVE,
        )
        .order_by(Appointment.datetime_start)
    )
    return list(result.scalars().all())


async def get_active_user_appointments(session: AsyncSession, user_tg_id: int) -> list[Appointment]:
    result = await session.execute(
        select(Appointment)
        .options(joinedload(Appointment.service), joinedload(Appointment.master))
        .join(User, User.id == Appointment.user_id)
        .where(
            User.tg_id == user_tg_id,
            Appointment.status == AppointmentStatus.ACTIVE,
            Appointment.datetime_start >= datetime.now(KYIV_TZ),
            Appointment.service_id != BLOCK_SERVICE_ID,
        )
        .order_by(Appointment.datetime_start)
    )
    return list(result.scalars().all())


async def get_user_history(session: AsyncSession, user_tg_id: int) -> list[Appointment]:
    result = await session.execute(
        select(Appointment)
        .options(joinedload(Appointment.service), joinedload(Appointment.master))
        .join(User, User.id == Appointment.user_id)
        .where(
            User.tg_id == user_tg_id,
            Appointment.datetime_start < datetime.now(KYIV_TZ),
            Appointment.status.in_([AppointmentStatus.ACTIVE, AppointmentStatus.COMPLETED]),
            Appointment.service_id != BLOCK_SERVICE_ID,
        )
        .order_by(Appointment.datetime_start.desc())
        .limit(10)
    )
    return list(result.scalars().all())


async def cancel_appointment_in_db(session: AsyncSession, appointment_id: int, user_tg_id: int) -> Appointment | None:
    result = await session.execute(
        select(Appointment)
        .options(joinedload(Appointment.user), joinedload(Appointment.master), joinedload(Appointment.service))
        .join(User, User.id == Appointment.user_id)
        .where(
            Appointment.id == appointment_id,
            User.tg_id == user_tg_id,
            Appointment.status == AppointmentStatus.ACTIVE,
        )
    )
    appointment = result.scalar_one_or_none()
    if appointment:
        appointment.status = AppointmentStatus.CANCELLED
        await session.commit()
    return appointment


async def admin_cancel_appointment(session: AsyncSession, appointment_id: int) -> Appointment | None:
    result = await session.execute(
        select(Appointment)
        .options(joinedload(Appointment.user), joinedload(Appointment.master), joinedload(Appointment.service))
        .where(Appointment.id == appointment_id, Appointment.status == AppointmentStatus.ACTIVE)
    )
    appointment = result.scalar_one_or_none()
    if appointment:
        appointment.status = AppointmentStatus.CANCELLED
        await session.commit()
    return appointment


async def get_masters_statistics(session: AsyncSession):
    query = (
        select(Master, func.count(Appointment.id).label("total"))
        .outerjoin(
            Appointment,
            and_(
                Appointment.master_id == Master.id,
                Appointment.status.in_([AppointmentStatus.ACTIVE, AppointmentStatus.COMPLETED]),
                Appointment.service_id != BLOCK_SERVICE_ID,
                Appointment.is_counted == True,
            ),
        )
        .group_by(Master.id)
        .order_by(func.count(Appointment.id).desc())
    )
    rows = (await session.execute(query)).all()
    stats, now = [], datetime.now(KYIV_TZ)
    for master, total in rows:
        if not master.is_active and master.deleted_at:
            del_time = to_kyiv(master.deleted_at)
            if (now - del_time).days >= 7:
                continue
            stats.append((f"{master.name} (Видалений)", total))
        else:
            stats.append((master.name, total))
    return stats


async def clear_statistics_in_db(session: AsyncSession):
    await session.execute(
        update(Appointment)
        .where(Appointment.status.in_([AppointmentStatus.ACTIVE, AppointmentStatus.COMPLETED]))
        .values(is_counted=False)
    )
    await session.commit()


async def soft_delete_master_in_db(session: AsyncSession, master_id: int) -> Master | None:
    master = await session.get(Master, master_id)
    if master:
        master.is_active = False
        master.deleted_at = datetime.now(KYIV_TZ)
        await session.commit()
    return master


async def restore_master_in_db(session: AsyncSession, master_id: int) -> Master | None:
    master = await session.get(Master, master_id)
    if master:
        master.is_active = True
        master.deleted_at = None
        await session.commit()
    return master


async def get_free_masters_for_time(
    session: AsyncSession,
    target_time: datetime,
    exclude_master_id: int,
    duration_mins: int = 60,
):
    masters = await get_active_masters(session)
    free_masters = []
    for m in masters:
        if m.id == exclude_master_id:
            continue
        if await check_slot_available(session, m.id, target_time, duration_mins):
            free_masters.append(m)
    return free_masters


async def get_future_appointments_for_master(session: AsyncSession, master_id: int) -> list[Appointment]:
    result = await session.execute(
        select(Appointment)
        .options(joinedload(Appointment.user), joinedload(Appointment.service), joinedload(Appointment.master))
        .where(
            Appointment.master_id == master_id,
            Appointment.status == AppointmentStatus.ACTIVE,
            Appointment.datetime_start > datetime.now(KYIV_TZ),
        )
    )
    return list(result.scalars().all())
