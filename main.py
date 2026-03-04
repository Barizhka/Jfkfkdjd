import os
import asyncio
import logging
import re
from datetime import datetime
from contextlib import suppress
from typing import Optional, Tuple

from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command, CommandObject
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv
import aiosqlite

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_IDS = list(map(int, os.getenv("ADMIN_IDS", "").split(","))) if os.getenv("ADMIN_IDS") else []

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())

# ========== База данных ==========
DB_PATH = "database.db"

async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER UNIQUE,
                username TEXT,
                first_name TEXT,
                last_name TEXT,
                registered_date TEXT,
                balance INTEGER DEFAULT 0,
                total_deals INTEGER DEFAULT 0,
                last_deal_time INTEGER DEFAULT 0
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS reviews (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                from_user_id INTEGER,
                to_user_id INTEGER,
                type TEXT CHECK(type IN ('positive', 'negative')),
                comment TEXT,
                photo_id TEXT,
                date TEXT,
                deal_id INTEGER DEFAULT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS deals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                seller_id INTEGER,
                buyer_id INTEGER,
                amount INTEGER,
                status TEXT DEFAULT 'pending',
                created_at TEXT,
                confirmed_by_seller INTEGER DEFAULT 0,
                confirmed_by_buyer INTEGER DEFAULT 0,
                escrow_message_id INTEGER DEFAULT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)
        await db.commit()

async def get_user(telegram_id: int) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM users WHERE telegram_id = ?", (telegram_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None

async def create_user(telegram_id: int, username: str, first_name: str, last_name: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR IGNORE INTO users (telegram_id, username, first_name, last_name, registered_date) VALUES (?, ?, ?, ?, ?)",
            (telegram_id, username, first_name, last_name, datetime.now().isoformat())
        )
        await db.commit()

async def ensure_user_registered(user: types.User):
    """Гарантирует, что пользователь есть в БД. Если нет – создаёт запись."""
    existing = await get_user(user.id)
    if not existing:
        await create_user(user.id, user.username or "", user.first_name or "", user.last_name or "")

async def update_last_deal_time(telegram_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET last_deal_time = ? WHERE telegram_id = ?", (int(datetime.now().timestamp()), telegram_id))
        await db.commit()

async def can_create_deal(telegram_id: int) -> Tuple[bool, int]:
    user = await get_user(telegram_id)
    if not user:
        return False, 0
    last = user['last_deal_time']
    now = int(datetime.now().timestamp())
    if now - last < 300:
        return False, last + 300 - now
    return True, 0

# ========== Клавиатуры ==========
def main_menu_keyboard():
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="🚀 Создать сделку (≈7%)", callback_data="create_deal"))
    builder.row(
        InlineKeyboardButton(text="🔍 Поиск", callback_data="search"),
        InlineKeyboardButton(text="👤 Профиль", callback_data="my_profile")
    )
    return builder.as_markup()

def profile_keyboard(owner: bool, target_user_id: int):
    builder = InlineKeyboardBuilder()
    if owner:
        builder.row(
            InlineKeyboardButton(text="Мои сделки", callback_data="my_deals"),
            InlineKeyboardButton(text="Моя репутация", callback_data="my_reputation")
        )
        builder.row(
            InlineKeyboardButton(text="💳 Депозит", callback_data="deposit"),
            InlineKeyboardButton(text="◀️ Назад", callback_data="back_to_main")
        )
    else:
        builder.row(
            InlineKeyboardButton(text="🛒 Пригласить в сделку", callback_data=f"invite_deal_{target_user_id}"),
            InlineKeyboardButton(text="👤 Репутация", callback_data=f"reputation_{target_user_id}")
        )
    return builder.as_markup()

def reputation_choice_keyboard(user_id: int):
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="Все", callback_data=f"reputation_all_{user_id}"),
        InlineKeyboardButton(text="Положительные", callback_data=f"reputation_pos_{user_id}"),
        InlineKeyboardButton(text="Отрицательные", callback_data=f"reputation_neg_{user_id}")
    )
    return builder.as_markup()

def review_navigation_keyboard(reviews: list, page: int, total_pages: int, user_id: int, filter_type: str):
    builder = InlineKeyboardBuilder()
    nav_row = []
    if page > 0:
        nav_row.append(InlineKeyboardButton(text="◀️", callback_data=f"rep_page_{user_id}_{filter_type}_{page-1}"))
    nav_row.append(InlineKeyboardButton(text=f"{page+1}/{total_pages}", callback_data="ignore"))
    if page < total_pages - 1:
        nav_row.append(InlineKeyboardButton(text="▶️", callback_data=f"rep_page_{user_id}_{filter_type}_{page+1}"))
    builder.row(*nav_row)
    builder.row(InlineKeyboardButton(text="📤 Поделиться профилем", url=f"https://t.me/{bot.username}?start=profile_{user_id}"))
    return builder.as_markup()

