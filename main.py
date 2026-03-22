import asyncio
import json
import logging
import os
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from html import escape
from pathlib import Path

from dotenv import load_dotenv
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, NetworkError, TimedOut
from telegram.request import HTTPXRequest
from telegram.ext import (
    AIORateLimiter,
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)


BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
    handlers=[
        logging.FileHandler(BASE_DIR / "shop_bot.log", encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger("shop_bot")

BOT_TOKEN = os.getenv("SHOP_BOT_TOKEN", os.getenv("BOT_TOKEN", "")).strip()
OWNER_ID = int(os.getenv("SHOP_OWNER_ID", os.getenv("OWNER_ID", "0")) or 0)
DB_PATH = BASE_DIR / os.getenv("SHOP_DB_PATH", "shop.sqlite3").strip()
CONFIG_PATH = BASE_DIR / os.getenv("SHOP_CONFIG_PATH", "shop_config.json").strip()

SHOP_CURRENCY = os.getenv("SHOP_CURRENCY", "RUB").strip() or "RUB"
SHOP_PAYMENT_METHOD = os.getenv("SHOP_PAYMENT_METHOD", "YuMoney").strip() or "YuMoney"
SHOP_SUPPORT_USERNAME = os.getenv("SHOP_SUPPORT_USERNAME", "").strip().lstrip("@")
SHOP_PAYMENT_BANK = os.getenv("SHOP_PAYMENT_BANK", "").strip()
SHOP_PAYMENT_CARD = os.getenv("SHOP_PAYMENT_CARD", "").strip()

STATUS_NEW = "new"
STATUS_WAITING_RECEIPT = "waiting_receipt"
STATUS_RECEIPT_SENT = "receipt_sent"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUS_CANCELED = "canceled"

WAITING_ORDER_KEY = "waiting_order_id"
ADMIN_MODE_KEY = "admin_mode"
ADMIN_DRAFT_KEY = "admin_draft"

ADMIN_MODE_BROADCAST = "broadcast"
ADMIN_MODE_ADD_PRODUCT_TITLE = "add_product_title"
ADMIN_MODE_ADD_PRODUCT_DESCRIPTION = "add_product_description"
ADMIN_MODE_ADD_PRODUCT_IMAGE = "add_product_image"
ADMIN_MODE_ADD_PRODUCT_PRICE = "add_product_price"
ADMIN_MODE_ADD_PRODUCT_STOCK = "add_product_stock"
ADMIN_MODE_ADD_PRODUCT_DELIVERY = "add_product_delivery"
ADMIN_MODE_EDIT_PRODUCT_DELIVERY = "edit_product_delivery"
ADMIN_MODE_SET_HERO_IMAGE = "set_hero_image"
ADMIN_MODE_IMPORT_PRODUCTS = "import_products"

CATALOG_PAGE_SIZE = 8
ADMIN_PRODUCTS_PAGE_SIZE = 8
API_CONNECT_TIMEOUT = float(os.getenv("API_CONNECT_TIMEOUT", "25"))
API_READ_TIMEOUT = float(os.getenv("API_READ_TIMEOUT", "35"))
API_WRITE_TIMEOUT = float(os.getenv("API_WRITE_TIMEOUT", "35"))
API_POOL_TIMEOUT = float(os.getenv("API_POOL_TIMEOUT", "35"))
API_MEDIA_WRITE_TIMEOUT = float(os.getenv("API_MEDIA_WRITE_TIMEOUT", "60"))
SEND_RETRIES = max(1, int(os.getenv("SEND_RETRIES", "3")))
SEND_RETRY_DELAY = float(os.getenv("SEND_RETRY_DELAY", "1.5"))
CAPTCHA_EXPECTED_KEY = "captcha_expected"
CAPTCHA_CHOICES_KEY = "captcha_choices"
CAPTCHA_SALT_KEY = "captcha_salt"
SETTING_HERO_IMAGE = "hero_image_file_id"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def money(amount: int) -> str:
    return f"{amount} {SHOP_CURRENCY}"


def status_label(status: str) -> str:
    labels = {
        STATUS_NEW: "Новый",
        STATUS_WAITING_RECEIPT: "Ждет чек",
        STATUS_RECEIPT_SENT: "Чек на проверке",
        STATUS_APPROVED: "Оплачено",
        STATUS_REJECTED: "Отклонено",
        STATUS_CANCELED: "Отменено",
    }
    return labels.get(status, status)


async def tg_request(label: str, callback, *args, **kwargs):
    last_exc: Exception | None = None
    for attempt in range(1, SEND_RETRIES + 1):
        try:
            return await callback(*args, **kwargs)
        except (TimedOut, NetworkError) as exc:
            last_exc = exc
            logger.warning(
                "%s failed on attempt %s/%s: %s",
                label,
                attempt,
                SEND_RETRIES,
                exc.__class__.__name__,
            )
            if attempt >= SEND_RETRIES:
                break
            await asyncio.sleep(SEND_RETRY_DELAY)
    if last_exc is not None:
        raise last_exc


@dataclass
class Product:
    id: int
    title: str
    price_rub: int
    description: str
    image_file_id: str
    stock_quantity: int
    delivery_text: str
    is_active: int
    created_at: str
    updated_at: str


@dataclass
class Order:
    id: int
    user_id: int
    username: str
    full_name: str
    product_id: str
    product_title: str
    quantity: int
    amount_rub: int
    delivery_text: str
    status: str
    receipt_file_id: str
    receipt_type: str
    receipt_caption: str
    receipt_message_id: int | None
    admin_note: str
    created_at: str
    updated_at: str
    approved_at: str
    approved_by: int | None
    rejected_at: str
    rejected_by: int | None


class Catalog:
    def __init__(self, path: Path):
        self.path = path
        self.shop_name = "Магазин"
        self.shop_description = "Добро пожаловать"
        self.reload()

    def reload(self) -> None:
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.shop_name = data.get("shop_name", "Магазин")
        self.shop_description = data.get("shop_description", "Добро пожаловать")


class Database:
    def __init__(self, path: Path):
        self.path = path
        self._init_db()

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS products (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    price_rub INTEGER NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    image_file_id TEXT NOT NULL DEFAULT '',
                    stock_quantity INTEGER NOT NULL DEFAULT 1,
                    delivery_text TEXT NOT NULL DEFAULT '',
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            product_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(products)").fetchall()
            }
            if "image_file_id" not in product_columns:
                conn.execute(
                    "ALTER TABLE products ADD COLUMN image_file_id TEXT NOT NULL DEFAULT ''"
                )
            if "stock_quantity" not in product_columns:
                conn.execute(
                    "ALTER TABLE products ADD COLUMN stock_quantity INTEGER NOT NULL DEFAULT 1"
                )
            if "delivery_text" not in product_columns:
                conn.execute(
                    "ALTER TABLE products ADD COLUMN delivery_text TEXT NOT NULL DEFAULT ''"
                )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT NOT NULL DEFAULT '',
                    full_name TEXT NOT NULL DEFAULT '',
                    is_verified INTEGER NOT NULL DEFAULT 0,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL
                )
                """
            )
            user_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(users)").fetchall()
            }
            if "is_verified" not in user_columns:
                conn.execute(
                    "ALTER TABLE users ADD COLUMN is_verified INTEGER NOT NULL DEFAULT 0"
                )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    username TEXT NOT NULL DEFAULT '',
                    full_name TEXT NOT NULL DEFAULT '',
                    product_id TEXT NOT NULL,
                    product_title TEXT NOT NULL,
                    quantity INTEGER NOT NULL DEFAULT 1,
                    amount_rub INTEGER NOT NULL,
                    delivery_text TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    receipt_file_id TEXT NOT NULL DEFAULT '',
                    receipt_type TEXT NOT NULL DEFAULT '',
                    receipt_caption TEXT NOT NULL DEFAULT '',
                    receipt_message_id INTEGER,
                    admin_note TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    approved_at TEXT NOT NULL DEFAULT '',
                    approved_by INTEGER,
                    rejected_at TEXT NOT NULL DEFAULT '',
                    rejected_by INTEGER
                )
                """
            )
            order_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(orders)").fetchall()
            }
            if "quantity" not in order_columns:
                conn.execute(
                    "ALTER TABLE orders ADD COLUMN quantity INTEGER NOT NULL DEFAULT 1"
                )
            if "delivery_text" not in order_columns:
                conn.execute(
                    "ALTER TABLE orders ADD COLUMN delivery_text TEXT NOT NULL DEFAULT ''"
                )

    def upsert_user(self, *, user_id: int, username: str, full_name: str) -> None:
        now = utc_now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO users (user_id, username, full_name, first_seen_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username = excluded.username,
                    full_name = excluded.full_name,
                    last_seen_at = excluded.last_seen_at
                """,
                (user_id, username, full_name, now, now),
            )

    def list_user_ids(self) -> list[int]:
        with self.connect() as conn:
            rows = conn.execute("SELECT user_id FROM users ORDER BY user_id").fetchall()
        return [int(row["user_id"]) for row in rows]

    def count_users(self) -> int:
        with self.connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])

    def is_user_verified(self, user_id: int) -> bool:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT is_verified FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        return bool(row and row["is_verified"])

    def set_user_verified(self, user_id: int, is_verified: bool = True) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE users SET is_verified = ? WHERE user_id = ?",
                (1 if is_verified else 0, user_id),
            )

    def get_setting(self, key: str, default: str = "") -> str:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = ?",
                (key,),
            ).fetchone()
        return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )

    def create_product(
        self,
        *,
        title: str,
        price_rub: int,
        description: str,
        image_file_id: str = "",
        stock_quantity: int = 1,
        delivery_text: str = "",
    ) -> Product:
        now = utc_now_iso()
        with self.connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO products (
                    title, price_rub, description, image_file_id, stock_quantity, delivery_text,
                    is_active, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    title,
                    price_rub,
                    description,
                    image_file_id,
                    stock_quantity,
                    delivery_text,
                    now,
                    now,
                ),
            )
            product_id = int(cursor.lastrowid)
        return self.get_product(product_id)

    def get_product(self, product_id: int, *, active_only: bool | None = None) -> Product | None:
        query = "SELECT * FROM products WHERE id = ?"
        params: list[object] = [product_id]
        if active_only is True:
            query += " AND is_active = 1 AND stock_quantity > 0"
        elif active_only is False:
            query += " AND is_active = 0"
        with self.connect() as conn:
            row = conn.execute(query, params).fetchone()
        return self._row_to_product(row) if row else None

    def list_products(
        self,
        *,
        active_only: bool | None = True,
        limit: int = CATALOG_PAGE_SIZE,
        offset: int = 0,
    ) -> list[Product]:
        query = "SELECT * FROM products"
        params: list[object] = []
        if active_only is True:
            query += " WHERE is_active = 1 AND stock_quantity > 0"
        elif active_only is False:
            query += " WHERE is_active = 0"
        query += " ORDER BY id DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_product(row) for row in rows]

    def count_products(self, *, active_only: bool | None = None) -> int:
        query = "SELECT COUNT(*) FROM products"
        params: list[object] = []
        if active_only is True:
            query += " WHERE is_active = 1 AND stock_quantity > 0"
        elif active_only is False:
            query += " WHERE is_active = 0"
        with self.connect() as conn:
            return int(conn.execute(query, params).fetchone()[0])

    def set_product_active(self, product_id: int, is_active: bool) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE products SET is_active = ?, updated_at = ? WHERE id = ?",
                (1 if is_active else 0, utc_now_iso(), product_id),
            )

    def update_product_delivery_text(self, product_id: int, delivery_text: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE products SET delivery_text = ?, updated_at = ? WHERE id = ?",
                (delivery_text, utc_now_iso(), product_id),
            )

    def delete_product(self, product_id: int) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM products WHERE id = ?", (product_id,))

    def create_order(
        self,
        *,
        user_id: int,
        username: str,
        full_name: str,
        product: Product,
        quantity: int,
    ) -> Order:
        now = utc_now_iso()
        with self.connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO orders (
                    user_id, username, full_name, product_id, product_title, quantity, amount_rub, delivery_text,
                    status, receipt_file_id, receipt_type, receipt_caption, receipt_message_id,
                    admin_note, created_at, updated_at, approved_at, approved_by, rejected_at, rejected_by
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', '', NULL, '', ?, ?, '', NULL, '', NULL)
                """,
                (
                    user_id,
                    username,
                    full_name,
                    product.id,
                    product.title,
                    quantity,
                    product.price_rub * quantity,
                    product.delivery_text,
                    STATUS_WAITING_RECEIPT,
                    now,
                    now,
                ),
            )
            order_id = int(cursor.lastrowid)
        return self.get_order(order_id)

    def reduce_product_stock(self, product_id: int, quantity: int) -> bool:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT stock_quantity FROM products WHERE id = ?",
                (product_id,),
            ).fetchone()
            if row is None:
                return False
            current_stock = int(row["stock_quantity"])
            if quantity <= 0 or current_stock < quantity:
                return False
            conn.execute(
                "UPDATE products SET stock_quantity = stock_quantity - ?, updated_at = ? WHERE id = ?",
                (quantity, utc_now_iso(), product_id),
            )
            return True

    def get_order(self, order_id: int) -> Order:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if row is None:
            raise KeyError(f"Order {order_id} not found")
        return self._row_to_order(row)

    def get_user_order(self, order_id: int, user_id: int) -> Order | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM orders WHERE id = ? AND user_id = ?",
                (order_id, user_id),
            ).fetchone()
        return self._row_to_order(row) if row else None

    def list_user_orders(self, user_id: int, limit: int = 10) -> list[Order]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM orders WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                (user_id, limit),
            ).fetchall()
        return [self._row_to_order(row) for row in rows]

    def list_pending_orders(self, limit: int = 20) -> list[Order]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM orders
                WHERE status = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (STATUS_RECEIPT_SENT, limit),
            ).fetchall()
        return [self._row_to_order(row) for row in rows]

    def get_latest_waiting_order(self, user_id: int) -> Order | None:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM orders
                WHERE user_id = ? AND status = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (user_id, STATUS_WAITING_RECEIPT),
            ).fetchone()
        return self._row_to_order(row) if row else None

    def set_receipt(
        self,
        order_id: int,
        *,
        receipt_file_id: str,
        receipt_type: str,
        receipt_caption: str,
        receipt_message_id: int | None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE orders
                SET status = ?, receipt_file_id = ?, receipt_type = ?, receipt_caption = ?,
                    receipt_message_id = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    STATUS_RECEIPT_SENT,
                    receipt_file_id,
                    receipt_type,
                    receipt_caption,
                    receipt_message_id,
                    utc_now_iso(),
                    order_id,
                ),
            )

    def set_status(
        self,
        order_id: int,
        status: str,
        *,
        admin_id: int | None = None,
        admin_note: str | None = None,
    ) -> None:
        now = utc_now_iso()
        fields = ["status = ?", "updated_at = ?"]
        params: list[object] = [status, now]

        if admin_note is not None:
            fields.append("admin_note = ?")
            params.append(admin_note)

        if status == STATUS_APPROVED:
            fields.append("approved_at = ?")
            fields.append("approved_by = ?")
            params.extend([now, admin_id])
        elif status == STATUS_REJECTED:
            fields.append("rejected_at = ?")
            fields.append("rejected_by = ?")
            params.extend([now, admin_id])

        params.append(order_id)

        with self.connect() as conn:
            conn.execute(f"UPDATE orders SET {', '.join(fields)} WHERE id = ?", params)

    def _row_to_product(self, row: sqlite3.Row | None) -> Product | None:
        if row is None:
            return None
        return Product(**dict(row))

    def _row_to_order(self, row: sqlite3.Row) -> Order:
        return Order(**dict(row))


