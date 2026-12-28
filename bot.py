import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Optional
from urllib.parse import quote

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

logging.basicConfig(level=logging.INFO)
router = Router()

URL_RE = re.compile(r"https?://\S+")
SUPPORTED_DOMAINS = ("instagram.com", "instagr.am", "t.me", "telegram.me", "telegram.dog")

USERS_FILE = Path("/tmp/bot_users.json")
TRACK_CACHE: dict[str, dict] = {}
VIDEO_CACHE: dict[str, str] = {}


def parse_admin_ids() -> set[int]:
    raw = os.getenv("ADMIN_IDS", "1168440752,8961034447")
    ids: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if part.isdigit():
            ids.add(int(part))
    return ids


ADMIN_IDS = parse_admin_ids()
REQUIRED_CHANNEL_RAW = os.getenv("REQUIRED_CHANNEL", "-1005690919505").strip()
REQUIRED_CHANNEL_URL = os.getenv("REQUIRED_CHANNEL_URL", "https://t.me/+52y1_iiF6rU0YzAy").strip()

CROSS_PROMO_TEXT = os.getenv("CROSS_PROMO_TEXT", "🚀 Robiya Hub — barcha loyihalar").strip()
CROSS_PROMO_URL = os.getenv("CROSS_PROMO_URL", "https://t.me/+52y1_iiF6rU0YzAy").strip()
BOT_USERNAME = os.getenv("BOT_USERNAME", "").strip().lstrip("@")

AWAITING_BROADCAST: set[int] = set()


def parse_channel_id(raw: str) -> Optional[int | str]:
    if not raw:
        return None
    if raw.lstrip("-").isdigit():
        return int(raw)
    return raw


REQUIRED_CHANNEL = parse_channel_id(REQUIRED_CHANNEL_RAW)


# -------------------- Foydalanuvchilar bazasi (/tmp) --------------------
def load_users() -> set[int]:
    if not USERS_FILE.exists():
        return set()
    try:
        data = json.loads(USERS_FILE.read_text(encoding="utf-8"))
        return {int(x) for x in data if str(x).isdigit()}
    except Exception:
        return set()


def save_user(user_id: int) -> None:
    users = load_users()
    if user_id not in users:
        users.add(user_id)
        try:
            USERS_FILE.write_text(json.dumps(sorted(users)), encoding="utf-8")
        except Exception as e:
            logging.warning("Users saqlashda xato: %s", e)


# -------------------- Telegram Menu (/) buyruqlarini sozlash --------------------
async def set_bot_commands(bot: Bot) -> None:
    user_commands = [
        BotCommand(command="start", description="🔄 Botni ishga tushirish"),
        BotCommand(command="help", description="ℹ️ Yordam va qo‘llanma"),
    ]
    await bot.set_my_commands(user_commands, scope=BotCommandScopeDefault())

    admin_commands = [
        BotCommand(command="start", description="🔄 Botni ishga tushirish"),
        BotCommand(command="stat", description="📊 Foydalanuvchilar soni"),
        BotCommand(command="reklama", description="📣 Reklama yuborish"),
        BotCommand(command="bekor", description="❌ Reklamani bekor qilish"),
        BotCommand(command="sozlamalar", description="⚙️ Bot sozlamalari"),
        BotCommand(command="baza", description="💾 Bazani yuklab olish"),
    ]
    for admin_id in ADMIN_IDS:
        try:
            await bot.set_my_commands(
                admin_commands,
                scope=BotCommandScopeChat(chat_id=admin_id),
            )
        except Exception as e:
            logging.warning("Admin %s uchun buyruqlar o‘rnatishda xato: %s", admin_id, e)


# -------------------- Render Health Server --------------------
async def health_handler(request: web.Request) -> web.Response:
    return web.Response(text="OK", status=200)


