import os
import sqlite3
import threading
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from http.server import BaseHTTPRequestHandler, HTTPServer

from telegram import (
    Update,
    ReplyKeyboardMarkup,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)


# =========================
# SOZLAMALAR
# =========================

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID")

TASHKENT_TZ = ZoneInfo("Asia/Tashkent")

DB_FILE = "bookings.db"


# =========================
# RENDER HEALTH SERVER
# =========================

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, format, *args):
        pass


def keep_awake():
    """Render bepul serveri 15 daqiqa so'rovsiz qolsa uxlaydi.
    Bot har 10 daqiqada o'z manziliga so'rov yuborib, uyg'oq turadi."""
    import time
    import urllib.request

    url = os.environ.get("RENDER_EXTERNAL_URL")

    if not url:
        return

    while True:
        time.sleep(600)

        try:
            urllib.request.urlopen(url, timeout=30).read()
        except Exception as error:
            print("KEEP AWAKE ERROR:", error, flush=True)


def start_server():
    port = int(os.environ.get("PORT", "10000"))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    server.serve_forever()


# =========================
# DATABASE
# =========================

DATABASE_URL = os.getenv("DATABASE_URL")


class PgConnection:
    """Postgres ulanishi, sqlite3 bilan bir xil ko'rinishda ishlaydi."""

    def __init__(self, url):
        import psycopg
        from psycopg.rows import dict_row

        self.conn = psycopg.connect(url, row_factory=dict_row)

    def execute(self, sql, params=()):
        return self.conn.execute(sql.replace("?", "%s"), params or None)

    def commit(self):
        self.conn.commit()

    def close(self):
        self.conn.close()


def get_db():
    global DATABASE_URL

    if DATABASE_URL:
        try:
            return PgConnection(DATABASE_URL)
        except ImportError as error:
            # Kutubxona o'rnatilmagan bo'lsa, bot to'xtab qolmasin
            print("POSTGRES UNAVAILABLE, USING SQLITE:", error, flush=True)
            DATABASE_URL = None

    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()

    if DATABASE_URL:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS bookings (
                id SERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                name TEXT NOT NULL,
                phone TEXT NOT NULL,
                service TEXT NOT NULL,
                booking_date TEXT NOT NULL,
                booking_time TEXT NOT NULL,
                created_at TEXT NOT NULL,
                reminded INTEGER DEFAULT 0
            )
        """)
    else:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS bookings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                phone TEXT NOT NULL,
                service TEXT NOT NULL,
                booking_date TEXT NOT NULL,
                booking_time TEXT NOT NULL,
                created_at TEXT NOT NULL,
                reminded INTEGER DEFAULT 0
            )
        """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)

    conn.commit()

    # Eslatma kutayotgan yozuvlar xotirada turadi,
    # shunda baza har daqiqada bezovta qilinmaydi.
    rows = conn.execute("""
        SELECT *
        FROM bookings
        WHERE reminded = 0
    """).fetchall()

    PENDING_REMINDERS.clear()
    PENDING_REMINDERS.extend(dict(row) for row in rows)

    conn.close()

    print(
        "DB:",
        "postgres" if DATABASE_URL else "sqlite",
        "| pending reminders:",
        len(PENDING_REMINDERS),
        flush=True
    )


PENDING_REMINDERS = []


def is_time_booked(booking_date, booking_time):
    conn = get_db()

    row = conn.execute("""
        SELECT id
        FROM bookings
        WHERE booking_date = ?
        AND booking_time = ?
    """, (booking_date, booking_time)).fetchone()

    conn.close()

    return row is not None


def save_booking(
    user_id,
    name,
    phone,
    service,
    booking_date,
    booking_time
):
    conn = get_db()

    cursor = conn.execute("""
        INSERT INTO bookings
        (
            user_id,
            name,
            phone,
            service,
            booking_date,
            booking_time,
            created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        RETURNING id
    """, (
        user_id,
        name,
        phone,
        service,
        booking_date,
        booking_time,
        datetime.now(TASHKENT_TZ).isoformat()
    ))

    booking_id = cursor.fetchone()["id"]

    conn.commit()
    conn.close()

    PENDING_REMINDERS.append({
        "id": booking_id,
        "user_id": user_id,
        "service": service,
        "booking_date": booking_date,
        "booking_time": booking_time,
    })

    return booking_id


# =========================
# ADMIN PANEL
# =========================

def is_admin(user_id):
    return ADMIN_CHAT_ID and str(user_id) == str(ADMIN_CHAT_ID)