catalog = Catalog(CONFIG_PATH)
db = Database(DB_PATH)


def is_admin(user_id: int) -> bool:
    return OWNER_ID and user_id == OWNER_ID


def remember_user(user) -> None:
    full_name = " ".join(part for part in [user.first_name, user.last_name] if part).strip()
    db.upsert_user(
        user_id=user.id,
        username=user.username or "",
        full_name=full_name or user.first_name or str(user.id),
    )


def clear_admin_mode(context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop(ADMIN_MODE_KEY, None)
    context.user_data.pop(ADMIN_DRAFT_KEY, None)


def set_admin_mode(
    context: ContextTypes.DEFAULT_TYPE,
    mode: str,
    draft: dict[str, object] | None = None,
) -> None:
    context.user_data[ADMIN_MODE_KEY] = mode
    if draft is None:
        context.user_data.pop(ADMIN_DRAFT_KEY, None)
    else:
        context.user_data[ADMIN_DRAFT_KEY] = draft


def get_admin_mode(context: ContextTypes.DEFAULT_TYPE) -> str | None:
    value = context.user_data.get(ADMIN_MODE_KEY)
    return str(value) if value else None


def get_hero_image_file_id() -> str:
    return db.get_setting(SETTING_HERO_IMAGE, "")


def generate_captcha(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> tuple[int, int, int, list[int]]:
    salt = int(context.user_data.get(CAPTCHA_SALT_KEY, 0) or 0)
    left = 2 + ((user_id + salt) % 5)
    right = 3 + (((user_id // 2) + salt) % 5)
    expected = left + right
    choices = [expected, expected + 1, max(0, expected - 1)]
    if salt % 2 == 0:
        choices = [choices[1], choices[0], choices[2]]
    context.user_data[CAPTCHA_SALT_KEY] = salt + 1
    return left, right, expected, choices


def build_captcha_keyboard(choices: list[int]) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(str(choice), callback_data=f"captcha:{choice}")]
        for choice in choices
    ]
    return InlineKeyboardMarkup(rows)


async def send_captcha(message, context: ContextTypes.DEFAULT_TYPE) -> None:
    left, right, expected, choices = generate_captcha(context, message.from_user.id)
    context.user_data[CAPTCHA_EXPECTED_KEY] = expected
    context.user_data[CAPTCHA_CHOICES_KEY] = choices
    await tg_request(
        "reply_text",
        message.reply_text,
        (
            "Проверка для новых пользователей.\n\n"
            f"Сколько будет: {left} + {right} ?"
        ),
        reply_markup=build_captcha_keyboard(choices),
    )


async def ensure_verified_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user = update.effective_user
    if db.is_user_verified(user.id):
        return True
    await send_captcha(update.effective_message, context)
    return False


async def ensure_verified_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user = update.effective_user
    if db.is_user_verified(user.id):
        return True
    await update.callback_query.answer("Сначала пройдите капчу", show_alert=True)
    await tg_request(
        "reply_text",
        update.callback_query.message.reply_text,
        "Сначала пройдите капчу через /start",
    )
    return False


def get_selected_quantities(context: ContextTypes.DEFAULT_TYPE) -> dict[str, int]:
    values = context.user_data.get("selected_quantities")
    if isinstance(values, dict):
        return values
    values = {}
    context.user_data["selected_quantities"] = values
    return values


def get_selected_quantity(
    context: ContextTypes.DEFAULT_TYPE,
    product_id: int,
    max_quantity: int,
) -> int:
    selected = get_selected_quantities(context).get(str(product_id), 1)
    if max_quantity <= 0:
        return 0
    return max(1, min(int(selected), max_quantity))


def set_selected_quantity(
    context: ContextTypes.DEFAULT_TYPE,
    product_id: int,
    quantity: int,
    max_quantity: int,
) -> int:
    values = get_selected_quantities(context)
    selected = 0 if max_quantity <= 0 else max(1, min(quantity, max_quantity))
    values[str(product_id)] = selected
    return selected


def main_menu_keyboard(user_id: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("Каталог", callback_data="menu:catalog")],
        [InlineKeyboardButton("Мои заказы", callback_data="menu:orders")],
        [InlineKeyboardButton("Как купить", callback_data="menu:help")],
    ]
    if is_admin(user_id):
        rows.append([InlineKeyboardButton("Админ-панель", callback_data="admin:panel")])
    return InlineKeyboardMarkup(rows)


def catalog_keyboard(page: int = 0) -> InlineKeyboardMarkup:
    total = db.count_products(active_only=True)
    offset = page * CATALOG_PAGE_SIZE
    products = db.list_products(active_only=True, limit=CATALOG_PAGE_SIZE, offset=offset)
    rows = [
        [InlineKeyboardButton(f"{product.title} - {money(product.price_rub)}", callback_data=f"catalog:item:{product.id}")]
        for product in products
    ]
    nav_row: list[InlineKeyboardButton] = []
    if page > 0:
        nav_row.append(InlineKeyboardButton("Назад", callback_data=f"catalog:page:{page - 1}"))
    if offset + CATALOG_PAGE_SIZE < total:
        nav_row.append(InlineKeyboardButton("Еще", callback_data=f"catalog:page:{page + 1}"))
    if nav_row:
        rows.append(nav_row)
    rows.append([InlineKeyboardButton("Главное меню", callback_data="menu:home")])
    return InlineKeyboardMarkup(rows)


def product_keyboard(product: Product, quantity: int, page: int = 0) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if product.stock_quantity > 0:
        rows.append(
            [
                InlineKeyboardButton("-", callback_data=f"product:qty:{product.id}:{quantity - 1}:{page}"),
                InlineKeyboardButton(f"{quantity} шт.", callback_data="noop"),
                InlineKeyboardButton("+", callback_data=f"product:qty:{product.id}:{quantity + 1}:{page}"),
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    f"Оплатить {quantity} шт. - {money(product.price_rub * quantity)}",
                    callback_data=f"order:create:{product.id}:{quantity}",
                )
            ]
        )
    else:
        rows.append([InlineKeyboardButton("Нет в наличии", callback_data="noop")])
    rows.append([InlineKeyboardButton("Назад в каталог", callback_data=f"catalog:page:{page}")])
    return InlineKeyboardMarkup(rows)


def order_payment_keyboard(order_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Мои заказы", callback_data="menu:orders")],
            [InlineKeyboardButton("Отменить заказ", callback_data=f"user:cancel:{order_id}")],
        ]
    )