# ========== Состояния FSM ==========
class DealStates(StatesGroup):
    choose_role = State()
    enter_amount = State()
    confirm_deal = State()

class SearchStates(StatesGroup):
    enter_username = State()

# ========== Вспомогательные функции ==========
async def display_profile(target_message: Message, target_user_id: int, owner: bool = False):
    """Показывает профиль пользователя (из БД или временный из Telegram)"""
    # Пытаемся получить из БД
    user_db = await get_user(target_user_id)
    if user_db:
        # Статистика репутации
        async with aiosqlite.connect(DB_PATH) as db:
            async with db.execute("SELECT COUNT(*) FROM reviews WHERE to_user_id = ? AND type = 'positive'", (target_user_id,)) as cur:
                pos = (await cur.fetchone())[0]
            async with db.execute("SELECT COUNT(*) FROM reviews WHERE to_user_id = ? AND type = 'negative'", (target_user_id,)) as cur:
                neg = (await cur.fetchone())[0]
            total = pos + neg
            percent_pos = round(pos / total * 100, 2) if total else 0
            percent_neg = round(neg / total * 100, 2) if total else 0

        text = (
            f"👤 @{user_db['username']} (ID: {user_db['telegram_id']})\n\n"
            f"🏆 {total} шт. · {percent_pos}% положительных · {percent_neg}% отрицательных\n"
            f"🛡 {user_db['total_deals']} шт. • {user_db['balance']} RUB сумма сделок\n\n"
            f"💳 Депозит: {user_db['balance']} ( ~ {user_db['balance']} ₽ )\n\n"
            f"📆 Зарегистрирован {datetime.fromisoformat(user_db['registered_date']).strftime('%d %B %Y года')}."
        )
        await target_message.answer(text, reply_markup=profile_keyboard(owner, target_user_id))
        return

    # Если нет в БД, пробуем получить из Telegram
    try:
        chat = await bot.get_chat(target_user_id)
        username = chat.username or ""
        first_name = chat.first_name or ""
        text = (
            f"👤 @{username} (ID: {chat.id})\n\n"
            f"🏆 0 шт. · 0% положительных · 0% отрицательных\n"
            f"🛡 0 шт. • 0 RUB сумма сделок\n\n"
            f"⚠️ Пользователь не зарегистрирован в боте. Для полноценного взаимодействия ему нужно отправить /start.\n\n"
            f"💳 Депозит: 0 ( ~ 0 ₽ )\n\n"
            f"📆 Зарегистрирован: —"
        )
        await target_message.answer(text, reply_markup=profile_keyboard(owner, chat.id))
    except Exception:
        await target_message.answer("Пользователь с таким ID не найден в Telegram.")

# ========== Обработчики ==========
@dp.message(Command("start"))
async def cmd_start(message: Message, command: CommandObject):
    args = command.args
    if args and args.startswith("profile_"):
        try:
            user_id = int(args.split("_")[1])
            await display_profile(message, user_id, owner=(message.from_user.id == user_id))
            return
        except:
            pass

    await ensure_user_registered(message.from_user)
    text = (
        "FPK | Репутация — твоя гарантия безопасности.\n\n"
        "Здесь можно смотреть и сохранять репутацию, а при сомнениях — провести сделку у нас."
    )
    await message.answer(text, reply_markup=main_menu_keyboard())

@dp.message(Command("myprofile"))
async def cmd_myprofile(message: Message):
    await ensure_user_registered(message.from_user)
    await display_profile(message, message.from_user.id, owner=True)

@dp.callback_query(F.data == "my_profile")
async def callback_my_profile(callback: CallbackQuery):
    await ensure_user_registered(callback.from_user)
    await display_profile(callback.message, callback.from_user.id, owner=True)
    await callback.answer()

@dp.callback_query(F.data == "back_to_main")
async def callback_back_to_main(callback: CallbackQuery):
    text = (
        "FPK | Репутация — твоя гарантия безопасности.\n\n"
        "Здесь можно смотреть и сохранять репутацию, а при сомнениях — провести сделку у нас."
    )
    await callback.message.edit_text(text, reply_markup=main_menu_keyboard())
    await callback.answer()

@dp.callback_query(F.data == "search")
async def callback_search(callback: CallbackQuery, state: FSMContext):
    await ensure_user_registered(callback.from_user)
    await callback.message.edit_text("Введите юзернейм пользователя (например, @username):")
    await state.set_state(SearchStates.enter_username)
    await callback.answer()