async def start_health_server() -> None:
    port = int(os.getenv("PORT", "10000"))
    app = web.Application()
    app.router.add_get("/", health_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logging.info("Health server listening on port %s", port)


# -------------------- Majburiy obuna tekshiruvi --------------------
def get_subscribe_keyboard() -> InlineKeyboardMarkup:
    buttons = []
    if REQUIRED_CHANNEL_URL:
        buttons.append([InlineKeyboardButton(text="📢 Kanalga qo‘shilish", url=REQUIRED_CHANNEL_URL)])
    buttons.append([InlineKeyboardButton(text="✅ Tekshirish", callback_data="check_sub")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


async def is_subscribed(bot: Bot, user_id: int) -> bool:
    if REQUIRED_CHANNEL is None:
        return True
    try:
        member = await bot.get_chat_member(chat_id=REQUIRED_CHANNEL, user_id=user_id)
        return member.status in ("member", "administrator", "creator")
    except TelegramBadRequest as e:
        logging.warning("Obuna tekshirishda xato (bot kanalda adminmi?): %s", e)
        return True
    except Exception as e:
        logging.warning("Obuna tekshirishda kutilmagan xato: %s", e)
        return True


async def ensure_subscribed(message: Message, bot: Bot) -> bool:
    if await is_subscribed(bot, message.from_user.id):
        return True
    await message.answer(
        "⚠️ Botdan foydalanish uchun avval kanalimizga a’zo bo‘ling!\n\n"
        "A’zo bo‘lgach, pastdagi **✅ Tekshirish** tugmasini bosing.",
        reply_markup=get_subscribe_keyboard(),
        parse_mode="Markdown",
    )
    return False


# -------------------- Yordamchi funksiyalar --------------------
def short_key(value: str) -> str:
    return hashlib.md5(value.encode("utf-8")).hexdigest()[:10]


def get_share_keyboard(bot_username: str) -> Optional[InlineKeyboardMarkup]:
    rows: list[list[InlineKeyboardButton]] = []
    if bot_username:
        share_text = quote("Zo‘r musiqa va video yuklovchi bot! Sinab ko‘ring:")
        bot_url = quote(f"https://t.me/{bot_username}")
        rows.append(
            [
                InlineKeyboardButton(
                    text="👥 Do‘stlarga ulashish",
                    url=f"https://t.me/share/url?url={bot_url}&text={share_text}",
                )
            ]
        )
    if CROSS_PROMO_URL and CROSS_PROMO_TEXT:
        rows.append([InlineKeyboardButton(text=CROSS_PROMO_TEXT, url=CROSS_PROMO_URL)])
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def extract_supported_url(text: str) -> Optional[str]:
    match = URL_RE.search(text or "")
    if not match:
        return None
    url = match.group(0).rstrip(").,]>")
    if any(domain in url.lower() for domain in SUPPORTED_DOMAINS):
        return url
    return None


async def search_itunes(query: str, limit: int = 5) -> list[dict]:
    url = "https://itunes.apple.com/search"
    params = {"term": query, "media": "music", "limit": limit}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, params=params, timeout=15) as resp:
                if resp.status != 200:
                    return []
                data = await resp.json(content_type=None)
    except Exception as e:
        logging.warning("iTunes qidiruv xatosi: %s", e)
        return []

    results = []
    for item in data.get("results", []):
        results.append(
            {
                "artist": item.get("artistName", "Noma'lum"),
                "title": item.get("trackName", "Noma'lum"),
                "preview": item.get("previewUrl"),
                "url": item.get("trackViewUrl"),
            }
        )
    return results


async def fetch_lyrics(artist: str, title: str) -> Optional[str]:
    url = "https://lrclib.net/api/search"
    params = {"track_name": title, "artist_name": artist}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, params=params, timeout=15) as resp:
                if resp.status != 200:
                    return None
                items = await resp.json(content_type=None)
    except Exception as e:
        logging.warning("Lyrics qidiruv xatosi: %s", e)
        return None

    if not isinstance(items, list):
        return None
    for row in items:
        plain = (row.get("plainLyrics") or "").strip()
        if plain:
            return plain
    return None


def _download_with_ytdlp(url: str, out_dir: str) -> Path:
    import yt_dlp

    ydl_opts = {
        "outtmpl": os.path.join(out_dir, "%(id)s.%(ext)s"),
        "format": "mp4[filesize<50M]/best[filesize<50M]/best",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 20,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        path = Path(ydl.prepare_filename(info))
        if not path.exists():
            files = list(Path(out_dir).glob("*"))
            if not files:
                raise FileNotFoundError("Video fayl topilmadi")
            path = files[0]
        return path


def _extract_audio_with_ffmpeg(video_url: str, out_dir: str) -> Path:
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise RuntimeError("ffmpeg topilmadi")

    import yt_dlp

    audio_path = Path(out_dir) / "audio.mp3"
    ydl_opts = {
        "outtmpl": os.path.join(out_dir, "audio.%(ext)s"),
        "format": "bestaudio/best",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }
        ],
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        ydl.extract_info(video_url, download=True)

    if audio_path.exists():
        return audio_path
    candidates = list(Path(out_dir).glob("audio.*"))
    if candidates:
        return candidates[0]
    raise FileNotFoundError("Audio fayl yaratilmadi")


def cleanup_dir(path: str) -> None:
    try:
        for name in os.listdir(path):
            try:
                os.remove(os.path.join(path, name))
            except OSError:
                pass
        os.rmdir(path)
    except OSError:
        pass


# -------------------- Admin buyruqlari --------------------
@router.message(Command("stat"))
async def cmd_stat(message: Message) -> None:
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        return
    users = load_users()
    await message.answer(
        "📊 Bot statistikasi:\n\n"
        f"👥 Jami foydalanuvchilar: {len(users)} ta\n"
        f"📢 Majburiy kanal: {REQUIRED_CHANNEL_RAW or 'Yo‘q'}"
    )


@router.message(Command("sozlamalar"))
async def cmd_sozlamalar(message: Message) -> None:
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        return
    admins_text = ", ".join(str(a) for a in sorted(ADMIN_IDS))
    sub_status = "✅ Yoqilgan" if REQUIRED_CHANNEL else "❌ O‘chirilgan"
    await message.answer(
        "⚙️ Bot sozlamalari:\n\n"
        f"👤 Adminlar: {admins_text}\n"
        f"📢 Majburiy obuna: {sub_status}\n"
        f"🆔 Kanal ID: {REQUIRED_CHANNEL_RAW or 'Kiritilmagan'}\n"
        f"🔗 Kanal linki: {REQUIRED_CHANNEL_URL or 'Kiritilmagan'}\n"
        f"👥 Bazadagi foydalanuvchilar: {len(load_users())} ta\n\n"
        "💡 Sozlamalarni o‘zgartirish uchun Render → Environment bo‘limidan yangilang."
    )


@router.message(Command("baza"))
async def cmd_baza(message: Message) -> None:
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        return
    users = load_users()
    if not USERS_FILE.exists() or not users:
        await message.answer("📭 Baza hozircha bo‘sh.")
        return
    await message.answer_document(
        document=FSInputFile(USERS_FILE),
        caption=f"💾 Foydalanuvchilar bazasi ({len(users)} ta)",
    )


@router.message(Command("reklama"))
async def cmd_reklama(message: Message) -> None:
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        return
    AWAITING_BROADCAST.add(message.from_user.id)
    await message.answer(
        "📣 Reklama rejimiga kirdingiz!\n"
        "Endi barcha foydalanuvchilarga yuboriladigan **matn, rasm, video yoki post**ni yuboring.\n"
        "Bekor qilish uchun `/bekor` yozing.",
        parse_mode="Markdown",
    )


@router.message(Command("bekor"))
async def cmd_bekor(message: Message) -> None:
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        return
    AWAITING_BROADCAST.discard(message.from_user.id)
    await message.answer("❌ Reklama yuborish bekor qilindi.")


# -------------------- Reklama (har qanday media/matn) --------------------
@router.message(
    lambda m: bool(
        m.from_user
        and m.from_user.id in ADMIN_IDS
        and m.from_user.id in AWAITING_BROADCAST
        and not (m.text or "").strip().startswith("/")
    )
)
async def handle_broadcast_message(message: Message, bot: Bot) -> None:
    user_id = message.from_user.id
    AWAITING_BROADCAST.discard(user_id)

    users = load_users()
    sent = 0
    failed = 0
    progress = await message.answer(f"📣 Reklama {len(users)} ta foydalanuvchiga yuborilmoqda...")

    for uid in users:
        try:
            await bot.copy_message(
                chat_id=uid,
                from_chat_id=message.chat.id,
                message_id=message.message_id,
            )
            sent += 1
            await asyncio.sleep(0.05)
        except Exception:
            failed += 1

    await progress.edit_text(
        f"✅ Reklama yakunlandi!\n📤 Yuborildi: {sent}\n⚠️ Xato/blok: {failed}"
    )


# -------------------- Foydalanuvchi handlerlari --------------------
@router.message(CommandStart())
async def cmd_start(message: Message, bot: Bot) -> None:
    save_user(message.from_user.id)
    if not await ensure_subscribed(message, bot):
        return
    me = await bot.get_me()
    kb = get_share_keyboard(BOT_USERNAME or (me.username or ""))
    await message.answer(
        "🎶 Salom! **Musiqa ProMax** botiga xush kelibsiz!\n\n"
        "🔍 1) Qo‘shiq nomi yoki ijrochini yozing\n"
        "🎬 2) Instagram yoki Telegram video linkini tashlang",
        reply_markup=kb,
        parse_mode="Markdown",
    )


@router.message(Command("help"))
async def cmd_help(message: Message, bot: Bot) -> None:
    me = await bot.get_me()
    kb = get_share_keyboard(BOT_USERNAME or (me.username or ""))
    await message.answer(
        "ℹ️ **Botdan foydalanish bo‘yicha qo‘llanma:**\n\n"
        "🎵 Qo‘shiq topish uchun — qo‘shiq nomi yoki ijrochini yozing.\n"
        "🎬 Video yuklash uchun — Instagram yoki Telegram linkini yuboring.\n"
        "🎵 Yuklangan video tagidan **Audiosini ajratish** tugmasini bosib MP3 olishingiz mumkin.\n"
        "⚠️ Video hajmi 50 MB dan oshmasligi kerak.",
        reply_markup=kb,
        parse_mode="Markdown",
    )


@router.callback_query(F.data == "check_sub")
async def cb_check_sub(callback: CallbackQuery, bot: Bot) -> None:
    save_user(callback.from_user.id)
    if await is_subscribed(bot, callback.from_user.id):
        await callback.answer("✅ Obuna tasdiqlandi!", show_alert=False)
        await callback.message.edit_text(
            "🎶 Rahmat! Endi botdan to‘liq foydalanishingiz mumkin:\n\n"
            "🔍 Qo‘shiq nomi yoki ijrochini yozing\n"
            "🎬 Instagram yoki Telegram video linkini tashlang"
        )
    else:
        await callback.answer("❌ Hali kanalga a’zo bo‘lmagansiz!", show_alert=True)


@router.callback_query(F.data.startswith("lyrics:"))
async def cb_lyrics(callback: CallbackQuery) -> None:
    key = callback.data.split(":", 1)[1]
    track = TRACK_CACHE.get(key)
    if not track:
        await callback.answer("Matn keshdan o‘chgan, qayta qidiring.", show_alert=True)
        return

    await callback.answer("📝 Matn qidirilmoqda...")
    lyrics = await fetch_lyrics(track["artist"], track["title"])
    if not lyrics:
        search_url = quote(f"{track['artist']} {track['title']} lyrics")
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="🌐 Google’da qidirish",
                        url=f"https://www.google.com/search?q={search_url}",
                    )
                ]
            ]
        )
        await callback.message.answer(
            f"😔 {track['artist']} — {track['title']} matni bazada topilmadi.",
            reply_markup=kb,
        )
        return

    text = f"📝 {track['artist']} — {track['title']}\n\n{lyrics}"
    if len(text) > 3900:
        text = text[:3900] + "\n\n...(davomi qisqartirildi)"
    await callback.message.answer(text)


