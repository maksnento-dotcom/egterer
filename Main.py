import asyncio
import logging
import os
import random
import sqlite3
from contextlib import closing
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from math import ceil

from aiogram import BaseMiddleware, Bot, Dispatcher, F, types
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramForbiddenError, TelegramNetworkError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.utils.keyboard import InlineKeyboardBuilder
from admin_panel import BannedUserMiddleware, admin_router
from dotenv import load_dotenv

from engine import DRONE_NAMES, calculate_raid

load_dotenv()

DB_NAME = "game_bot.db"
DRONE_PRICES = {
    "kamikaze": 5,
    "bomber": 15,
    "interceptor": 10,
    "shooter": 10,
}
ATTACK_DRONES = ("kamikaze", "bomber", "shooter")
DEFENSE_DRONES = ("interceptor", "shooter")
BUILDING_NAMES = {
    "hq": "Штаб",
    "factory": "Фабрика",
    "aa": "ПВО",
    "power_plant": "Электростанция",
}
BUILDING_HP = {
    "hq": 50,
    "factory": 25,
    "aa": 20,
    "power_plant": 20,
}
MAX_SQUAD_SIZE = 5
MAX_ENERGY = 20
ATTACK_COOLDOWN = timedelta(minutes=15)
ENERGY_REGEN_INTERVAL = timedelta(minutes=30)
INITIAL_ENERGY = 5
CURRENT_WINDOW_OWNER = ContextVar("current_window_owner", default=None)


def register_callback_window(chat_id, message_id, owner_id):
    if owner_id is None:
        return
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            conn.execute(
                """INSERT INTO callback_window_owners
                   (chat_id, message_id, owner_tg_id, created_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(chat_id, message_id) DO UPDATE SET
                       owner_tg_id = excluded.owner_tg_id,
                       created_at = excluded.created_at""",
                (
                    chat_id,
                    message_id,
                    owner_id,
                    datetime.now(timezone.utc).isoformat(sep=" "),
                ),
            )


def get_callback_window_owner(chat_id, message_id):
    with closing(sqlite3.connect(DB_NAME)) as conn:
        row = conn.execute(
            """SELECT owner_tg_id FROM callback_window_owners
               WHERE chat_id = ? AND message_id = ?""",
            (chat_id, message_id),
        ).fetchone()
    return row[0] if row else None


def callback_window_allows(user_id, chat_id, chat_type, owner_id):
    if owner_id is not None:
        return user_id == owner_id
    return chat_type == "private" and user_id == chat_id


class CallbackWindowOwnerMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        if isinstance(event, types.CallbackQuery):
            message = event.message
            if message is None:
                await event.answer("Это окно больше недоступно.", show_alert=True)
                return None

            chat = message.chat
            owner_id = get_callback_window_owner(chat.id, message.message_id)
            if not callback_window_allows(
                event.from_user.id,
                chat.id,
                chat.type,
                owner_id,
            ):
                await event.answer(
                    "Это окно другого игрока.",
                    show_alert=True,
                )
                return None

        user = getattr(event, "from_user", None)
        token = CURRENT_WINDOW_OWNER.set(user.id if user else None)
        try:
            return await handler(event, data)
        finally:
            CURRENT_WINDOW_OWNER.reset(token)


class CallbackWindowRequestMiddleware(BaseRequestMiddleware):
    async def __call__(self, make_request, bot, method):
        result = await make_request(bot, method)
        reply_markup = getattr(method, "reply_markup", None)
        if not getattr(reply_markup, "inline_keyboard", None):
            return result

        chat_id = getattr(method, "chat_id", None)
        message_id = getattr(method, "message_id", None)
        result_chat = getattr(result, "chat", None)
        if result_chat is not None:
            chat_id = result_chat.id
        if message_id is None:
            message_id = getattr(result, "message_id", None)

        try:
            chat_id = int(chat_id)
        except (TypeError, ValueError):
            return result
        if message_id is None:
            return result

        owner_id = CURRENT_WINDOW_OWNER.get()
        if chat_id > 0:
            owner_id = chat_id
        register_callback_window(chat_id, message_id, owner_id)
        return result


dp = Dispatcher(storage=MemoryStorage())
dp.message.middleware(BannedUserMiddleware())
dp.message.middleware(CallbackWindowOwnerMiddleware())
dp.callback_query.middleware(BannedUserMiddleware())
dp.callback_query.middleware(CallbackWindowOwnerMiddleware())
dp.include_router(admin_router)


class AttackStates(StatesGroup):
    waiting_username = State()
    selecting_target = State()
    selecting_building = State()
    selecting_drones = State()


class DefenseStates(StatesGroup):
    selecting_building = State()
    selecting = State()


class FarmStates(StatesGroup):
    playing = State()
    finished = State()


class ClanStates(StatesGroup):
    waiting_name = State()
    waiting_treasury_deposit = State()
    waiting_treasury_withdraw = State()
    waiting_tax = State()
    waiting_garrison_count = State()


def build_main_menu_keyboard():
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="👤 Профиль", callback_data="menu:profile")
    keyboard.button(text="🌾 Фарм", callback_data="menu:farm")
    keyboard.button(text="🚁 Магазин", callback_data="menu:shop")
    keyboard.button(text="⚔️ Атака", callback_data="menu:attack")
    keyboard.button(text="🛡 Настроить оборону", callback_data="defense:start")
    keyboard.button(text="🏗 База", callback_data="menu:base")
    keyboard.button(text="🏆 Достижения", callback_data="menu:achievements")
    keyboard.button(text="🏰 Кланы", callback_data="menu:clans")
    keyboard.adjust(2, 2, 2, 2)
    return keyboard.as_markup()


def build_private_reply_keyboard():
    return types.ReplyKeyboardMarkup(
        keyboard=[
            [
                types.KeyboardButton(text="👤 Профиль"),
                types.KeyboardButton(text="🌾 Фарм"),
            ],
            [
                types.KeyboardButton(text="🚁 Магазин"),
                types.KeyboardButton(text="⚔️ Атака"),
            ],
            [
                types.KeyboardButton(text="🛡 Оборона"),
                types.KeyboardButton(text="🏰 Кланы"),
            ],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


CLAN_BUILDINGS = {
    "town_hall": {
        "name": "Ратуша",
        "hp": 500,
        "build_price": 0,
        "repair_price": 300,
    },
    "treasury": {
        "name": "Казна",
        "hp": 250,
        "build_price": 0,
        "repair_price": 125,
    },
    "air_defense": {
        "name": "ПВО",
        "hp": 200,
        "build_price": 250,
        "repair_price": 100,
    },
    "missile_silo": {
        "name": "Ракетная шахта",
        "hp": 200,
        "build_price": 500,
        "repair_price": 150,
    },
}
CLAN_MISSILE_PRICE = 50
CLAN_MISSILE_MIN_DAMAGE = 10
CLAN_MISSILE_MAX_DAMAGE = 30
CLAN_ROLE_NAMES = {
    "leader": "👑 Лидер",
    "officer": "👮‍♀️ Офицер",
    "member": "🪖 Рядовой",
}


def get_user_clan(tg_id):
    with closing(sqlite3.connect(DB_NAME)) as conn:
        row = conn.execute(
            """SELECT c.id, c.name, c.leader_id, c.coins, c.tax_percent,
                      c.suzerain_id, c.shield_until, c.independent_until
               FROM clan_members AS m
               JOIN clans AS c ON c.id = m.clan_id
               WHERE m.tg_id = ?""",
            (tg_id,),
        ).fetchone()
        if not row:
            return None
        member = conn.execute(
            "SELECT role FROM clan_members WHERE clan_id = ? AND tg_id = ?",
            (row[0], tg_id),
        ).fetchone()
    return row, member[0]


def get_clan_buildings(clan_id):
    with closing(sqlite3.connect(DB_NAME)) as conn:
        rows = conn.execute(
            "SELECT type, hp, max_hp FROM clan_buildings WHERE clan_id = ?",
            (clan_id,),
        ).fetchall()
    return {building_type: (hp, max_hp) for building_type, hp, max_hp in rows}


def get_clan_garrison(clan_id, building_type):
    with closing(sqlite3.connect(DB_NAME)) as conn:
        rows = conn.execute(
            """SELECT drone_type, SUM(count) FROM clan_garrison
               WHERE clan_id = ? AND building_type = ?
               GROUP BY drone_type""",
            (clan_id, building_type),
        ).fetchall()
    return {drone_type: count for drone_type, count in rows}


def build_clans_menu_keyboard(has_clan):
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="🏰 Кланы", callback_data="clan:list")
    if has_clan:
        keyboard.button(text="👥 Мой клан", callback_data="clan:my")
    else:
        keyboard.button(text="➕ Создать клан", callback_data="clan:create")
    keyboard.button(text="⬅️ Главное меню", callback_data="menu:main")
    keyboard.adjust(1)
    return keyboard.as_markup()


def build_my_clan_keyboard(role, is_vassal=False):
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="🏰 Кланы", callback_data="clan:list")
    keyboard.button(text="🛡 Настроить оборону", callback_data="clan:defense")
    keyboard.button(text="💰 Казна", callback_data="clan:treasury")
    if is_vassal:
        keyboard.button(text="🏳️ Объявить независимость", callback_data="clan:independence")
    if role in ("leader", "officer"):
        keyboard.button(text="⚙️ Управление", callback_data="clan:manage")
    keyboard.button(text="⬅️ Назад", callback_data="menu:clans")
    keyboard.adjust(2, 2, 1)
    return keyboard.as_markup()


def build_clan_management_keyboard():
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="👥 Участники", callback_data="clan:members")
    keyboard.button(text="🏗 Стройка/починка", callback_data="clan:build")
    keyboard.button(text="🛒 Магазин ракет", callback_data="clan:shop")
    keyboard.button(text="🗑 Расформировать клан", callback_data="clan:disband")
    keyboard.button(text="⬅️ Назад", callback_data="clan:my")
    keyboard.adjust(2, 1, 1)
    return keyboard.as_markup()


def build_diplomacy_request_keyboard(from_clan_id, relation):
    keyboard = InlineKeyboardBuilder()
    keyboard.button(
        text="✅ Принять мир" if relation == "peace" else "✅ Принять пакт",
        callback_data=f"clan:diplomacy:accept:{from_clan_id}",
    )
    keyboard.button(
        text="❌ Отклонить предложение",
        callback_data=f"clan:diplomacy:reject:{from_clan_id}",
    )
    keyboard.adjust(1)
    return keyboard.as_markup()


def build_garrison_building_keyboard(clan_id):
    keyboard = InlineKeyboardBuilder()
    buildings = get_clan_buildings(clan_id)
    for building_type, (hp, max_hp) in buildings.items():
        name = CLAN_BUILDINGS.get(building_type, {}).get("name", building_type)
        keyboard.button(
            text=f"🏰 {name} — {hp}/{max_hp} HP",
            callback_data=f"clan:garrison:building:{building_type}",
        )
    keyboard.button(text="⬅️ Назад", callback_data="clan:my")
    keyboard.adjust(1)
    return keyboard.as_markup()


def build_garrison_controls_keyboard(building_type, counts):
    keyboard = InlineKeyboardBuilder()
    for drone_type, icon in (("shooter", "🎯"), ("interceptor", "🛡")):
        count = counts.get(drone_type, 0)
        label = DRONE_NAMES[drone_type]
        keyboard.button(
            text=f"➖ {icon} {label} ({count})",
            callback_data=f"clan:garrison:remove:{building_type}:{drone_type}",
        )
        keyboard.button(
            text=f"➕ {icon} {label}",
            callback_data=f"clan:garrison:add:{building_type}:{drone_type}",
        )
    keyboard.button(text="⬅️ К зданиям", callback_data="clan:defense")
    keyboard.adjust(2, 2, 1)
    return keyboard.as_markup()


def apply_clan_vassalization(conn, clan_id, suzerain_id, now=None):
    now = now or datetime.now()
    shield_until = now + timedelta(hours=24)
    conn.execute(
        "UPDATE clans SET suzerain_id = NULL, shield_until = NULL, independent_until = NULL "
        "WHERE suzerain_id = ?",
        (clan_id,),
    )
    conn.execute(
        """UPDATE clans
           SET suzerain_id = ?, shield_until = ?, independent_until = ?
           WHERE id = ?""",
        (
            suzerain_id,
            shield_until.isoformat(sep=" "),
            (now + timedelta(hours=24)).isoformat(sep=" "),
            clan_id,
        ),
    )


def vassalize_clan(clan_id, suzerain_id):
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            apply_clan_vassalization(conn, clan_id, suzerain_id)


def transfer_vassals(old_suzerain_id, new_suzerain_id):
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            conn.execute(
                "UPDATE clans SET suzerain_id = NULL, shield_until = NULL, independent_until = NULL "
                "WHERE suzerain_id = ?",
                (old_suzerain_id,),
            )


def init_db():
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            conn.execute(
                f"""CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY,
                    tg_id INTEGER UNIQUE,
                    username TEXT,
                    display_name TEXT,
                    coins INTEGER DEFAULT 100,
                    last_farm DATETIME,
                    shield_until DATETIME,
                    recovery_until DATETIME,
                    is_active INTEGER DEFAULT 0,
                    is_banned INTEGER NOT NULL DEFAULT 0,
                    energy INTEGER NOT NULL DEFAULT {INITIAL_ENERGY},
                    energy_updated_at DATETIME
                )"""
            )
            user_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()
            }
            if "last_attack" not in user_columns:
                conn.execute("ALTER TABLE users ADD COLUMN last_attack DATETIME")
            if "is_banned" not in user_columns:
                conn.execute(
                    "ALTER TABLE users ADD COLUMN is_banned INTEGER NOT NULL DEFAULT 0"
                )
            if "energy" not in user_columns:
                conn.execute(
                    f"ALTER TABLE users ADD COLUMN energy INTEGER NOT NULL DEFAULT {INITIAL_ENERGY}"
                )
            if "energy_updated_at" not in user_columns:
                conn.execute("ALTER TABLE users ADD COLUMN energy_updated_at DATETIME")
            if "display_name" not in user_columns:
                conn.execute("ALTER TABLE users ADD COLUMN display_name TEXT")
            if "total_damage" not in user_columns:
                conn.execute(
                    "ALTER TABLE users ADD COLUMN total_damage INTEGER NOT NULL DEFAULT 0"
                )
            now = datetime.now()
            conn.execute(
                "UPDATE users SET energy_updated_at = ? WHERE energy_updated_at IS NULL",
                (now.isoformat(sep=" "),),
            )
            conn.execute(
                "UPDATE users SET energy = MIN(energy, ?)",
                (MAX_ENERGY,),
            )

            conn.execute(
                """CREATE TABLE IF NOT EXISTS buildings (
                    user_id INTEGER,
                    type TEXT,
                    hp INTEGER,
                    max_hp INTEGER,
                    last_tick DATETIME,
                    FOREIGN KEY(user_id) REFERENCES users(tg_id)
                )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS drone_inventory (
                    user_id INTEGER NOT NULL,
                    type TEXT NOT NULL,
                    quantity INTEGER NOT NULL DEFAULT 0,
                    defense_count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (user_id, type),
                    FOREIGN KEY(user_id) REFERENCES users(tg_id)
                )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS building_defense (
                    user_id INTEGER NOT NULL,
                    building_type TEXT NOT NULL,
                    drone_type TEXT NOT NULL,
                    count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (user_id, building_type, drone_type),
                    FOREIGN KEY(user_id) REFERENCES users(tg_id)
                )"""
            )
            conn.execute(
                """INSERT OR IGNORE INTO building_defense
                   (user_id, building_type, drone_type, count)
                   SELECT inventory.user_id, 'hq', inventory.type,
                          inventory.defense_count
                   FROM drone_inventory AS inventory
                   WHERE inventory.defense_count > 0
                     AND NOT EXISTS (
                         SELECT 1 FROM building_defense
                         WHERE user_id = inventory.user_id
                     )"""
            )
            user_ids = [
                row[0] for row in conn.execute("SELECT tg_id FROM users").fetchall()
            ]
            for building_type, hp in BUILDING_HP.items():
                conn.execute(
                    """INSERT OR IGNORE INTO buildings
                       (user_id, type, hp, max_hp, last_tick)
                       SELECT users.tg_id, ?, ?, ?, ? FROM users
                       WHERE NOT EXISTS (
                           SELECT 1 FROM buildings
                           WHERE user_id = users.tg_id AND type = ?
                       )""",
                    (
                        building_type,
                        hp,
                        hp,
                        now.isoformat(sep=" "),
                        building_type,
                    ),
                )
                conn.execute(
                    """UPDATE buildings
                       SET hp = CASE WHEN hp = max_hp THEN ? ELSE MIN(hp, ?) END,
                           max_hp = ?
                       WHERE type = ?""",
                    (hp, hp, hp, building_type),
                )
            conn.executemany(
                """INSERT OR IGNORE INTO drone_inventory (user_id, type)
                   VALUES (?, ?)""",
                [
                    (user_id, drone_type)
                    for user_id in user_ids
                    for drone_type in DRONE_PRICES
                ],
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS clans (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT UNIQUE NOT NULL,
                    leader_id INTEGER NOT NULL,
                    coins INTEGER NOT NULL DEFAULT 0,
                    missiles INTEGER NOT NULL DEFAULT 0,
                    tax_percent INTEGER NOT NULL DEFAULT 0,
                    suzerain_id INTEGER,
                    shield_until DATETIME,
                    independent_until DATETIME,
                    created_at DATETIME NOT NULL
                )"""
            )
            clan_columns = {
                row[1]
                for row in conn.execute("PRAGMA table_info(clans)").fetchall()
            }
            if "missiles" not in clan_columns:
                conn.execute(
                    "ALTER TABLE clans ADD COLUMN missiles INTEGER NOT NULL DEFAULT 0"
                )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS clan_members (
                    clan_id INTEGER NOT NULL,
                    tg_id INTEGER NOT NULL,
                    role TEXT NOT NULL DEFAULT 'member',
                    joined_at DATETIME NOT NULL,
                    PRIMARY KEY (clan_id, tg_id)
                )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS clan_buildings (
                    clan_id INTEGER NOT NULL,
                    type TEXT NOT NULL,
                    hp INTEGER NOT NULL,
                    max_hp INTEGER NOT NULL,
                    PRIMARY KEY (clan_id, type)
                )"""
            )
            conn.execute("DELETE FROM clan_buildings WHERE type = 'agency'")
            conn.execute("DELETE FROM clan_buildings WHERE type = 'prison'")
            conn.execute(
                """CREATE TABLE IF NOT EXISTS clan_diplomacy (
                    clan_id INTEGER NOT NULL,
                    other_clan_id INTEGER NOT NULL,
                    relation TEXT NOT NULL,
                    PRIMARY KEY (clan_id, other_clan_id)
                )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS clan_market (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    unit_type TEXT NOT NULL,
                    price INTEGER NOT NULL,
                    expires_at DATETIME NOT NULL
                )"""
            )
            for table in (
                "agent_market_state",
                "agent_market_offers",
                "clan_agents",
                "agent_names",
                "agent_operations",
                "clan_agent_casus_belli",
            ):
                conn.execute(f"DROP TABLE IF EXISTS {table}")
            conn.execute(
                """CREATE TABLE IF NOT EXISTS callback_window_owners (
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    owner_tg_id INTEGER NOT NULL,
                    created_at DATETIME NOT NULL,
                    PRIMARY KEY (chat_id, message_id)
                )"""
            )
            conn.execute(
                "DELETE FROM callback_window_owners WHERE created_at < ?",
                (
                    (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(
                        sep=" "
                    ),
                ),
            )
            conn.execute("DROP TABLE IF EXISTS clan_prisoners")
            conn.execute(
                """CREATE TABLE IF NOT EXISTS clan_garrison (
                    clan_id INTEGER NOT NULL,
                    tg_id INTEGER NOT NULL,
                    building_type TEXT NOT NULL,
                    drone_type TEXT NOT NULL,
                    count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (clan_id, tg_id, building_type, drone_type)
                )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS clan_join_requests (
                    clan_id INTEGER NOT NULL,
                    tg_id INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at DATETIME NOT NULL,
                    PRIMARY KEY (clan_id, tg_id)
                )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS clan_diplomacy_requests (
                    from_clan_id INTEGER NOT NULL,
                    to_clan_id INTEGER NOT NULL,
                    relation TEXT NOT NULL,
                    created_at DATETIME NOT NULL,
                    PRIMARY KEY (from_clan_id, to_clan_id)
                )"""
            )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_clan_members_single_clan "
                "ON clan_members (tg_id)"
            )