@dp.message(SearchStates.enter_username)
async def process_search(message: Message, state: FSMContext):
    username = message.text.strip().replace("@", "")
    # Ищем в БД
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM users WHERE username = ?", (username,))
        user_db = await cursor.fetchone()
    if user_db:
        user_db = dict(user_db)
        await display_profile(message, user_db['telegram_id'], owner=False)
        await state.clear()
        return

    # Не нашли в БД – пробуем через Telegram API
    try:
        chat = await bot.get_chat(f"@{username}")
        # Показываем временный профиль
        text = (
            f"👤 @{chat.username} (ID: {chat.id})\n\n"
            f"🏆 0 шт. · 0% положительных · 0% отрицательных\n"
            f"🛡 0 шт. • 0 RUB сумма сделок\n\n"
            f"⚠️ Пользователь не зарегистрирован в боте. Для полноценного взаимодействия ему нужно отправить /start.\n\n"
            f"💳 Депозит: 0 ( ~ 0 ₽ )\n\n"
            f"📆 Зарегистрирован: —"
        )
        await message.answer(text, reply_markup=profile_keyboard(False, chat.id))
    except Exception:
        await message.answer("Пользователь с таким юзернеймом не найден.")
    await state.clear()

@dp.message(Command("id"))
async def cmd_id(message: Message, command: CommandObject):
    if not command.args:
        await message.answer("Укажите юзернейм: /id @username")
        return
    username = command.args.replace("@", "").strip()
    # Аналогично поиску
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM users WHERE username = ?", (username,))
        user_db = await cursor.fetchone()
    if user_db:
        user_db = dict(user_db)
        await display_profile(message, user_db['telegram_id'], owner=False)
        return
    try:
        chat = await bot.get_chat(f"@{username}")
        text = (
            f"👤 @{chat.username} (ID: {chat.id})\n\n"
            f"🏆 0 шт. · 0% положительных · 0% отрицательных\n"
            f"🛡 0 шт. • 0 RUB сумма сделок\n\n"
            f"⚠️ Пользователь не зарегистрирован в боте. Для полноценного взаимодействия ему нужно отправить /start.\n\n"
            f"💳 Депозит: 0 ( ~ 0 ₽ )\n\n"
            f"📆 Зарегистрирован: —"
        )
        await message.answer(text, reply_markup=profile_keyboard(False, chat.id))
    except Exception:
        await message.answer("Пользователь с таким юзернеймом не найден.")

# ========== Репутация ==========
@dp.message(F.photo, F.caption.regexp(r'^(\+реп|-реп)\s+@?(\w+)\s*(.*)$'))
async def add_review(message: Message):
    await ensure_user_registered(message.from_user)
    match = re.match(r'^(\+реп|-реп)\s+@?(\w+)\s*(.*)$', message.caption)
    if not match:
        return
    rep_type = match.group(1)
    target_username = match.group(2)
    comment = match.group(3).strip()

    if not message.photo:
        await message.reply("Необходимо прикрепить фото к отзыву.")
        return

    # Находим целевого пользователя
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM users WHERE username = ?", (target_username,))
        target_user = await cursor.fetchone()
    if not target_user:
        await message.reply("Пользователь с таким юзернеймом не зарегистрирован в боте.")
        return
    target_id = target_user['telegram_id']

    # Проверка на частоту
    today_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT COUNT(*) FROM reviews WHERE from_user_id = ? AND to_user_id = ? AND date >= ?",
            (message.from_user.id, target_id, today_start)
        ) as cur:
            count = (await cur.fetchone())[0]
    if count > 0:
        await message.reply("Вы уже оставляли отзыв этому пользователю сегодня. Попробуйте завтра.")
        return

    photo_id = message.photo[-1].file_id
    review_type = 'positive' if rep_type == '+реп' else 'negative'
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO reviews (from_user_id, to_user_id, type, comment, photo_id, date) VALUES (?, ?, ?, ?, ?, ?)",
            (message.from_user.id, target_id, review_type, comment, photo_id, datetime.now().isoformat())
        )
        await db.commit()

    await message.reply(f"✅ Отзыв оставлен пользователю @{target_username}.")
    try:
        await bot.send_message(
            target_id,
            f"🎉 Вам оставили {'положительный' if review_type == 'positive' else 'отрицательный'} отзыв в профиль!"
        )
    except:
        pass