async def admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user

    if not is_admin(user.id):
        await update.message.reply_text(
            "❌ Bu bo‘lim faqat operator uchun."
        )
        return

    keyboard = [
        [
            InlineKeyboardButton(
                "📋 Bugungi bronlar",
                callback_data="admin_today"
            )
        ],
        [
            InlineKeyboardButton(
                "📅 Barcha bronlar",
                callback_data="admin_all"
            )
        ],
    ]

    await update.message.reply_text(
        "👩‍💼 ADMIN PANEL\n\n"
        "Kerakli bo‘limni tanlang 👇",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


async def show_admin_today(query):
    conn = get_db()

    today = datetime.now(
        TASHKENT_TZ
    ).date().isoformat()

    rows = conn.execute("""
        SELECT *
        FROM bookings
        WHERE booking_date = ?
        ORDER BY booking_time
    """, (today,)).fetchall()

    conn.close()

    if not rows:
        await query.edit_message_text(
            "📋 BUGUNGI BRONLAR\n\n"
            "Bugun bronlar yo‘q."
        )
        return

    text = "📋 BUGUNGI BRONLAR\n\n"

    for row in rows:
        text += (
            f"🆔 #{row['id']}\n"
            f"🕐 {row['booking_time']}\n"
            f"👤 {row['name']}\n"
            f"📞 {row['phone']}\n"
            f"🩸 {row['service']}\n\n"
        )

    await query.edit_message_text(text)


async def show_admin_all(query):
    conn = get_db()

    rows = conn.execute("""
        SELECT *
        FROM bookings
        ORDER BY booking_date, booking_time
        LIMIT 50
    """).fetchall()

    conn.close()

    if not rows:
        await query.edit_message_text(
            "📋 BRONLAR\n\n"
            "Hozircha bronlar yo‘q."
        )
        return

    text = "📋 OXIRGI 50 TA BRON\n\n"

    for row in rows:
        text += (
            f"🆔 #{row['id']}\n"
            f"📅 {row['booking_date']}\n"
            f"🕐 {row['booking_time']}\n"
            f"👤 {row['name']}\n"
            f"📞 {row['phone']}\n"
            f"🩸 {row['service']}\n\n"
        )

    await query.edit_message_text(text)


# =========================
# XIZMATLAR
# =========================

SERVICES = {
    "h1": "Hijoma + zaytunli massaj",
    "h2": "Yuz hijomasi + yengil chiskasi bilan",
    "h3": "Chertma hijoma",
    "h4": "Lab uchun hijoma",
    "h5": "Oyoqdagi shishlar va og‘riqlar uchun hijoma",
    "h6": "Boshda hijoma",
    "h7": "Detoks hijoma",

    "m1": "Bitta sohaga massaj",
    "m2": "Obshiy massaj",
    "m3": "Koreyksya figura massaj",
    "m4": "Relax massaj",
    "m5": "Bo‘yin massaj",
    "m6": "Oyoq sohasiga massaj",
    "m7": "Bolalar massaji",
    "m8": "Asalli massaj",

    "z1": "Zuluk donasi",
    "z2": "Vaginalniy zuluk",
    "z3": "Zuluklar — Turkiyaniki 🇹🇷",
}


# =========================
# ASOSIY MENYU
# =========================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [
        ["💰 Xizmatlar va narxlar"],
        ["📅 Qabulga yozilish"],
        ["ℹ️ Hijoma haqida"],
        ["📍 Manzil", "📞 Operator"],
        ["📢 Telegram kanal"],
    ]

    await update.message.reply_text(
        "🌷 Assalomu alaykum!\n\n"
        "🩸 Shafran Hijoma botiga xush kelibsiz!\n\n"
        "Kerakli bo‘limni tanlang 👇",
        reply_markup=ReplyKeyboardMarkup(
            keyboard,
            resize_keyboard=True
        )
    )


# =========================
# XIZMATLAR MENYUSI
# =========================

async def xizmatlar_menu(update: Update):
    keyboard = [
        ["🩸 Hijoma"],
        ["💆 Massaj"],
        ["🪱 Zuluk"],
        ["🔙 Asosiy menyu"],
    ]

    await update.message.reply_text(
        "💰 XIZMATLAR VA NARXLAR\n\n"
        "Kerakli xizmat turini tanlang 👇",
        reply_markup=ReplyKeyboardMarkup(
            keyboard,
            resize_keyboard=True
        )
    )


# =========================
# HIJOMA
# =========================

async def hijoma(update: Update):
    await update.message.reply_text(
        "🩸 HIJOMA XIZMATLARI\n\n"
        "1️⃣ Hijoma + zaytunli massaj — 300 000 so‘m\n\n"
        "2️⃣ Yuz hijomasi + yengil chiskasi bilan — 450 000 so‘m\n\n"
        "3️⃣ Chertma hijoma — 150 000 so‘m\n\n"
        "4️⃣ Lab uchun hijoma — 100 000 so‘m\n\n"
        "5️⃣ Oyoqdagi shishlar va og‘riqlar uchun hijoma — 200 000 so‘m\n\n"
        "6️⃣ Boshda hijoma — 200 000 so‘m\n\n"
        "7️⃣ Detoks hijoma — 300 000 so‘m"
    )


# =========================
# MASSAJ
# =========================

async def massaj(update: Update):
    await update.message.reply_text(
        "💆 MASSAJ XIZMATLARI\n\n"
        "1️⃣ Bitta sohaga massaj — 100 000 so‘m\n\n"
        "2️⃣ Obshiy massaj — 400 000 so‘m\n\n"
        "3️⃣ Koreyksya figura massaj — 300 000 so‘m\n\n"
        "4️⃣ Relax massaj — 300 000 so‘m\n\n"
        "5️⃣ Bo‘yin massaj — 90 000 so‘m\n\n"
        "6️⃣ Oyoq sohasiga massaj — 90 000 so‘m\n\n"
        "7️⃣ Bolalar massaji — 60 000–130 000 so‘m\n\n"
        "8️⃣ Asalli massaj — 150 000 so‘m"
    )


# =========================
# ZULUK
# =========================

async def zuluk(update: Update):
    await update.message.reply_text(
        "🪱 ZULUK XIZMATLARI\n\n"
        "1️⃣ Zuluk donasi — 50 000 so‘mdan\n\n"
        "2️⃣ Vaginalniy zuluk — 400 000 so‘m\n\n"
        "3️⃣ Zuluklar — Turkiyaniki 🇹🇷\n"
        "Narxi alohida aniqlanadi."
    )


# =========================
# QABUL BOSHLASH
# =========================

