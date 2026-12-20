import re
import sqlite3
from contextlib import closing
from datetime import datetime

from aiogram import BaseMiddleware, F, Router, types
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from engine import DRONE_NAMES


ADMIN_ID = 8203948836
ADMIN_COMMAND_PATTERN = re.compile(
    r"^/Админ(?:@[A-Za-z0-9_]+)?\s*$",
    re.IGNORECASE,
)
DB_NAME = "game_bot.db"
STARTING_COINS = 100
STARTING_ENERGY = 5
MAX_SQLITE_INTEGER = 2**63 - 1
TARGETS_PER_PAGE = 10


class AdminStates(StatesGroup):
    choosing_target_method = State()
    waiting_for_username = State()
    selecting_target = State()
    waiting_for_coins = State()
    selecting_drone = State()
    waiting_for_drone = State()
    confirming_ban = State()
    confirming_reset = State()


admin_router = Router(name="admin_panel")
admin_router.message.filter(
    F.chat.type == "private",
    F.from_user.id == ADMIN_ID,
)
admin_router.callback_query.filter(
    F.message.chat.type == "private",
    F.from_user.id == ADMIN_ID,
)


def is_user_banned(tg_id):
    with closing(sqlite3.connect(DB_NAME)) as conn:
        row = conn.execute(
            "SELECT is_banned FROM users WHERE tg_id = ?",
            (tg_id,),
        ).fetchone()
    return bool(row and row[0])


def sync_user_profile(user):
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            conn.execute(
                "UPDATE users SET username = ?, display_name = ? WHERE tg_id = ?",
                (user.username, user.full_name, user.id),
            )


class BannedUserMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user:
            if user.id != ADMIN_ID and is_user_banned(user.id):
                return None
            sync_user_profile(user)
        return await handler(event, data)


def build_admin_main_keyboard():
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="💰 Выдать монеты", callback_data="admin:coins")
    keyboard.button(text="🚁 Выдать дроны", callback_data="admin:drones")
    keyboard.button(text="🚫 Бан / разбан", callback_data="admin:ban")
    keyboard.button(text="♻️ Сбросить аккаунт", callback_data="admin:reset")
    keyboard.button(text="Закрыть", callback_data="admin:close")
    keyboard.adjust(1)
    return keyboard.as_markup()


def build_admin_back_keyboard():
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="← В админ-панель", callback_data="admin:main")
    return keyboard.as_markup()


def build_target_method_keyboard():
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="Найти по @username", callback_data="admin:target:username")
    keyboard.button(text="Найти в списке", callback_data="admin:target:list")
    keyboard.button(text="← В админ-панель", callback_data="admin:main")
    keyboard.adjust(1)
    return keyboard.as_markup()


def build_admin_target_list_keyboard(targets, offset, total):
    keyboard = InlineKeyboardBuilder()
    for tg_id, display_name in targets:
        keyboard.button(
            text=(display_name or "Без ника")[:40],
            callback_data=f"admin:target:{tg_id}",
        )
    if offset > 0:
        keyboard.button(
            text="← Назад",
            callback_data=f"admin:list:{max(0, offset - TARGETS_PER_PAGE)}",
        )
    if offset + TARGETS_PER_PAGE < total:
        keyboard.button(
            text="Далее →",
            callback_data=f"admin:list:{offset + TARGETS_PER_PAGE}",
        )
    keyboard.button(text="Отмена", callback_data="admin:main")
    keyboard.adjust(1)
    return keyboard.as_markup()


def build_drone_keyboard():
    keyboard = InlineKeyboardBuilder()
    for drone_type, drone_name in DRONE_NAMES.items():
        keyboard.button(
            text=drone_name,
            callback_data=f"admin:drone:{drone_type}",
        )
    keyboard.button(text="← В админ-панель", callback_data="admin:main")
    keyboard.adjust(1)
    return keyboard.as_markup()


def build_ban_confirmation_keyboard(is_banned):
    keyboard = InlineKeyboardBuilder()
    action = "unban" if is_banned else "ban"
    label = "Снять бан" if is_banned else "Забанить"
    keyboard.button(text=label, callback_data=f"admin:{action}:confirm")
    keyboard.button(text="Отмена", callback_data="admin:main")
    keyboard.adjust(1)
    return keyboard.as_markup()


def parse_positive_values(text, count):
    parts = (text or "").split()
    if len(parts) != count:
        return None
    try:
        values = tuple(int(part) for part in parts)
    except ValueError:
        return None
    if any(value <= 0 or value > MAX_SQLITE_INTEGER for value in values):
        return None
    return values


def get_player(tg_id):
    with closing(sqlite3.connect(DB_NAME)) as conn:
        return conn.execute(
            """SELECT username, is_banned, display_name
               FROM users WHERE tg_id = ?""",
            (tg_id,),
        ).fetchone()


