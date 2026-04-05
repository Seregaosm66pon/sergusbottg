"""
Telegram bot: Premium emoji -> sticker pack.
Works without Telegram Premium on the user's side.
"""

import asyncio
import logging
import re
import shutil
import time
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramNetworkError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputSticker,
    Message,
    MessageEntity,
)

from config import ADMIN_ID, BOT_TOKEN
from utils import convert_webm_for_sticker, download_sticker, resize_for_sticker

LOG_FILE = Path("bot.log")
TEMP_DIR = Path("temp")
TEMP_DIR.mkdir(exist_ok=True)

MAX_SESSION_EMOJI = 120
DEBUG_PASSWORD = "rubybotcghptpp"
DEBUG_LOG_LINES = 40

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
    ],
)
logger = logging.getLogger(__name__)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())


class PackStates(StatesGroup):
    collecting = State()
    naming_pack = State()
    naming_title = State()


class AdminStates(StatesGroup):
    waiting_password = State()


user_sessions: dict[int, list[dict]] = {}
last_message_time: dict[int, float] = {}
verified_subscribers: set[int] = set()
authorized_admins: set[int] = set()
stats = {
    "skipped_video_total": 0,
}


async def tg_call(func, *args, retries: int = 3, delay: float = 1.0, **kwargs):
    last_error = None
    for attempt in range(retries):
        try:
            return await func(*args, **kwargs)
        except TelegramNetworkError as e:
            last_error = e
            if attempt == retries - 1:
                break
            await asyncio.sleep(delay * (attempt + 1))
    if last_error:
        raise last_error


def is_spam(user_id: int) -> bool:
    now = time.monotonic()
    previous = last_message_time.get(user_id)
    last_message_time[user_id] = now
    return previous is not None and now - previous < 1


def load_required_channels() -> list[str]:
    chan_file = Path("chan.txt")
    if not chan_file.exists():
        return []

    channels: list[str] = []
    for line in chan_file.read_text(encoding="utf-8", errors="ignore").splitlines():
        channel = line.strip().rstrip(",")
        if channel.startswith("@"):
            channels.append(channel)
    return channels


REQUIRED_CHANNELS = load_required_channels()