@router.callback_query(F.data.startswith("extract_audio:"))
async def cb_extract_audio(callback: CallbackQuery) -> None:
    key = callback.data.split(":", 1)[1]
    video_url = VIDEO_CACHE.get(key)
    if not video_url:
        await callback.answer("Link eskirgan, videoni qayta yuboring.", show_alert=True)
        return

    await callback.answer("🎵 Audio ajratilmoqda...")
    status = await callback.message.answer("🎵 Videodan audio ajratilmoqda... ⏳")
    tmp_dir = tempfile.mkdtemp(prefix="aud_", dir="/tmp")
    try:
        audio_path = await asyncio.to_thread(_extract_audio_with_ffmpeg, video_url, tmp_dir)
        await callback.message.answer_audio(
            audio=FSInputFile(audio_path),
            caption="🎵 Videodan ajratilgan audio",
        )
        await status.delete()
    except Exception as e:
        logging.warning("Audio ajratish xatosi: %s", e)
        await status.edit_text(
            "⚠️ Audio ajratib bo‘lmadi (serverda ffmpeg o‘rnatilmagan bo‘lishi mumkin)."
        )
    finally:
        cleanup_dir(tmp_dir)


@router.message(F.text.regexp(r"https?://"))
async def handle_link(message: Message, bot: Bot) -> None:
    save_user(message.from_user.id)
    if not await ensure_subscribed(message, bot):
        return

    url = extract_supported_url(message.text or "")
    if not url:
        await message.answer("⚠️ Faqat Instagram yoki Telegram video linkini yuboring.")
        return

    status = await message.answer("🎬 Link qabul qilindi, video yuklanmoqda... ⏳")
    tmp_dir = tempfile.mkdtemp(prefix="vid_", dir="/tmp")
    try:
        video_path = await asyncio.to_thread(_download_with_ytdlp, url, tmp_dir)
        size_mb = video_path.stat().st_size / (1024 * 1024)
        if size_mb > 49:
            await status.edit_text("⚠️ Video hajmi bot limiti (50 MB) dan katta ekan.")
            return

        vkey = short_key(url)
        VIDEO_CACHE[vkey] = url

        rows = [
            [InlineKeyboardButton(text="🎵 Audiosini ajratish", callback_data=f"extract_audio:{vkey}")]
        ]
        if CROSS_PROMO_URL and CROSS_PROMO_TEXT:
            rows.append([InlineKeyboardButton(text=CROSS_PROMO_TEXT, url=CROSS_PROMO_URL)])

        caption = "✅ Tayyor! 🎬"
        if CROSS_PROMO_TEXT and CROSS_PROMO_URL:
            caption += f"\n{CROSS_PROMO_TEXT}: {CROSS_PROMO_URL}"

        await message.answer_video(
            video=FSInputFile(video_path),
            caption=caption,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
        await status.delete()
    except Exception as e:
        logging.warning("Video yuklash xatosi: %s", e)
        await status.edit_text(
            "😔 Videoni yuklab bo‘lmadi. Havola ochiq/mavjudligini tekshirib, qayta yuboring."
        )
    finally:
        cleanup_dir(tmp_dir)


@router.message(F.text)
async def handle_text_search(message: Message, bot: Bot) -> None:
    user_id = message.from_user.id
    save_user(user_id)

    if not await ensure_subscribed(message, bot):
        return

    query = (message.text or "").strip()
    if query.startswith("/"):
        return

    status = await message.answer(f"🔎 «{query}» qidirilmoqda... ⏳")
    tracks = await search_itunes(query, limit=5)

    if not tracks:
        await status.edit_text(f"😔 «{query}» bo‘yicha qo‘shiq topilmadi.")
        return

    lines = [f"🎶 «{query}» bo‘yicha natijalar:\n"]
    buttons = []
    for i, t in enumerate(tracks, start=1):
        lines.append(f"{i}. {t['artist']} — {t['title']}")
        key = short_key(f"{t['artist']}|{t['title']}|{i}")
        TRACK_CACHE[key] = t

        row: list[InlineKeyboardButton] = []
        link = t.get("preview") or t.get("url")
        if link:
            row.append(InlineKeyboardButton(text=f"▶️ {i}. {t['title'][:20]}", url=link))
        row.append(InlineKeyboardButton(text="📝 Matni", callback_data=f"lyrics:{key}"))
        buttons.append(row)

    kb = InlineKeyboardMarkup(inline_keyboard=buttons)
    await status.edit_text("\n".join(lines), reply_markup=kb)


async def main() -> None:
    token = os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN")
    if not token:
        raise RuntimeError("BOT_TOKEN yoki TELEGRAM_TOKEN topilmadi.")

    await start_health_server()
    bot = Bot(token=token)
    await set_bot_commands(bot)
    dp = Dispatcher()
    dp.include_router(router)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