async def start_booking(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [
        [
            InlineKeyboardButton(
                "🩸 Hijoma",
                callback_data="cat_h"
            )
        ],
        [
            InlineKeyboardButton(
                "💆 Massaj",
                callback_data="cat_m"
            )
        ],
        [
            InlineKeyboardButton(
                "🪱 Zuluk",
                callback_data="cat_z"
            )
        ],
        [
            InlineKeyboardButton(
                "❌ Bekor qilish",
                callback_data="cancel_booking"
            )
        ],
    ]

    await update.message.reply_text(
        "📅 QABULGA YOZILISH\n\n"
        "Xizmat turini tanlang 👇",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


# =========================
# XIZMAT TANLASH
# =========================

async def show_services(query, category):
    if category == "h":
        items = [
            ("h1", "1️⃣ Hijoma + zaytunli massaj"),
            ("h2", "2️⃣ Yuz hijomasi"),
            ("h3", "3️⃣ Chertma hijoma"),
            ("h4", "4️⃣ Lab uchun hijoma"),
            ("h5", "5️⃣ Oyoqdagi shishlar uchun hijoma"),
            ("h6", "6️⃣ Boshda hijoma"),
            ("h7", "7️⃣ Detoks hijoma"),
        ]

    elif category == "m":
        items = [
            ("m1", "1️⃣ Bitta sohaga massaj"),
            ("m2", "2️⃣ Obshiy massaj"),
            ("m3", "3️⃣ Koreyksya figura massaj"),
            ("m4", "4️⃣ Relax massaj"),
            ("m5", "5️⃣ Bo‘yin massaj"),
            ("m6", "6️⃣ Oyoq sohasiga massaj"),
            ("m7", "7️⃣ Bolalar massaji"),
            ("m8", "8️⃣ Asalli massaj"),
        ]

    else:
        items = [
            ("z1", "1️⃣ Zuluk donasi"),
            ("z2", "2️⃣ Vaginalniy zuluk"),
            ("z3", "3️⃣ Zuluklar — Turkiyaniki 🇹🇷"),
        ]

    keyboard = []

    for service_id, name in items:
        keyboard.append([
            InlineKeyboardButton(
                name,
                callback_data=f"service_{service_id}"
            )
        ])

    keyboard.append([
        InlineKeyboardButton(
            "🔙 Orqaga",
            callback_data="booking_start"
        )
    ])

    await query.edit_message_text(
        "📋 Xizmatni tanlang 👇",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


# =========================
# SANA
# =========================

def day_name(date):
    names = [
        "Dushanba",
        "Seshanba",
        "Chorshanba",
        "Payshanba",
        "Juma",
        "Shanba",
        "Yakshanba"
    ]

    return names[date.weekday()]


def get_dates():
    result = []

    today = datetime.now(
        TASHKENT_TZ
    ).date()

    for i in range(14):
        date = today + timedelta(days=i)

        if date.weekday() == 6:
            continue

        result.append(date)

    return result


async def show_dates(query):
    keyboard = []

    for date in get_dates():
        keyboard.append([
            InlineKeyboardButton(
                f"📅 {day_name(date)} — "
                f"{date.strftime('%d.%m')}",
                callback_data=f"date_{date.isoformat()}"
            )
        ])

    keyboard.append([
        InlineKeyboardButton(
            "🔙 Xizmatni o‘zgartirish",
            callback_data="booking_start"
        )
    ])

    await query.edit_message_text(
        "📅 SANANI TANLANG\n\n"
        "🚫 Yakshanba kuni qabul yo‘q.",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


# =========================
# VAQTLAR
# =========================

def get_time_slots():
    result = []

    current = 9 * 60
    end = 17 * 60

    while current + 40 <= end:
        hour = current // 60
        minute = current % 60

        result.append(
            f"{hour:02d}:{minute:02d}"
        )

        current += 40

    return result


async def show_times(query, selected_date):
    date_obj = datetime.strptime(
        selected_date,
        "%Y-%m-%d"
    ).date()

    now = datetime.now(TASHKENT_TZ)

    available = []

    for time_text in get_time_slots():
        hour, minute = map(
            int,
            time_text.split(":")
        )

        slot = datetime(
            date_obj.year,
            date_obj.month,
            date_obj.day,
            hour,
            minute,
            tzinfo=TASHKENT_TZ
        )

        if date_obj == now.date() and slot <= now:
            continue

        if not is_time_booked(
            selected_date,
            time_text
        ):
            available.append(time_text)

    if not available:
        await query.edit_message_text(
            "😔 Bu kun uchun bo‘sh vaqt qolmagan.\n\n"
            "Boshqa kunni tanlang."
        )
        return

    keyboard = []
    row = []

    for time_text in available:
        row.append(
            InlineKeyboardButton(
                f"🕐 {time_text}",
                callback_data=(
                    f"time_{selected_date}_{time_text}"
                )
            )
        )

        if len(row) == 2:
            keyboard.append(row)
            row = []

    if row:
        keyboard.append(row)

    keyboard.append([
        InlineKeyboardButton(
            "🔙 Sanani o‘zgartirish",
            callback_data="booking_dates"
        )
    ])

    await query.edit_message_text(
        f"📅 {day_name(date_obj)} — "
        f"{date_obj.strftime('%d.%m.%Y')}\n\n"
        "🕐 BO‘SH VAQTNI TANLANG\n\n"
        "⏱ Har bir qabul: 40 daqiqa",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


# =========================
# CALLBACK
# =========================

async def booking_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query

    await query.answer()

    data = query.data

    # =====================
    # ADMIN
    # =====================

    if data == "admin_today":
        if not is_admin(query.from_user.id):
            await query.edit_message_text(
                "❌ Ruxsat yo‘q."
            )
            return

        await show_admin_today(query)
        return

    if data == "admin_all":
        if not is_admin(query.from_user.id):
            await query.edit_message_text(
                "❌ Ruxsat yo‘q."
            )
            return

        await show_admin_all(query)
        return

    # =====================
    # BOOKING
    # =====================

    if data == "booking_start":
        keyboard = [
            [
                InlineKeyboardButton(
                    "🩸 Hijoma",
                    callback_data="cat_h"
                )
            ],
            [
                InlineKeyboardButton(
                    "💆 Massaj",
                    callback_data="cat_m"
                )
            ],
            [
                InlineKeyboardButton(
                    "🪱 Zuluk",
                    callback_data="cat_z"
                )
            ],
            [
                InlineKeyboardButton(
                    "❌ Bekor qilish",
                    callback_data="cancel_booking"
                )
            ],
        ]

        await query.edit_message_text(
            "📅 QABULGA YOZILISH\n\n"
            "Xizmat turini tanlang 👇",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )

    elif data.startswith("cat_"):
        category = data.replace(
            "cat_",
            ""
        )

        await show_services(
            query,
            category
        )

    elif data.startswith("service_"):
        service_id = data.replace(
            "service_",
            ""
        )

        if service_id not in SERVICES:
            await query.edit_message_text(
                "❌ Xizmat topilmadi."
            )
            return

        context.user_data[
            "service_id"
        ] = service_id

        await show_dates(query)

    elif data.startswith("date_"):
        selected_date = data.replace(
            "date_",
            ""
        )

        context.user_data[
            "booking_date"
        ] = selected_date

        await show_times(
            query,
            selected_date
        )

    elif data == "booking_dates":
        await show_dates(query)

    elif data.startswith("time_"):
        parts = data.split("_")

        selected_date = parts[1]
        selected_time = parts[2]

        service_id = context.user_data.get(
            "service_id"
        )

        if not service_id:
            await query.edit_message_text(
                "❌ Xizmat topilmadi."
            )
            return

        if is_time_booked(
            selected_date,
            selected_time
        ):
            await query.edit_message_text(
                "😔 Bu vaqt hozirgina band qilindi.\n\n"
                "Iltimos, boshqa vaqtni tanlang."
            )
            return

        context.user_data[
            "booking_time"
        ] = selected_time

        service_name = SERVICES[service_id]

        date_obj = datetime.strptime(
            selected_date,
            "%Y-%m-%d"
        ).date()

        await query.edit_message_text(
            "✅ VAQT TANLANDI\n\n"
            f"🩸 Xizmat:\n{service_name}\n\n"
            f"📅 Sana: {day_name(date_obj)} — "
            f"{date_obj.strftime('%d.%m.%Y')}\n"
            f"🕐 Vaqt: {selected_time}\n"
            "⏱ Davomiyligi: 40 daqiqa\n\n"
            "Endi ismingizni yozing 👇"
        )

        context.user_data[
            "booking_step"
        ] = "name"

    elif data == "cancel_booking":
        context.user_data.clear()

        await query.edit_message_text(
            "❌ Qabulga yozilish bekor qilindi."
        )

    elif data == "confirm_booking":
        await finish_booking(
            query,
            context
        )

    elif data == "edit_booking":
        context.user_data[
            "booking_step"
        ] = "name"

        await query.edit_message_text(
            "✏️ Ismingizni qaytadan yozing:"
        )


# =========================
# ISM
# =========================

async def handle_name(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    if context.user_data.get(
        "booking_step"
    ) != "name":
        return

    name = update.message.text.strip()

    if len(name) < 2:
        await update.message.reply_text(
            "Iltimos, ismingizni to‘liqroq yozing 🙂"
        )
        return

    context.user_data["name"] = name
    context.user_data[
        "booking_step"
    ] = "phone"

    keyboard = [
        [
            KeyboardButton(
                "📞 Telefon raqamni yuborish",
                request_contact=True
            )
        ],
        [
            KeyboardButton(
                "❌ Bekor qilish"
            )
        ]
    ]

    await update.message.reply_text(
        "📞 Telefon raqamingizni yuboring:",
        reply_markup=ReplyKeyboardMarkup(
            keyboard,
            resize_keyboard=True,
            one_time_keyboard=True
        )
    )


# =========================
# TELEFON
# =========================

async def handle_phone(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    if context.user_data.get(
        "booking_step"
    ) != "phone":
        return

    phone = None

    if update.message.contact:
        phone = update.message.contact.phone_number

    elif update.message.text:
        phone = update.message.text.strip()

    if not phone:
        await update.message.reply_text(
            "📞 Telefon raqamingizni yuboring."
        )
        return

    context.user_data["phone"] = phone
    context.user_data[
        "booking_step"
    ] = "confirm"

    service_id = context.user_data.get(
        "service_id"
    )

    booking_date = context.user_data.get(
        "booking_date"
    )

    booking_time = context.user_data.get(
        "booking_time"
    )

    name = context.user_data.get(
        "name"
    )

    service_name = SERVICES.get(
        service_id,
        "Noma'lum xizmat"
    )

    date_obj = datetime.strptime(
        booking_date,
        "%Y-%m-%d"
    ).date()

    keyboard = [
        [
            InlineKeyboardButton(
                "✅ Tasdiqlash",
                callback_data="confirm_booking"
            )
        ],
        [
            InlineKeyboardButton(
                "✏️ O‘zgartirish",
                callback_data="edit_booking"
            )
        ],
        [
            InlineKeyboardButton(
                "❌ Bekor qilish",
                callback_data="cancel_booking"
            )
        ],
    ]

    await update.message.reply_text(
        "📋 QABUL MA'LUMOTLARI\n\n"
        f"👤 Ism: {name}\n"
        f"📞 Telefon: {phone}\n"
        f"🩸 Xizmat: {service_name}\n"
        f"📅 Sana: {day_name(date_obj)} — "
        f"{date_obj.strftime('%d.%m.%Y')}\n"
        f"🕐 Vaqt: {booking_time}\n"
        "⏱ Davomiyligi: 40 daqiqa\n\n"
        "Ma'lumotlar to‘g‘rimi?",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


# =========================
# BRONNI YAKUNLASH
# =========================

async def finish_booking(
    query,
    context
):
    user = query.from_user

    service_id = context.user_data.get(
        "service_id"
    )

    booking_date = context.user_data.get(
        "booking_date"
    )

    booking_time = context.user_data.get(
        "booking_time"
    )

    name = context.user_data.get(
        "name"
    )

    phone = context.user_data.get(
        "phone"
    )

    if not all([
        service_id,
        booking_date,
        booking_time,
        name,
        phone
    ]):
        await query.edit_message_text(
            "❌ Ma'lumotlar to‘liq emas.\n\n"
            "Qabulga qaytadan yoziling."
        )

        context.user_data.clear()
        return

    if is_time_booked(
        booking_date,
        booking_time
    ):
        await query.edit_message_text(
            "😔 Kechirasiz, bu vaqt boshqa mijoz "
            "tomonidan band qilindi.\n\n"
            "Iltimos, boshqa vaqtni tanlang."
        )

        context.user_data.clear()
        return

    service_name = SERVICES[
        service_id
    ]

    booking_id = save_booking(
        user.id,
        name,
        phone,
        service_name,
        booking_date,
        booking_time
    )

    date_obj = datetime.strptime(
        booking_date,
        "%Y-%m-%d"
    ).date()

    # =====================
    # MIJOZGA
    # =====================

    await query.edit_message_text(
        "🎉 QABUL MUVAFFAQIYATLI BAND QILINDI!\n\n"
        f"🆔 Bron raqami: #{booking_id}\n"
        f"👤 Ism: {name}\n"
        f"📞 Telefon: {phone}\n"
        f"🩸 Xizmat: {service_name}\n"
        f"📅 Sana: {day_name(date_obj)} — "
        f"{date_obj.strftime('%d.%m.%Y')}\n"
        f"🕐 Vaqt: {booking_time}\n\n"
        "🌷 Sizni kutamiz!\n"
        "📍 General Uzoqov 32-uy"
    )

    # =====================
    # OPERATORGA
    # =====================

    if ADMIN_CHAT_ID:
        try:
            await query.get_bot().send_message(
                chat_id=ADMIN_CHAT_ID,
                text=(
                    "🔔 YANGI QABUL!\n\n"
                    f"🆔 Bron: #{booking_id}\n"
                    f"👤 Ism: {name}\n"
                    f"📞 Telefon: {phone}\n"
                    f"🩸 Xizmat: {service_name}\n"
                    f"📅 Sana: "
                    f"{date_obj.strftime('%d.%m.%Y')}\n"
                    f"🕐 Vaqt: {booking_time}\n"
                    f"👤 Telegram ID: {user.id}"
                )
            )
        except Exception:
            pass

    context.user_data.clear()


# =========================
# Eslatma
# =========================

async def reminder_job(
    context: ContextTypes.DEFAULT_TYPE
):
    now = datetime.now(TASHKENT_TZ)

    for row in list(PENDING_REMINDERS):
        try:
            booking_datetime = datetime.strptime(
                f"{row['booking_date']} "
                f"{row['booking_time']}",
                "%Y-%m-%d %H:%M"
            ).replace(
                tzinfo=TASHKENT_TZ
            )

            difference = (
                booking_datetime - now
            )

            # O'tib ketgan qabullar ro'yxatdan chiqariladi
            if difference <= timedelta(minutes=0):
                PENDING_REMINDERS.remove(row)
                continue

            if difference <= timedelta(minutes=60):
                await context.bot.send_message(
                    chat_id=row["user_id"],
                    text=(
                        "⏰ QABULINGIZGA 1 SOAT QOLDI!\n\n"
                        f"🩸 {row['service']}\n"
                        f"📅 {row['booking_date']}\n"
                        f"🕐 {row['booking_time']}\n\n"
                        "🌷 Sizni Shafran Hijomada kutamiz!"
                    )
                )

                PENDING_REMINDERS.remove(row)

                conn = get_db()
                conn.execute("""
                    UPDATE bookings
                    SET reminded = 1
                    WHERE id = ?
                """, (row["id"],))
                conn.commit()
                conn.close()

        except Exception as error:
            print("REMINDER ERROR:", error, flush=True)



# =========================
# GURUH: qo'shildi xabarlarini o'chirish va kunlik eslatma
# =========================

GROUP_REMINDER_HOUR = 10   # har kuni soat 10:00 (Toshkent)


def get_setting(key):
    conn = get_db()
    row = conn.execute(
        "SELECT value FROM settings WHERE key = ?", (key,)
    ).fetchone()
    conn.close()
    return dict(row)["value"] if row else None


def set_setting(key, value):
    conn = get_db()
    conn.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )
    conn.commit()
    conn.close()


def remember_group(chat_id):
    """Guruh ID sini saqlab qo'yadi, eslatma shu guruhga boradi."""
    try:
        if get_setting("group_chat_id") != str(chat_id):
            set_setting("group_chat_id", chat_id)
            print("GROUP SAVED:", chat_id, flush=True)
    except Exception as error:
        print("GROUP SAVE ERROR:", error, flush=True)


async def delete_service_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    """'... guruhga qo'shildi' va 'guruhni tark etdi' xabarlarini o'chiradi."""
    message = update.effective_message
    if not message:
        return

    remember_group(message.chat_id)

    try:
        await message.delete()
    except Exception as error:
        # Bot guruhda admin bo'lmasa o'chira olmaydi
        print("DELETE ERROR:", error, flush=True)


async def track_group(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    """Guruhdagi har qanday xabardan guruh ID sini eslab qoladi."""
    if update.effective_chat:
        remember_group(update.effective_chat.id)


GROUP_REMINDERS = [
    (
        "🌿 Assalomu alaykum, aziz a’zolar!\n\n"
        "Rasululloh ﷺ: «Davolanadigan narsalaringizning eng yaxshisi — hijomadir», "
        "deganlar (Buxoriy, Muslim).\n\n"
        "🩸 Hijoma + zaytunli massaj — 300 000 so‘m\n\n"
        "📅 Qabulga yozilish: @Shafran_hijoma_bot\n"
        "📞 +998 94 504 09 18"
    ),
    (
        "🌷 Bugun o‘zingizga g‘amxo‘rlik qiling!\n\n"
        "Bosh og‘rig‘i, bel va bo‘yin og‘rig‘i, charchoq, qon bosimi — "
        "hijoma tanani yengillashtirishga yordam beradi.\n\n"
        "🩸 Hijoma — 300 000 so‘m\n"
        "🪱 Zuluk — donasi 50 000 so‘m\n"
        "💆 Massajlar — 60 000 so‘mdan\n\n"
        "📅 Yozilish: @Shafran_hijoma_bot\n"
        "📞 +998 94 504 09 18"
    ),
    (
        "⏰ Eslatma: qabulga oldindan yoziling!\n\n"
        "Navbat kutib o‘tirmaslik uchun qulay kun va vaqtni botdan "
        "1 daqiqada band qiling.\n\n"
        "📅 @Shafran_hijoma_bot\n"
        "📍 Toshkent, General Uzoqov ko‘chasi, 32\n"
        "🕐 Dushanba–Shanba: 09:00–17:00"
    ),
    (
        "🤍 Hijoma — sunnat amal.\n\n"
        "Uni niyat bilan qildirgan inson ham sog‘lig‘iga, ham savobga "
        "erishadi. Shifo Allohdan.\n\n"
        "🩸 Hijoma + zaytunli massaj — 300 000 so‘m\n"
        "✨ Yuz hijomasi + yengil chiska — 450 000 so‘m\n"
        "🧠 Boshda hijoma — 200 000 so‘m\n\n"
        "📅 Yozilish: @Shafran_hijoma_bot\n"
        "📞 +998 94 504 09 18"
    ),
    (
        "🌿 Hijomadan oldin bilib qo‘ying:\n\n"
        "✔️ Muolajadan 2–3 soat oldin og‘ir ovqat yemang\n"
        "✔️ Homiladorlik, kamqonlik yoki qon suyultiruvchi dori "
        "ichayotgan bo‘lsangiz, oldindan ayting\n"
        "✔️ Muolajadan keyin dam oling, ko‘p suv iching\n\n"
        "📅 Yozilish: @Shafran_hijoma_bot\n"
        "📞 +998 94 504 09 18"
    ),
    (
        "💆 Charchoq va og‘riqdan qutuling!\n\n"
        "Bo‘yin massaji — 90 000 so‘m\n"
        "Relax massaj — 300 000 so‘m\n"
        "Obshiy massaj — 400 000 so‘m\n"
        "Asalli massaj — 150 000 so‘m\n\n"
        "📅 Yozilish: @Shafran_hijoma_bot\n"
        "📞 +998 94 504 09 18"
    ),
]


# ---------- Bugungi bo'sh vaqtlar ----------

def free_slots_today():
    now = datetime.now(TASHKENT_TZ)
    today = now.strftime("%Y-%m-%d")
    future = []
    for slot in get_time_slots():
        h, m = map(int, slot.split(":"))
        if h * 60 + m > now.hour * 60 + now.minute + 30:
            future.append(slot)
    free = [slot for slot in future if not is_time_booked(today, slot)]
    return future, free


def free_slots_text():
    try:
        future, slots = free_slots_today()
    except Exception as error:
        print("FREE SLOTS ERROR:", error, flush=True)
        return ""
    if not future:
        return ""
    if not slots:
        return "\n\n📌 Bugungi joylar to‘ldi. Ertangi kunga yozilishingiz mumkin."
    return "\n\n🟢 Bugun bo‘sh vaqtlar: " + ", ".join(slots[:8])


# ---------- Hijoma sunnat kunlari (hijriy 17, 19, 21) ----------

def hijri_day():
    try:
        from hijridate import Gregorian
        d = datetime.now(TASHKENT_TZ).date()
        return Gregorian(d.year, d.month, d.day).to_hijri().day
    except Exception as error:
        print("HIJRI ERROR:", error, flush=True)
        return None


def sunnah_text():
    day = hijri_day()
    if day in (16, 18, 20):
        return (
            "🌙 ERTAGA — HIJOMA UCHUN SUNNAT KUN!\n\n"
            f"Ertaga hijriy oyning {day + 1}-kuni. Rasululloh ﷺ hijomani "
            "hijriy oyning 17, 19 va 21-kunlari qilishni tavsiya qilganlar "
            "(Abu Dovud, Termiziy).\n\n"
            "Sunnat kunlarida joylar tez to‘ladi — hoziroq yoziling!\n\n"
            "🩸 Hijoma + zaytunli massaj — 300 000 so‘m\n"
            "📅 Yozilish: @Shafran_hijoma_bot\n"
            "📞 +998 94 504 09 18"
        )
    if day in (17, 19, 21):
        return (
            f"🌙 BUGUN — HIJRIY OYNING {day}-KUNI, HIJOMA UCHUN SUNNAT KUN!\n\n"
            "Sunnatni tiriltirish niyatida hijoma qildiring. Shifo Allohdan 🤍\n\n"
            "🩸 Hijoma + zaytunli massaj — 300 000 so‘m\n"
            "📅 Yozilish: @Shafran_hijoma_bot\n"
            "📞 +998 94 504 09 18"
        )
    return None


async def send_group_reminder(context: ContextTypes.DEFAULT_TYPE):
    now = datetime.now(TASHKENT_TZ)

    # Yakshanba dam olish kuni — eslatma yuborilmaydi
    if now.weekday() == 6:
        return

    chat_id = get_setting("group_chat_id") or os.getenv("GROUP_CHAT_ID")
    if not chat_id:
        print("GROUP REMINDER: guruh hali aniqlanmagan", flush=True)
        return

    # Kechagi eslatmani o'chiramiz, guruh to'lib ketmasin
    old_id = get_setting("last_reminder_msg_id")
    if old_id:
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=int(old_id))
        except Exception as error:
            print("OLD REMINDER DELETE ERROR:", error, flush=True)

    text = sunnah_text() or GROUP_REMINDERS[
        now.timetuple().tm_yday % len(GROUP_REMINDERS)
    ]
    text += free_slots_text()

    try:
        sent = await context.bot.send_message(chat_id=chat_id, text=text)
        set_setting("last_reminder_msg_id", sent.message_id)
        set_setting("last_reminder_date", now.strftime("%Y-%m-%d"))
    except Exception as error:
        print("GROUP REMINDER ERROR:", error, flush=True)


async def group_reminder_check(context: ContextTypes.DEFAULT_TYPE):
    """Har 5 daqiqada tekshiradi: bugun eslatma ketganmi? Bot qayta ishga
    tushsa ham eslatma o'tkazib yuborilmaydi va ikki marta ketmaydi."""
    now = datetime.now(TASHKENT_TZ)
    if now.hour < GROUP_REMINDER_HOUR or now.hour >= 20:
        return
    if get_setting("last_reminder_date") == now.strftime("%Y-%m-%d"):
        return
    await send_group_reminder(context)


async def eslatma_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    """/eslatma — admin guruhda yozsa, eslatma darhol yuboriladi (sinov uchun)."""
    if not is_admin(update.effective_user.id):
        return

    chat = update.effective_chat
    if chat.type in ("group", "supergroup"):
        remember_group(chat.id)
        try:
            await update.message.delete()
        except Exception:
            pass

    set_setting("last_reminder_date", "")
    await send_group_reminder(context)




# ---------- Muolajadan keyin fikr so'rash ----------

async def feedback_job(context: ContextTypes.DEFAULT_TYPE):
    """Kecha qabulda bo'lganlarga ertasi kuni soat 11:00 dan keyin bir marta yoziladi."""
    now = datetime.now(TASHKENT_TZ)
    if now.hour < 11 or now.hour >= 20:
        return
    today = now.strftime("%Y-%m-%d")
    if get_setting("last_feedback_date") == today:
        return
    set_setting("last_feedback_date", today)

    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    conn = get_db()
    rows = conn.execute(
        "SELECT user_id, name, service FROM bookings WHERE booking_date = ?",
        (yesterday,),
    ).fetchall()
    conn.close()

    sent = set()
    for row in rows:
        row = dict(row)
        if row["user_id"] in sent:
            continue
        sent.add(row["user_id"])
        try:
            await context.bot.send_message(
                chat_id=row["user_id"],
                text=(
                    f"🌷 Assalomu alaykum, {row['name']}!\n\n"
                    f"Kecha «{row['service']}» muolajasini oldingiz. "
                    "O‘zingizni qanday his qilyapsiz?\n\n"
                    "Fikringizni shu yerga yozib qoldiring — biz uchun juda muhim 🤍\n\n"
                    "Keyingi muolajaga yozilish uchun «📅 Qabulga yozilish» tugmasini bosing."
                ),
            )
        except Exception as error:
            print("FEEDBACK ERROR:", error, flush=True)


# ---------- Guruhda reklama va havolalarni o'chirish ----------

ADMIN_CACHE = {}


async def is_group_admin(context, chat_id, user_id):
    key = (chat_id, user_id)
    cached = ADMIN_CACHE.get(key)
    if cached and cached[1] > datetime.now():
        return cached[0]
    try:
        member = await context.bot.get_chat_member(chat_id, user_id)
        result = member.status in ("administrator", "creator")
    except Exception:
        result = False
    ADMIN_CACHE[key] = (result, datetime.now() + timedelta(minutes=30))
    return result


async def anti_spam(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    if not message:
        return

    has_link = any(
        e.type in ("url", "text_link", "mention")
        for e in tuple(message.entities or ()) + tuple(message.caption_entities or ())
    )
    is_forward = message.forward_origin is not None
    if not (has_link or is_forward):
        return

    # Guruh nomidan yoki kanal orqali adminlar yozgan bo'lsa tegmaymiz
    if message.sender_chat and message.sender_chat.id == message.chat_id:
        return
    user = message.from_user
    if not user or user.is_bot and user.id == context.bot.id:
        return
    if is_admin(user.id) or await is_group_admin(context, message.chat_id, user.id):
        return

    try:
        await message.delete()
    except Exception as error:
        print("ANTISPAM DELETE ERROR:", error, flush=True)


# =========================
# QOLGAN MENYU
# =========================

async def menu(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    text = update.message.text

    if text == "💰 Xizmatlar va narxlar":
        await xizmatlar_menu(update)

    elif text == "🩸 Hijoma":
        await hijoma(update)

    elif text == "💆 Massaj":
        await massaj(update)

    elif text == "🪱 Zuluk":
        await zuluk(update)

    elif text == "🔙 Asosiy menyu":
        await start(update, context)

    elif text == "📅 Qabulga yozilish":
        await start_booking(update, context)

    elif text == "ℹ️ Hijoma haqida":
        await update.message.reply_text(
            "🩸 HIJOMA HAQIDA\n\n"
            "Hijoma qadimdan qo‘llanib kelgan "
            "an’anaviy muolaja usullaridan biridir.\n\n"
            "🌷 Shafran Hijomada muolajalar tozalik "
            "va ehtiyotkorlikka rioya qilgan holda "
            "amalga oshiriladi."
        )

    elif text == "📍 Manzil":
        await update.message.reply_text(
            "📍 Manzil:\n\n"
            "Toshkent shahri, Shayxontohur tumani,\n"
            "General Uzoqov 32-uy\n\n"
            "🕐 Dushanba–Shanba: 09:00–17:00\n"
            "🚫 Yakshanba: dam olish kuni"
        )

    elif text == "📞 Operator":
        await update.message.reply_text(
            "📞 Operator bilan bog‘lanish:\n\n"
            "+998 94 504 09 18"
        )

    elif text == "📢 Telegram kanal":
        await update.message.reply_text(
            "📢 Telegram kanalimiz:\n\n"
            "https://t.me/Shafran_hijoma"
        )

    elif text == "❌ Bekor qilish":
        context.user_data.clear()

        await start(update, context)

    else:
        # Mijozning fikri yoki savoli adminga yuboriladi
        if ADMIN_CHAT_ID and not is_admin(update.effective_user.id):
            user = update.effective_user
            try:
                await context.bot.send_message(
                    chat_id=ADMIN_CHAT_ID,
                    text=(
                        "💬 MIJOZDAN XABAR\n\n"
                        f"👤 {user.full_name}"
                        + (f" (@{user.username})" if user.username else "")
                        + f"\n🆔 {user.id}\n\n{text}"
                    ),
                )
                await update.message.reply_text(
                    "🤍 Rahmat! Xabaringiz adminga yetkazildi."
                )
            except Exception as error:
                print("FORWARD ERROR:", error, flush=True)


# =========================
# BOOKING TEXT HANDLER
# =========================

async def handle_booking_text(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    step = context.user_data.get(
        "booking_step"
    )

    if step == "name":
        await handle_name(
            update,
            context
        )
        return

    if step == "phone":
        await handle_phone(
            update,
            context
        )
        return

    await menu(
        update,
        context
    )


# =========================
# MAIN
# =========================

def main():
    print("BOT STARTING...", flush=True)
    if not BOT_TOKEN:
        raise RuntimeError(
            "BOT_TOKEN topilmadi"
        )

    init_db()

    threading.Thread(
        target=start_server,
        daemon=True
    ).start()

    threading.Thread(
        target=keep_awake,
        daemon=True
    ).start()

    app = (
        Application
        .builder()
        .token(BOT_TOKEN)
        .build()
    )

    # START
    app.add_handler(
        CommandHandler(
            "start",
            start,
            filters=filters.ChatType.PRIVATE
        )
    )

    # ADMIN
    app.add_handler(
        CommandHandler(
            "admin",
            admin_panel
        )
    )

    # GURUH: qo'shildi / chiqdi xabarlarini o'chirish
    app.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS
            & (filters.StatusUpdate.NEW_CHAT_MEMBERS
               | filters.StatusUpdate.LEFT_CHAT_MEMBER),
            delete_service_message
        )
    )

    # GURUH: sinov uchun eslatma
    app.add_handler(
        CommandHandler(
            "eslatma",
            eslatma_command
        )
    )

    # GURUH: begona reklama va havolalarni o'chirish
    app.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS & ~filters.StatusUpdate.ALL,
            anti_spam
        ),
        group=2
    )

    # GURUH ID sini eslab qolish
    app.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS,
            track_group
        ),
        group=1
    )

    # CALLBACK
    app.add_handler(
        CallbackQueryHandler(
            booking_callback
        )
    )

    # CONTACT
    app.add_handler(
        MessageHandler(
            filters.CONTACT & filters.ChatType.PRIVATE,
            handle_phone
        )
    )

    # TEXT
    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE,
            handle_booking_text
        )
    )

    # REMINDER
    if app.job_queue:
        app.job_queue.run_repeating(
            reminder_job,
            interval=60,
            first=10
        )

        app.job_queue.run_repeating(
            group_reminder_check,
            interval=300,
            first=30
        )

        app.job_queue.run_repeating(
            feedback_job,
            interval=600,
            first=60
        )

    # RUN
    print("POLLING STARTING...", flush=True)
    app.run_polling(
        drop_pending_updates=False
    )


# =========================
# START
# =========================

if __name__ == "__main__":
    main()