def retry_keyboard(order_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Отправить чек заново", callback_data=f"user:retry:{order_id}")],
            [InlineKeyboardButton("Каталог", callback_data="menu:catalog")],
        ]
    )


def admin_panel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Чеки на проверке", callback_data="admin:pending")],
            [InlineKeyboardButton("Товары", callback_data="admin:products")],
            [InlineKeyboardButton("Дизайн", callback_data="admin:design")],
            [InlineKeyboardButton("Рассылка", callback_data="admin:broadcast")],
            [InlineKeyboardButton("Сбросить режим", callback_data="admin:cancel_mode")],
            [InlineKeyboardButton("Главное меню", callback_data="menu:home")],
        ]
    )


def admin_products_keyboard(page: int = 0) -> InlineKeyboardMarkup:
    total = db.count_products(active_only=None)
    offset = page * ADMIN_PRODUCTS_PAGE_SIZE
    products = db.list_products(active_only=None, limit=ADMIN_PRODUCTS_PAGE_SIZE, offset=offset)
    rows = [
        [
            InlineKeyboardButton(
                f"#{product.id} {'ON' if product.is_active else 'OFF'} - {product.title}",
                callback_data=f"admin:product:{product.id}",
            )
        ]
        for product in products
    ]
    nav_row: list[InlineKeyboardButton] = []
    if page > 0:
        nav_row.append(InlineKeyboardButton("Назад", callback_data=f"admin:products_page:{page - 1}"))
    if offset + ADMIN_PRODUCTS_PAGE_SIZE < total:
        nav_row.append(InlineKeyboardButton("Еще", callback_data=f"admin:products_page:{page + 1}"))
    if nav_row:
        rows.append(nav_row)
    rows.append([InlineKeyboardButton("Добавить товар", callback_data="admin:add_product")])
    rows.append([InlineKeyboardButton("Массовая загрузка", callback_data="admin:import_products")])
    rows.append([InlineKeyboardButton("В админ-панель", callback_data="admin:panel")])
    return InlineKeyboardMarkup(rows)


def admin_product_keyboard(product: Product) -> InlineKeyboardMarkup:
    toggle_label = "Выключить товар" if product.is_active else "Включить товар"
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(toggle_label, callback_data=f"admin:toggle_product:{product.id}")],
            [InlineKeyboardButton("Изменить текст выдачи", callback_data=f"admin:edit_delivery:{product.id}")],
            [InlineKeyboardButton("Удалить товар", callback_data=f"admin:delete_product:{product.id}")],
            [InlineKeyboardButton("К товарам", callback_data="admin:products")],
        ]
    )