def build_subscription_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=f"Подписаться {channel}", url=f"https://t.me/{channel[1:]}")]
        for channel in REQUIRED_CHANNELS
    ]
    rows.append([InlineKeyboardButton(text="Проверить подписку", callback_data="check_subs")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def is_user_subscribed(user_id: int) -> bool:
    if user_id == ADMIN_ID or user_id in verified_subscribers or not REQUIRED_CHANNELS:
        return True

    for channel in REQUIRED_CHANNELS:
        try:
            member = await tg_call(bot.get_chat_member, channel, user_id)
        except Exception as e:
            logger.warning("Не удалось проверить подписку %s для %s: %s", channel, user_id, e)
            return False

        if member.status not in {"member", "administrator", "creator"}:
            return False

    verified_subscribers.add(user_id)
    return True


async def ensure_subscription_message(message: Message) -> bool:
    if await is_user_subscribed(message.from_user.id):
        return True

    if REQUIRED_CHANNELS:
        channels_text = "\n".join(f"• {channel}" for channel in REQUIRED_CHANNELS)
        await message.answer(
            "Чтобы пользоваться ботом, подпишись на каналы ниже:\n\n"
            f"{channels_text}\n\n"
            "После подписки нажми кнопку проверки.",
            reply_markup=build_subscription_keyboard(),
        )
    return False


async def ensure_subscription_callback(call: CallbackQuery) -> bool:
    if await is_user_subscribed(call.from_user.id):
        return True

    if call.message:
        await call.message.answer(
            "Подпишись на обязательные каналы и нажми кнопку проверки.",
            reply_markup=build_subscription_keyboard(),
        )
    await call.answer("Подписан не на все каналы", show_alert=True)
    return False


def has_session_capacity(user_id: int) -> bool:
    return len(user_sessions.get(user_id, [])) < MAX_SESSION_EMOJI


def read_debug_log() -> str:
    if not LOG_FILE.exists():
        return "Лог-файл еще не создан."

    lines = LOG_FILE.read_text(encoding="utf-8", errors="ignore").splitlines()
    tail = lines[-DEBUG_LOG_LINES:] if lines else []
    text = "\n".join(tail) if tail else "Лог-файл пуст."
    return text[-3500:]


async def ensure_admin_access(message: Message, state: FSMContext, command_name: str) -> bool:
    if message.from_user.id != ADMIN_ID:
        return False

    if message.from_user.id in authorized_admins:
        return True

    await state.set_state(AdminStates.waiting_password)
    await state.update_data(admin_command=command_name)
    await message.answer(f"Введи пароль для /{command_name}:")
    return False


async def send_admin_panel(message: Message, state: FSMContext):
    current_state = await state.get_state()
    active_sessions = sum(1 for items in user_sessions.values() if items)
    skip_video_total = stats["skipped_video_total"]
    ffmpeg_status = "yes" if shutil.which("ffmpeg") else "no"

    await message.answer(
        "<b>Админ-панель</b>\n\n"
        f"ID админа: <code>{ADMIN_ID}</code>\n"
        f"Активных сессий: <b>{active_sessions}</b>\n"
        f"Пользователей в памяти: <b>{len(user_sessions)}</b>\n"
        f"Каналов в обязательной подписке: <b>{len(REQUIRED_CHANNELS)}</b>\n"
        f"FFmpeg в PATH: <b>{ffmpeg_status}</b>\n"
        f"Skip video-emoji: <b>{skip_video_total}</b>\n"
        f"Текущее состояние: <code>{current_state or 'none'}</code>",
        parse_mode="HTML",
    )


async def start_session(message: Message, state: FSMContext, user_id: int):
    user_sessions[user_id] = []
    await state.set_state(PackStates.collecting)
    await message.answer(
        "Отправляй сообщения с кастомными эмодзи.\n\n"
        "• Пересылай сообщения от Premium-пользователей\n"
        "• Или пришли ссылку: <code>https://t.me/addemoji/НазваниеПака</code>\n\n"
        "Когда соберешь нужные — напиши /done",
        parse_mode="HTML",
    )


@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    if is_spam(message.from_user.id):
        return
    if not await ensure_subscription_message(message):
        return

    await state.clear()
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Создать стикер-пак", callback_data="create_pack")],
            [InlineKeyboardButton(text="Как отправить эмодзи боту?", callback_data="howto")],
        ]
    )
    await message.answer(
        "✨ <b>Premium Emoji -> Sticker Pack Bot</b>\n\n"
        "Конвертирую кастомные премиум-эмодзи в обычный стикер-пак.\n\n"
        "<b>Как это работает:</b>\n"
        "1. Пришли сообщение с кастомными эмодзи\n"
        "2. Бот скачает эмодзи\n"
        "3. Бот создаст стикер-пак",
        parse_mode="HTML",
        reply_markup=kb,
    )


@dp.callback_query(F.data == "howto")
async def cb_howto(call: CallbackQuery):
    if not await ensure_subscription_callback(call):
        return

    await call.message.answer(
        "📖 <b>Как отправить кастомные эмодзи боту:</b>\n\n"
        "<b>Способ 1:</b> переслать сообщение с кастомными эмодзи.\n"
        "<b>Способ 2:</b> прислать ссылку вида <code>https://t.me/addemoji/НазваниеПака</code>\n"
        "<b>Способ 3:</b> если у тебя Premium, отправь сообщение напрямую.\n\n"
        "Обычные Unicode-эмодзи не подходят.",
        parse_mode="HTML",
    )
    await call.answer()


@dp.callback_query(F.data == "create_pack")
async def cb_create_pack(call: CallbackQuery, state: FSMContext):
    if not await ensure_subscription_callback(call):
        return
    await start_session(call.message, state, call.from_user.id)
    await call.answer()


@dp.callback_query(F.data == "check_subs")
async def cb_check_subs(call: CallbackQuery):
    if await is_user_subscribed(call.from_user.id):
        verified_subscribers.add(call.from_user.id)
        last_message_time.pop(call.from_user.id, None)
        await call.answer("Подписка подтверждена", show_alert=True)
        if call.message:
            await call.message.answer("Подписка подтверждена. Теперь можно пользоваться ботом.")
        return

    await call.answer("Подписан не на все каналы", show_alert=True)


