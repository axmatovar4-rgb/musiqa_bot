import asyncio
import logging
import os
import re
import tempfile
from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import CommandStart
from aiogram.types import FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message

logging.basicConfig(level=logging.INFO)
router = Router()

URL_RE = re.compile(r"https?://\S+")
SUPPORTED_DOMAINS = ("instagram.com", "instagr.am", "t.me", "telegram.me", "telegram.dog")


async def health_handler(request: web.Request) -> web.Response:
    return web.Response(text="OK", status=200)


async def start_health_server() -> None:
    port = int(os.getenv("PORT", "10000"))
    app = web.Application()
    app.router.add_get("/", health_handler)
    app.router.add_head("/", health_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logging.info("Health server listening on port %s", port)


def extract_supported_url(text: str) -> str | None:
    match = URL_RE.search(text or "")
    if not match:
        return None
    url = match.group(0).rstrip(").,]>")
    if any(domain in url.lower() for domain in SUPPORTED_DOMAINS):
        return url
    return None


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await message.answer(
        "Salom! Musiqa botga xush kelibsiz:\n"
        "1) Qo‘shiq nomi yoki ijrochini yozing\n"
        "2) Ovoz (voice) yoki audio yuboring\n"
        "3) Instagram yoki Telegram video linkini tashlang"
    )


@router.message(F.voice | F.audio | F.video_note)
async def handle_audio(message: Message, bot: Bot) -> None:
    status = await message.answer("Audio qabul qilindi, qo‘shiq aniqlanmoqda...")
    tmp_dir = tempfile.mkdtemp(prefix="aud_", dir="/tmp")
    try:
        media = message.voice or message.audio or message.video_note
        file_path = os.path.join(tmp_dir, f"{media.file_unique_id}.ogg")
        await bot.download(media, destination=file_path)
        # Keyingi bosqichda shu file_path ni tanish API'ga (masalan AudD) yuboramiz
        await status.edit_text("Audio yuklandi. Aniqlash API ulanishi kutilmoqda.")
    finally:
        for name in os.listdir(tmp_dir):
            try:
                os.remove(os.path.join(tmp_dir, name))
            except OSError:
                pass
        try:
            os.rmdir(tmp_dir)
        except OSError:
            pass


@router.message(F.text.regexp(r"https?://"))
async def handle_link(message: Message) -> None:
    url = extract_supported_url(message.text or "")
    if not url:
        await message.answer("Faqat Instagram yoki Telegram linkini yuboring.")
        return

    status = await message.answer("Link qabul qilindi, video tayyorlanyapti...")
    tmp_dir = tempfile.mkdtemp(prefix="vid_", dir="/tmp")
    try:
        # Keyingi bosqichda yt-dlp orqali videoni yuklab, FSInputFile bilan yuboramiz
        await status.edit_text(
            f"Link aniqlandi:\n{url}\n\nVideoni yuklab berish moduli keyingi qadamda ulanadi."
        )
    finally:
        for name in os.listdir(tmp_dir):
            try:
                os.remove(os.path.join(tmp_dir, name))
            except OSError:
                pass
        try:
            os.rmdir(tmp_dir)
        except OSError:
            pass


@router.message(F.text)
async def handle_text_search(message: Message) -> None:
    query = message.text.strip()
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"🔎 {query[:30]}", callback_data=f"search:{query[:40]}")]
        ]
    )
    await message.answer(f"«{query}» bo‘yicha qidiruv tayyor.", reply_markup=kb)


async def main() -> None:
    token = os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN")
    if not token:
        raise RuntimeError("BOT_TOKEN yoki TELEGRAM_TOKEN topilmadi.")

    await start_health_server()
    bot = Bot(token=token)
    dp = Dispatcher()
    dp.include_router(router)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