def find_player_by_username(username):
    username = (username or "").strip().removeprefix("@")
    if not username or any(character.isspace() for character in username):
        return None
    with closing(sqlite3.connect(DB_NAME)) as conn:
        return conn.execute(
            """SELECT tg_id FROM users
               WHERE username IS NOT NULL AND username = ? COLLATE NOCASE
               ORDER BY tg_id LIMIT 1""",
            (username,),
        ).fetchone()


def get_admin_targets(offset):
    with closing(sqlite3.connect(DB_NAME)) as conn:
        total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        targets = conn.execute(
            """SELECT tg_id, display_name FROM users
               ORDER BY display_name COLLATE NOCASE, tg_id
               LIMIT ? OFFSET ?""",
            (TARGETS_PER_PAGE, offset),
        ).fetchall()
    return targets, total


def add_coins(tg_id, amount):
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT coins FROM users WHERE tg_id = ?",
                (tg_id,),
            ).fetchone()
            if not row:
                return "missing", None
            if row[0] + amount > MAX_SQLITE_INTEGER:
                return "overflow", None
            balance = row[0] + amount
            conn.execute(
                "UPDATE users SET coins = ? WHERE tg_id = ?",
                (balance, tg_id),
            )
    return "ok", balance


def add_drone(tg_id, drone_type, amount):
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """SELECT quantity FROM drone_inventory
                   WHERE user_id = ? AND type = ?""",
                (tg_id, drone_type),
            ).fetchone()
            if not row:
                return "missing", None
            if row[0] + amount > MAX_SQLITE_INTEGER:
                return "overflow", None
            quantity = row[0] + amount
            conn.execute(
                """UPDATE drone_inventory SET quantity = ?
                   WHERE user_id = ? AND type = ?""",
                (quantity, tg_id, drone_type),
            )
    return "ok", quantity


def set_player_banned(tg_id, is_banned):
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT is_banned FROM users WHERE tg_id = ?",
                (tg_id,),
            ).fetchone()
            if not row:
                return "missing"
            if bool(row[0]) == is_banned:
                return "unchanged"
            conn.execute(
                """UPDATE users SET is_banned = ?, is_active = ?
                   WHERE tg_id = ?""",
                (int(is_banned), int(not is_banned), tg_id),
            )
    return "ok"


def reset_player(tg_id):
    now = datetime.now().isoformat(sep=" ")
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            player = conn.execute(
                "SELECT 1 FROM users WHERE tg_id = ?",
                (tg_id,),
            ).fetchone()
            if not player:
                return False
            conn.execute(
                """UPDATE users
                   SET coins = ?, energy = ?, energy_updated_at = ?,
                       last_farm = NULL, last_attack = NULL,
                       shield_until = NULL, recovery_until = NULL
                   WHERE tg_id = ?""",
                (STARTING_COINS, STARTING_ENERGY, now, tg_id),
            )
            conn.execute(
                """UPDATE drone_inventory
                   SET quantity = 0, defense_count = 0
                   WHERE user_id = ?""",
                (tg_id,),
            )
            conn.execute(
                "DELETE FROM building_defense WHERE user_id = ?",
                (tg_id,),
            )
            conn.execute(
                "UPDATE buildings SET hp = max_hp WHERE user_id = ?",
                (tg_id,),
            )
    return True


@admin_router.message(F.text.regexp(ADMIN_COMMAND_PATTERN))
async def open_admin_panel(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "🔐 Панель администратора",
        reply_markup=build_admin_main_keyboard(),
    )