@dp.callback_query(F.data.startswith("reputation_"))
async def callback_reputation(callback: CallbackQuery):
    data = callback.data.split("_")
    if len(data) == 2:  # reputation_user_id
        user_id = int(data[1])
        # Проверяем, зарегистрирован ли пользователь
        user = await get_user(user_id)
        if not user:
            await callback.message.edit_text("Пользователь не зарегистрирован в боте, отзывов нет.")
            await callback.answer()
            return
        await callback.message.edit_text(
            "Выберите тип репутации для просмотра:",
            reply_markup=reputation_choice_keyboard(user_id)
        )
    elif len(data) == 3:  # reputation_all_user_id
        filter_type = data[1]
        user_id = int(data[2])
        await show_reputation(callback.message, user_id, filter_type, page=0)
    await callback.answer()

async def show_reputation(message: Message, user_id: int, filter_type: str, page: int):
    user = await get_user(user_id)
    if not user:
        await message.edit_text("Пользователь не зарегистрирован в боте, отзывов нет.")
        return

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        if filter_type == 'all':
            query = "SELECT * FROM reviews WHERE to_user_id = ? ORDER BY date DESC LIMIT 5 OFFSET ?"
            params = (user_id, page*5)
        else:
            query = "SELECT * FROM reviews WHERE to_user_id = ? AND type = ? ORDER BY date DESC LIMIT 5 OFFSET ?"
            params = (user_id, filter_type, page*5)
        cursor = await db.execute(query, params)
        rows = await cursor.fetchall()
        reviews = [dict(row) for row in rows]

        if filter_type == 'all':
            cursor = await db.execute("SELECT COUNT(*) FROM reviews WHERE to_user_id = ?", (user_id,))
        else:
            cursor = await db.execute("SELECT COUNT(*) FROM reviews WHERE to_user_id = ? AND type = ?", (user_id, filter_type))
        total_count = (await cursor.fetchone())[0]

    if not reviews:
        await message.edit_text("У пользователя пока нет отзывов.")
        return

    lines = [f"🏆 Информация по репутации пользователя"]
    for r in reviews:
        from_user = await get_user(r['from_user_id'])
        from_username = from_user['username'] if from_user else "Неизвестно"
        date = datetime.fromisoformat(r['date']).strftime('%d.%m.%Y')
        sign = "✅" if r['type'] == 'positive' else "❌"
        lines.append(f"{sign} От @{from_username} – {date}")

    total_pages = (total_count + 4) // 5
    await message.edit_text(
        "\n".join(lines),
        reply_markup=review_navigation_keyboard(reviews, page, total_pages, user_id, filter_type)
    )

@dp.callback_query(F.data.startswith("rep_page_"))
async def rep_page_callback(callback: CallbackQuery):
    _, _, user_id, filter_type, page = callback.data.split("_")
    user_id = int(user_id)
    page = int(page)
    await show_reputation(callback.message, user_id, filter_type, page)
    await callback.answer()

# ========== Сделки ==========
@dp.callback_query(F.data == "create_deal")
async def create_deal_start(callback: CallbackQuery, state: FSMContext):
    await ensure_user_registered(callback.from_user)
    can, wait = await can_create_deal(callback.from_user.id)
    if not can:
        minutes = wait // 60
        seconds = wait % 60
        await callback.message.edit_text(f"Вы можете создавать сделку раз в 5 минут. Подождите {minutes} мин {seconds} сек.")
        await callback.answer()
        return

    await callback.message.edit_text("Кем вы являетесь в сделке?", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Продавец", callback_data="deal_role_seller"),
         InlineKeyboardButton(text="Покупатель", callback_data="deal_role_buyer")]
    ]))
    await state.set_state(DealStates.choose_role)
    await callback.answer()

@dp.callback_query(DealStates.choose_role, F.data.startswith("deal_role_"))
async def deal_role_chosen(callback: CallbackQuery, state: FSMContext):
    role = callback.data.split("_")[2]
    await state.update_data(role=role)
    await callback.message.edit_text("Введите сумму сделки в RUB:")
    await state.set_state(DealStates.enter_amount)
    await callback.answer()

@dp.message(DealStates.enter_amount)
async def deal_amount_entered(message: Message, state: FSMContext):
    try:
        amount = int(message.text.strip())
        if amount <= 0:
            raise ValueError
    except:
        await message.reply("Введите корректное положительное число.")
        return

    await state.update_data(amount=amount)
    await message.answer("Введите @username второй стороны (пользователь должен быть зарегистрирован в боте):")
    await state.set_state(DealStates.confirm_deal)