def get_user(tg_id):
    with closing(sqlite3.connect(DB_NAME)) as conn:
        return conn.execute(
            """SELECT id, tg_id, username, display_name, coins, is_active
               FROM users WHERE tg_id = ?""",
            (tg_id,),
        ).fetchone()


def get_inventory(tg_id):
    with closing(sqlite3.connect(DB_NAME)) as conn:
        rows = conn.execute(
            "SELECT type, quantity FROM drone_inventory WHERE user_id = ?",
            (tg_id,),
        ).fetchall()
    return {drone_type: quantity for drone_type, quantity in rows}


def get_available_attack_inventory(tg_id):
    with closing(sqlite3.connect(DB_NAME)) as conn:
        rows = conn.execute(
            """SELECT inventory.type, inventory.quantity,
                      inventory.defense_count,
                      COALESCE(SUM(garrison.count), 0)
               FROM drone_inventory AS inventory
               LEFT JOIN clan_garrison AS garrison
                 ON garrison.tg_id = inventory.user_id
                AND garrison.drone_type = inventory.type
               WHERE inventory.user_id = ?
               GROUP BY inventory.type, inventory.quantity,
                        inventory.defense_count""",
            (tg_id,),
        ).fetchall()
    return {
        drone_type: max(0, quantity - defense_count - garrisoned)
        for drone_type, quantity, defense_count, garrisoned in rows
    }


def get_defense_counts(tg_id):
    with closing(sqlite3.connect(DB_NAME)) as conn:
        rows = conn.execute(
            "SELECT type, defense_count FROM drone_inventory WHERE user_id = ?",
            (tg_id,),
        ).fetchall()
    return {drone_type: count for drone_type, count in rows}


def get_building_defense_counts(tg_id, building_type):
    with closing(sqlite3.connect(DB_NAME)) as conn:
        rows = conn.execute(
            """SELECT drone_type, count FROM building_defense
               WHERE user_id = ? AND building_type = ?""",
            (tg_id, building_type),
        ).fetchall()
    return {drone_type: count for drone_type, count in rows}


def get_building_defense_stock(tg_id, building_type):
    with closing(sqlite3.connect(DB_NAME)) as conn:
        inventory_rows = conn.execute(
            "SELECT type, quantity FROM drone_inventory WHERE user_id = ?",
            (tg_id,),
        ).fetchall()
        assigned_rows = conn.execute(
            """SELECT drone_type, SUM(count) FROM building_defense
               WHERE user_id = ? AND building_type != ?
               GROUP BY drone_type""",
            (tg_id, building_type),
        ).fetchall()
    inventory = dict(inventory_rows)
    assigned_elsewhere = dict(assigned_rows)
    return {
        drone_type: max(
            0, quantity - assigned_elsewhere.get(drone_type, 0)
        )
        for drone_type, quantity in inventory.items()
    }


def get_attack_wait(tg_id):
    with closing(sqlite3.connect(DB_NAME)) as conn:
        row = conn.execute(
            "SELECT last_attack FROM users WHERE tg_id = ? AND is_active = 1",
            (tg_id,),
        ).fetchone()
    if not row or not row[0]:
        return 0
    remaining = (
        datetime.fromisoformat(str(row[0])) + ATTACK_COOLDOWN - datetime.now()
    ).total_seconds()
    return max(0, ceil(remaining))


def regenerate_energy(conn, tg_id, now):
    row = conn.execute(
        "SELECT energy, energy_updated_at FROM users WHERE tg_id = ?",
        (tg_id,),
    ).fetchone()
    if not row:
        raise RuntimeError(f"Не найден игрок {tg_id} для обновления энергии.")

    energy, updated_at = row
    last_update = (
        datetime.fromisoformat(str(updated_at)) if updated_at else now
    )
    power_plant = conn.execute(
        """SELECT 1 FROM buildings
           WHERE user_id = ? AND type = 'power_plant' AND hp > 0""",
        (tg_id,),
    ).fetchone()
    if power_plant:
        intervals = int(
            (now - last_update).total_seconds()
            // ENERGY_REGEN_INTERVAL.total_seconds()
        )
        if intervals > 0:
            energy = min(MAX_ENERGY, energy + intervals)
            last_update += ENERGY_REGEN_INTERVAL * intervals
    else:
        last_update = now

    conn.execute(
        "UPDATE users SET energy = ?, energy_updated_at = ? WHERE tg_id = ?",
        (energy, last_update.isoformat(sep=" "), tg_id),
    )
    return energy


def get_energy(tg_id):
    now = datetime.now()
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            return regenerate_energy(conn, tg_id, now)


def register_user(tg_id, username, display_name):
    buildings = [
        (building_type, hp, hp) for building_type, hp in BUILDING_HP.items()
    ]
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            now = datetime.now()
            cur = conn.execute(
                """INSERT OR IGNORE INTO users
                   (tg_id, username, display_name, is_active)
                   VALUES (?, ?, ?, 1)""",
                (tg_id, username, display_name),
            )
            conn.execute(
                "UPDATE users SET username = ?, display_name = ? WHERE tg_id = ?",
                (username, display_name, tg_id),
            )
            conn.execute(
                """UPDATE users SET energy_updated_at = ?
                   WHERE tg_id = ? AND energy_updated_at IS NULL""",
                (now.isoformat(sep=" "), tg_id),
            )
            if cur.rowcount:
                conn.executemany(
                    """INSERT INTO buildings
                       (user_id, type, hp, max_hp, last_tick)
                       VALUES (?, ?, ?, ?, ?)""",
                    [
                        (tg_id, building, hp, max_hp, now.isoformat(sep=" "))
                        for building, hp, max_hp in buildings
                    ],
                )
            conn.executemany(
                """INSERT OR IGNORE INTO drone_inventory (user_id, type)
                   VALUES (?, ?)""",
                [(tg_id, drone_type) for drone_type in DRONE_PRICES],
            )


def build_shop_keyboard():
    keyboard = InlineKeyboardBuilder()
    for drone_type, price in DRONE_PRICES.items():
        keyboard.button(
            text=f"{DRONE_NAMES[drone_type]} — {price} монет",
            callback_data=f"shop:{drone_type}",
        )
    keyboard.button(text="⬅️ Главное меню", callback_data="menu:main")
    keyboard.adjust(1)
    return keyboard.as_markup()


def build_attack_menu():
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="Найти по юзу", callback_data="attack:username")
    keyboard.button(text="Найти в списке", callback_data="attack:list")
    keyboard.button(text="Найти случайного", callback_data="attack:random")
    keyboard.button(text="⬅️ Главное меню", callback_data="menu:main")
    keyboard.adjust(1)
    return keyboard.as_markup()


def build_target_list_keyboard(targets, offset):
    keyboard = InlineKeyboardBuilder()
    page = targets[offset : offset + 10]
    for tg_id, display_name in page:
        label = display_name or "Без ника"
        keyboard.button(
            text=label[:40],
            callback_data=f"attack:target:{tg_id}",
        )
    if offset > 0:
        keyboard.button(text="← Назад", callback_data=f"attack:page:{max(0, offset - 10)}")
    if offset + 10 < len(targets):
        keyboard.button(text="Далее →", callback_data=f"attack:page:{offset + 10}")
    keyboard.button(text="Отмена", callback_data="cancel")
    keyboard.adjust(1)
    return keyboard.as_markup()


def build_building_keyboard(buildings, prefix="attack"):
    keyboard = InlineKeyboardBuilder()
    for building_type, hp, max_hp in buildings:
        keyboard.button(
            text=f"{BUILDING_NAMES.get(building_type, building_type)} — {hp}/{max_hp} HP",
            callback_data=f"{prefix}:building:{building_type}",
        )
    keyboard.button(text="Отмена", callback_data="cancel")
    keyboard.adjust(1)
    return keyboard.as_markup()


def build_selection_keyboard(stock, selected, drone_types, prefix, can_confirm):
    keyboard = InlineKeyboardBuilder()
    labels = {
        drone_type: (
            f"{DRONE_NAMES[drone_type]}: "
            f"{selected.get(drone_type, 0)}/{stock.get(drone_type, 0)}"
        )
        for drone_type in drone_types
    }
    label_width = max(map(len, labels.values()), default=0)

    for drone_type in drone_types:
        keyboard.button(
            text="−",
            callback_data=f"{prefix}:remove:{drone_type}",
        )
        keyboard.button(
            text=labels[drone_type] + "\u2007" * (label_width - len(labels[drone_type])),
            callback_data="noop",
        )
        keyboard.button(
            text="+",
            callback_data=f"{prefix}:add:{drone_type}",
        )
    if can_confirm:
        button_text = "Начать налёт" if prefix == "attack" else "Сохранить оборону"
        callback_data = "attack:launch" if prefix == "attack" else "defense:save"
        keyboard.button(text=button_text, callback_data=callback_data)
    keyboard.button(text="Отмена", callback_data="cancel")
    row_sizes = [3] * len(drone_types)
    if can_confirm:
        row_sizes.append(1)
    row_sizes.append(1)
    keyboard.adjust(*row_sizes)
    return keyboard.as_markup()


def get_active_targets(exclude_tg_id):
    with closing(sqlite3.connect(DB_NAME)) as conn:
        return conn.execute(
            """SELECT tg_id, display_name FROM users
               WHERE is_active = 1 AND tg_id != ?
               ORDER BY display_name COLLATE NOCASE, tg_id""",
            (exclude_tg_id,),
        ).fetchall()


def get_live_buildings(tg_id):
    with closing(sqlite3.connect(DB_NAME)) as conn:
        return conn.execute(
            """SELECT type, hp, max_hp FROM buildings
               WHERE user_id = ? AND hp > 0
               ORDER BY CASE type
                   WHEN 'hq' THEN 1 WHEN 'factory' THEN 2 WHEN 'aa' THEN 3
                   WHEN 'power_plant' THEN 4 ELSE 5 END""",
            (tg_id,),
        ).fetchall()


FARM_COOLDOWN = timedelta(hours=1)
FARM_RETRY_COST = 25
FARM_MINES = 6
FARM_SAFE_REWARD = (5, 10, 15, 25, 40)


def get_farm_reward(safe_count):
    if safe_count <= 0:
        return 0
    if safe_count <= len(FARM_SAFE_REWARD):
        return sum(FARM_SAFE_REWARD[:safe_count])
    return sum(FARM_SAFE_REWARD)


def split_farm_reward(conn, tg_id, reward):
    membership = conn.execute(
        """SELECT m.clan_id, c.suzerain_id
           FROM clan_members AS m
           JOIN clans AS c ON c.id = m.clan_id
           WHERE m.tg_id = ?""",
        (tg_id,),
    ).fetchone()
    if not membership:
        return reward, 0, None

    clan_id, suzerain_id = membership
    treasury_clan_id = suzerain_id or clan_id
    tax_row = conn.execute(
        "SELECT tax_percent FROM clans WHERE id = ?",
        (treasury_clan_id,),
    ).fetchone()
    tax_percent = tax_row[0] if tax_row else 0
    tax = reward * max(0, min(100, tax_percent)) // 100
    return reward - tax, tax, treasury_clan_id


def build_farm_grid(opened, mines, exploded_index=None, revealed=False):
    keyboard = InlineKeyboardBuilder()
    for index in range(25):
        if revealed and index in mines:
            text = "💥" if index == exploded_index else "💣"
            callback_data = "noop"
        elif index in opened:
            text = "✅"
            callback_data = "noop"
        else:
            text = "⬜"
            callback_data = f"farm:cell:{index}"
        keyboard.button(text=text, callback_data=callback_data)
    keyboard.adjust(*([5] * 5))
    return keyboard.as_markup()


def build_farm_playing_keyboard(opened, mines):
    keyboard = build_farm_grid(opened, mines)
    keyboard.inline_keyboard.append([
        types.InlineKeyboardButton(
            text="Забрать награду",
            callback_data="farm:collect",
        )
    ])
    return keyboard


def build_farm_explosion_grid(opened, mines, exploded_index):
    keyboard = build_farm_grid(
        opened,
        mines,
        exploded_index=exploded_index,
        revealed=True,
    )
    keyboard.inline_keyboard.append([
        types.InlineKeyboardButton(
            text=f"Еще раз {FARM_RETRY_COST}🪙",
            callback_data="farm:again",
        )
    ])
    return keyboard


def build_farm_retry_keyboard():
    keyboard = InlineKeyboardBuilder()
    keyboard.button(
        text=f"Участвовать за {FARM_RETRY_COST}🪙",
        callback_data="farm:again",
    )
    keyboard.button(text="⬅️ Главное меню", callback_data="menu:main")
    keyboard.adjust(1)
    return keyboard.as_markup()


def farm_wait_text(last_farm):
    if not last_farm:
        return None
    next_farm = datetime.fromisoformat(str(last_farm)) + FARM_COOLDOWN
    remaining = next_farm - datetime.now()
    if remaining.total_seconds() <= 0:
        return None
    wait_min = max(1, ceil(remaining.total_seconds() / 60))
    hours, minutes = divmod(wait_min, 60)
    if hours:
        return f"{hours} ч {minutes} мин"
    return f"{minutes} мин"


async def start_free_farm(callback, state):
    user = get_user(callback.from_user.id)
    if not user:
        await callback.answer("Сначала создай профиль командой /start.", show_alert=True)
        return

    now = datetime.now()
    with closing(sqlite3.connect(DB_NAME)) as conn:
        row = conn.execute(
            "SELECT last_farm FROM users WHERE tg_id = ?",
            (callback.from_user.id,),
        ).fetchone()
    wait = farm_wait_text(row[0] if row else None)
    if wait:
        await callback.message.edit_text(
            f"🌾 Фарм доступен через {wait}.\n"
            "Можно участвовать снова за плату:",
            reply_markup=build_farm_retry_keyboard(),
        )
        await callback.answer()
        return

    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            conn.execute(
                "UPDATE users SET last_farm = ? WHERE tg_id = ?",
                (now.isoformat(sep=" "), callback.from_user.id),
            )
    await start_farm_game(callback, state)


async def start_paid_farm(callback, state):
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT coins, is_active FROM users WHERE tg_id = ?",
                (callback.from_user.id,),
            ).fetchone()
            if not row or not row[1]:
                await callback.answer("Сначала создай профиль командой /start.", show_alert=True)
                return
            if row[0] < FARM_RETRY_COST:
                await callback.answer(
                    f"Недостаточно монет. Нужно {FARM_RETRY_COST}.",
                    show_alert=True,
                )
                return
            conn.execute(
                "UPDATE users SET coins = coins - ? WHERE tg_id = ?",
                (FARM_RETRY_COST, callback.from_user.id),
            )
    await start_farm_game(callback, state)