def admin_pending_keyboard(orders: list[Order]) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                f"#{order.id} - {order.product_title} - {order.quantity} шт. - {money(order.amount_rub)}",
                callback_data=f"admin:view:{order.id}",
            )
        ]
        for order in orders
    ]
    rows.append([InlineKeyboardButton("Назад", callback_data="admin:panel")])
    return InlineKeyboardMarkup(rows)


def admin_order_keyboard(order_id: int, include_back: bool = True) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton("Подтвердить", callback_data=f"admin:approve:{order_id}"),
            InlineKeyboardButton("Отклонить", callback_data=f"admin:reject:{order_id}"),
        ]
    ]
    if include_back:
        rows.append([InlineKeyboardButton("К списку чеков", callback_data="admin:pending")])
    return InlineKeyboardMarkup(rows)


def completed_admin_order_keyboard(order_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Открыть заказ", callback_data=f"admin:view:{order_id}")],
            [InlineKeyboardButton("К списку чеков", callback_data="admin:pending")],
        ]
    )


def admin_cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("Отменить режим", callback_data="admin:cancel_mode")]])


def admin_design_keyboard(has_hero_image: bool) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton("Установить обложку", callback_data="admin:set_hero_image")]]
    if has_hero_image:
        rows.append([InlineKeyboardButton("Удалить обложку", callback_data="admin:remove_hero_image")])
    rows.append([InlineKeyboardButton("В админ-панель", callback_data="admin:panel")])
    return InlineKeyboardMarkup(rows)