@dp.message(Command("newpack"))
async def cmd_newpack(message: Message, state: FSMContext):
    if is_spam(message.from_user.id):
        return
    if not await ensure_subscription_message(message):
        return
    await start_session(message, state, message.from_user.id)


@dp.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext):
    if is_spam(message.from_user.id):
        return
    if not await ensure_admin_access(message, state, "admin"):
        return
    await send_admin_panel(message, state)


@dp.message(Command("debug"))
async def cmd_debug(message: Message, state: FSMContext):
    if is_spam(message.from_user.id):
        return
    if not await ensure_admin_access(message, state, "debug"):
        return
    await message.answer(f"<pre>{read_debug_log()}</pre>", parse_mode="HTML")


@dp.message(AdminStates.waiting_password)
async def handle_admin_password(message: Message, state: FSMContext):
    if is_spam(message.from_user.id):
        return

    if (message.text or "").strip() != DEBUG_PASSWORD:
        await state.clear()
        await message.answer("Неверный пароль.")
        return

    data = await state.get_data()
    command_name = data.get("admin_command", "admin")
    authorized_admins.add(message.from_user.id)
    await state.clear()

    if command_name == "debug":
        await message.answer(f"<pre>{read_debug_log()}</pre>", parse_mode="HTML")
        return

    await send_admin_panel(message, state)


@dp.message(Command("done"))
async def cmd_done(message: Message, state: FSMContext):
    if is_spam(message.from_user.id):
        return
    if not await ensure_subscription_message(message):
        return

    user_id = message.from_user.id
    session = user_sessions.get(user_id, [])
    if not session:
        await message.answer("Ты еще не добавил ни одного эмодзи.")
        return

    await state.set_state(PackStates.naming_pack)
    await message.answer(
        f"Собрано <b>{len(session)}</b> эмодзи.\n\n"
        "Придумай короткое имя пака.\n"
        "Только латиница, цифры и <code>_</code>.\n\n"
        "Пример: <code>my_stickers</code>",
        parse_mode="HTML",
    )


@dp.message(PackStates.naming_pack)
async def handle_pack_name(message: Message, state: FSMContext):
    if is_spam(message.from_user.id):
        return
    if not await ensure_subscription_message(message):
        return

    name = (message.text or "").strip()
    if not re.match(r"^[a-zA-Z0-9_]{3,30}$", name):
        await message.answer("Только латиница, цифры и _, длина 3-30 символов.")
        return

    await state.update_data(pack_name=name)
    await state.set_state(PackStates.naming_title)
    await message.answer("Теперь пришли заголовок пака.", parse_mode="HTML")


@dp.message(PackStates.naming_title)
async def handle_pack_title(message: Message, state: FSMContext):
    if is_spam(message.from_user.id):
        return
    if not await ensure_subscription_message(message):
        return

    title = (message.text or "").strip()
    if not 1 <= len(title) <= 64:
        await message.answer("Заголовок должен быть от 1 до 64 символов.")
        return

    data = await state.get_data()
    user_id = message.from_user.id
    await state.clear()

    status = await message.answer("Создаю стикер-пак, подожди...")
    await create_sticker_pack(status, user_id, data["pack_name"], title)