@admin_router.callback_query(F.data == "admin:close")
async def close_admin_panel(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text("Панель администратора закрыта.")
    await callback.answer()


@admin_router.callback_query(F.data == "admin:main")
async def return_to_admin_panel(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text(
        "🔐 Панель администратора",
        reply_markup=build_admin_main_keyboard(),
    )
    await callback.answer()


@admin_router.callback_query(F.data == "admin:coins")
async def request_coins(callback: types.CallbackQuery, state: FSMContext):
    await request_target(callback, state, "coins")
    await callback.answer()


async def request_target(callback, state, action):
    await state.set_data({"action": action})
    await state.set_state(AdminStates.choosing_target_method)
    await callback.message.edit_text(
        "Как найти игрока?",
        reply_markup=build_target_method_keyboard(),
    )


@admin_router.callback_query(F.data == "admin:drones")
async def request_drone_target(callback: types.CallbackQuery, state: FSMContext):
    await request_target(callback, state, "drones")
    await callback.answer()


@admin_router.callback_query(F.data == "admin:ban")
async def request_ban_target(callback: types.CallbackQuery, state: FSMContext):
    await request_target(callback, state, "ban")
    await callback.answer()


@admin_router.callback_query(F.data == "admin:reset")
async def request_reset_target(callback: types.CallbackQuery, state: FSMContext):
    await request_target(callback, state, "reset")
    await callback.answer()


@admin_router.callback_query(
    AdminStates.choosing_target_method,
    F.data == "admin:target:username",
)
async def request_username(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(AdminStates.waiting_for_username)
    await callback.message.edit_text(
        "Введи @username игрока:",
        reply_markup=build_admin_back_keyboard(),
    )
    await callback.answer()


@admin_router.message(AdminStates.waiting_for_username, F.text)
async def select_player_by_username(message: types.Message, state: FSMContext):
    player = find_player_by_username(message.text)
    if not player:
        await message.answer("Игрок с таким @username не найден. Попробуй ещё раз.")
        return
    text, keyboard = await prepare_target_action(state, player[0])
    await message.answer(text, reply_markup=keyboard)


@admin_router.callback_query(
    AdminStates.choosing_target_method,
    F.data == "admin:target:list",
)
async def show_admin_target_list(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(AdminStates.selecting_target)
    targets, total = get_admin_targets(0)
    if not targets:
        await callback.message.edit_text(
            "В списке пока нет игроков.",
            reply_markup=build_admin_back_keyboard(),
        )
    else:
        await callback.message.edit_text(
            "Выбери игрока:",
            reply_markup=build_admin_target_list_keyboard(targets, 0, total),
        )
    await callback.answer()


@admin_router.callback_query(
    AdminStates.selecting_target,
    F.data.startswith("admin:list:"),
)
async def show_admin_target_page(callback: types.CallbackQuery):
    offset = int(callback.data.rsplit(":", 1)[1])
    targets, total = get_admin_targets(offset)
    if not targets:
        await callback.answer("Список игроков изменился. Открой его заново.", show_alert=True)
        return
    await callback.message.edit_reply_markup(
        reply_markup=build_admin_target_list_keyboard(targets, offset, total),
    )
    await callback.answer()


@admin_router.callback_query(
    AdminStates.selecting_target,
    F.data.startswith("admin:target:"),
)
async def select_player_from_list(callback: types.CallbackQuery, state: FSMContext):
    tg_id = int(callback.data.rsplit(":", 1)[1])
    text, keyboard = await prepare_target_action(state, tg_id)
    await callback.message.edit_text(text, reply_markup=keyboard)
    await callback.answer()


async def prepare_target_action(state: FSMContext, tg_id):
    data = await state.get_data()
    action = data.get("action")
    player = get_player(tg_id)
    if not player:
        await state.clear()
        return "Игрок не найден. Открой админ-панель и начни заново.", build_admin_main_keyboard()
    display_name = player[2] or "Без ника"
    await state.update_data(target_id=tg_id)

    if action == "coins":
        await state.set_state(AdminStates.waiting_for_coins)
        return (
            f"Игрок: {display_name}. Введи количество монет:",
            build_admin_back_keyboard(),
        )
    if action == "drones":
        await state.set_state(AdminStates.selecting_drone)
        return (
            f"Выбери тип дрона для игрока {display_name}:",
            build_drone_keyboard(),
        )
    if action == "ban":
        is_banned = bool(player[1])
        await state.update_data(ban_action="unban" if is_banned else "ban")
        await state.set_state(AdminStates.confirming_ban)
        operation = "снять бан с" if is_banned else "забанить"
        return (
            f"Игрок {display_name} "
            f"{'уже забанен' if is_banned else 'сейчас активен'}. "
            f"Подтвердить действие: {operation}?",
            build_ban_confirmation_keyboard(is_banned),
        )
    if action == "reset":
        await state.set_state(AdminStates.confirming_reset)
        return (
            f"Сбросить аккаунт игрока {display_name} к стартовому состоянию?\n"
            "Будут обнулены дроны и оборона, здания восстановлены, "
            "монеты и энергия вернутся к стартовым значениям. "
            "Бан, если есть, сохранится.",
            types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text="Подтвердить сброс",
                            callback_data="admin:reset:confirm",
                        )
                    ],
                    [
                        types.InlineKeyboardButton(
                            text="Отмена",
                            callback_data="admin:main",
                        )
                    ],
                ]
            ),
        )

    await state.clear()
    return "Не удалось определить действие. Начни заново.", build_admin_main_keyboard()


