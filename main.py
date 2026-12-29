import os
import asyncio
import logging

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.types import BotCommand

from middlewares import DbSessionMiddleware
from database import async_session_maker, engine, init_db
from tasks import scheduler
from user_router import router as user_router
from admin_router import admin_router
from barber_router import barber_router

logging.basicConfig(level=logging.INFO)


async def set_bot_commands(bot: Bot) -> None:
    await bot.set_my_commands(
        [
            BotCommand(command="start", description="Головне меню"),
            BotCommand(command="help", description="Контакти та довідка"),
            BotCommand(command="cancel", description="Скасувати поточну дію"),
            BotCommand(command="barber", description="Кабінет барбера"),
            BotCommand(command="admin", description="Панель адміністратора"),
        ]
    )


async def main():
    token = os.getenv("BOT_TOKEN")
    if not token:
        raise RuntimeError("Не задано BOT_TOKEN у змінних середовища або .env файлі.")

    await init_db()

    bot = Bot(token=token, default=DefaultBotProperties(parse_mode="HTML"))
    dp = Dispatcher()

    dp.update.outer_middleware(DbSessionMiddleware(async_session_maker))

    dp.include_router(admin_router)
    dp.include_router(barber_router)
    dp.include_router(user_router)

    await set_bot_commands(bot)
    scheduler.start()

    try:
        await dp.start_polling(bot)
    finally:
        scheduler.shutdown(wait=False)
        await engine.dispose()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