@dp.message()
async def process_any_message(message: Message, state: FSMContext):
    if is_spam(message.from_user.id):
        return
    if not await ensure_subscription_message(message):
        return

    if message.text and message.text.startswith("/"):
        return

    user_id = message.from_user.id
    current_state = await state.get_state()
    text = message.text or message.caption or ""
    pack_match = re.search(r"t\.me/addemoji/(\w+)", text)
    entities: list[MessageEntity] = message.entities or message.caption_entities or []
    custom_entities = [entity for entity in entities if entity.type == "custom_emoji"]
    has_payload = bool(pack_match or custom_entities)

    if current_state == PackStates.collecting.state:
        if not has_session_capacity(user_id):
            await message.answer(f"Лимит одной сессии: {MAX_SESSION_EMOJI} emoji. Нажми /done или /cancel.")
            return
        if not has_payload:
            await message.answer(
                "Кастомные эмодзи не найдены.\n\n"
                "Пришли сообщение с кастомными эмодзи или ссылку <code>t.me/addemoji/...</code>",
                parse_mode="HTML",
            )
            return
    else:
        if has_payload:
            user_sessions.setdefault(user_id, [])
            await state.set_state(PackStates.collecting)
        else:
            if current_state is None:
                await message.answer("Чтобы собрать стикер-пак, пришли кастомные эмодзи или нажми /newpack.")
            return

    if pack_match:
        await handle_pack_link(message, pack_match.group(1))
        return

    session = user_sessions.get(user_id, [])
    existing_ids = {item["custom_emoji_id"] for item in session}
    added = 0

    for entity in custom_entities:
        if len(session) >= MAX_SESSION_EMOJI:
            break

        cid = entity.custom_emoji_id
        if cid in existing_ids:
            continue

        try:
            stickers = await tg_call(bot.get_custom_emoji_stickers, [cid])
            if stickers:
                sticker = stickers[0]
                session.append(
                    {
                        "custom_emoji_id": cid,
                        "file_id": sticker.file_id,
                        "file_unique_id": sticker.file_unique_id,
                        "is_animated": sticker.is_animated,
                        "is_video": sticker.is_video,
                        "thumb_file_id": getattr(getattr(sticker, "thumbnail", None), "file_id", ""),
                        "emoji": sticker.emoji or "🙂",
                    }
                )
                existing_ids.add(cid)
                added += 1
        except Exception as e:
            logger.error("Ошибка получения эмодзи %s: %s", cid, e)

    user_sessions[user_id] = session

    if added == 0:
        await message.answer("Не удалось получить эмодзи из сообщения.")
        return

    await message.answer(
        f"Добавлено: <b>+{added}</b>\n"
        f"Всего: <b>{len(session)}</b>\n\n"
        "Продолжай или напиши /done",
        parse_mode="HTML",
    )


async def handle_pack_link(message: Message, pack_name: str):
    user_id = message.from_user.id
    status_msg = await message.answer(f"Загружаю пак <code>{pack_name}</code>...", parse_mode="HTML")

    try:
        sticker_set = await tg_call(bot.get_sticker_set, pack_name)
    except Exception as e:
        await status_msg.edit_text(f"Пак не найден: <code>{e}</code>", parse_mode="HTML")
        return

    if sticker_set.sticker_type != "custom_emoji":
        await status_msg.edit_text(
            "Это не пак кастомных эмодзи.\n"
            "Нужна ссылка вида <code>t.me/addemoji/...</code>",
            parse_mode="HTML",
        )
        return

    session = user_sessions.get(user_id, [])
    existing_ids = {item["file_unique_id"] for item in session}
    added = 0

    for sticker in sticker_set.stickers:
        if len(session) >= MAX_SESSION_EMOJI:
            break
        if sticker.file_unique_id in existing_ids:
            continue

        session.append(
            {
                "custom_emoji_id": getattr(sticker, "custom_emoji_id", "") or "",
                "file_id": sticker.file_id,
                "file_unique_id": sticker.file_unique_id,
                "is_animated": sticker.is_animated,
                "is_video": sticker.is_video,
                "thumb_file_id": getattr(getattr(sticker, "thumbnail", None), "file_id", ""),
                "emoji": sticker.emoji or "🙂",
            }
        )
        existing_ids.add(sticker.file_unique_id)
        added += 1

    user_sessions[user_id] = session
    await status_msg.edit_text(
        f"Из пака «<b>{sticker_set.title}</b>» добавлено: <b>{added}</b>\n"
        f"Всего: <b>{len(session)}</b>\n\n"
        "Продолжай добавлять или напиши /done",
        parse_mode="HTML",
    )