@admin_router.message(AdminStates.waiting_for_coins, F.text)
async def grant_coins(message: types.Message, state: FSMContext):
    values = parse_positive_values(message.text, 1)
    if not values:
        await message.answer("Введи одно положительное число — количество монет.")
        return
    data = await state.get_data()
    tg_id = data.get("target_id")
    if not isinstance(tg_id, int):
        await state.clear()
        await message.answer("Не удалось определить игрока. Начни заново.")
        return
    amount = values[0]
    result, balance = add_coins(tg_id, amount)
    if result == "missing":
        await message.answer("Игрок не найден. Проверь ID и попробуй снова.")
        return
    if result == "overflow":
        await message.answer("Итоговый баланс превышает допустимое значение.")
        return
    await state.clear()
    await message.answer(
        f"Игроку {tg_id} добавлено {amount} монет. Баланс: {balance}.",
        reply_markup=build_admin_main_keyboard(),
    )


@admin_router.callback_query(
    AdminStates.selecting_drone,
    F.data.startswith("admin:drone:"),
)
async def select_drone(callback: types.CallbackQuery, state: FSMContext):
    drone_type = callback.data.rsplit(":", 1)[1]
    if drone_type not in DRONE_NAMES:
        await callback.answer("Неизвестный тип дрона.", show_alert=True)
        return
    await state.update_data(drone_type=drone_type)
    await state.set_state(AdminStates.waiting_for_drone)
    await callback.message.edit_text(
        f"Введи количество дронов «{DRONE_NAMES[drone_type]}»:",
        reply_markup=build_admin_back_keyboard(),
    )
    await callback.answer()


@admin_router.message(AdminStates.waiting_for_drone, F.text)
async def grant_drones(message: types.Message, state: FSMContext):
    values = parse_positive_values(message.text, 1)
    if not values:
        await message.answer("Введи одно положительное число — количество дронов.")
        return
    data = await state.get_data()
    tg_id = data.get("target_id")
    drone_type = data.get("drone_type")
    if not isinstance(tg_id, int) or drone_type not in DRONE_NAMES:
        await state.clear()
        await message.answer("Не удалось определить игрока или тип дрона. Начни заново.")
        return
    amount = values[0]
    result, quantity = add_drone(tg_id, drone_type, amount)
    if result == "missing":
        await message.answer("Игрок или его инвентарь не найден. Проверь ID.")
        return
    if result == "overflow":
        await message.answer("Итоговое количество превышает допустимое значение.")
        return
    await state.clear()
    await message.answer(
        f"Игроку {tg_id} добавлено {amount} дронов "
        f"«{DRONE_NAMES[drone_type]}». Всего: {quantity}.",
        reply_markup=build_admin_main_keyboard(),
    )


@admin_router.callback_query(
    AdminStates.confirming_ban,
    F.data.in_({"admin:ban:confirm", "admin:unban:confirm"}),
)
async def confirm_ban_action(callback: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    tg_id = data.get("target_id")
    action = data.get("ban_action")
    should_ban = callback.data == "admin:ban:confirm"
    if not isinstance(tg_id, int) or action != ("ban" if should_ban else "unban"):
        await state.clear()
        await callback.answer("Данные операции устарели. Начни заново.", show_alert=True)
        return
    if should_ban and tg_id == ADMIN_ID:
        await callback.answer("Нельзя забанить собственный аккаунт.", show_alert=True)
        return

    result = set_player_banned(tg_id, should_ban)
    if result != "ok":
        await state.clear()
        message = "Игрок не найден." if result == "missing" else "Статус игрока уже изменён."
        await callback.message.edit_text(
            message,
            reply_markup=build_admin_main_keyboard(),
        )
        await callback.answer()
        return

    notification = ""
    if should_ban:
        try:
            await callback.bot.send_message(
                tg_id,
                "Ваш аккаунт заблокирован администратором.",
            )
        except (TelegramForbiddenError, TelegramBadRequest):
            notification = (
                "\nНе удалось отправить уведомление в личку: "
                "игрок должен открыть бота."
            )
    await state.clear()
    await callback.message.edit_text(
        f"Игрок {tg_id} {'забанен' if should_ban else 'разбанен'}."
        f"{notification}",
        reply_markup=build_admin_main_keyboard(),
    )
    await callback.answer()


@admin_router.callback_query(
    AdminStates.confirming_reset,
    F.data == "admin:reset:confirm",
)
async def confirm_reset(callback: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    tg_id = data.get("target_id")
    if not isinstance(tg_id, int) or not reset_player(tg_id):
        await state.clear()
        await callback.message.edit_text(
            "Игрок не найден.",
            reply_markup=build_admin_main_keyboard(),
        )
        await callback.answer()
        return
    await state.clear()
    await callback.message.edit_text(
        f"Аккаунт игрока {tg_id} сброшен к стартовому состоянию.",
        reply_markup=build_admin_main_keyboard(),
    )
    await callback.answer()