async def start_farm_game(callback, state):
    mines = random.sample(range(25), FARM_MINES)
    await state.set_state(FarmStates.playing)
    await state.update_data(
        mines=mines,
        opened=[],
        safe_count=0,
        exploded=False,
    )
    await callback.message.edit_text(
        "🌾 Фарм\nОткрой клетки поля. Если заберешь награду сейчас:\n"
        "Монет: 0",
        reply_markup=build_farm_playing_keyboard([], mines),
    )
    await callback.answer()


async def start_building_selection(target_id, state):
    target = get_user(target_id)
    if not target or not target[5]:
        return "Профиль цели не найден или не активен.", None
    buildings = get_live_buildings(target_id)
    if not buildings:
        return "У этого игрока не осталось целых зданий.", None
    await state.update_data(target_id=target_id)
    await state.set_state(AttackStates.selecting_building)
    target_name = target[2] or f"Игрок {target_id}"
    return (
        f"Цель: {target_name}. Выбери здание для атаки:",
        build_building_keyboard(buildings),
    )


def selection_text(title, selected, limit):
    total = sum(selected.values())
    return f"{title}\nВыбрано: {total}/{limit}."


async def perform_attack(attacker_id, target_id, building_type, selected):
    if attacker_id == target_id:
        return {"error": "Нельзя атаковать самого себя."}
    total_selected = sum(selected.values())
    if not selected or total_selected < 1 or total_selected > MAX_SQUAD_SIZE:
        return {"error": "Нужно выбрать от 1 до 5 дронов."}
    if building_type not in BUILDING_NAMES:
        return {"error": "Неизвестный тип здания."}
    if any(
        drone not in ATTACK_DRONES
        or not isinstance(count, int)
        or count < 0
        for drone, count in selected.items()
    ):
        return {"error": "Выбран некорректный состав отряда."}

    now = datetime.now()
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            attacker = conn.execute(
                "SELECT last_attack FROM users WHERE tg_id = ? AND is_active = 1",
                (attacker_id,),
            ).fetchone()
            target = conn.execute(
                "SELECT username FROM users WHERE tg_id = ? AND is_active = 1",
                (target_id,),
            ).fetchone()
            if not attacker:
                return {"error": "Сначала создай профиль командой /start."}
            if not target:
                return {"error": "Профиль цели больше не активен."}

            if attacker[0]:
                ready_at = datetime.fromisoformat(str(attacker[0])) + ATTACK_COOLDOWN
                remaining = ceil((ready_at - now).total_seconds())
                if remaining > 0:
                    return {
                        "error": (
                            "Следующая атака будет доступна через "
                            f"{max(1, ceil(remaining / 60))} мин."
                        )
                    }

            energy = regenerate_energy(conn, attacker_id, now)
            energy_cost = total_selected
            if energy < energy_cost:
                return {
                    "error": (
                        f"Недостаточно энергии: нужно {energy_cost}, "
                        f"доступно {energy}."
                    )
                }

            stock_rows = conn.execute(
                """SELECT inventory.type, inventory.quantity,
                          inventory.defense_count,
                          COALESCE(SUM(garrison.count), 0)
                   FROM drone_inventory AS inventory
                   LEFT JOIN clan_garrison AS garrison
                     ON garrison.tg_id = inventory.user_id
                    AND garrison.drone_type = inventory.type
                   WHERE inventory.user_id = ?
                   GROUP BY inventory.type, inventory.quantity,
                            inventory.defense_count""",
                (attacker_id,),
            ).fetchall()
            stock = {
                drone_type: max(0, quantity - defense_count - garrisoned)
                for drone_type, quantity, defense_count, garrisoned in stock_rows
            }
            for drone_type, count in selected.items():
                if count > stock.get(drone_type, 0):
                    return {
                        "error": f"Недостаточно дронов «{DRONE_NAMES[drone_type]}»."
                    }

            building = conn.execute(
                """SELECT hp, max_hp FROM buildings
                   WHERE user_id = ? AND type = ? AND hp > 0""",
                (target_id, building_type),
            ).fetchone()
            if not building:
                return {"error": "Это здание уже уничтожено или не найдено."}

            defender_rows = conn.execute(
                """SELECT drone_type, count FROM building_defense
                   WHERE user_id = ? AND building_type = ? AND count > 0""",
                (target_id, building_type),
            ).fetchall()
            attacker_drones = [
                drone_type
                for drone_type, count in selected.items()
                for _ in range(count)
            ]
            defender_drones = [
                drone_type
                for drone_type, count in defender_rows
                for _ in range(count)
            ]
            aa_building = conn.execute(
                "SELECT hp FROM buildings WHERE user_id = ? AND type = 'aa'",
                (target_id,),
            ).fetchone()
            report = await calculate_raid(
                attacker_drones,
                defender_drones,
                bool(aa_building and aa_building[0] > 0),
            )

            for drone_type, count in report["attacker_losses"].items():
                cursor = conn.execute(
                    """UPDATE drone_inventory SET quantity = quantity - ?
                       WHERE user_id = ? AND type = ? AND quantity >= ?""",
                    (count, attacker_id, drone_type, count),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError("Не удалось списать потерянные атакующие дроны.")
            for drone_type, count in report["defender_losses"].items():
                cursor = conn.execute(
                    """UPDATE drone_inventory
                       SET quantity = quantity - ?, defense_count = defense_count - ?
                       WHERE user_id = ? AND type = ?
                         AND quantity >= ? AND defense_count >= ?""",
                    (count, count, target_id, drone_type, count, count),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError("Не удалось списать потерянные дроны защиты.")
                cursor = conn.execute(
                    """UPDATE building_defense SET count = count - ?
                       WHERE user_id = ? AND building_type = ?
                         AND drone_type = ? AND count >= ?""",
                    (count, target_id, building_type, drone_type, count),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError("Не удалось списать защиту здания.")

            hp_after = max(0, building[0] - report["damage"])
            if building_type == "power_plant" and hp_after == 0:
                regenerate_energy(conn, target_id, now)
            conn.execute(
                "UPDATE buildings SET hp = ? WHERE user_id = ? AND type = ?",
                (hp_after, target_id, building_type),
            )
            if hp_after == 0:
                conn.execute(
                    """UPDATE drone_inventory
                       SET defense_count = defense_count - COALESCE(
                           (SELECT SUM(count) FROM building_defense
                        WHERE user_id = ? AND building_type = ?
                          AND drone_type = drone_inventory.type), 0)
                       WHERE user_id = ?""",
                    (target_id, building_type, target_id),
                )
                conn.execute(
                    """DELETE FROM building_defense
                       WHERE user_id = ? AND building_type = ?""",
                    (target_id, building_type),
                )
            cursor = conn.execute(
                """UPDATE users SET energy = energy - ?
                   WHERE tg_id = ? AND energy >= ?""",
                (energy_cost, attacker_id, energy_cost),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Не удалось списать энергию за атаку.")
            conn.execute(
                "UPDATE users SET last_attack = ? WHERE tg_id = ?",
                (now.isoformat(sep=" "), attacker_id),
            )
            conn.execute(
                "UPDATE users SET total_damage = total_damage + ? WHERE tg_id = ?",
                (report["damage"], attacker_id),
            )

    return {
        "target_name": target[0] or f"Игрок {target_id}",
        "building_type": building_type,
        "building_hp_before": building[0],
        "building_max_hp": building[1],
        "building_hp_after": hp_after,
        **report,
    }


def format_attack_result(result):
    if result.get("error"):
        return result["error"]
    lines = [
        f"Налёт на игрока {result['target_name']} завершён.",
        f"Здание: {BUILDING_NAMES.get(result['building_type'], result['building_type'])}",
        (
            f"Урон: {result['damage']}. HP: "
            f"{result['building_hp_after']}/{result['building_max_hp']} "
            f"(было {result['building_hp_before']})."
        ),
        f"Сбито атакующих дронов: {result['downed']}.",
    ]
    if result["building_hp_after"] == 0:
        lines.append(
            f"❌ Здание «{BUILDING_NAMES[result['building_type']]}» уничтожено."
        )
    if result["attacker_losses"]:
        lost = ", ".join(
            f"{DRONE_NAMES[drone]} ×{count}"
            for drone, count in result["attacker_losses"].items()
        )
        lines.append(f"Потери атакующего: {lost}.")
    if result["defender_losses"]:
        lost = ", ".join(
            f"{DRONE_NAMES[drone]} ×{count}"
            for drone, count in result["defender_losses"].items()
        )
        lines.append(f"Потери обороны цели: {lost}.")
    if result["details"]:
        lines.extend(["", *result["details"]])
    return "\n".join(lines)


def format_defense_result(result):
    lines = [
        f"⚠️ Твоё здание «{BUILDING_NAMES[result['building_type']]}» атаковано.",
        (
            f"Урон: {result['damage']}. HP: "
            f"{result['building_hp_after']}/{result['building_max_hp']} "
            f"(было {result['building_hp_before']})."
        ),
    ]
    if result["building_hp_after"] == 0:
        lines.append(
            f"❌ Здание «{BUILDING_NAMES[result['building_type']]}» уничтожено."
        )
    if result["defender_details"]:
        lines.extend(["", *result["defender_details"]])
    else:
        lines.extend(["", "Защитники не вступили в бой."])
    return "\n".join(lines)


def get_profile_text(tg_id, fallback_name):
    user = get_user(tg_id)
    if not user:
        return None

    with closing(sqlite3.connect(DB_NAME)) as conn:
        total_damage = conn.execute(
            "SELECT total_damage FROM users WHERE tg_id = ?",
            (tg_id,),
        ).fetchone()
    energy = get_energy(tg_id)

    return (
        f"👤 {user[3] or fallback_name}\n"
        f"💰 Монеты: {user[4]}\n\n"
        f"⚡ Энергия: {energy}/{MAX_ENERGY} "
        "(−1 за дрон, +1/30 мин при целой электростанции)\n"
        f"💥 Всего нанесено урона: {total_damage[0] if total_damage else 0}"
    )


def get_base_text(tg_id):
    user = get_user(tg_id)
    if not user:
        return None

    with closing(sqlite3.connect(DB_NAME)) as conn:
        builds = conn.execute(
            "SELECT type, hp, max_hp FROM buildings WHERE user_id = ?",
            (tg_id,),
        ).fetchall()
        defense_rows = conn.execute(
            """SELECT building_type, drone_type, count
               FROM building_defense WHERE user_id = ? AND count > 0""",
            (tg_id,),
        ).fetchall()
    defense_by_building = {}
    for building_type, drone_type, count in defense_rows:
        defense_by_building.setdefault(building_type, []).append(
            f"{DRONE_NAMES[drone_type]} ×{count}"
        )
    inventory = get_inventory(tg_id)
    defense = get_defense_counts(tg_id)

    status = "🏗 Состояние базы:\n"
    for building_type, hp, max_hp in builds:
        status += (
            f"- {BUILDING_NAMES.get(building_type, building_type.upper())}: "
            f"{hp}/{max_hp} HP\n"
        )
        assigned = defense_by_building.get(building_type)
        if assigned:
            status += f"  Оборона: {', '.join(assigned)}\n"
    status += "\n🚁 Дроны:\n"
    for drone_type, quantity in inventory.items():
        status += (
            f"- {DRONE_NAMES[drone_type]}: {quantity}"
            f" (в обороне: {defense.get(drone_type, 0)})\n"
        )
    return status


def get_building_repair_cost(hp, max_hp):
    return max(0, max_hp - hp)


def build_base_keyboard(tg_id):
    keyboard = InlineKeyboardBuilder()
    with closing(sqlite3.connect(DB_NAME)) as conn:
        builds = conn.execute(
            "SELECT type, hp, max_hp FROM buildings WHERE user_id = ?",
            (tg_id,),
        ).fetchall()
    for building_type, hp, max_hp in builds:
        cost = get_building_repair_cost(hp, max_hp)
        if cost > 0:
            keyboard.button(
                text=(
                    f"Починить {BUILDING_NAMES.get(building_type, building_type)} "
                    f"— {cost}🪙"
                ),
                callback_data=f"base:repair:{building_type}",
            )
    keyboard.button(text="⬅️ Главное меню", callback_data="menu:main")
    keyboard.adjust(1)
    return keyboard.as_markup()


def shop_text(tg_id):
    user = get_user(tg_id)
    if not user:
        return None
    return f"🚁 Магазин дронов\nТвои монеты: {user[4]}\nВыбери дрон для покупки:"


async def edit_callback_text(callback, text, reply_markup):
    if callback.message.text != text:
        await callback.message.edit_text(text, reply_markup=reply_markup)


@dp.callback_query(F.data == "menu:main")
async def show_main_menu(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await edit_callback_text(
        callback,
        "Главное меню. Выбери действие:",
        build_main_menu_keyboard(),
    )
    await callback.answer()


@dp.callback_query(F.data == "menu:profile")
async def show_profile_button(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    status = get_profile_text(callback.from_user.id, callback.from_user.full_name)
    if status is None:
        await callback.answer("Сначала создай профиль командой /start.", show_alert=True)
        return
    await edit_callback_text(callback, status, build_main_menu_keyboard())
    await callback.answer()


@dp.callback_query(F.data == "menu:base")
async def show_base_button(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    status = get_base_text(callback.from_user.id)
    if status is None:
        await callback.answer("Сначала создай профиль командой /start.", show_alert=True)
        return
    await edit_callback_text(
        callback,
        status,
        build_base_keyboard(callback.from_user.id),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("base:repair:"))
async def repair_base_building(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    building_type = callback.data.rsplit(":", 1)[1]
    if building_type not in BUILDING_NAMES:
        await callback.answer("Неизвестное здание.", show_alert=True)
        return

    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            user = conn.execute(
                "SELECT coins FROM users WHERE tg_id = ?",
                (callback.from_user.id,),
            ).fetchone()
            building = conn.execute(
                "SELECT hp, max_hp FROM buildings WHERE user_id = ? AND type = ?",
                (callback.from_user.id, building_type),
            ).fetchone()
            if not user:
                await callback.answer("Сначала создай профиль командой /start.", show_alert=True)
                return
            if not building:
                await callback.answer("Здание не найдено.", show_alert=True)
                return
            hp, max_hp = building
            cost = get_building_repair_cost(hp, max_hp)
            if cost <= 0:
                await callback.answer("Здание уже полностью починено.", show_alert=True)
                return
            if user[0] < cost:
                await callback.answer(
                    f"Недостаточно монет: нужно {cost}.",
                    show_alert=True,
                )
                return
            conn.execute(
                "UPDATE users SET coins = coins - ? WHERE tg_id = ?",
                (cost, callback.from_user.id),
            )
            conn.execute(
                "UPDATE buildings SET hp = max_hp, last_tick = ? "
                "WHERE user_id = ? AND type = ?",
                (datetime.now().isoformat(sep=" "), callback.from_user.id, building_type),
            )

    status = get_base_text(callback.from_user.id)
    await callback.message.edit_text(
        f"{status}\n\n✅ Починено: {BUILDING_NAMES[building_type]}.",
        reply_markup=build_base_keyboard(callback.from_user.id),
    )
    await callback.answer("Здание починено!")


@dp.callback_query(F.data == "menu:achievements")
async def show_achievements_button(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    if not get_user(callback.from_user.id):
        await callback.answer("Сначала создай профиль командой /start.", show_alert=True)
        return
    await edit_callback_text(
        callback,
        "🏆 Достижения\n\nЭтот раздел появится позже.",
        build_main_menu_keyboard(),
    )
    await callback.answer()


@dp.callback_query(F.data == "menu:clans")
async def show_clans_menu(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    if not get_user(callback.from_user.id):
        await callback.answer("Сначала создай профиль командой /start.", show_alert=True)
        return
    membership = get_user_clan(callback.from_user.id)
    await edit_callback_text(
        callback,
        "Кланы\nВыбери раздел:",
        build_clans_menu_keyboard(membership is not None),
    )
    await callback.answer()


@dp.callback_query(F.data == "clan:create")
async def create_clan_start(callback: types.CallbackQuery, state: FSMContext):
    if not get_user(callback.from_user.id):
        await callback.answer("Сначала создай профиль командой /start.", show_alert=True)
        return
    if get_user_clan(callback.from_user.id):
        await callback.answer("Ты уже состоишь в клане.", show_alert=True)
        return
    await state.set_state(ClanStates.waiting_name)
    await callback.message.edit_text(
        "Отправь название нового клана:",
        reply_markup=build_main_menu_keyboard(),
    )
    await callback.answer()


@dp.message(ClanStates.waiting_name)
async def create_clan_finish(message: types.Message, state: FSMContext):
    name = (message.text or "").strip()
    if len(name) < 3 or len(name) > 40:
        await message.answer("Название клана должно содержать от 3 до 40 символов.")
        return
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            existing_member = conn.execute(
                "SELECT 1 FROM clan_members WHERE tg_id = ?",
                (message.from_user.id,),
            ).fetchone()
            existing_name = conn.execute(
                "SELECT 1 FROM clans WHERE name = ? COLLATE NOCASE",
                (name,),
            ).fetchone()
            if existing_member:
                await state.clear()
                await message.answer("Ты уже состоишь в клане.")
                return
            if existing_name:
                await message.answer("Клан с таким названием уже существует.")
                return
            now = datetime.now()
            cursor = conn.execute(
                """INSERT INTO clans
                   (name, leader_id, coins, tax_percent, created_at)
                   VALUES (?, ?, 0, 0, ?)""",
                (name, message.from_user.id, now.isoformat(sep=" ")),
            )
            clan_id = cursor.lastrowid
            conn.execute(
                """INSERT INTO clan_members
                   (clan_id, tg_id, role, joined_at)
                   VALUES (?, ?, 'leader', ?)""",
                (clan_id, message.from_user.id, now.isoformat(sep=" ")),
            )
            conn.executemany(
                """INSERT INTO clan_buildings
                   (clan_id, type, hp, max_hp) VALUES (?, ?, ?, ?)""",
                [
                    (clan_id, "town_hall", 500, 500),
                    (clan_id, "treasury", 250, 250),
                ],
            )
    await state.clear()
    await message.answer(
        f"Клан «{name}» создан!",
        reply_markup=build_my_clan_keyboard("leader"),
    )


@dp.callback_query(F.data == "clan:my")
async def show_my_clan(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    membership = get_user_clan(callback.from_user.id)
    if not membership:
        await callback.answer("Ты не состоишь в клане.", show_alert=True)
        return
    clan, role = membership
    clan_id, name, coins, tax = clan[0], clan[1], clan[3], clan[4]
    suzerain_id, shield = clan[5], clan[6]
    buildings = get_clan_buildings(clan_id)
    lines = [f"🏰 Клан «{name}»", f"Роль: {CLAN_ROLE_NAMES[role]}"]
    if suzerain_id:
        lines.append("Статус: вассал")
    else:
        lines.append("Статус: независимый")
    if shield:
        try:
            until = datetime.fromisoformat(str(shield))
            if until > datetime.now():
                lines.append(f"🛡 Неуязвимость до {until.strftime('%d.%m %H:%M')}")
        except ValueError:
            pass
    lines.append(f"💰 Казна: {coins} монет")
    lines.append(f"Налог: {tax}%")
    lines.append("\nЗдания:")
    for type_key, info in CLAN_BUILDINGS.items():
        if type_key not in buildings:
            continue
        hp, max_hp = buildings[type_key]
        lines.append(f"- {info['name']}: {hp}/{max_hp} HP")
    await callback.message.edit_text(
        "\n".join(lines),
        reply_markup=build_my_clan_keyboard(role, bool(suzerain_id)),
    )
    await callback.answer()


@dp.callback_query(F.data == "clan:manage")
async def show_clan_management(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    membership = get_user_clan(callback.from_user.id)
    if not membership or membership[1] not in ("leader", "officer"):
        await callback.answer("Управление доступно только лидеру и офицерам.", show_alert=True)
        return
    await callback.message.edit_text(
        f"⚙️ Управление кланом «{membership[0][1]}»",
        reply_markup=build_clan_management_keyboard(),
    )
    await callback.answer()


@dp.callback_query(F.data == "clan:list")
async def show_clan_list(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    with closing(sqlite3.connect(DB_NAME)) as conn:
        clans = conn.execute(
            "SELECT id, name, suzerain_id FROM clans ORDER BY name"
        ).fetchall()
    if not clans:
        await callback.message.edit_text(
            "Пока нет ни одного клана.",
            reply_markup=build_clans_menu_keyboard(get_user_clan(callback.from_user.id) is not None),
        )
        await callback.answer()
        return
    keyboard = InlineKeyboardBuilder()
    for clan_id, name, suzerain_id in clans:
        status = " (вассал)" if suzerain_id else ""
        keyboard.button(text=f"🏰 {name}{status}", callback_data=f"clan:view:{clan_id}")
    keyboard.button(text="⬅️ Назад", callback_data="menu:clans")
    keyboard.adjust(1)
    await callback.message.edit_text("Список кланов:", reply_markup=keyboard.as_markup())
    await callback.answer()


@dp.callback_query(F.data.startswith("clan:view:"))
async def show_clan_detail(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    try:
        clan_id = int(callback.data.rsplit(":", 1)[1])
    except (AttributeError, ValueError):
        await callback.answer("Клан не найден.", show_alert=True)
        return
    with closing(sqlite3.connect(DB_NAME)) as conn:
        clan = conn.execute(
            "SELECT id, name, leader_id, tax_percent, suzerain_id FROM clans WHERE id = ?",
            (clan_id,),
        ).fetchone()
        members = conn.execute(
            "SELECT COUNT(*), SUM(role = 'officer'), SUM(role = 'member') FROM clan_members WHERE clan_id = ?",
            (clan_id,),
        ).fetchone()
    if not clan:
        await callback.answer("Клан не найден.", show_alert=True)
        return
    _, name, leader_id, tax, suzerain_id = clan
    leader = get_user(leader_id)
    leader_name = leader[3] if leader and leader[3] else f"Игрок {leader_id}"
    text = (
        f"🏰 Клан «{name}»\n"
        f"👑 Лидер: {leader_name}\n"
        f"Участников: {members[0]}\n"
        f"Налог: {tax}%\n"
        f"Статус: {'вассал' if suzerain_id else 'независимый'}"
    )

    keyboard = InlineKeyboardBuilder()
    membership = get_user_clan(callback.from_user.id)
    if (
        membership
        and membership[1] == "leader"
        and suzerain_id == membership[0][0]
    ):
        keyboard.button(
            text="🕊 Освободить вассала",
            callback_data=f"clan:free_vassal:{clan_id}",
        )
    if membership and membership[0][0] != clan_id and membership[1] in ("leader", "officer"):
        keyboard.button(text="✉️ Написать лидеру", callback_data=f"clan:leader:{leader_id}")
        with closing(sqlite3.connect(DB_NAME)) as conn:
            relation = conn.execute(
                """SELECT relation FROM clan_diplomacy
                   WHERE clan_id = ? AND other_clan_id = ?""",
                (membership[0][0], clan_id),
            ).fetchone()
        if relation and relation[0] == "war":
            keyboard.button(text="🕊 Предложить мир", callback_data=f"clan:diplomacy:peace:{clan_id}")
            if not suzerain_id:
                keyboard.button(
                    text="🚀 Атаковать клан",
                    callback_data=f"clan:missile:buildings:{clan_id}",
                )
        else:
            keyboard.button(text="⚔️ Объявить войну", callback_data=f"clan:diplomacy:war:{clan_id}")
            keyboard.button(text="🕊 Предложить пакт о ненападении", callback_data=f"clan:diplomacy:peace_pact:{clan_id}")
    if not membership:
        keyboard.button(text="📨 Подать заявку", callback_data=f"clan:join:{clan_id}")
    keyboard.button(text="⬅️ К списку кланов", callback_data="clan:list")
    keyboard.adjust(1)
    await callback.message.edit_text(text, reply_markup=keyboard.as_markup())
    await callback.answer()


@dp.callback_query(F.data == "clan:independence")
async def declare_clan_independence(callback: types.CallbackQuery):
    membership = get_user_clan(callback.from_user.id)
    if not membership or membership[1] != "leader":
        await callback.answer("Объявить независимость может только лидер клана.", show_alert=True)
        return
    clan_id = membership[0][0]
    now = datetime.now()
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            clan = conn.execute(
                """SELECT name, suzerain_id, independent_until
                   FROM clans WHERE id = ?""",
                (clan_id,),
            ).fetchone()
            if not clan or not clan[1]:
                await callback.answer("Клан не является вассалом.", show_alert=True)
                return
            suzerain_id = clan[1]
            if clan[2]:
                until = datetime.fromisoformat(str(clan[2]))
                if until > now:
                    remaining = ceil((until - now).total_seconds() / 3600)
                    await callback.answer(
                        f"Повторно объявить независимость можно через {remaining} ч.",
                        show_alert=True,
                    )
                    return
            conn.execute(
                """INSERT INTO clan_diplomacy (clan_id, other_clan_id, relation)
                   VALUES (?, ?, 'war')
                   ON CONFLICT(clan_id, other_clan_id)
                   DO UPDATE SET relation = 'war'""",
                (clan_id, suzerain_id),
            )
            conn.execute(
                """INSERT INTO clan_diplomacy (clan_id, other_clan_id, relation)
                   VALUES (?, ?, 'war')
                   ON CONFLICT(clan_id, other_clan_id)
                   DO UPDATE SET relation = 'war'""",
                (suzerain_id, clan_id),
            )
            conn.execute(
                "UPDATE clans SET suzerain_id = NULL, shield_until = NULL, "
                "independent_until = ? WHERE id = ?",
                ((now + timedelta(hours=24)).isoformat(sep=" "), clan_id),
            )
    await callback.answer("Независимость объявлена. Между кланами началась война.", show_alert=True)
    await callback.message.edit_text(
        f"🏳️ Клан «{clan[0]}» объявил независимость.",
        reply_markup=build_my_clan_keyboard("leader", False),
    )


@dp.callback_query(F.data.startswith("clan:free_vassal:"))
async def free_vassal(callback: types.CallbackQuery):
    try:
        vassal_id = int(callback.data.rsplit(":", 1)[1])
    except (AttributeError, ValueError):
        await callback.answer("Вассал не найден.", show_alert=True)
        return
    membership = get_user_clan(callback.from_user.id)
    if not membership or membership[1] != "leader":
        await callback.answer("Освободить вассала может только лидер сюзерена.", show_alert=True)
        return
    suzerain_id = membership[0][0]
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            result = conn.execute(
                "UPDATE clans SET suzerain_id = NULL, shield_until = NULL, independent_until = NULL "
                "WHERE id = ? AND suzerain_id = ?",
                (vassal_id, suzerain_id),
            )
            if result.rowcount:
                conn.execute(
                    """DELETE FROM clan_diplomacy
                       WHERE (clan_id = ? AND other_clan_id = ?)
                          OR (clan_id = ? AND other_clan_id = ?)""",
                    (vassal_id, suzerain_id, suzerain_id, vassal_id),
                )
    if not result.rowcount:
        await callback.answer("Клан больше не является вашим вассалом.", show_alert=True)
        return
    await callback.answer("Вассал освобожден.", show_alert=True)
    await callback.message.edit_text("Вассал освобожден от сюзеренной зависимости.")


@dp.callback_query(F.data.startswith("clan:leader:"))
async def contact_clan_leader(callback: types.CallbackQuery):
    try:
        leader_id = int(callback.data.rsplit(":", 1)[1])
    except (AttributeError, ValueError):
        await callback.answer("Лидер не найден.", show_alert=True)
        return
    await callback.answer(
        f"Для связи откройте профиль лидера: tg://user?id={leader_id}",
        show_alert=True,
    )


@dp.callback_query(F.data.startswith("clan:join:"))
async def request_clan_membership(callback: types.CallbackQuery):
    if get_user_clan(callback.from_user.id):
        await callback.answer("Ты уже состоишь в клане.", show_alert=True)
        return
    try:
        clan_id = int(callback.data.rsplit(":", 1)[1])
    except (AttributeError, ValueError):
        await callback.answer("Клан не найден.", show_alert=True)
        return
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            clan = conn.execute(
                "SELECT name, leader_id FROM clans WHERE id = ?",
                (clan_id,),
            ).fetchone()
            if not clan:
                await callback.answer("Клан не найден.", show_alert=True)
                return
            conn.execute(
                """INSERT INTO clan_join_requests (clan_id, tg_id, status, created_at)
                   VALUES (?, ?, 'pending', ?)
                   ON CONFLICT(clan_id, tg_id)
                   DO UPDATE SET status = 'pending', created_at = excluded.created_at""",
                (clan_id, callback.from_user.id, datetime.now().isoformat(sep=" ")),
            )
    applicant = get_user(callback.from_user.id)
    applicant_name = (
        applicant[3] if applicant and applicant[3]
        else callback.from_user.full_name
    )
    try:
        await callback.bot.send_message(
            clan[1],
            f"📨 Игрок {applicant_name} подал заявку в клан «{clan[0]}».\n"
            f"ID: {callback.from_user.id}",
            reply_markup=build_clan_join_request_keyboard(
                clan_id,
                callback.from_user.id,
            ),
        )
    except TelegramForbiddenError:
        with closing(sqlite3.connect(DB_NAME)) as conn:
            with conn:
                conn.execute(
                    "DELETE FROM clan_join_requests WHERE clan_id = ? AND tg_id = ?",
                    (clan_id, callback.from_user.id),
                )
        await callback.answer("Лидер клана не может получить сообщения от бота.", show_alert=True)
        return
    await callback.answer("Заявка отправлена лидеру клана.", show_alert=True)


@dp.callback_query(F.data.startswith("clan:request:"))
async def handle_clan_join_request(callback: types.CallbackQuery):
    parts = callback.data.split(":")
    if len(parts) != 5:
        await callback.answer("Заявка не найдена.", show_alert=True)
        return
    action = parts[2]
    try:
        clan_id = int(parts[3])
        applicant_id = int(parts[4])
    except ValueError:
        await callback.answer("Заявка не найдена.", show_alert=True)
        return
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            clan = conn.execute(
                "SELECT leader_id, name FROM clans WHERE id = ?",
                (clan_id,),
            ).fetchone()
            request = conn.execute(
                """SELECT status FROM clan_join_requests
                   WHERE clan_id = ? AND tg_id = ?""",
                (clan_id, applicant_id),
            ).fetchone()
            if not clan or clan[0] != callback.from_user.id:
                await callback.answer("Только лидер этого клана может обработать заявку.", show_alert=True)
                return
            if not request or request[0] != "pending":
                await callback.answer("Заявка уже обработана.", show_alert=True)
                return
            if action == "accept":
                existing = conn.execute(
                    "SELECT 1 FROM clan_members WHERE tg_id = ?",
                    (applicant_id,),
                ).fetchone()
                if existing:
                    conn.execute(
                        "DELETE FROM clan_join_requests WHERE clan_id = ? AND tg_id = ?",
                        (clan_id, applicant_id),
                    )
                    await callback.answer("Игрок уже состоит в клане.", show_alert=True)
                    return
                conn.execute(
                    """INSERT INTO clan_members (clan_id, tg_id, role, joined_at)
                       VALUES (?, ?, 'member', ?)""",
                    (clan_id, applicant_id, datetime.now().isoformat(sep=" ")),
                )
            elif action != "decline":
                await callback.answer("Неизвестное действие.", show_alert=True)
                return
            conn.execute(
                "DELETE FROM clan_join_requests WHERE clan_id = ? AND tg_id = ?",
                (clan_id, applicant_id),
            )
    result = "принята" if action == "accept" else "отклонена"
    await callback.message.edit_text(f"Заявка игрока {applicant_id} {result}.")
    try:
        await callback.bot.send_message(
            applicant_id,
            f"Заявка в клан «{clan[1]}» {result}.",
        )
    except TelegramForbiddenError:
        await callback.answer(
            f"Заявка {result}, но игроку не удалось отправить уведомление.",
            show_alert=True,
        )
    else:
        await callback.answer(f"Заявка {result}.")


@dp.callback_query(F.data.startswith("clan:request_profile:"))
async def show_clan_applicant_profile(callback: types.CallbackQuery):
    try:
        applicant_id = int(callback.data.rsplit(":", 1)[1])
    except ValueError:
        await callback.answer("Профиль не найден.", show_alert=True)
        return
    applicant = get_user(applicant_id)
    if not applicant:
        await callback.answer("Профиль не найден.", show_alert=True)
        return
    profile = get_profile_text(applicant_id, applicant[3] or applicant[2] or str(applicant_id))
    await callback.message.answer(
        profile or f"Профиль игрока {applicant_id} не найден."
    )
    await callback.answer("Профиль отправлен в чат.")


def build_clan_join_request_keyboard(clan_id, applicant_id):
    keyboard = InlineKeyboardBuilder()
    keyboard.button(
        text="👤 Профиль игрока",
        callback_data=f"clan:request_profile:{applicant_id}",
    )
    keyboard.button(
        text="✅ Принять",
        callback_data=f"clan:request:accept:{clan_id}:{applicant_id}",
    )
    keyboard.button(
        text="❌ Отказать",
        callback_data=f"clan:request:decline:{clan_id}:{applicant_id}",
    )
    keyboard.adjust(1)
    return keyboard.as_markup()


@dp.callback_query(F.data.regexp(r"^clan:diplomacy:(war|peace|peace_pact):\d+$"))
async def clan_diplomacy_action(callback: types.CallbackQuery):
    parts = callback.data.split(":")
    if len(parts) != 4:
        await callback.answer("Неизвестное дипломатическое действие.", show_alert=True)
        return
    action = parts[2]
    try:
        other_clan_id = int(parts[3])
    except ValueError:
        await callback.answer("Клан не найден.", show_alert=True)
        return
    membership = get_user_clan(callback.from_user.id)
    if not membership or membership[1] not in ("leader", "officer"):
        await callback.answer("Только лидер или офицер может управлять дипломатией.", show_alert=True)
        return
    own_clan_id = membership[0][0]
    if own_clan_id == other_clan_id:
        await callback.answer("Нельзя выбрать свой клан.", show_alert=True)
        return
    relation = {"war": "war", "peace_pact": "nonaggression"}.get(action)
    if action == "peace":
        relation = "peace"
    if not relation:
        await callback.answer("Неизвестное действие.", show_alert=True)
        return
    with closing(sqlite3.connect(DB_NAME)) as conn:
        target = conn.execute(
            "SELECT leader_id, suzerain_id FROM clans WHERE id = ?",
            (other_clan_id,),
        ).fetchone()
        own = conn.execute(
            "SELECT suzerain_id FROM clans WHERE id = ?",
            (own_clan_id,),
        ).fetchone()
    if not target:
        await callback.answer("Клан не найден.", show_alert=True)
        return
    if target[1] or own[0]:
        await callback.answer("Вассальные кланы не могут вести независимую дипломатию.", show_alert=True)
        return
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            now = datetime.now().isoformat(sep=" ")
            if relation == "peace":
                current_relation = conn.execute(
                    """SELECT relation FROM clan_diplomacy
                       WHERE clan_id = ? AND other_clan_id = ?""",
                    (own_clan_id, other_clan_id),
                ).fetchone()
                if not current_relation or current_relation[0] != "war":
                    await callback.answer("Между кланами нет войны.", show_alert=True)
                    return
            if relation == "war":
                conn.execute(
                    """INSERT INTO clan_diplomacy (clan_id, other_clan_id, relation)
                       VALUES (?, ?, 'war')
                       ON CONFLICT(clan_id, other_clan_id)
                       DO UPDATE SET relation = 'war'""",
                    (own_clan_id, other_clan_id),
                )
                conn.execute(
                    """INSERT INTO clan_diplomacy (clan_id, other_clan_id, relation)
                       VALUES (?, ?, 'war')
                       ON CONFLICT(clan_id, other_clan_id)
                       DO UPDATE SET relation = 'war'""",
                    (other_clan_id, own_clan_id),
                )
                conn.execute(
                    """DELETE FROM clan_diplomacy_requests
                       WHERE (from_clan_id = ? AND to_clan_id = ?)
                          OR (from_clan_id = ? AND to_clan_id = ?)""",
                    (own_clan_id, other_clan_id, other_clan_id, own_clan_id),
                )
            else:
                conn.execute(
                    """INSERT INTO clan_diplomacy_requests
                       (from_clan_id, to_clan_id, relation, created_at)
                       VALUES (?, ?, ?, ?)
                       ON CONFLICT(from_clan_id, to_clan_id)
                       DO UPDATE SET relation = excluded.relation,
                                     created_at = excluded.created_at""",
                    (own_clan_id, other_clan_id, relation, now),
                )
    if relation == "war":
        try:
            await callback.bot.send_message(
                target[0],
                f"⚔️ Клан «{membership[0][1]}» объявил вашему клану войну.",
            )
        except TelegramForbiddenError:
            await callback.answer(
                "Война объявлена, но лидер противника не получил уведомление.",
                show_alert=True,
            )
        else:
            await callback.answer("Война объявлена.", show_alert=True)
        return
    try:
        await callback.bot.send_message(
            target[0],
            (
                f"Клан «{membership[0][1]}» предлагает заключить мир."
                if relation == "peace"
                else f"Клан «{membership[0][1]}» предлагает пакт о ненападении."
            ),
            reply_markup=build_diplomacy_request_keyboard(own_clan_id, relation),
        )
    except TelegramForbiddenError:
        with closing(sqlite3.connect(DB_NAME)) as conn:
            with conn:
                conn.execute(
                    "DELETE FROM clan_diplomacy_requests WHERE from_clan_id = ? AND to_clan_id = ?",
                    (own_clan_id, other_clan_id),
                )
        await callback.answer("Не удалось доставить предложение лидеру клана.", show_alert=True)
        return
    await callback.answer("Предложение пакта отправлено лидеру клана.", show_alert=True)


@dp.callback_query(F.data.startswith("clan:diplomacy:accept:"))
@dp.callback_query(F.data.startswith("clan:diplomacy:reject:"))
async def respond_to_diplomacy_request(callback: types.CallbackQuery):
    parts = callback.data.split(":")
    action = parts[2]
    try:
        from_clan_id = int(parts[3])
    except (IndexError, ValueError):
        await callback.answer("Предложение не найдено.", show_alert=True)
        return
    recipient = get_user_clan(callback.from_user.id)
    if not recipient or recipient[1] != "leader":
        await callback.answer("Ответить может только лидер клана.", show_alert=True)
        return
    to_clan_id = recipient[0][0]
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            request = conn.execute(
                """SELECT relation FROM clan_diplomacy_requests
                   WHERE from_clan_id = ? AND to_clan_id = ?""",
                (from_clan_id, to_clan_id),
            ).fetchone()
            source = conn.execute(
                "SELECT leader_id, name FROM clans WHERE id = ?",
                (from_clan_id,),
            ).fetchone()
            if not request or not source:
                await callback.answer("Предложение уже недействительно.", show_alert=True)
                return
            if request[0] not in ("peace", "nonaggression"):
                await callback.answer("Неизвестный тип предложения.", show_alert=True)
                return
            if action == "accept" and request[0] == "nonaggression":
                conn.execute(
                    """INSERT INTO clan_diplomacy (clan_id, other_clan_id, relation)
                       VALUES (?, ?, 'nonaggression')
                       ON CONFLICT(clan_id, other_clan_id)
                       DO UPDATE SET relation = 'nonaggression'""",
                    (from_clan_id, to_clan_id),
                )
                conn.execute(
                    """INSERT INTO clan_diplomacy (clan_id, other_clan_id, relation)
                       VALUES (?, ?, 'nonaggression')
                       ON CONFLICT(clan_id, other_clan_id)
                       DO UPDATE SET relation = 'nonaggression'""",
                    (to_clan_id, from_clan_id),
                )
            elif action == "accept" and request[0] == "peace":
                conn.execute(
                    """DELETE FROM clan_diplomacy
                       WHERE (clan_id = ? AND other_clan_id = ?)
                          OR (clan_id = ? AND other_clan_id = ?)""",
                    (from_clan_id, to_clan_id, to_clan_id, from_clan_id),
                )
            conn.execute(
                """DELETE FROM clan_diplomacy_requests
                   WHERE from_clan_id = ? AND to_clan_id = ?""",
                (from_clan_id, to_clan_id),
            )
            if action == "accept":
                conn.execute(
                    """DELETE FROM clan_diplomacy_requests
                       WHERE from_clan_id = ? AND to_clan_id = ?""",
                    (to_clan_id, from_clan_id),
                )
    accepted = action == "accept"
    await callback.message.edit_text(
        "✅ Пакт о ненападении заключен."
        if accepted
        else "❌ Предложение пакта отклонено."
    )
    try:
        await callback.bot.send_message(
            source[0],
            (
                f"Клан «{recipient[0][1]}» "
                f"{'принял' if accepted else 'отклонил'} "
                f"{'предложение мира' if request[0] == 'peace' else 'пакт о ненападении'}."
            ),
        )
    except TelegramForbiddenError:
        await callback.answer("Ответ сохранен; уведомить отправителя не удалось.", show_alert=True)
    else:
        await callback.answer("Ответ сохранен и отправлен.")


@dp.callback_query(F.data == "clan:members")
async def show_clan_members(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    membership = get_user_clan(callback.from_user.id)
    if not membership or membership[1] not in ("leader", "officer"):
        await callback.answer("Список управления доступен лидеру и офицерам.", show_alert=True)
        return
    await display_clan_members(callback, membership[0][0])
    await callback.answer()


async def display_clan_members(callback, clan_id):
    with closing(sqlite3.connect(DB_NAME)) as conn:
        rows = conn.execute(
            """SELECT tg_id, role FROM clan_members
               WHERE clan_id = ? ORDER BY
               CASE role WHEN 'leader' THEN 1 WHEN 'officer' THEN 2 ELSE 3 END,
               tg_id""",
            (clan_id,),
        ).fetchall()
    lines = ["Участники клана:"]
    keyboard = InlineKeyboardBuilder()
    for tg_id, role in rows:
        user = get_user(tg_id)
        name = user[3] if user and user[3] else f"Игрок {tg_id}"
        lines.append(f"{CLAN_ROLE_NAMES[role]} — {name}")
        keyboard.button(
            text=f"{CLAN_ROLE_NAMES[role]} {name[:30]}",
            callback_data=f"clan:manage:member:{tg_id}",
        )
    keyboard.button(text="⬅️ Назад", callback_data="clan:manage")
    keyboard.adjust(1)
    await callback.message.edit_text("\n".join(lines), reply_markup=keyboard.as_markup())


@dp.callback_query(F.data.startswith("clan:manage:member:"))
async def show_managed_clan_member(callback: types.CallbackQuery):
    try:
        target_id = int(callback.data.rsplit(":", 1)[1])
    except (AttributeError, ValueError):
        await callback.answer("Игрок не найден.", show_alert=True)
        return
    membership = get_user_clan(callback.from_user.id)
    if not membership or membership[1] not in ("leader", "officer"):
        await callback.answer("Недостаточно прав.", show_alert=True)
        return
    clan_id = membership[0][0]
    with closing(sqlite3.connect(DB_NAME)) as conn:
        target = conn.execute(
            "SELECT role FROM clan_members WHERE clan_id = ? AND tg_id = ?",
            (clan_id, target_id),
        ).fetchone()
    if not target:
        await callback.answer("Игрок больше не состоит в клане.", show_alert=True)
        return
    user = get_user(target_id)
    display_name = user[3] if user and user[3] else f"Игрок {target_id}"
    keyboard = InlineKeyboardBuilder()
    if target_id != callback.from_user.id and target[0] != "leader":
        if membership[1] == "leader" or target[0] == "member":
            keyboard.button(
                text="👢 Исключить",
                callback_data=f"clan:kick:{target_id}",
            )
        if membership[1] == "leader":
            if target[0] == "member":
                keyboard.button(
                    text="⬆️ Повысить до офицера",
                    callback_data=f"clan:promote:{target_id}",
                )
            elif target[0] == "officer":
                keyboard.button(
                    text="⬇️ Снять офицера",
                    callback_data=f"clan:demote:{target_id}",
                )
            keyboard.button(
                text="👑 Передать владельца",
                callback_data=f"clan:transfer:{target_id}",
            )
    keyboard.button(text="⬅️ К участникам", callback_data="clan:members")
    keyboard.adjust(1)
    await callback.message.edit_text(
        f"👤 {display_name}\nРоль: {CLAN_ROLE_NAMES[target[0]]}",
        reply_markup=keyboard.as_markup(),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("clan:kick:"))
async def kick_clan_member(callback: types.CallbackQuery):
    try:
        target_id = int(callback.data.rsplit(":", 1)[1])
    except (AttributeError, ValueError):
        await callback.answer("Игрок не найден.", show_alert=True)
        return
    membership = get_user_clan(callback.from_user.id)
    if not membership or membership[1] not in ("leader", "officer"):
        await callback.answer("Недостаточно прав.", show_alert=True)
        return
    clan_id = membership[0][0]
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            member = conn.execute(
                "SELECT role FROM clan_members WHERE clan_id = ? AND tg_id = ?",
                (clan_id, target_id),
            ).fetchone()
            if (
                not member
                or member[0] == "leader"
                or (membership[1] == "officer" and member[0] != "member")
                or target_id == callback.from_user.id
            ):
                await callback.answer("Нельзя исключить этого игрока.", show_alert=True)
                return
            conn.execute(
                "DELETE FROM clan_members WHERE clan_id = ? AND tg_id = ?",
                (clan_id, target_id),
            )
            conn.execute(
                "DELETE FROM clan_garrison WHERE clan_id = ? AND tg_id = ?",
                (clan_id, target_id),
            )
            conn.execute(
                "DELETE FROM clan_join_requests WHERE clan_id = ? AND tg_id = ?",
                (clan_id, target_id),
            )
    await display_clan_members(callback, clan_id)
    try:
        await callback.bot.send_message(target_id, "Тебя исключили из клана.")
    except TelegramForbiddenError:
        await callback.answer(
            "Участник исключен, но ему не удалось отправить уведомление.",
            show_alert=True,
        )
    else:
        await callback.answer("Участник исключен.")


@dp.callback_query(F.data.startswith("clan:promote:"))
async def promote_clan_member(callback: types.CallbackQuery):
    try:
        target_id = int(callback.data.rsplit(":", 1)[1])
    except (AttributeError, ValueError):
        await callback.answer("Игрок не найден.", show_alert=True)
        return
    membership = get_user_clan(callback.from_user.id)
    if not membership or membership[1] != "leader":
        await callback.answer("Повышать участников может только лидер.", show_alert=True)
        return
    clan_id = membership[0][0]
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            cursor = conn.execute(
                """UPDATE clan_members SET role = 'officer'
                   WHERE clan_id = ? AND tg_id = ? AND role = 'member'""",
                (clan_id, target_id),
            )
            if cursor.rowcount != 1:
                await callback.answer("Повысить можно только рядового этого клана.", show_alert=True)
                return
    await display_clan_members(callback, clan_id)
    await callback.answer("Игрок повышен до офицера.")


@dp.callback_query(F.data.startswith("clan:demote:"))
async def demote_clan_officer(callback: types.CallbackQuery):
    try:
        target_id = int(callback.data.rsplit(":", 1)[1])
    except (AttributeError, ValueError):
        await callback.answer("Участник не найден.", show_alert=True)
        return
    membership = get_user_clan(callback.from_user.id)
    if not membership or membership[1] != "leader":
        await callback.answer("Снимать офицеров может только владелец клана.", show_alert=True)
        return
    clan_id = membership[0][0]
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            result = conn.execute(
                "UPDATE clan_members SET role = 'member' "
                "WHERE clan_id = ? AND tg_id = ? AND role = 'officer'",
                (clan_id, target_id),
            )
    if result.rowcount != 1:
        await callback.answer("Снять можно только офицера этого клана.", show_alert=True)
        return
    await display_clan_members(callback, clan_id)
    await callback.answer("Офицер снят.")


@dp.callback_query(F.data.startswith("clan:transfer:"))
async def confirm_transfer_clan(callback: types.CallbackQuery):
    try:
        target_id = int(callback.data.rsplit(":", 1)[1])
    except (AttributeError, ValueError):
        await callback.answer("Участник не найден.", show_alert=True)
        return
    membership = get_user_clan(callback.from_user.id)
    if not membership or membership[1] != "leader":
        await callback.answer("Передавать клан может только его владелец.", show_alert=True)
        return
    clan_id = membership[0][0]
    with closing(sqlite3.connect(DB_NAME)) as conn:
        target = conn.execute(
            "SELECT role FROM clan_members WHERE clan_id = ? AND tg_id = ?",
            (clan_id, target_id),
        ).fetchone()
    if not target:
        await callback.answer("Участник больше не состоит в клане.", show_alert=True)
        return
    keyboard = InlineKeyboardBuilder()
    keyboard.button(
        text="✅ Передать владельца",
        callback_data=f"clan:transfer_confirm:{target_id}",
    )
    keyboard.button(text="Отмена", callback_data="clan:manage")
    await callback.message.edit_text(
        "Передать владение клана этому участнику?",
        reply_markup=keyboard.as_markup(),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("clan:transfer_confirm:"))
async def transfer_clan_owner(callback: types.CallbackQuery):
    try:
        target_id = int(callback.data.rsplit(":", 1)[1])
    except (AttributeError, ValueError):
        await callback.answer("Участник не найден.", show_alert=True)
        return
    membership = get_user_clan(callback.from_user.id)
    if not membership or membership[1] != "leader":
        await callback.answer("Передавать клан может только владелец.", show_alert=True)
        return
    clan_id = membership[0][0]
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            target = conn.execute(
                "SELECT role FROM clan_members WHERE clan_id = ? AND tg_id = ?",
                (clan_id, target_id),
            ).fetchone()
            if not target:
                await callback.answer("Участник больше не состоит в клане.", show_alert=True)
                return
            conn.execute(
                "UPDATE clans SET leader_id = ? WHERE id = ?",
                (target_id, clan_id),
            )
            conn.execute(
                "UPDATE clan_members SET role = 'member' WHERE clan_id = ? AND tg_id = ?",
                (clan_id, callback.from_user.id),
            )
            conn.execute(
                "UPDATE clan_members SET role = 'leader' WHERE clan_id = ? AND tg_id = ?",
                (clan_id, target_id),
            )
    await callback.answer("Владение кланом передано.", show_alert=True)
    await callback.message.edit_text(
        "Владение кланом передано другому участнику.",
        reply_markup=build_my_clan_keyboard("member"),
    )


@dp.callback_query(F.data == "clan:disband")
async def confirm_disband_clan(callback: types.CallbackQuery):
    membership = get_user_clan(callback.from_user.id)
    if not membership or membership[1] != "leader":
        await callback.answer("Расформировать клан может только владелец.", show_alert=True)
        return
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="✅ Расформировать", callback_data="clan:disband_confirm")
    keyboard.button(text="Отмена", callback_data="clan:manage")
    await callback.message.edit_text(
        "Расформировать клан навсегда?",
        reply_markup=keyboard.as_markup(),
    )
    await callback.answer()


@dp.callback_query(F.data == "clan:disband_confirm")
async def disband_clan(callback: types.CallbackQuery):
    membership = get_user_clan(callback.from_user.id)
    if not membership or membership[1] != "leader":
        await callback.answer("Расформировать клан может только владелец.", show_alert=True)
        return
    clan_id = membership[0][0]
    clan_name = membership[0][1]
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            members = conn.execute(
                "SELECT tg_id FROM clan_members WHERE clan_id = ?",
                (clan_id,),
            ).fetchall()
            conn.execute(
                "UPDATE clans SET suzerain_id = NULL, shield_until = NULL, independent_until = NULL "
                "WHERE suzerain_id = ?",
                (clan_id,),
            )
            for table in (
                "clan_garrison",
                "clan_join_requests",
                "clan_diplomacy",
                "clan_buildings",
                "clan_members",
            ):
                conn.execute(f"DELETE FROM {table} WHERE clan_id = ?", (clan_id,))
            conn.execute(
                """DELETE FROM clan_diplomacy_requests
                   WHERE from_clan_id = ? OR to_clan_id = ?""",
                (clan_id, clan_id),
            )
            conn.execute("DELETE FROM clans WHERE id = ?", (clan_id,))
    for member in members:
        try:
            await callback.bot.send_message(
                member[0],
                f"Клан «{clan_name}» был расформирован.",
            )
        except TelegramForbiddenError:
            pass
    await callback.message.edit_text(
        "Клан расформирован.",
        reply_markup=build_main_menu_keyboard(),
    )
    await callback.answer("Клан расформирован.")


@dp.callback_query(F.data == "clan:defense")
async def show_clan_defense(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    membership = get_user_clan(callback.from_user.id)
    if not membership:
        await callback.answer("Ты не состоишь в клане.", show_alert=True)
        return
    buildings = get_clan_buildings(membership[0][0])
    if not buildings:
        await callback.answer("В клане пока нет зданий для размещения гарнизона.", show_alert=True)
        return
    await callback.message.edit_text(
        "🛡 Выбери здание для размещения своих стрелковых дронов "
        "и перехватчиков:",
        reply_markup=build_garrison_building_keyboard(membership[0][0]),
    )
    await callback.answer()


@dp.callback_query(F.data == "clan:shop")
async def show_clan_missile_shop(callback: types.CallbackQuery, state: FSMContext = None):
    if state:
        await state.clear()
    membership = get_user_clan(callback.from_user.id)
    if not membership or membership[1] not in ("leader", "officer"):
        await callback.answer("Магазин доступен лидеру и офицерам.", show_alert=True)
        return
    clan_id = membership[0][0]
    with closing(sqlite3.connect(DB_NAME)) as conn:
        clan = conn.execute(
            "SELECT missiles, coins FROM clans WHERE id = ?",
            (clan_id,),
        ).fetchone()
        silo = conn.execute(
            """SELECT hp, max_hp FROM clan_buildings
               WHERE clan_id = ? AND type = 'missile_silo'""",
            (clan_id,),
        ).fetchone()
    if not clan:
        await callback.answer("Клан не найден.", show_alert=True)
        return
    lines = [
        "🛒 Магазин ракет",
        f"Ракет: {clan[0]}",
        f"Казна: {clan[1]} монет",
        f"Урон одной ракеты: {CLAN_MISSILE_MIN_DAMAGE}–{CLAN_MISSILE_MAX_DAMAGE}",
        "ПВО цели перехватывает каждую ракету с шансом 50%.",
    ]
    keyboard = InlineKeyboardBuilder()
    if not silo or silo[0] <= 0:
        lines.append("Для покупки и запуска нужна целая ракетная шахта.")
    else:
        lines.append(f"Ракетная шахта: {silo[0]}/{silo[1]} HP")
        keyboard.button(
            text=f"🛒 Купить ракету — {CLAN_MISSILE_PRICE}🪙",
            callback_data="clan:missile:buy",
        )
    keyboard.button(text="⬅️ Назад", callback_data="clan:manage")
    keyboard.adjust(1)
    await callback.message.edit_text("\n".join(lines), reply_markup=keyboard.as_markup())
    await callback.answer()


@dp.callback_query(F.data == "clan:missile:buy")
async def buy_clan_missile(callback: types.CallbackQuery):
    membership = get_user_clan(callback.from_user.id)
    if not membership or membership[1] not in ("leader", "officer"):
        await callback.answer("Покупать ракеты могут лидер и офицеры.", show_alert=True)
        return
    clan_id = membership[0][0]
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            clan = conn.execute(
                "SELECT coins FROM clans WHERE id = ?",
                (clan_id,),
            ).fetchone()
            silo = conn.execute(
                """SELECT hp FROM clan_buildings
                   WHERE clan_id = ? AND type = 'missile_silo'""",
                (clan_id,),
            ).fetchone()
            if not silo or silo[0] <= 0:
                await callback.answer("Сначала построй и почини ракетную шахту.", show_alert=True)
                return
            if not clan or clan[0] < CLAN_MISSILE_PRICE:
                await callback.answer(
                    f"В казне недостаточно монет: нужно {CLAN_MISSILE_PRICE}.",
                    show_alert=True,
                )
                return
            conn.execute(
                """UPDATE clans SET coins = coins - ?, missiles = missiles + 1
                   WHERE id = ?""",
                (CLAN_MISSILE_PRICE, clan_id),
            )
    await show_clan_missile_shop(callback)


@dp.callback_query(F.data.startswith("clan:missile:buildings:"))
async def show_clan_missile_buildings(callback: types.CallbackQuery):
    membership = get_user_clan(callback.from_user.id)
    if not membership or membership[1] not in ("leader", "officer"):
        await callback.answer("Ракетные атаки доступны лидеру и офицерам.", show_alert=True)
        return
    try:
        target_id = int(callback.data.rsplit(":", 1)[1])
    except (AttributeError, ValueError):
        await callback.answer("Клан-цель не найдена.", show_alert=True)
        return
    own_clan_id = membership[0][0]
    with closing(sqlite3.connect(DB_NAME)) as conn:
        missiles = conn.execute(
            "SELECT missiles FROM clans WHERE id = ?",
            (own_clan_id,),
        ).fetchone()
        silo = conn.execute(
            """SELECT hp FROM clan_buildings
               WHERE clan_id = ? AND type = 'missile_silo'""",
            (own_clan_id,),
        ).fetchone()
        target = conn.execute(
            "SELECT name, suzerain_id, shield_until FROM clans WHERE id = ?",
            (target_id,),
        ).fetchone()
        at_war = conn.execute(
            """SELECT 1 FROM clan_diplomacy
               WHERE clan_id = ? AND other_clan_id = ? AND relation = 'war'""",
            (own_clan_id, target_id),
        ).fetchone()
        buildings = conn.execute(
            """SELECT type, hp, max_hp FROM clan_buildings
               WHERE clan_id = ? AND hp > 0 ORDER BY type""",
            (target_id,),
        ).fetchall()
    if not missiles or missiles[0] <= 0:
        await callback.answer("Нет ракет. Купи их в магазине ракет.", show_alert=True)
        return
    if not silo or silo[0] <= 0:
        await callback.answer("Нужна целая ракетная шахта.", show_alert=True)
        return
    if not target or target_id == own_clan_id or not at_war or target[1]:
        await callback.answer("Атаковать можно только независимый вражеский клан.", show_alert=True)
        return
    if target[2]:
        shield_until = datetime.fromisoformat(str(target[2]))
        if shield_until > datetime.now():
            await callback.answer("Клан защищен от атак на время неуязвимости.", show_alert=True)
            return
    keyboard = InlineKeyboardBuilder()
    for building_type, hp, max_hp in buildings:
        name = CLAN_BUILDINGS.get(building_type, {}).get("name", building_type)
        keyboard.button(
            text=f"🏰 {name} — {hp}/{max_hp} HP",
            callback_data=f"clan:missile:launch:{target_id}:{building_type}",
        )
    keyboard.button(text="⬅️ К клану", callback_data=f"clan:view:{target_id}")
    keyboard.adjust(1)
    await callback.message.edit_text(
        f"Выбери здание клана «{target[0]}» для ракетного удара:",
        reply_markup=keyboard.as_markup(),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("clan:missile:launch:"))
async def launch_clan_missile(callback: types.CallbackQuery):
    parts = callback.data.split(":")
    if len(parts) != 5:
        await callback.answer("Некорректная цель.", show_alert=True)
        return
    try:
        target_id = int(parts[3])
    except ValueError:
        await callback.answer("Клан-цель не найдена.", show_alert=True)
        return
    building_type = parts[4]
    if building_type not in CLAN_BUILDINGS:
        await callback.answer("Здание не найдено.", show_alert=True)
        return
    membership = get_user_clan(callback.from_user.id)
    if not membership or membership[1] not in ("leader", "officer"):
        await callback.answer("Ракетные атаки доступны лидеру и офицерам.", show_alert=True)
        return

    attacker_id = membership[0][0]
    now = datetime.now()
    result = None
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            attacker = conn.execute(
                """SELECT missiles, suzerain_id FROM clans WHERE id = ?""",
                (attacker_id,),
            ).fetchone()
            target = conn.execute(
                """SELECT name, suzerain_id, shield_until, leader_id
                   FROM clans WHERE id = ?""",
                (target_id,),
            ).fetchone()
            silo = conn.execute(
                """SELECT hp FROM clan_buildings
                   WHERE clan_id = ? AND type = 'missile_silo'""",
                (attacker_id,),
            ).fetchone()
            at_war = conn.execute(
                """SELECT 1 FROM clan_diplomacy
                   WHERE clan_id = ? AND other_clan_id = ? AND relation = 'war'""",
                (attacker_id, target_id),
            ).fetchone()
            building = conn.execute(
                """SELECT hp, max_hp FROM clan_buildings
                   WHERE clan_id = ? AND type = ? AND hp > 0""",
                (target_id, building_type),
            ).fetchone()
            if not attacker or not target or target_id == attacker_id:
                await callback.answer("Клан-цель не найдена.", show_alert=True)
                return
            if attacker[1] or target[1] or not at_war:
                await callback.answer("Атаковать можно только независимый клан, которому объявлена война.", show_alert=True)
                return
            if target[2]:
                shield_until = datetime.fromisoformat(str(target[2]))
                if shield_until > now:
                    await callback.answer("Клан временно неуязвим.", show_alert=True)
                    return
            if not silo or silo[0] <= 0:
                await callback.answer("Для атаки нужна целая ракетная шахта.", show_alert=True)
                return
            if attacker[0] <= 0:
                await callback.answer("В арсенале нет ракет.", show_alert=True)
                return
            if not building:
                await callback.answer("Здание уже разрушено или отсутствует.", show_alert=True)
                return

            pvo = conn.execute(
                """SELECT 1 FROM clan_buildings
                   WHERE clan_id = ? AND type = 'air_defense' AND hp > 0""",
                (target_id,),
            ).fetchone()
            conn.execute(
                "UPDATE clans SET missiles = missiles - 1 WHERE id = ?",
                (attacker_id,),
            )
            if pvo and random.random() < 0.5:
                result = {
                    "message": f"🛡 ПВО клана «{target[0]}» сбило ракету! Ракета израсходована.",
                    "target_leader": target[3],
                }
            else:
                damage = random.randint(
                    CLAN_MISSILE_MIN_DAMAGE,
                    CLAN_MISSILE_MAX_DAMAGE,
                )
                hp_after = max(0, building[0] - damage)
                conn.execute(
                    """UPDATE clan_buildings SET hp = ?
                       WHERE clan_id = ? AND type = ?""",
                    (hp_after, target_id, building_type),
                )
                destroyed_town_hall = building_type == "town_hall" and hp_after == 0
                if destroyed_town_hall:
                    apply_clan_vassalization(
                        conn,
                        target_id,
                        attacker_id,
                        now,
                    )
                    conn.execute(
                        """DELETE FROM clan_diplomacy
                           WHERE (clan_id = ? AND other_clan_id = ?)
                              OR (clan_id = ? AND other_clan_id = ?)""",
                        (attacker_id, target_id, target_id, attacker_id),
                    )
                result = {
                    "message": (
                        f"🚀 Ракета нанесла {damage} урона зданию "
                        f"«{CLAN_BUILDINGS[building_type]['name']}» клана «{target[0]}».\n"
                        f"Осталось HP: {hp_after}/{building[1]}."
                    ),
                    "target_leader": target[3],
                    "destroyed_town_hall": destroyed_town_hall,
                }

    if result.get("destroyed_town_hall"):
        result["message"] += "\nРатуша уничтожена: клан стал вассалом, неуязвимость — 24 часа."
    try:
        await callback.bot.send_message(
            result["target_leader"],
            f"⚠️ На клан «{membership[0][1]}» совершена ракетная атака.\n"
            f"{result['message']}",
        )
    except TelegramForbiddenError:
        result["message"] += "\n⚠️ Лидеру цели не удалось отправить уведомление в личку."
    keyboard = InlineKeyboardBuilder()
    keyboard.button(
        text="⬅️ К клану",
        callback_data=f"clan:view:{target_id}",
    )
    await callback.message.edit_text(
        result["message"],
        reply_markup=keyboard.as_markup(),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("clan:garrison:building:"))
async def select_garrison_building(callback: types.CallbackQuery):
    building_type = callback.data.rsplit(":", 1)[1]
    membership = get_user_clan(callback.from_user.id)
    if not membership:
        await callback.answer("Ты не состоишь в клане.", show_alert=True)
        return
    buildings = get_clan_buildings(membership[0][0])
    if building_type not in buildings:
        await callback.answer("Здание не найдено.", show_alert=True)
        return
    with closing(sqlite3.connect(DB_NAME)) as conn:
        own_counts = dict(conn.execute(
            """SELECT drone_type, count FROM clan_garrison
               WHERE clan_id = ? AND tg_id = ? AND building_type = ?""",
            (membership[0][0], callback.from_user.id, building_type),
        ).fetchall())
    total_counts = get_clan_garrison(membership[0][0], building_type)
    lines = [
        f"🛡 Гарнизон здания «{CLAN_BUILDINGS[building_type]['name']}»",
        "Твои дроны:",
    ]
    for drone_type in ("shooter", "interceptor"):
        lines.append(
            f"- {DRONE_NAMES[drone_type]}: {own_counts.get(drone_type, 0)} "
            f"(всего в гарнизоне: {total_counts.get(drone_type, 0)})"
        )
    await callback.message.edit_text(
        "\n".join(lines),
        reply_markup=build_garrison_controls_keyboard(building_type, own_counts),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("clan:garrison:add:"))
@dp.callback_query(F.data.startswith("clan:garrison:remove:"))
async def change_clan_garrison(callback: types.CallbackQuery):
    parts = callback.data.split(":")
    if len(parts) != 5:
        await callback.answer("Некорректное действие.", show_alert=True)
        return
    action, building_type, drone_type = parts[2], parts[3], parts[4]
    if building_type not in CLAN_BUILDINGS or drone_type not in ("shooter", "interceptor"):
        await callback.answer("В гарнизон можно отправлять только стрелков и перехватчиков.", show_alert=True)
        return
    membership = get_user_clan(callback.from_user.id)
    if not membership:
        await callback.answer("Ты не состоишь в клане.", show_alert=True)
        return
    clan_id = membership[0][0]
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute(
                "SELECT 1 FROM clan_buildings WHERE clan_id = ? AND type = ?",
                (clan_id, building_type),
            ).fetchone():
                await callback.answer("Здание не найдено.", show_alert=True)
                return
            current = conn.execute(
                """SELECT count FROM clan_garrison
                   WHERE clan_id = ? AND tg_id = ? AND building_type = ?
                     AND drone_type = ?""",
                (clan_id, callback.from_user.id, building_type, drone_type),
            ).fetchone()
            own_count = current[0] if current else 0
            if action == "remove":
                if own_count <= 0:
                    await callback.answer("В этом здании нет твоих таких дронов.")
                    return
                conn.execute(
                    """UPDATE clan_garrison SET count = count - 1
                       WHERE clan_id = ? AND tg_id = ? AND building_type = ?
                         AND drone_type = ?""",
                    (clan_id, callback.from_user.id, building_type, drone_type),
                )
                conn.execute(
                    """DELETE FROM clan_garrison WHERE clan_id = ? AND tg_id = ?
                       AND building_type = ? AND drone_type = ? AND count <= 0""",
                    (clan_id, callback.from_user.id, building_type, drone_type),
                )
            elif action == "add":
                inventory = conn.execute(
                    """SELECT quantity, defense_count FROM drone_inventory
                       WHERE user_id = ? AND type = ?""",
                    (callback.from_user.id, drone_type),
                ).fetchone()
                assigned = conn.execute(
                    """SELECT COALESCE(SUM(count), 0) FROM clan_garrison
                       WHERE tg_id = ? AND drone_type = ?""",
                    (callback.from_user.id, drone_type),
                ).fetchone()[0]
                available = (
                    inventory[0] - inventory[1] if inventory else 0
                ) - assigned
                if available <= 0:
                    await callback.answer("Нет свободных дронов этого типа.", show_alert=True)
                    return
                conn.execute(
                    """INSERT INTO clan_garrison
                       (clan_id, tg_id, building_type, drone_type, count)
                       VALUES (?, ?, ?, ?, 1)
                       ON CONFLICT(clan_id, tg_id, building_type, drone_type)
                       DO UPDATE SET count = count + 1""",
                    (clan_id, callback.from_user.id, building_type, drone_type),
                )
            else:
                await callback.answer("Неизвестное действие.", show_alert=True)
                return
    await select_garrison_building(callback)


@dp.callback_query(F.data == "clan:build")
async def show_clan_buildings(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    membership = get_user_clan(callback.from_user.id)
    if not membership or membership[1] not in ("leader", "officer"):
        await callback.answer("Стройка и починка доступны лидеру и офицерам.", show_alert=True)
        return
    clan_id = membership[0][0]
    with closing(sqlite3.connect(DB_NAME)) as conn:
        buildings = conn.execute(
            """SELECT type, hp, max_hp
               FROM clan_buildings WHERE clan_id = ?""",
            (clan_id,),
        ).fetchall()
    buildings = {
        type_key: (hp, max_hp)
        for type_key, hp, max_hp in buildings
    }
    lines = ["Стройка и починка клановых зданий:"]
    keyboard = InlineKeyboardBuilder()
    for type_key, info in CLAN_BUILDINGS.items():
        if type_key in buildings:
            hp, max_hp = buildings[type_key]
            lines.append(f"- {info['name']}: {hp}/{max_hp} HP")
            if hp < max_hp:
                keyboard.button(
                    text=f"🔧 Починить {info['name']} — {info['repair_price']}🪙",
                    callback_data=f"clan:repair:{type_key}",
                )
        else:
            if info["build_price"]:
                lines.append(f"- {info['name']}: не построено")
                keyboard.button(
                    text=f"🏗 Построить {info['name']} — {info['build_price']}🪙",
                    callback_data=f"clan:build:{type_key}",
                )
    keyboard.button(text="⬅️ Назад", callback_data="clan:manage")
    keyboard.adjust(1)
    await callback.message.edit_text("\n".join(lines), reply_markup=keyboard.as_markup())
    await callback.answer()


@dp.callback_query(F.data.startswith("clan:build:"))
async def build_clan_building(callback: types.CallbackQuery):
    type_key = callback.data.rsplit(":", 1)[1]
    membership = get_user_clan(callback.from_user.id)
    if not membership:
        await callback.answer("Ты не состоишь в клане.", show_alert=True)
        return
    if membership[1] not in ("leader", "officer"):
        await callback.answer("Строить могут только лидер и офицеры.", show_alert=True)
        return
    if type_key not in ("air_defense", "missile_silo"):
        await callback.answer("Это здание нельзя построить.", show_alert=True)
        return
    clan_id = membership[0][0]
    info = CLAN_BUILDINGS[type_key]
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT 1 FROM clan_buildings WHERE clan_id = ? AND type = ?",
                (clan_id, type_key),
            ).fetchone()
            if existing:
                await callback.answer("Здание уже построено.", show_alert=True)
                return
            payment = conn.execute(
                """UPDATE clans SET coins = coins - ?
                   WHERE id = ? AND coins >= ?""",
                (info["build_price"], clan_id, info["build_price"]),
            )
            if not payment.rowcount:
                await callback.answer(
                    f"В казне недостаточно монет: нужно {info['build_price']}.",
                    show_alert=True,
                )
                return
            conn.execute(
                """INSERT INTO clan_buildings
                   (clan_id, type, hp, max_hp) VALUES (?, ?, ?, ?)""",
                (clan_id, type_key, info["hp"], info["hp"]),
            )
    await callback.message.edit_text(
        f"{info['name']} построена.",
        reply_markup=build_clan_management_keyboard(),
    )
    await callback.answer(f"{info['name']} построена!", show_alert=True)


@dp.callback_query(F.data.startswith("clan:repair:"))
async def repair_clan_building(callback: types.CallbackQuery):
    type_key = callback.data.rsplit(":", 1)[1]
    membership = get_user_clan(callback.from_user.id)
    if not membership or membership[1] not in ("leader", "officer"):
        await callback.answer("Починить могут лидер или офицер.", show_alert=True)
        return
    if type_key not in CLAN_BUILDINGS:
        await callback.answer("Неизвестное здание.", show_alert=True)
        return
    clan_id = membership[0][0]
    info = CLAN_BUILDINGS[type_key]
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            building = conn.execute(
                """SELECT hp, max_hp
                   FROM clan_buildings WHERE clan_id = ? AND type = ?""",
                (clan_id, type_key),
            ).fetchone()
            treasury = conn.execute(
                "SELECT coins FROM clans WHERE id = ?",
                (clan_id,),
            ).fetchone()
            if not building:
                await callback.answer("Здание не построено.", show_alert=True)
                return
            if building[0] >= building[1]:
                await callback.answer("Здание уже целое.", show_alert=True)
                return
            repair_price = info["repair_price"]
            if not treasury or treasury[0] < repair_price:
                await callback.answer(
                    f"В казне недостаточно монет: нужно {repair_price}.",
                    show_alert=True,
                )
                return
            conn.execute(
                "UPDATE clans SET coins = coins - ? WHERE id = ?",
                (repair_price, clan_id),
            )
            conn.execute(
                """UPDATE clan_buildings SET hp = max_hp
                   WHERE clan_id = ? AND type = ?""",
                (clan_id, type_key),
            )
    await callback.answer(
        f"{info['name']} починена за {repair_price} монет!",
        show_alert=True,
    )
    await callback.message.edit_text(
        f"{info['name']} починена.",
        reply_markup=build_clan_management_keyboard(),
    )


@dp.callback_query(F.data == "clan:treasury")
async def show_clan_treasury(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    membership = get_user_clan(callback.from_user.id)
    if not membership:
        await callback.answer("Ты не состоишь в клане.", show_alert=True)
        return
    role = membership[1]
    clan = membership[0]
    name, coins, tax = clan[1], clan[3], clan[4]
    keyboard = InlineKeyboardBuilder()
    if role in ("leader", "officer"):
        keyboard.button(text="📥 Вложить монеты", callback_data="clan:treasury:deposit")
    if role == "leader":
        keyboard.button(text="📤 Забрать монеты", callback_data="clan:treasury:withdraw")
        if not clan[5]:
            keyboard.button(text="📊 Установить налог / дань", callback_data="clan:treasury:tax")
    keyboard.button(text="⬅️ Назад", callback_data="clan:my")
    keyboard.adjust(1)
    await callback.message.edit_text(
        f"Казна клана «{name}»\nМонет: {coins}\nНалог: {tax}%",
        reply_markup=keyboard.as_markup(),
    )
    await callback.answer()


@dp.callback_query(F.data == "clan:treasury:deposit")
async def treasury_deposit_start(callback: types.CallbackQuery, state: FSMContext):
    membership = get_user_clan(callback.from_user.id)
    if not membership or membership[1] not in ("leader", "officer"):
        await callback.answer("Вносить монеты могут лидер и офицеры.", show_alert=True)
        return
    await state.set_state(ClanStates.waiting_treasury_deposit)
    await callback.message.edit_text("Сколько монет вложить в казну?")
    await callback.answer()


@dp.message(ClanStates.waiting_treasury_deposit)
async def treasury_deposit_finish(message: types.Message, state: FSMContext):
    try:
        amount = int((message.text or "").strip())
    except ValueError:
        await message.answer("Введите целое число монет.")
        return
    if amount <= 0:
        await message.answer("Сумма должна быть больше нуля.")
        return
    membership = get_user_clan(message.from_user.id)
    if not membership or membership[1] not in ("leader", "officer"):
        await state.clear()
        await message.answer("Вносить монеты могут лидер и офицеры.")
        return
    clan_id = membership[0][0]
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            user = conn.execute(
                "SELECT coins FROM users WHERE tg_id = ?",
                (message.from_user.id,),
            ).fetchone()
            if not user or user[0] < amount:
                await state.clear()
                await message.answer("Недостаточно монет.")
                return
            conn.execute(
                "UPDATE users SET coins = coins - ? WHERE tg_id = ?",
                (amount, message.from_user.id),
            )
            conn.execute(
                "UPDATE clans SET coins = coins + ? WHERE id = ?",
                (amount, clan_id),
            )
    await state.clear()
    await message.answer(f"В казну клана вложено {amount} монет.")


@dp.callback_query(F.data == "clan:treasury:withdraw")
async def treasury_withdraw_start(callback: types.CallbackQuery, state: FSMContext):
    membership = get_user_clan(callback.from_user.id)
    if not membership or membership[1] != "leader":
        await callback.answer("Забрать монеты может только лидер.", show_alert=True)
        return
    await state.set_state(ClanStates.waiting_treasury_withdraw)
    await callback.message.edit_text("Сколько монет забрать из казны?")
    await callback.answer()


@dp.message(ClanStates.waiting_treasury_withdraw)
async def treasury_withdraw_finish(message: types.Message, state: FSMContext):
    try:
        amount = int((message.text or "").strip())
    except ValueError:
        await message.answer("Введите целое число монет.")
        return
    if amount <= 0:
        await message.answer("Сумма должна быть больше нуля.")
        return
    membership = get_user_clan(message.from_user.id)
    if not membership or membership[1] != "leader":
        await state.clear()
        await message.answer("Забрать монеты может только лидер.")
        return
    clan_id = membership[0][0]
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            clan = conn.execute(
                "SELECT coins FROM clans WHERE id = ?",
                (clan_id,),
            ).fetchone()
            if not clan or clan[0] < amount:
                await state.clear()
                await message.answer("В казне недостаточно монет.")
                return
            conn.execute(
                "UPDATE clans SET coins = coins - ? WHERE id = ?",
                (amount, clan_id),
            )
            conn.execute(
                "UPDATE users SET coins = coins + ? WHERE tg_id = ?",
                (amount, message.from_user.id),
            )
    await state.clear()
    await message.answer(f"Из казны получено {amount} монет.")


@dp.callback_query(F.data == "clan:treasury:tax")
async def treasury_tax_start(callback: types.CallbackQuery, state: FSMContext):
    membership = get_user_clan(callback.from_user.id)
    if not membership or membership[1] != "leader":
        await callback.answer("Налог может установить только лидер.", show_alert=True)
        return
    await state.set_state(ClanStates.waiting_tax)
    await callback.message.edit_text("Укажи новый налог в процентах от 0 до 100:")
    await callback.answer()


@dp.message(ClanStates.waiting_tax)
async def treasury_tax_finish(message: types.Message, state: FSMContext):
    try:
        tax = int((message.text or "").strip())
    except ValueError:
        await message.answer("Введите целое число от 0 до 100.")
        return
    if tax < 0 or tax > 100:
        await message.answer("Налог должен быть от 0 до 100%.")
        return
    membership = get_user_clan(message.from_user.id)
    if not membership or membership[1] != "leader":
        await state.clear()
        await message.answer("Налог может установить только лидер.")
        return
    if membership[0][5]:
        await state.clear()
        await message.answer("Вассальный клан не устанавливает дань — налог назначает сюзерен.")
        return
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            conn.execute(
                "UPDATE clans SET tax_percent = ? WHERE id = ?",
                (tax, membership[0][0]),
            )
    await state.clear()
    await message.answer(f"Налог клана установлен: {tax}%.")


@dp.callback_query(F.data == "menu:farm")
async def farm_button(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await start_free_farm(callback, state)


@dp.callback_query(F.data == "farm:again")
async def farm_again(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await start_paid_farm(callback, state)


@dp.callback_query(FarmStates.playing, F.data.startswith("farm:cell:"))
async def open_farm_cell(callback: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if data.get("exploded"):
        await callback.answer("Фарм уже завершен.", show_alert=True)
        return
    mines = data.get("mines", [])
    opened = list(data.get("opened", []))
    safe_count = int(data.get("safe_count", 0))
    try:
        index = int(callback.data.rsplit(":", 1)[1])
    except (AttributeError, ValueError):
        await callback.answer("Некорректная клетка.", show_alert=True)
        return
    if index < 0 or index >= 25:
        await callback.answer("Некорректная клетка.", show_alert=True)
        return
    if index in mines:
        await state.update_data(exploded=True)
        await state.set_state(FarmStates.finished)
        await callback.message.edit_text(
            "💥 Фарм провален!\nКлетка с миной открыта. Награда не выдана.",
            reply_markup=build_farm_explosion_grid(opened, mines, index),
        )
        await callback.answer("Ты подорвался!")
        return
    if index in opened:
        await callback.answer("Эта клетка уже открыта.")
        return

    opened.append(index)
    safe_count += 1
    await state.update_data(opened=opened, safe_count=safe_count)
    reward = get_farm_reward(safe_count)
    await callback.message.edit_text(
        "🌾 Фарм\n"
        f"Открыто безопасных клеток: {safe_count}\n"
        "Если заберешь награду сейчас:\n"
        f"Монет: {reward}"
        + ("\nПредметы: +1 случайный дрон" if safe_count >= 5 else ""),
        reply_markup=build_farm_playing_keyboard(opened, mines),
    )
    await callback.answer()


@dp.callback_query(FarmStates.playing, F.data == "farm:collect")
async def collect_farm(callback: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if data.get("exploded"):
        await callback.answer("Фарм уже завершен.", show_alert=True)
        return
    safe_count = int(data.get("safe_count", 0))
    if safe_count <= 0:
        await callback.answer("Сначала открой хотя бы одну безопасную клетку.")
        return

    reward = get_farm_reward(safe_count)
    drone_type = random.choice(tuple(DRONE_NAMES)) if safe_count >= 5 else None
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            player_reward, tax, treasury_clan_id = split_farm_reward(
                conn,
                callback.from_user.id,
                reward,
            )
            conn.execute(
                "UPDATE users SET coins = coins + ? WHERE tg_id = ?",
                (player_reward, callback.from_user.id),
            )
            if tax and treasury_clan_id:
                conn.execute(
                    "UPDATE clans SET coins = coins + ? WHERE id = ?",
                    (tax, treasury_clan_id),
                )
            if drone_type:
                conn.execute(
                    """INSERT INTO drone_inventory (user_id, type, quantity)
                       VALUES (?, ?, 1)
                       ON CONFLICT(user_id, type)
                       DO UPDATE SET quantity = quantity + 1""",
                    (callback.from_user.id, drone_type),
                )

    await state.clear()
    text = f"🌾 Фарм завершен!\nПолучено монет: {player_reward}"
    if tax:
        text += f"\nЗачислено в казну клана: {tax}"
    if drone_type:
        text += f"\nПолучен предмет: {DRONE_NAMES[drone_type]} ×1"
    await callback.message.edit_text(
        text,
        reply_markup=build_main_menu_keyboard(),
    )
    await callback.answer("Награда получена!")


@dp.callback_query(FarmStates.finished, F.data.startswith("farm:cell:"))
@dp.callback_query(FarmStates.finished, F.data == "farm:collect")
async def finished_farm_action(callback: types.CallbackQuery):
    await callback.answer(
        "Фарм уже завершен. Нажми «Еще раз», чтобы начать заново.",
        show_alert=True,
    )


@dp.callback_query(F.data == "menu:shop")
async def shop_button(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    text = shop_text(callback.from_user.id)
    if text is None:
        await callback.answer("Сначала создай профиль командой /start.", show_alert=True)
        return
    await edit_callback_text(callback, text, build_shop_keyboard())
    await callback.answer()


@dp.callback_query(F.data == "menu:attack")
async def attack_button(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    if not get_user(callback.from_user.id):
        await callback.answer("Сначала создай профиль командой /start.", show_alert=True)
        return
    wait_seconds = get_attack_wait(callback.from_user.id)
    if wait_seconds:
        await callback.answer(
            f"Атака будет доступна через {max(1, ceil(wait_seconds / 60))} мин.",
            show_alert=True,
        )
        return
    await callback.message.edit_text(
        f"Энергия: {get_energy(callback.from_user.id)}/{MAX_ENERGY}. "
        "1 энергия за дрон, +1/30 мин при целой электростанции.\n"
        "Как будем искать цель?",
        reply_markup=build_attack_menu(),
    )
    await callback.answer()


@dp.message(Command("start"))
async def cmd_start(message: types.Message, state: FSMContext):
    await state.clear()
    user = get_user(message.from_user.id)
    if message.chat.type != "private":
        if not user:
            return await message.reply("Сначала напиши мне в ЛС, чтобы активировать профиль!")
        return await message.reply("Твой профиль уже активен!")

    if not user:
        register_user(
            message.from_user.id,
            message.from_user.username,
            message.from_user.full_name,
        )
        await message.answer(
            "Привет, добро пожаловать в Беспилотные войны.\nВыбери действие:",
            reply_markup=build_main_menu_keyboard(),
        )
    else:
        await message.answer(
            "Твой профиль уже создан. Выбери действие:",
            reply_markup=build_main_menu_keyboard(),
        )
    await message.answer(
        "Быстрое меню:",
        reply_markup=build_private_reply_keyboard(),
    )


@dp.message(F.chat.type == "private", F.text == "👤 Профиль")
async def reply_profile(message: types.Message, state: FSMContext):
    await state.clear()
    status = get_profile_text(message.from_user.id, message.from_user.full_name)
    if status is None:
        return await message.answer("Сначала создай профиль командой /start.")
    await message.answer(status, reply_markup=build_main_menu_keyboard())


@dp.message(F.chat.type == "private", F.text == "🌾 Фарм")
async def reply_farm(message: types.Message, state: FSMContext):
    await state.clear()
    if not get_user(message.from_user.id):
        await message.answer("Сначала создай профиль через /start.")
        return
    with closing(sqlite3.connect(DB_NAME)) as conn:
        row = conn.execute(
            "SELECT last_farm FROM users WHERE tg_id = ?",
            (message.from_user.id,),
        ).fetchone()
    wait = farm_wait_text(row[0] if row else None)
    if wait:
        await message.answer(
            f"🌾 Фарм доступен через {wait}.\nМожно участвовать снова за плату:",
            reply_markup=build_farm_retry_keyboard(),
        )
        return
    mines = random.sample(range(25), FARM_MINES)
    await state.set_state(FarmStates.playing)
    await state.update_data(mines=mines, opened=[], safe_count=0, exploded=False)
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            conn.execute(
                "UPDATE users SET last_farm = ? WHERE tg_id = ?",
                (datetime.now().isoformat(sep=" "), message.from_user.id),
            )
    await message.answer(
        "🌾 Фарм\nОткрой клетки поля. Если заберешь награду сейчас:\nМонет: 0",
        reply_markup=build_farm_playing_keyboard([], mines),
    )


@dp.message(F.chat.type == "private", F.text == "🚁 Магазин")
async def reply_shop(message: types.Message, state: FSMContext):
    await state.clear()
    text = shop_text(message.from_user.id)
    if text is None:
        return await message.answer("Сначала создай профиль командой /start.")
    await message.answer(text, reply_markup=build_shop_keyboard())


@dp.message(F.chat.type == "private", F.text == "⚔️ Атака")
async def reply_attack(message: types.Message, state: FSMContext):
    await state.clear()
    if not get_user(message.from_user.id):
        return await message.answer("Сначала создай профиль командой /start.")
    wait_seconds = get_attack_wait(message.from_user.id)
    if wait_seconds:
        return await message.answer(
            "Следующая атака будет доступна через "
            f"{max(1, ceil(wait_seconds / 60))} мин."
        )
    await message.answer(
        f"Энергия: {get_energy(message.from_user.id)}/{MAX_ENERGY}. "
        "1 энергия за дрон, +1/30 мин при целой электростанции.\n"
        "Как будем искать цель?",
        reply_markup=build_attack_menu(),
    )


@dp.message(F.chat.type == "private", F.text == "Кланы")
@dp.message(F.chat.type == "private", F.text == "🏰 Кланы")
async def reply_clans(message: types.Message, state: FSMContext):
    await state.clear()
    if not get_user(message.from_user.id):
        return await message.answer("Сначала создай профиль через /start.")
    membership = get_user_clan(message.from_user.id)
    await message.answer(
        "Кланы\nВыбери раздел:",
        reply_markup=build_clans_menu_keyboard(membership is not None),
    )


@dp.message(F.chat.type == "private", F.text == "🛡 Оборона")
async def reply_defense_setup(message: types.Message, state: FSMContext):
    await state.clear()
    if not get_user(message.from_user.id):
        return await message.answer("Сначала создай профиль через /start.")
    buildings = get_live_buildings(message.from_user.id)
    if not buildings:
        return await message.answer("Нет целых зданий для размещения обороны.")
    await state.set_state(DefenseStates.selecting_building)
    await message.answer(
        "Выбери здание, которое нужно защитить:",
        reply_markup=build_building_keyboard(buildings, prefix="defense"),
    )


@dp.message(Command("farm"))
async def cmd_farm(message: types.Message, state: FSMContext):
    await state.clear()
    await reply_farm(message, state)


@dp.message(Command("me"))
@dp.message(F.text.lower() == "профиль")
async def cmd_profile(message: types.Message, state: FSMContext):
    await state.clear()
    status = get_profile_text(message.from_user.id, message.from_user.full_name)
    if status is None:
        return await message.reply("Напиши /start в ЛС.")
    await message.answer(status, reply_markup=build_main_menu_keyboard())


@dp.message(Command("shop"))
async def cmd_shop(message: types.Message, state: FSMContext):
    await state.clear()
    text = shop_text(message.from_user.id)
    if text is None:
        return await message.reply("Сначала напиши /start в ЛС.")
    await message.answer(
        text,
        reply_markup=build_shop_keyboard(),
    )


@dp.callback_query(F.data.startswith("shop:"))
async def buy_drone(callback: types.CallbackQuery):
    drone_type = callback.data.split(":", 1)[1]
    if drone_type not in DRONE_PRICES:
        return await callback.answer("Такого дрона нет в магазине.", show_alert=True)

    price = DRONE_PRICES[drone_type]
    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                """UPDATE users SET coins = coins - ?
                   WHERE tg_id = ? AND is_active = 1 AND coins >= ?""",
                (price, callback.from_user.id, price),
            )
            if cursor.rowcount:
                conn.execute(
                    """INSERT INTO drone_inventory (user_id, type, quantity)
                       VALUES (?, ?, 1)
                       ON CONFLICT(user_id, type)
                       DO UPDATE SET quantity = quantity + 1""",
                    (callback.from_user.id, drone_type),
                )
                balance = conn.execute(
                    "SELECT coins FROM users WHERE tg_id = ?",
                    (callback.from_user.id,),
                ).fetchone()[0]
            else:
                balance = None

    if balance is None:
        await callback.answer("Не хватает монет или профиль не найден.", show_alert=True)
        return
    await callback.answer("Дрон куплен!")
    await callback.message.edit_text(
        f"🚁 Магазин дронов\nТвои монеты: {balance}\n"
        f"Куплен дрон: {DRONE_NAMES[drone_type]}.",
        reply_markup=build_shop_keyboard(),
    )


@dp.message(Command("attack"))
async def cmd_attack(message: types.Message, state: FSMContext):
    await state.clear()
    user = get_user(message.from_user.id)
    if not user:
        return await message.reply("Сначала напиши /start в ЛС.")
    wait_seconds = get_attack_wait(message.from_user.id)
    if wait_seconds:
        return await message.reply(
            f"Следующая атака будет доступна через "
            f"{max(1, ceil(wait_seconds / 60))} мин."
        )
    await message.answer(
        f"Энергия: {get_energy(message.from_user.id)}/{MAX_ENERGY}. "
        "1 энергия за дрон, +1/30 мин при целой электростанции.\n"
        "Как будем искать цель?",
        reply_markup=build_attack_menu(),
    )


@dp.callback_query(F.data == "attack:username")
async def attack_find_username(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(AttackStates.waiting_username)
    await callback.message.edit_text(
        "Введи username игрока, например @username:",
        reply_markup=types.InlineKeyboardMarkup(
            inline_keyboard=[
                [types.InlineKeyboardButton(text="Отмена", callback_data="cancel")]
            ]
        ),
    )
    await callback.answer()


@dp.message(Command("cancel"))
async def cancel_message(message: types.Message, state: FSMContext):
    await state.clear()
    await message.reply("Действие отменено.")


@dp.message(AttackStates.waiting_username)
async def attack_username_received(message: types.Message, state: FSMContext):
    username = (message.text or "").strip().removeprefix("@")
    if not username or any(character.isspace() for character in username):
        return await message.reply("Введи username без пробелов или нажми /cancel.")
    with closing(sqlite3.connect(DB_NAME)) as conn:
        row = conn.execute(
            """SELECT tg_id FROM users
               WHERE username IS NOT NULL AND username = ? COLLATE NOCASE
                 AND is_active = 1""",
            (username,),
        ).fetchone()
    if not row:
        return await message.reply("Активный игрок с таким username не найден.")
    if row[0] == message.from_user.id:
        return await message.reply("Ты сам себя бомбить собрался? Долбаеб шоле?")
    text, keyboard = await start_building_selection(row[0], state)
    await message.answer(text, reply_markup=keyboard)


@dp.callback_query(F.data == "attack:list")
async def attack_target_list(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(AttackStates.selecting_target)
    targets = get_active_targets(callback.from_user.id)
    if not targets:
        await callback.message.edit_text(
            "Пока нет других активных игроков.",
            reply_markup=build_attack_menu(),
        )
    else:
        await callback.message.edit_text(
            "Выбери цель:",
            reply_markup=build_target_list_keyboard(targets, 0),
        )
    await callback.answer()


@dp.callback_query(AttackStates.selecting_target, F.data.startswith("attack:page:"))
async def attack_target_page(callback: types.CallbackQuery):
    offset = int(callback.data.rsplit(":", 1)[1])
    targets = get_active_targets(callback.from_user.id)
    if not targets:
        await callback.message.edit_text("Пока нет других активных игроков.")
    else:
        await callback.message.edit_reply_markup(
            reply_markup=build_target_list_keyboard(targets, offset),
        )
    await callback.answer()


@dp.callback_query(AttackStates.selecting_target, F.data.startswith("attack:target:"))
async def attack_target_selected(callback: types.CallbackQuery, state: FSMContext):
    target_id = int(callback.data.rsplit(":", 1)[1])
    text, keyboard = await start_building_selection(target_id, state)
    await callback.message.edit_text(text, reply_markup=keyboard)
    await callback.answer()


@dp.callback_query(F.data == "attack:random")
async def attack_random_target(callback: types.CallbackQuery, state: FSMContext):
    targets = get_active_targets(callback.from_user.id)
    if not targets:
        await callback.message.edit_text(
            "Пока нет других активных игроков.",
            reply_markup=build_attack_menu(),
        )
    else:
        target_id = random.choice(targets)[0]
        text, keyboard = await start_building_selection(target_id, state)
        await callback.message.edit_text(text, reply_markup=keyboard)
    await callback.answer()


@dp.callback_query(AttackStates.selecting_building, F.data.startswith("attack:building:"))
async def attack_building_selected(callback: types.CallbackQuery, state: FSMContext):
    building_type = callback.data.rsplit(":", 1)[1]
    data = await state.get_data()
    target_id = data.get("target_id")
    if building_type not in BUILDING_NAMES or not target_id:
        await callback.answer("Не удалось выбрать здание.", show_alert=True)
        return
    if not get_live_buildings(target_id):
        await callback.message.edit_text("У цели не осталось целых зданий.")
        await state.clear()
        await callback.answer()
        return

    inventory = get_available_attack_inventory(callback.from_user.id)
    if not any(inventory.get(drone_type, 0) for drone_type in ATTACK_DRONES):
        await callback.answer("Сначала купи атакующие дроны в /shop.", show_alert=True)
        return
    await state.update_data(building_type=building_type, selected_drones={})
    await state.set_state(AttackStates.selecting_drones)
    await callback.message.edit_text(
        selection_text("Выбери до 5 дронов для налёта:", {}, MAX_SQUAD_SIZE),
        reply_markup=build_selection_keyboard(
            inventory,
            {},
            ATTACK_DRONES,
            "attack",
            can_confirm=False,
        ),
    )
    await callback.answer()


async def change_selection(callback, state, prefix, drone_types, limit):
    _, action, drone_type = callback.data.split(":")
    if drone_type not in drone_types:
        return await callback.answer("Неизвестный тип дрона.", show_alert=True)

    data = await state.get_data()
    selected_key = "selected_drones" if prefix == "attack" else "selected_defense"
    selected = data.get(selected_key, {})
    if prefix == "defense":
        building_type = data.get("defense_building_type")
        if not building_type:
            return await callback.answer("Сначала выбери здание.", show_alert=True)
        stock = get_building_defense_stock(callback.from_user.id, building_type)
    else:
        stock = get_available_attack_inventory(callback.from_user.id)
    total = sum(selected.values())

    if action == "add":
        if selected.get(drone_type, 0) >= stock.get(drone_type, 0):
            return await callback.answer("В запасе нет такого дрона.")
        if total >= limit:
            return await callback.answer(f"Можно выбрать не больше {limit} дронов.")
        selected[drone_type] = selected.get(drone_type, 0) + 1
    elif action == "remove":
        if selected.get(drone_type, 0) == 0:
            return await callback.answer("Этот дрон не выбран.")
        selected[drone_type] -= 1

    await state.update_data(**{selected_key: selected})
    text = selection_text(
        "Выбери до 5 дронов для налёта:"
        if prefix == "attack"
        else (
            f"Выбери до 5 дронов для обороны здания "
            f"«{BUILDING_NAMES[data['defense_building_type']]}»:"
        ),
        selected,
        limit,
    )
    await callback.message.edit_text(
        text,
        reply_markup=build_selection_keyboard(
            stock,
            selected,
            drone_types,
            prefix,
            can_confirm=prefix == "defense" or sum(selected.values()) > 0,
        ),
    )
    await callback.answer()


@dp.callback_query(AttackStates.selecting_drones, F.data.startswith("attack:add:"))
@dp.callback_query(AttackStates.selecting_drones, F.data.startswith("attack:remove:"))
async def change_attack_selection(callback: types.CallbackQuery, state: FSMContext):
    await change_selection(callback, state, "attack", ATTACK_DRONES, MAX_SQUAD_SIZE)


@dp.callback_query(AttackStates.selecting_drones, F.data == "attack:launch")
async def launch_attack(callback: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    selected = data.get("selected_drones", {})
    if not selected or sum(selected.values()) == 0:
        await callback.answer("Выбери хотя бы один дрон.", show_alert=True)
        return
    result = await perform_attack(
        callback.from_user.id,
        data["target_id"],
        data["building_type"],
        selected,
    )
    await state.clear()
    notification_note = ""
    if not result.get("error"):
        try:
            await callback.bot.send_message(
                data["target_id"],
                format_defense_result(result),
            )
        except TelegramForbiddenError:
            notification_note = (
                "\n\n⚠️ Не удалось отправить уведомление защитнику: "
                "он должен открыть бота и начать с ним диалог."
            )
    await callback.message.edit_text(
        format_attack_result(result) + notification_note,
        reply_markup=build_main_menu_keyboard(),
    )
    await callback.answer()


@dp.callback_query(F.data == "defense:start")
async def defense_setup(callback: types.CallbackQuery, state: FSMContext):
    if not get_user(callback.from_user.id):
        await callback.answer("Сначала создай профиль через /start.", show_alert=True)
        return
    buildings = get_live_buildings(callback.from_user.id)
    if not buildings:
        await callback.answer(
            "Нет целых зданий для размещения обороны.",
            show_alert=True,
        )
        return
    await state.set_state(DefenseStates.selecting_building)
    await callback.message.edit_text(
        "Выбери здание, которое нужно защитить:",
        reply_markup=build_building_keyboard(buildings, prefix="defense"),
    )
    await callback.answer()


@dp.callback_query(
    DefenseStates.selecting_building,
    F.data.startswith("defense:building:"),
)
async def select_defense_building(callback: types.CallbackQuery, state: FSMContext):
    building_type = callback.data.rsplit(":", 1)[1]
    buildings = get_live_buildings(callback.from_user.id)
    if (
        building_type not in BUILDING_NAMES
        or building_type not in {building[0] for building in buildings}
    ):
        await callback.answer(
            "Это здание уже уничтожено или не найдено.",
            show_alert=True,
        )
        return

    stock = get_building_defense_stock(callback.from_user.id, building_type)
    selected = get_building_defense_counts(callback.from_user.id, building_type)
    selected = {drone: selected.get(drone, 0) for drone in DEFENSE_DRONES}
    await state.update_data(
        defense_building_type=building_type,
        selected_defense=selected,
    )
    await state.set_state(DefenseStates.selecting)
    await callback.message.edit_text(
        selection_text(
            f"Настрой оборону здания «{BUILDING_NAMES[building_type]}»:",
            selected,
            MAX_SQUAD_SIZE,
        ),
        reply_markup=build_selection_keyboard(
            stock,
            selected,
            DEFENSE_DRONES,
            "defense",
            can_confirm=True,
        ),
    )
    await callback.answer()


@dp.callback_query(DefenseStates.selecting, F.data.startswith("defense:add:"))
@dp.callback_query(DefenseStates.selecting, F.data.startswith("defense:remove:"))
async def change_defense_selection(callback: types.CallbackQuery, state: FSMContext):
    await change_selection(callback, state, "defense", DEFENSE_DRONES, MAX_SQUAD_SIZE)


@dp.callback_query(DefenseStates.selecting, F.data == "defense:save")
async def save_defense(callback: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    selected = data.get("selected_defense", {})
    building_type = data.get("defense_building_type")
    if building_type not in BUILDING_NAMES:
        await callback.answer("Не удалось определить здание.", show_alert=True)
        return
    if sum(selected.values()) > MAX_SQUAD_SIZE:
        await callback.answer("Можно выставить не больше 5 дронов.", show_alert=True)
        return

    with closing(sqlite3.connect(DB_NAME)) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            inventory = {
                drone_type: quantity
                for drone_type, quantity in conn.execute(
                    "SELECT type, quantity FROM drone_inventory WHERE user_id = ?",
                    (callback.from_user.id,),
                ).fetchall()
            }
            assigned_elsewhere = {
                drone_type: count
                for drone_type, count in conn.execute(
                    """SELECT drone_type, SUM(count) FROM building_defense
                       WHERE user_id = ? AND building_type != ?
                       GROUP BY drone_type""",
                    (callback.from_user.id, building_type),
                ).fetchall()
            }
            if any(
                drone_type not in DEFENSE_DRONES
                or not isinstance(count, int)
                or count < 0
                or count > inventory.get(drone_type, 0)
                - assigned_elsewhere.get(drone_type, 0)
                for drone_type, count in selected.items()
            ):
                await callback.answer("В запасе недостаточно выбранных дронов.", show_alert=True)
                return
            conn.execute(
                """DELETE FROM building_defense
                   WHERE user_id = ? AND building_type = ?""",
                (callback.from_user.id, building_type),
            )
            for drone_type, count in selected.items():
                if count:
                    conn.execute(
                        """INSERT INTO building_defense
                           (user_id, building_type, drone_type, count)
                           VALUES (?, ?, ?, ?)""",
                        (callback.from_user.id, building_type, drone_type, count),
                    )
            conn.execute(
                """UPDATE drone_inventory
                   SET defense_count = COALESCE(
                       (SELECT SUM(count) FROM building_defense
                        WHERE user_id = drone_inventory.user_id
                          AND drone_type = drone_inventory.type), 0)
                   WHERE user_id = ?""",
                (callback.from_user.id,),
            )

    await state.clear()
    await callback.message.edit_text(
        "Оборона сохранена.",
        reply_markup=build_main_menu_keyboard(),
    )
    await callback.answer("Оборона сохранена.")


@dp.callback_query(F.data == "cancel")
async def cancel_action(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text(
        "Действие отменено. Главное меню:",
        reply_markup=build_main_menu_keyboard(),
    )
    await callback.answer()


@dp.callback_query(F.data == "noop")
async def noop_callback(callback: types.CallbackQuery):
    await callback.answer()


async def configure_bot_commands(bot):
    commands = [
        types.BotCommand(command="start", description="Показать меню (новый профиль — в ЛС)"),
        types.BotCommand(command="farm", description="Играть в поле с минами"),
        types.BotCommand(command="shop", description="Открыть магазин дронов"),
        types.BotCommand(command="attack", description="Атаковать игрока"),
        types.BotCommand(command="me", description="Показать профиль"),
        types.BotCommand(command="cancel", description="Отменить действие"),
    ]
    await bot.set_my_commands(
        commands,
        scope=types.BotCommandScopeAllPrivateChats(),
    )
    await bot.set_my_commands(
        commands,
        scope=types.BotCommandScopeAllGroupChats(),
    )


async def main():
    init_db()
    token = os.getenv('TELEGRAM_TOKEN')
    if not token:
        raise RuntimeError("Не задан TELEGRAM_TOKEN в файле .env.")
    bot = Bot(token=token)
    bot.session.middleware.register(CallbackWindowRequestMiddleware())
    retry_delay = 5
    try:
        while True:
            try:
                await configure_bot_commands(bot)
                break
            except TelegramNetworkError as exc:
                logging.getLogger(__name__).warning(
                    "Не удалось связаться с Telegram API: %s. "
                    "Повторная попытка через %s секунд.",
                    exc,
                    retry_delay,
                )
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, 60)
        await dp.start_polling(bot, close_bot_session=False)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())