async def create_sticker_pack(message: Message, user_id: int, pack_name: str, title: str):
    session = user_sessions.get(user_id, [])
    if not session:
        await message.edit_text("Сессия истекла. Начни заново через /newpack")
        return

    bot_info = await tg_call(bot.get_me)
    full_name = f"{pack_name}_by_{bot_info.username}"
    stickers_input: list[InputSticker] = []
    failed = 0
    skipped_video = 0

    for idx, item in enumerate(session):
        downloaded: Path | None = None
        converted_video: Path | None = None
        resized: Path | None = None
        preview: Path | None = None

        try:
            ext = ".tgs" if item["is_animated"] else (".webm" if item["is_video"] else ".webp")
            source_file_id = item["file_id"]
            file_path = TEMP_DIR / f"{user_id}_{idx}_{item['file_unique_id']}{ext}"
            downloaded = await download_sticker(bot, source_file_id, file_path)

            if not downloaded:
                failed += 1
                continue

            if not item["is_animated"] and not item["is_video"]:
                resized = await resize_for_sticker(downloaded, size=512)
                use_path = resized or downloaded
                sticker_file = BufferedInputFile(use_path.read_bytes(), filename=f"s_{idx}.webp")
                fmt = "static"
            elif item["is_animated"]:
                sticker_file = BufferedInputFile(downloaded.read_bytes(), filename=f"s_{idx}.tgs")
                fmt = "animated"
            else:
                converted_video = await convert_webm_for_sticker(downloaded)
                if converted_video:
                    sticker_file = BufferedInputFile(converted_video.read_bytes(), filename=f"s_{idx}.webm")
                    fmt = "video"
                elif item.get("thumb_file_id"):
                    preview_path = TEMP_DIR / f"{user_id}_{idx}_{item['file_unique_id']}_thumb.jpg"
                    preview = await download_sticker(bot, item["thumb_file_id"], preview_path)
                    if not preview:
                        skipped_video += 1
                        stats["skipped_video_total"] += 1
                        continue
                    resized = await resize_for_sticker(preview, size=512)
                    use_path = resized or preview
                    sticker_file = BufferedInputFile(use_path.read_bytes(), filename=f"s_{idx}.webp")
                    fmt = "static"
                else:
                    skipped_video += 1
                    stats["skipped_video_total"] += 1
                    continue

            stickers_input.append(
                InputSticker(
                    sticker=sticker_file,
                    emoji_list=[item["emoji"]],
                    format=fmt,
                )
            )

        except Exception as e:
            logger.error("Стикер %s ошибка: %s", idx, e)
            failed += 1
        finally:
            if resized:
                resized.unlink(missing_ok=True)
            if preview:
                preview.unlink(missing_ok=True)
            if converted_video:
                converted_video.unlink(missing_ok=True)
            if downloaded:
                downloaded.unlink(missing_ok=True)

    if not stickers_input:
        await message.edit_text("Не удалось обработать ни одного эмодзи. Попробуй другой пак.")
        user_sessions.pop(user_id, None)
        return

    try:
        await tg_call(
            bot.create_new_sticker_set,
            user_id=user_id,
            name=full_name,
            title=title,
            stickers=stickers_input,
            sticker_type="regular",
        )

        link = f"https://t.me/addstickers/{full_name}"
        text = (
            f"🎉 <b>Стикер-пак готов!</b>\n\n"
            f"🏷 <b>{title}</b>\n"
            f"🖼 Стикеров: <b>{len(stickers_input)}</b>"
        )
        if failed:
            text += f"\n⚠️ Ошибок обработки: {failed}"
        if skipped_video:
            text += f"\n⚠️ Пропущено video-emoji: {skipped_video}"
        text += f"\n\n🔗 <a href='{link}'>Добавить стикеры</a>"

        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="Добавить стикеры", url=link)],
                [InlineKeyboardButton(text="Создать еще", callback_data="create_pack")],
            ]
        )
        await message.edit_text(text, parse_mode="HTML", reply_markup=kb)

    except Exception as e:
        err = str(e)
        logger.error("Ошибка создания пака: %s", err)
        if "already occupied" in err or "STICKERSET_INVALID" in err:
            hint = "Имя пака уже занято. Попробуй другое."
        elif "PEER_ID_INVALID" in err:
            hint = "Сначала напиши боту в личку хотя бы один раз."
        elif "STICKER_VIDEO_DIMENSIONS" in err:
            hint = "Telegram отклонил video-emoji по размерам."
        else:
            hint = f"<code>{err}</code>"
        await message.edit_text(f"Ошибка: {hint}", parse_mode="HTML")
    finally:
        user_sessions.pop(user_id, None)


@dp.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    if is_spam(message.from_user.id):
        return
    if not await ensure_subscription_message(message):
        return

    user_sessions.pop(message.from_user.id, None)
    await state.clear()
    await message.answer("Отменено. Нажми /start для меню.")


async def main():
    logger.info("Бот запускается...")
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())