async def answer_or_edit(
    query,
    text: str,
    reply_markup: InlineKeyboardMarkup,
    *,
    keep_media: bool = False,
) -> None:
    try:
        message = query.message
        has_media_caption = bool(
            message
            and (
                getattr(message, "photo", None)
                or getattr(message, "video", None)
                or getattr(message, "animation", None)
                or getattr(message, "document", None)
            )
        )
        if has_media_caption:
            if keep_media:
                await tg_request(
                    "edit_message_caption",
                    query.edit_message_caption,
                    caption=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=reply_markup,
                )
            else:
                await tg_request("delete_message", message.delete)
                await tg_request(
                    "send_message",
                    query.message.get_bot().send_message,
                    chat_id=message.chat_id,
                    text=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=reply_markup,
                    disable_web_page_preview=True,
                )
        else:
            await tg_request(
                "edit_message_text",
                query.edit_message_text,
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
    except BadRequest:
        await tg_request(
            "reply_text",
            query.message.reply_text,
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )


def build_payment_details(order: Order) -> str:
    lines = [
        f"<b>Заказ #{order.id}</b>",
        f"Товар: {escape(order.product_title)}",
        f"Количество: <b>{order.quantity} шт.</b>",
        f"Сумма: <b>{money(order.amount_rub)}</b>",
        "",
        f"<b>Реквизиты для оплаты через {escape(SHOP_PAYMENT_METHOD)}</b>",
    ]

    if SHOP_PAYMENT_BANK:
        lines.append(f"Банк: {escape(SHOP_PAYMENT_BANK)}")
    if SHOP_PAYMENT_CARD:
        lines.append(f"Карта: <code>{escape(SHOP_PAYMENT_CARD)}</code>")

    lines.extend(
        [
            "",
            "После оплаты отправьте сюда фото, скриншот или PDF чека одним сообщением.",
            "Я отправлю чек админу на подтверждение.",
        ]
    )
    return "\n".join(lines)


def build_product_text(product: Product, quantity: int) -> str:
    lines = [
        f"<b>{escape(product.title)}</b>",
        "",
        escape(product.description) if product.description else "Без описания.",
        "",
        f"Цена за 1 шт.: <b>{money(product.price_rub)}</b>",
        f"В наличии: <b>{product.stock_quantity} шт.</b>",
    ]
    if product.stock_quantity > 0:
        lines.append(f"Выбрано: <b>{quantity} шт.</b>")
        lines.append(f"К оплате: <b>{money(product.price_rub * quantity)}</b>")
    else:
        lines.append("<b>Сейчас товара нет в наличии.</b>")
    return "\n".join(lines)


def format_order(order: Order, *, include_user: bool = False) -> str:
    lines = [
        f"<b>Заказ #{order.id}</b>",
        f"Товар: {escape(order.product_title)}",
        f"Количество: {order.quantity} шт.",
        f"Сумма: {money(order.amount_rub)}",
        f"Статус: <b>{status_label(order.status)}</b>",
    ]
    if include_user:
        user_ref = f"@{order.username}" if order.username else str(order.user_id)
        lines.append(f"Покупатель: {escape(order.full_name)} ({escape(user_ref)})")
        lines.append(f"User ID: <code>{order.user_id}</code>")
    if order.receipt_caption:
        lines.append(f"Комментарий к чеку: {escape(order.receipt_caption)}")
    return "\n".join(lines)


def format_orders_list(orders: list[Order]) -> str:
    if not orders:
        return (
            "<b>Мои заказы</b>\n\n"
            "Пока заказов нет. Откройте каталог и выберите товар."
        )
    lines = ["<b>Мои заказы</b>", ""]
    for order in orders:
        lines.append(
            f"#{order.id} - {escape(order.product_title)} - {order.quantity} шт. - {money(order.amount_rub)} - {status_label(order.status)}"
        )
    return "\n".join(lines)


def format_product(product: Product) -> str:
    return (
        f"<b>Товар #{product.id}</b>\n"
        f"Название: {escape(product.title)}\n"
        f"Цена: {money(product.price_rub)}\n"
        f"Остаток: <b>{product.stock_quantity} шт.</b>\n"
        f"Картинка: <b>{'Есть' if product.image_file_id else 'Нет'}</b>\n"
        f"Текст выдачи: <b>{'Есть' if product.delivery_text.strip() else 'Нет'}</b>\n"
        f"Статус: <b>{'Включен' if product.is_active else 'Выключен'}</b>\n\n"
        f"{escape(product.description) or 'Без описания'}"
    )


def welcome_text(user_id: int) -> str:
    lines = [
        f"<b>{escape(catalog.shop_name)}</b>",
        "",
        escape(catalog.shop_description),
        "",
        "Все сделано максимально просто:",
        "1. Выберите товар кнопкой.",
        "2. Оплатите по карте.",
        "3. Отправьте чек.",
        "4. Админ подтвердит оплату.",
    ]
    if is_admin(user_id):
        lines.extend(["", "У вас также доступна админ-панель."])
    return "\n".join(lines)


def help_text() -> str:
    lines = [
        "<b>Как проходит покупка</b>",
        "",
        '1. Нажмите "Каталог".',
        "2. Выберите товар.",
        "3. Оплатите по реквизитам.",
        "4. Отправьте фото, скриншот или PDF чека.",
        "5. После проверки бот сообщит, что оплата подтверждена.",
    ]
    if SHOP_SUPPORT_USERNAME:
        lines.extend(["", f"Поддержка: @{escape(SHOP_SUPPORT_USERNAME)}"])
    return "\n".join(lines)


def admin_panel_text() -> str:
    pending_count = len(db.list_pending_orders(limit=50))
    total_products = db.count_products(active_only=None)
    active_products = db.count_products(active_only=True)
    users_count = db.count_users()
    return (
        "<b>Админ-панель</b>\n\n"
        f"Чеков на проверке: <b>{pending_count}</b>\n"
        f"Товаров: <b>{active_products}</b> активных из <b>{total_products}</b>\n"
        f"Пользователей в базе: <b>{users_count}</b>\n"
        "Здесь можно проверять чеки, управлять товарами и запускать рассылку."
    )


def admin_design_text() -> str:
    hero_image = get_hero_image_file_id().strip()
    return (
        "<b>Дизайн</b>\n\n"
        f"Обложка главного экрана: <b>{'Установлена' if hero_image else 'Не установлена'}</b>\n\n"
        "Здесь можно менять внешний вид магазина. Сейчас доступна картинка для шапки главного экрана."
    )


async def set_commands(application: Application) -> None:
    await application.bot.set_my_commands(
        [
            BotCommand("start", "Открыть магазин"),
            BotCommand("orders", "Мои заказы"),
            BotCommand("admin", "Админ-панель"),
        ]
    )


async def send_home(message, user_id: int) -> None:
    hero_image = get_hero_image_file_id().strip()
    if hero_image:
        await tg_request(
            "reply_photo",
            message.reply_photo,
            photo=hero_image,
            caption=welcome_text(user_id),
            parse_mode=ParseMode.HTML,
            reply_markup=main_menu_keyboard(user_id),
        )
        return
    await tg_request(
        "reply_text",
        message.reply_text,
        welcome_text(user_id),
        parse_mode=ParseMode.HTML,
        reply_markup=main_menu_keyboard(user_id),
        disable_web_page_preview=True,
    )


async def send_home_from_query(query, user_id: int) -> None:
    hero_image = get_hero_image_file_id().strip()
    if hero_image:
        bot = query.message.get_bot()
        chat_id = query.message.chat_id
        try:
            await tg_request("delete_message", query.message.delete)
        except BadRequest:
            pass
        await tg_request(
            "send_photo",
            bot.send_photo,
            chat_id=chat_id,
            photo=hero_image,
            caption=welcome_text(user_id),
            parse_mode=ParseMode.HTML,
            reply_markup=main_menu_keyboard(user_id),
        )
        return
    await answer_or_edit(query, welcome_text(user_id), main_menu_keyboard(user_id))


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    remember_user(update.effective_user)
    context.user_data.pop(WAITING_ORDER_KEY, None)
    clear_admin_mode(context)
    if not db.is_user_verified(update.effective_user.id):
        await send_captcha(update.effective_message, context)
        return
    await send_home(update.effective_message, update.effective_user.id)


async def show_orders(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    remember_user(update.effective_user)
    if not await ensure_verified_message(update, context):
        return
    orders = db.list_user_orders(update.effective_user.id)
    await tg_request(
        "reply_text",
        update.effective_message.reply_text,
        format_orders_list(orders),
        parse_mode=ParseMode.HTML,
        reply_markup=main_menu_keyboard(update.effective_user.id),
    )


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    remember_user(update.effective_user)
    if not await ensure_verified_message(update, context):
        return
    if not is_admin(update.effective_user.id):
        await tg_request(
            "reply_text",
            update.effective_message.reply_text,
            "Эта команда доступна только владельцу магазина.",
        )
        return
    clear_admin_mode(context)
    await tg_request(
        "reply_text",
        update.effective_message.reply_text,
        admin_panel_text(),
        parse_mode=ParseMode.HTML,
        reply_markup=admin_panel_keyboard(),
    )


async def menu_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    remember_user(query.from_user)
    if not await ensure_verified_callback(update, context):
        return
    data = query.data

    if data == "menu:home":
        await query.answer()
        await send_home_from_query(query, query.from_user.id)
        return

    if data == "menu:catalog":
        if db.count_products(active_only=True) == 0:
            await query.answer()
            await answer_or_edit(
                query,
                "<b>Каталог пуст.</b>\n\nСейчас в магазине нет активных товаров.",
                InlineKeyboardMarkup([[InlineKeyboardButton("Главное меню", callback_data="menu:home")]]),
            )
            return
        context.user_data["catalog_page"] = 0
        await query.answer()
        await answer_or_edit(
            query,
            "<b>Каталог товаров</b>\n\nВыберите, что хотите купить:",
            catalog_keyboard(0),
        )
        return

    if data == "menu:orders":
        await query.answer()
        await answer_or_edit(
            query,
            format_orders_list(db.list_user_orders(query.from_user.id)),
            InlineKeyboardMarkup([[InlineKeyboardButton("Главное меню", callback_data="menu:home")]]),
        )
        return

    if data == "menu:help":
        await query.answer()
        await answer_or_edit(
            query,
            help_text(),
            InlineKeyboardMarkup([[InlineKeyboardButton("Главное меню", callback_data="menu:home")]]),
        )
        return


async def catalog_page_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    remember_user(query.from_user)
    if not await ensure_verified_callback(update, context):
        return
    _, _, raw_page = query.data.split(":", maxsplit=2)
    page = max(0, int(raw_page))
    context.user_data["catalog_page"] = page
    await query.answer()
    await answer_or_edit(
        query,
        "<b>Каталог товаров</b>\n\nВыберите, что хотите купить:",
        catalog_keyboard(page),
    )


async def catalog_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    remember_user(query.from_user)
    if not await ensure_verified_callback(update, context):
        return
    _, _, raw_product_id = query.data.split(":", maxsplit=2)
    product = db.get_product(int(raw_product_id), active_only=True)
    if product is None:
        await query.answer("Товар не найден", show_alert=True)
        return
    current_page = int(context.user_data.get("catalog_page", 0) or 0)
    context.user_data["catalog_page"] = current_page
    quantity = set_selected_quantity(context, product.id, 1, product.stock_quantity)
    await query.answer()
    text = build_product_text(product, quantity)
    if product.image_file_id:
        await query.message.reply_photo(
            photo=product.image_file_id,
            caption=text,
            parse_mode=ParseMode.HTML,
            reply_markup=product_keyboard(product, quantity, current_page),
        )
        return
    await answer_or_edit(query, text, product_keyboard(product, quantity, current_page))


async def product_quantity_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    remember_user(query.from_user)
    if not await ensure_verified_callback(update, context):
        return
    _, _, raw_product_id, raw_quantity, raw_page = query.data.split(":", maxsplit=4)
    product = db.get_product(int(raw_product_id), active_only=True)
    if product is None:
        await query.answer("Товар не найден", show_alert=True)
        return
    page = max(0, int(raw_page))
    quantity = set_selected_quantity(context, product.id, int(raw_quantity), product.stock_quantity)
    context.user_data["catalog_page"] = page
    await query.answer()
    await answer_or_edit(
        query,
        build_product_text(product, quantity),
        product_keyboard(product, quantity, page),
        keep_media=True,
    )


async def create_order(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    remember_user(query.from_user)
    if not await ensure_verified_callback(update, context):
        return
    _, _, raw_product_id, raw_quantity = query.data.split(":", maxsplit=3)
    product = db.get_product(int(raw_product_id), active_only=True)
    if product is None:
        await query.answer("Товар не найден", show_alert=True)
        return
    quantity = max(1, min(int(raw_quantity), product.stock_quantity))
    if product.stock_quantity <= 0:
        await query.answer("Товара больше нет в наличии", show_alert=True)
        return

    user = query.from_user
    full_name = " ".join(part for part in [user.first_name, user.last_name] if part).strip()
    order = db.create_order(
        user_id=user.id,
        username=user.username or "",
        full_name=full_name or user.first_name,
        product=product,
        quantity=quantity,
    )
    context.user_data[WAITING_ORDER_KEY] = order.id

    await query.answer()
    await answer_or_edit(query, build_payment_details(order), order_payment_keyboard(order.id))


async def user_order_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    remember_user(query.from_user)
    if not await ensure_verified_callback(update, context):
        return
    _, action, raw_order_id = query.data.split(":", maxsplit=2)
    order = db.get_user_order(int(raw_order_id), query.from_user.id)
    if order is None:
        await query.answer("Заказ не найден", show_alert=True)
        return

    if action == "cancel":
        if order.status in {STATUS_APPROVED, STATUS_CANCELED}:
            await query.answer("Этот заказ уже нельзя отменить", show_alert=True)
            return
        db.set_status(order.id, STATUS_CANCELED, admin_note="Отменен пользователем")
        context.user_data.pop(WAITING_ORDER_KEY, None)
        updated_order = db.get_order(order.id)
        await query.answer()
        await answer_or_edit(
            query,
            f"{format_order(updated_order)}\n\nЗаказ отменен.",
            InlineKeyboardMarkup([[InlineKeyboardButton("Каталог", callback_data="menu:catalog")]]),
        )
        return

    if action == "retry":
        if order.status != STATUS_REJECTED:
            await query.answer("Повторная отправка недоступна", show_alert=True)
            return
        db.set_status(order.id, STATUS_WAITING_RECEIPT)
        context.user_data[WAITING_ORDER_KEY] = order.id
        updated_order = db.get_order(order.id)
        await query.answer()
        await answer_or_edit(query, build_payment_details(updated_order), order_payment_keyboard(order.id))


async def admin_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    remember_user(query.from_user)
    if not await ensure_verified_callback(update, context):
        return

    if not is_admin(query.from_user.id):
        await query.answer("Недостаточно прав", show_alert=True)
        return

    data = query.data
    if data == "admin:panel":
        clear_admin_mode(context)
        await query.answer()
        await answer_or_edit(query, admin_panel_text(), admin_panel_keyboard())
        return

    if data == "admin:cancel_mode":
        clear_admin_mode(context)
        await query.answer()
        await answer_or_edit(
            query,
            admin_panel_text() + "\n\nТекущий режим ввода сброшен.",
            admin_panel_keyboard(),
        )
        return

    if data == "admin:products":
        await query.answer()
        await answer_or_edit(
            query,
            "<b>Товары</b>\n\nЗдесь можно добавлять сколько угодно товаров и включать или выключать их.",
            admin_products_keyboard(0),
        )
        return

    if data == "admin:design":
        await query.answer()
        await answer_or_edit(
            query,
            admin_design_text(),
            admin_design_keyboard(bool(get_hero_image_file_id().strip())),
        )
        return

    if data == "admin:set_hero_image":
        set_admin_mode(context, ADMIN_MODE_SET_HERO_IMAGE, {})
        await query.answer()
        await answer_or_edit(
            query,
            "<b>Обложка магазина</b>\n\nОтправьте следующим сообщением фото для шапки главного экрана.",
            admin_cancel_keyboard(),
        )
        return

    if data == "admin:remove_hero_image":
        db.set_setting(SETTING_HERO_IMAGE, "")
        clear_admin_mode(context)
        await query.answer("Обложка удалена")
        await answer_or_edit(
            query,
            admin_design_text(),
            admin_design_keyboard(False),
        )
        return

    if data.startswith("admin:products_page:"):
        _, _, _, raw_page = data.split(":", maxsplit=3)
        page = max(0, int(raw_page))
        await query.answer()
        await answer_or_edit(
            query,
            "<b>Товары</b>\n\nЗдесь можно добавлять сколько угодно товаров и включать или выключать их.",
            admin_products_keyboard(page),
        )
        return

    if data == "admin:add_product":
        set_admin_mode(context, ADMIN_MODE_ADD_PRODUCT_TITLE, {})
        await query.answer()
        await answer_or_edit(
            query,
            "<b>Добавление товара</b>\n\nШаг 1 из 6. Отправьте название нового товара одним сообщением.",
            admin_cancel_keyboard(),
        )
        return

    if data == "admin:import_products":
        set_admin_mode(context, ADMIN_MODE_IMPORT_PRODUCTS, {})
        await query.answer()
        await answer_or_edit(
            query,
            (
                "<b>Массовая загрузка товаров</b>\n\n"
                "Отправьте список строк в формате:\n"
                "<code>Название | Цена | Описание | Остаток | Текст выдачи</code>\n\n"
                "Часть полей можно опустить справа:\n"
                "<code>Подписка на 1 месяц | 490 | Доступ на 30 дней | 5 | login:demo password:123</code>"
            ),
            admin_cancel_keyboard(),
        )
        return

    if data == "admin:broadcast":
        set_admin_mode(context, ADMIN_MODE_BROADCAST, {})
        await query.answer()
        await answer_or_edit(
            query,
            "<b>Рассылка</b>\n\nОтправьте следующим сообщением текст, фото или пост, который нужно разослать всем пользователям.",
            admin_cancel_keyboard(),
        )
        return

    if data == "admin:pending":
        pending_orders = db.list_pending_orders()
        if not pending_orders:
            await query.answer()
            await answer_or_edit(
                query,
                "<b>Чеков на проверке нет.</b>",
                InlineKeyboardMarkup([[InlineKeyboardButton("Назад", callback_data="admin:panel")]]),
            )
            return
        await query.answer()
        await answer_or_edit(
            query,
            "<b>Чеки на проверке</b>\n\nВыберите заказ:",
            admin_pending_keyboard(pending_orders),
        )
        return

    if data.startswith("admin:product:"):
        _, _, raw_product_id = data.split(":", maxsplit=2)
        product = db.get_product(int(raw_product_id))
        if product is None:
            await query.answer("Товар не найден", show_alert=True)
            return
        await query.answer()
        if product.image_file_id:
            await query.message.reply_photo(
                photo=product.image_file_id,
                caption=format_product(product),
                parse_mode=ParseMode.HTML,
                reply_markup=admin_product_keyboard(product),
            )
            return
        await answer_or_edit(query, format_product(product), admin_product_keyboard(product))
        return

    if data.startswith("admin:toggle_product:"):
        _, raw_action, raw_product_id = data.split(":", maxsplit=2)
        product = db.get_product(int(raw_product_id))
        if product is None:
            await query.answer("Товар не найден", show_alert=True)
            return
        db.set_product_active(product.id, not bool(product.is_active))
        updated_product = db.get_product(product.id)
        await query.answer()
        await answer_or_edit(
            query,
            format_product(updated_product),
            admin_product_keyboard(updated_product),
            keep_media=True,
        )
        return

    if data.startswith("admin:edit_delivery:"):
        _, _, raw_product_id = data.split(":", maxsplit=2)
        product = db.get_product(int(raw_product_id))
        if product is None:
            await query.answer("Товар не найден", show_alert=True)
            return
        set_admin_mode(
            context,
            ADMIN_MODE_EDIT_PRODUCT_DELIVERY,
            {"product_id": product.id},
        )
        await query.answer()
        await answer_or_edit(
            query,
            (
                f"{format_product(product)}\n\n"
                "Отправьте новый текст выдачи следующим сообщением.\n"
                'Если хотите очистить его, отправьте "-"'
            ),
            admin_cancel_keyboard(),
        )
        return

    if data.startswith("admin:delete_product:"):
        _, raw_action, raw_product_id = data.split(":", maxsplit=2)
        product = db.get_product(int(raw_product_id))
        if product is None:
            await query.answer("Товар уже удален", show_alert=True)
            return
        db.delete_product(product.id)
        await query.answer("Товар удален")
        await answer_or_edit(
            query,
            f"<b>Товар удален.</b>\n\n{escape(product.title)}",
            admin_products_keyboard(0),
        )
        return

    if data == "noop":
        await query.answer()
        return

    _, action, raw_order_id = data.split(":", maxsplit=2)
    order = db.get_order(int(raw_order_id))

    if action == "view":
        keyboard = (
            admin_order_keyboard(order.id)
            if order.status == STATUS_RECEIPT_SENT
            else completed_admin_order_keyboard(order.id)
        )
        await query.answer()
        await answer_or_edit(query, format_order(order, include_user=True), keyboard)
        return

    if action == "approve":
        if order.status != STATUS_RECEIPT_SENT:
            await query.answer("Заказ уже обработан", show_alert=True)
            return
        product = db.get_product(int(order.product_id))
        if product is None:
            await query.answer("Товар удален. Заказ нельзя выдать.", show_alert=True)
            return
        if not db.reduce_product_stock(int(order.product_id), order.quantity):
            await query.answer("Не хватает остатка товара для выдачи", show_alert=True)
            return
        db.set_status(order.id, STATUS_APPROVED, admin_id=query.from_user.id, admin_note="Оплата подтверждена")
        updated_order = db.get_order(order.id)
        await query.answer()
        await query.edit_message_text(
            f"{format_order(updated_order, include_user=True)}\n\nОплата подтверждена.",
            parse_mode=ParseMode.HTML,
            reply_markup=completed_admin_order_keyboard(order.id),
        )
        delivery_text = updated_order.delivery_text.strip() or product.delivery_text.strip()
        user_message = (
            f"Оплата по заказу #{updated_order.id} подтверждена.\n"
            f"Товар: {updated_order.product_title}\n"
            f"Количество: {updated_order.quantity} шт.\n"
            f"Сумма: {money(updated_order.amount_rub)}"
        )
        if delivery_text:
            user_message += f"\n\nВаш заказ:\n{delivery_text}"
        await tg_request(
            "send_message",
            context.bot.send_message,
            chat_id=updated_order.user_id,
            text=user_message,
            reply_markup=main_menu_keyboard(updated_order.user_id),
        )
        return

    if action == "reject":
        if order.status != STATUS_RECEIPT_SENT:
            await query.answer("Заказ уже обработан", show_alert=True)
            return
        db.set_status(order.id, STATUS_REJECTED, admin_id=query.from_user.id, admin_note="Чек отклонен")
        updated_order = db.get_order(order.id)
        await query.answer()
        await query.edit_message_text(
            f"{format_order(updated_order, include_user=True)}\n\nЧек отклонен.",
            parse_mode=ParseMode.HTML,
            reply_markup=completed_admin_order_keyboard(order.id),
        )
        await context.bot.send_message(
            chat_id=updated_order.user_id,
            text=(
                f"Чек по заказу #{updated_order.id} отклонен.\n"
                "Проверьте оплату и отправьте чек заново."
            ),
            reply_markup=retry_keyboard(updated_order.id),
        )


async def handle_admin_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user_ids = db.list_user_ids()
    sent = 0
    failed = 0

    for user_id in user_ids:
        try:
            await context.bot.copy_message(
                chat_id=user_id,
                from_chat_id=message.chat_id,
                message_id=message.message_id,
            )
            sent += 1
        except Exception:
            failed += 1

    clear_admin_mode(context)
    await message.reply_text(
        f"Рассылка завершена.\nУспешно: {sent}\nНе доставлено: {failed}",
        reply_markup=admin_panel_keyboard(),
    )


async def handle_admin_add_product(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    mode = get_admin_mode(context)
    draft = dict(context.user_data.get(ADMIN_DRAFT_KEY, {}))
    text = (message.text or message.caption or "").strip()

    if mode == ADMIN_MODE_ADD_PRODUCT_TITLE:
        if not text:
            await message.reply_text("Отправьте название товара текстом.", reply_markup=admin_cancel_keyboard())
            return
        draft["title"] = text
        set_admin_mode(context, ADMIN_MODE_ADD_PRODUCT_DESCRIPTION, draft)
        await message.reply_text(
            "Теперь отправьте описание товара следующим сообщением.",
            reply_markup=admin_cancel_keyboard(),
        )
        return

    if mode == ADMIN_MODE_ADD_PRODUCT_DESCRIPTION:
        if not text:
            await message.reply_text(
                'Отправьте описание товара. Если описание не нужно, отправьте "-"',
                reply_markup=admin_cancel_keyboard(),
            )
            return
        draft["description"] = "" if text == "-" else text
        set_admin_mode(context, ADMIN_MODE_ADD_PRODUCT_IMAGE, draft)
        await message.reply_text(
            "Теперь отправьте картинку товара следующим сообщением.",
            reply_markup=admin_cancel_keyboard(),
        )
        return

    if mode == ADMIN_MODE_ADD_PRODUCT_IMAGE:
        image_file_id = ""
        if message.photo:
            image_file_id = message.photo[-1].file_id
        elif message.document:
            image_file_id = message.document.file_id
        if not image_file_id:
            await message.reply_text(
                "Сейчас нужен файл картинки. Отправьте фото или изображение документом.",
                reply_markup=admin_cancel_keyboard(),
            )
            return
        draft["image_file_id"] = image_file_id
        set_admin_mode(context, ADMIN_MODE_ADD_PRODUCT_PRICE, draft)
        await message.reply_text(
            "Теперь отправьте стоимость товара целым числом, например: 1490",
            reply_markup=admin_cancel_keyboard(),
        )
        return

    if mode == ADMIN_MODE_ADD_PRODUCT_PRICE:
        try:
            price = int(text.replace(" ", ""))
            if price <= 0:
                raise ValueError
        except ValueError:
            await message.reply_text(
                "Цена должна быть положительным целым числом. Пример: 1490",
                reply_markup=admin_cancel_keyboard(),
            )
            return
        draft["price_rub"] = price
        set_admin_mode(context, ADMIN_MODE_ADD_PRODUCT_STOCK, draft)
        await message.reply_text(
            "Теперь отправьте остаток товара целым числом, например: 25",
            reply_markup=admin_cancel_keyboard(),
        )
        return

    if mode == ADMIN_MODE_ADD_PRODUCT_STOCK:
        try:
            stock_quantity = int(text.replace(" ", ""))
            if stock_quantity < 0:
                raise ValueError
        except ValueError:
            await message.reply_text(
                "Остаток должен быть числом 0 или больше. Пример: 25",
                reply_markup=admin_cancel_keyboard(),
            )
            return
        draft["stock_quantity"] = stock_quantity
        set_admin_mode(context, ADMIN_MODE_ADD_PRODUCT_DELIVERY, draft)
        await message.reply_text(
            'Теперь отправьте текст выдачи. Это то, что бот пришлет после подтверждения оплаты. Если не нужно, отправьте "-"',
            reply_markup=admin_cancel_keyboard(),
        )
        return

    if mode == ADMIN_MODE_ADD_PRODUCT_DELIVERY:
        delivery_text = "" if text == "-" else text
        product = db.create_product(
            title=str(draft["title"]),
            price_rub=int(draft["price_rub"]),
            description=str(draft.get("description", "")),
            image_file_id=str(draft.get("image_file_id", "")),
            stock_quantity=int(draft.get("stock_quantity", 0)),
            delivery_text=delivery_text,
        )
        clear_admin_mode(context)
        if product.image_file_id:
            await message.reply_photo(
                photo=product.image_file_id,
                caption=f"Товар добавлен.\n\n{format_product(product)}",
                parse_mode=ParseMode.HTML,
                reply_markup=admin_product_keyboard(product),
            )
            return
        await message.reply_text(
            f"Товар добавлен.\n\n{format_product(product)}",
            parse_mode=ParseMode.HTML,
            reply_markup=admin_product_keyboard(product),
        )


async def handle_admin_edit_product_delivery(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    draft = dict(context.user_data.get(ADMIN_DRAFT_KEY, {}))
    product_id = int(draft.get("product_id", 0) or 0)
    product = db.get_product(product_id)
    if product is None:
        clear_admin_mode(context)
        await message.reply_text(
            "Товар не найден. Возможно, он уже удален.",
            reply_markup=admin_products_keyboard(0),
        )
        return

    text = (message.text or message.caption or "").strip()
    delivery_text = "" if text == "-" else text
    db.update_product_delivery_text(product.id, delivery_text)
    updated_product = db.get_product(product.id)
    clear_admin_mode(context)
    await message.reply_text(
        f"Текст выдачи обновлен.\n\n{format_product(updated_product)}",
        parse_mode=ParseMode.HTML,
        reply_markup=admin_product_keyboard(updated_product),
    )


async def handle_admin_set_hero_image(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    image_file_id = ""
    if message.photo:
        image_file_id = message.photo[-1].file_id
    elif message.document and (message.document.mime_type or "").startswith("image/"):
        image_file_id = message.document.file_id

    if not image_file_id:
        await message.reply_text(
            "Сейчас нужно отправить именно картинку. Подойдёт фото или изображение документом.",
            reply_markup=admin_cancel_keyboard(),
        )
        return

    db.set_setting(SETTING_HERO_IMAGE, image_file_id)
    clear_admin_mode(context)
    await message.reply_photo(
        photo=image_file_id,
        caption="Обложка главного экрана обновлена.",
        reply_markup=admin_design_keyboard(True),
    )


async def handle_admin_import_products(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    text = (message.text or message.caption or "").strip()
    if not text:
        await message.reply_text(
            "Отправьте список товаров текстом.",
            reply_markup=admin_cancel_keyboard(),
        )
        return

    created: list[Product] = []
    errors: list[str] = []

    for index, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        parts = [part.strip() for part in line.split("|", maxsplit=4)]
        if len(parts) < 2 or not parts[0]:
            errors.append(f"Строка {index}: нужен формат Название | Цена | Описание | Остаток | Текст выдачи")
            continue
        try:
            price = int(parts[1].replace(" ", ""))
            if price <= 0:
                raise ValueError
        except ValueError:
            errors.append(f"Строка {index}: цена должна быть положительным числом")
            continue
        description = parts[2] if len(parts) >= 3 else ""
        try:
            stock_quantity = int(parts[3].replace(" ", "")) if len(parts) >= 4 and parts[3] else 1
            if stock_quantity < 0:
                raise ValueError
        except ValueError:
            errors.append(f"Строка {index}: остаток должен быть числом 0 или больше")
            continue
        delivery_text = parts[4] if len(parts) >= 5 else ""
        created.append(
            db.create_product(
                title=parts[0],
                price_rub=price,
                description=description,
                stock_quantity=stock_quantity,
                delivery_text=delivery_text,
            )
        )

    clear_admin_mode(context)

    lines = [f"Загрузка завершена. Добавлено товаров: {len(created)}"]
    if created:
        lines.append("")
        lines.append("Последние добавленные:")
        for product in created[:5]:
            lines.append(f"#{product.id} - {product.title} - {money(product.price_rub)}")
    if errors:
        lines.append("")
        lines.append("Ошибки:")
        lines.extend(errors[:10])

    await message.reply_text(
        "\n".join(lines),
        reply_markup=admin_products_keyboard(0),
    )


async def notify_admin_about_receipt(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    order: Order,
) -> None:
    if not OWNER_ID:
        return

    await context.bot.send_message(
        chat_id=OWNER_ID,
        text=f"Новый чек на проверку\n\n{format_order(order, include_user=True)}",
        parse_mode=ParseMode.HTML,
        reply_markup=admin_order_keyboard(order.id, include_back=False),
    )
    await context.bot.copy_message(
        chat_id=OWNER_ID,
        from_chat_id=update.effective_chat.id,
        message_id=update.effective_message.message_id,
    )


async def receive_receipt(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user_id = update.effective_user.id

    order_id = context.user_data.get(WAITING_ORDER_KEY)
    order = db.get_user_order(int(order_id), user_id) if order_id else None
    if order is None:
        order = db.get_latest_waiting_order(user_id)

    if order is None:
        await message.reply_text(
            "Сначала выберите товар в каталоге, потом оплатите и отправьте чек.",
            reply_markup=main_menu_keyboard(user_id),
        )
        return

    if message.photo:
        receipt_file_id = message.photo[-1].file_id
        receipt_type = "photo"
    elif message.document:
        receipt_file_id = message.document.file_id
        receipt_type = "document"
    else:
        await message.reply_text("Отправьте фото, скриншот или PDF чека.")
        return

    receipt_caption = (message.caption or "").strip()
    db.set_receipt(
        order.id,
        receipt_file_id=receipt_file_id,
        receipt_type=receipt_type,
        receipt_caption=receipt_caption,
        receipt_message_id=message.message_id,
    )
    context.user_data.pop(WAITING_ORDER_KEY, None)
    updated_order = db.get_order(order.id)

    await notify_admin_about_receipt(update, context, updated_order)

    await message.reply_text(
        (
            f"Чек по заказу #{updated_order.id} отправлен админу.\n"
            "После проверки я пришлю подтверждение."
        ),
        reply_markup=main_menu_keyboard(user_id),
    )


async def fallback_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_verified_message(update, context):
        return
    waiting_order_id = context.user_data.get(WAITING_ORDER_KEY)
    if waiting_order_id:
        await update.effective_message.reply_text(
            "Сейчас я жду чек. Отправьте фото, скриншот или PDF файла оплаты."
        )
        return
    await send_home(update.effective_message, update.effective_user.id)


async def captcha_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    remember_user(query.from_user)

    expected = int(context.user_data.get(CAPTCHA_EXPECTED_KEY, -1) or -1)
    _, raw_value = query.data.split(":", maxsplit=1)
    selected_value = int(raw_value)

    if selected_value != expected:
        await query.answer("Неверный ответ", show_alert=True)
        return

    db.set_user_verified(query.from_user.id, True)
    context.user_data.pop(CAPTCHA_EXPECTED_KEY, None)
    context.user_data.pop(CAPTCHA_CHOICES_KEY, None)
    context.user_data.pop(CAPTCHA_SALT_KEY, None)
    await query.answer()
    await send_home_from_query(query, query.from_user.id)


async def private_message_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    remember_user(user)
    if not db.is_user_verified(user.id):
        await send_captcha(message, context)
        return

    if is_admin(user.id):
        mode = get_admin_mode(context)
        if mode == ADMIN_MODE_BROADCAST:
            await handle_admin_broadcast(update, context)
            return
        if mode == ADMIN_MODE_IMPORT_PRODUCTS:
            await handle_admin_import_products(update, context)
            return
        if mode == ADMIN_MODE_EDIT_PRODUCT_DELIVERY:
            await handle_admin_edit_product_delivery(update, context)
            return
        if mode == ADMIN_MODE_SET_HERO_IMAGE:
            await handle_admin_set_hero_image(update, context)
            return
        if mode in {
            ADMIN_MODE_ADD_PRODUCT_TITLE,
            ADMIN_MODE_ADD_PRODUCT_DESCRIPTION,
            ADMIN_MODE_ADD_PRODUCT_IMAGE,
            ADMIN_MODE_ADD_PRODUCT_PRICE,
            ADMIN_MODE_ADD_PRODUCT_STOCK,
            ADMIN_MODE_ADD_PRODUCT_DELIVERY,
        }:
            await handle_admin_add_product(update, context)
            return

    if message.photo or message.document:
        await receive_receipt(update, context)
        return

    await fallback_text(update, context)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.exception("Unhandled bot error", exc_info=context.error)
    if isinstance(context.error, (TimedOut, NetworkError)):
        logger.warning("Telegram API temporary network problem: %s", context.error)


def build_application() -> Application:
    request = HTTPXRequest(
        connect_timeout=API_CONNECT_TIMEOUT,
        read_timeout=API_READ_TIMEOUT,
        write_timeout=API_WRITE_TIMEOUT,
        pool_timeout=API_POOL_TIMEOUT,
        media_write_timeout=API_MEDIA_WRITE_TIMEOUT,
    )
    get_updates_request = HTTPXRequest(
        connect_timeout=API_CONNECT_TIMEOUT,
        read_timeout=max(API_READ_TIMEOUT, 40.0),
        write_timeout=API_WRITE_TIMEOUT,
        pool_timeout=API_POOL_TIMEOUT,
        media_write_timeout=API_MEDIA_WRITE_TIMEOUT,
    )
    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .request(request)
        .get_updates_request(get_updates_request)
        .rate_limiter(AIORateLimiter())
        .build()
    )

    private_chat = filters.ChatType.PRIVATE

    application.add_handler(CommandHandler("start", start, filters=private_chat))
    application.add_handler(CommandHandler("orders", show_orders, filters=private_chat))
    application.add_handler(CommandHandler("admin", admin_command, filters=private_chat))
    application.add_handler(CallbackQueryHandler(captcha_router, pattern=r"^captcha:"))
    application.add_handler(CallbackQueryHandler(menu_router, pattern=r"^menu:"))
    application.add_handler(CallbackQueryHandler(catalog_page_router, pattern=r"^catalog:page:"))
    application.add_handler(CallbackQueryHandler(catalog_router, pattern=r"^catalog:item:"))
    application.add_handler(CallbackQueryHandler(product_quantity_router, pattern=r"^product:qty:"))
    application.add_handler(CallbackQueryHandler(create_order, pattern=r"^order:create:"))
    application.add_handler(CallbackQueryHandler(lambda u, c: u.callback_query.answer(), pattern=r"^noop$"))
    application.add_handler(CallbackQueryHandler(user_order_router, pattern=r"^user:"))
    application.add_handler(CallbackQueryHandler(admin_router, pattern=r"^admin:"))
    application.add_handler(MessageHandler(private_chat & ~filters.COMMAND, private_message_router))
    application.add_error_handler(on_error)
    application.post_init = set_commands
    return application


def validate_settings() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Укажите SHOP_BOT_TOKEN или BOT_TOKEN в .env")
    if not OWNER_ID:
        raise RuntimeError("Укажите SHOP_OWNER_ID или OWNER_ID в .env")
    if not SHOP_PAYMENT_CARD:
        raise RuntimeError("Укажите SHOP_PAYMENT_CARD в .env")


def main() -> None:
    validate_settings()
    application = build_application()
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
