from aiogram.filters import BaseFilter
from aiogram.types import Message, CallbackQuery
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models import User, Master
from utils import parse_admin_ids


class IsAdmin(BaseFilter):
    def __init__(self, admin_ids: list[int] | None = None):
        self.admin_ids = admin_ids

    async def __call__(self, event: Message | CallbackQuery, session: AsyncSession) -> bool:
        user_id = event.from_user.id
        allowed = self.admin_ids if self.admin_ids is not None else parse_admin_ids()
        if user_id in allowed:
            return True
        res = await session.execute(select(User.is_admin).where(User.tg_id == user_id))
        return bool(res.scalar_one_or_none())


class IsBarber(BaseFilter):
    async def __call__(self, event: Message | CallbackQuery, session: AsyncSession) -> bool:
        user_id = event.from_user.id
        res = await session.execute(
            select(Master.id).where(Master.tg_id == user_id, Master.is_active == True)
        )
        return res.scalar_one_or_none() is not None