@dp.message(DealStates.confirm_deal)
async def deal_confirm(message: Message, state: FSMContext):
    username = message.text.strip().replace("@", "")
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM users WHERE username = ?", (username,))
        other_user = await cursor.fetchone()
    if not other_user:
        await message.reply("Пользователь не зарегистрирован в боте. Попросите его отправить /start.")
        return

    data = await state.get_data()
    amount = data['amount']
    role = data['role']
    creator_id = message.from_user.id
    other_id = other_user['telegram_id']

    if role == 'seller':
        seller_id = creator_id
        buyer_id = other_id
    else:
        seller_id = other_id
        buyer_id = creator_id

    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "INSERT INTO deals (seller_id, buyer_id, amount, created_at) VALUES (?, ?, ?, ?)",
            (seller_id, buyer_id, amount, datetime.now().isoformat())
        )
        deal_id = cursor.lastrowid
        await db.commit()

    await update_last_deal_time(creator_id)

    deal_text = (
        f"📦 Вам предложение сделки!\n"
        f"Продавец: @{(await get_user(seller_id))['username']}\n"
        f"Покупатель: @{(await get_user(buyer_id))['username']}\n"
        f"Сумма: {amount} RUB\n\n"
        f"Для подтверждения нажмите кнопку ниже."
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Принять", callback_data=f"accept_deal_{deal_id}"),
         InlineKeyboardButton(text="❌ Отклонить", callback_data=f"reject_deal_{deal_id}")]
    ])
    try:
        await bot.send_message(other_id, deal_text, reply_markup=keyboard)
        await message.answer("Предложение отправлено второй стороне.")
    except:
        await message.answer("Не удалось отправить сообщение второй стороне. Возможно, он не запускал бота.")

    await state.clear()

@dp.callback_query(F.data.startswith("accept_deal_"))
async def accept_deal(callback: CallbackQuery):
    deal_id = int(callback.data.split("_")[2])
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM deals WHERE id = ?", (deal_id,))
        deal = await cursor.fetchone()
        if not deal:
            await callback.answer("Сделка не найдена.")
            return
        if deal['status'] != 'pending':
            await callback.answer("Сделка уже обработана.")
            return

        await db.execute("UPDATE deals SET status = 'accepted' WHERE id = ?", (deal_id,))
        await db.commit()

    await callback.message.edit_text("Сделка принята! Теперь покупатель должен оплатить.")
    buyer_id = deal['buyer_id']
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💳 Я оплатил", callback_data=f"deal_paid_{deal_id}")]
    ])
    await bot.send_message(buyer_id, f"Продавец принял сделку №{deal_id}. После оплаты нажмите кнопку.", reply_markup=keyboard)
    await callback.answer()

@dp.callback_query(F.data.startswith("deal_paid_"))
async def deal_paid(callback: CallbackQuery):
    deal_id = int(callback.data.split("_")[2])
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE deals SET confirmed_by_buyer = 1 WHERE id = ?", (deal_id,))
        await db.commit()
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM deals WHERE id = ?", (deal_id,))
        deal = await cursor.fetchone()

    await callback.message.edit_text("Статус оплаты отмечен. Ожидайте подтверждения продавца.")
    seller_id = deal['seller_id']
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Подтвердить получение", callback_data=f"deal_confirm_receipt_{deal_id}")]
    ])
    await bot.send_message(seller_id, f"Покупатель отметил оплату по сделке №{deal_id}. Подтвердите получение средств.", reply_markup=keyboard)
    await callback.answer()

@dp.callback_query(F.data.startswith("deal_confirm_receipt_"))
async def deal_confirm_receipt(callback: CallbackQuery):
    deal_id = int(callback.data.split("_")[3])
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE deals SET confirmed_by_seller = 1 WHERE id = ?", (deal_id,))
        await db.commit()
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM deals WHERE id = ?", (deal_id,))
        deal = await cursor.fetchone()

    if deal['confirmed_by_seller'] and deal['confirmed_by_buyer']:
        await db.execute("UPDATE users SET balance = balance + ? WHERE telegram_id = ?", (deal['amount'], deal['seller_id']))
        await db.execute("UPDATE users SET balance = balance - ? WHERE telegram_id = ?", (deal['amount'], deal['buyer_id']))
        await db.execute("UPDATE deals SET status = 'completed' WHERE id = ?", (deal_id,))
        await db.commit()
        await callback.message.edit_text("Сделка завершена! Средства переведены продавцу.")
        await bot.send_message(deal['buyer_id'], f"Сделка №{deal_id} завершена. Продавец подтвердил получение.")
    else:
        await callback.message.edit_text("Вы подтвердили получение. Ожидаем подтверждения от покупателя.")
    await callback.answer()

# ========== Запуск ==========
async def main():
    await init_db()
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
