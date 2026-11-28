import sqlite3
import json
import os
import re
import hashlib
import secrets
import hmac
import urllib.parse
from datetime import datetime, timedelta

def load_local_env():
    """Load .env file from directory if present, without overwriting existing environment."""
    env_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if os.path.isfile(env_file):
        try:
            with open(env_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        k = k.strip()
                        v = v.strip().strip("'\"")
                        if k and k not in os.environ:
                            os.environ[k] = v
        except Exception:
            pass

load_local_env()

def clean_database_url(url: str) -> str:
    """Clean and sanitize DATABASE_URL for psycopg2 / Neon compatibility."""
    if not url:
        return ""
    url = url.strip()
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    
    # Strip channel_binding option which can cause psycopg2 OperationalError on Vercel
    try:
        parsed = urllib.parse.urlsplit(url)
        if parsed.query:
            params = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
            filtered = [(k, v) for k, v in params if k != "channel_binding"]
            new_query = urllib.parse.urlencode(filtered)
            url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, new_query, parsed.fragment))
    except Exception:
        pass
    return url

# Neon PostgreSQL / SQLite Environment Configuration
DATABASE_URL = clean_database_url(os.getenv("DATABASE_URL", ""))

if os.getenv("VERCEL"):
    DB_PATH = "/tmp/store.db"
else:
    DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "store.db")

def is_postgres() -> bool:
    """Return True if a valid PostgreSQL / Neon connection URL is configured."""
    url = clean_database_url(os.getenv("DATABASE_URL", ""))
    return bool(url and url.startswith("postgresql://"))

class UniversalRow(dict):
    """
    Universal row wrapper providing both dict key access (row['title'])
    and tuple integer index access (row[0]), guaranteeing identical behavior
    across both PostgreSQL (RealDictRow) and SQLite (sqlite3.Row).
    """
    def __getitem__(self, key):
        if isinstance(key, int):
            vals = list(self.values())
            return vals[key] if 0 <= key < len(vals) else None
        return super().__getitem__(key)

    def get(self, key, default=None):
        if isinstance(key, int):
            vals = list(self.values())
            return vals[key] if 0 <= key < len(vals) else default
        return super().get(key, default)

class CursorWrapper:
    """Cursor wrapper that returns UniversalRow instances and translates query results."""
    def __init__(self, raw_cursor, is_pg=False, db_wrapper=None):
        self.cursor = raw_cursor
        self.is_pg = is_pg
        self.db_wrapper = db_wrapper
        self.lastrowid = getattr(raw_cursor, "lastrowid", None)

    def execute(self, sql: str, params=()):
        if self.is_pg and self.db_wrapper:
            sql = self.db_wrapper._translate_query(sql)
        self.cursor.execute(sql, params)
        return self

    def executemany(self, sql: str, seq_of_params):
        if self.is_pg and self.db_wrapper:
            sql = self.db_wrapper._translate_query(sql)
        self.cursor.executemany(sql, seq_of_params)
        return self

    def fetchone(self):
        row = self.cursor.fetchone()
        if row is None:
            return None
        return UniversalRow(row)

    def fetchall(self):
        rows = self.cursor.fetchall()
        return [UniversalRow(r) for r in rows]

    def __iter__(self):
        for row in self.cursor:
            yield UniversalRow(row)

    def __getattr__(self, name):
        return getattr(self.cursor, name)

class DBWrapper:
    """
    Unified database connection wrapper for Neon PostgreSQL and SQLite.
    Translates query placeholders (? -> %s), handles PostgreSQL conflict clauses,
    and returns UniversalRow objects for seamless template rendering.
    """
    def __init__(self, raw_conn, is_pg=False):
        self.conn = raw_conn
        self.is_pg = is_pg

    def _translate_query(self, sql: str) -> str:
        if not self.is_pg:
            return sql
        
        # 1. Translate ? parameter placeholders to %s
        pg_sql = sql.replace("?", "%s")
        
        # 2. Translate SQLite INSERT OR IGNORE syntax for PostgreSQL
        if "INSERT OR IGNORE INTO categories" in pg_sql:
            pg_sql = pg_sql.replace("INSERT OR IGNORE INTO categories", "INSERT INTO categories")
            if "ON CONFLICT" not in pg_sql:
                pg_sql += " ON CONFLICT (slug) DO NOTHING"
        elif "INSERT OR IGNORE INTO products" in pg_sql:
            pg_sql = pg_sql.replace("INSERT OR IGNORE INTO products", "INSERT INTO products")
            if "ON CONFLICT" not in pg_sql:
                pg_sql += " ON CONFLICT (slug) DO NOTHING"
        elif "INSERT OR IGNORE INTO" in pg_sql:
            pg_sql = pg_sql.replace("INSERT OR IGNORE INTO", "INSERT INTO")
        
        return pg_sql

    def cursor(self):
        if self.is_pg:
            return CursorWrapper(self.conn.cursor(), is_pg=True, db_wrapper=self)
        return self.conn.cursor()

    def execute(self, sql: str, params=()):
        if self.is_pg:
            pg_sql = self._translate_query(sql)
            cur = self.conn.cursor()
            cur.execute(pg_sql, params)
            return CursorWrapper(cur, is_pg=True, db_wrapper=self)
        else:
            return self.conn.execute(sql, params)

    def executemany(self, sql: str, seq_of_params):
        if self.is_pg:
            pg_sql = self._translate_query(sql)
            cur = self.conn.cursor()
            cur.executemany(pg_sql, seq_of_params)
            return CursorWrapper(cur, is_pg=True, db_wrapper=self)
        else:
            return self.conn.executemany(sql, seq_of_params)

    def commit(self):
        return self.conn.commit()

    def rollback(self):
        return self.conn.rollback()

    def close(self):
        return self.conn.close()

def get_db_connection():
    """
    Establish database connection:
    - If DATABASE_URL is set, connects to Neon PostgreSQL.
    - Otherwise, falls back to local SQLite store.db for offline development.
    """
    if is_postgres():
        try:
            import psycopg2
            from psycopg2.extras import RealDictCursor
            url = clean_database_url(os.getenv("DATABASE_URL", ""))
            
            raw_conn = psycopg2.connect(url, cursor_factory=RealDictCursor)
            raw_conn.autocommit = False
            return DBWrapper(raw_conn, is_pg=True)
        except Exception as e:
            print(f"PostgreSQL connection error: {e}. Falling back to local SQLite.")
    
    # SQLite local fallback
    raw_conn = sqlite3.connect(DB_PATH)
    raw_conn.row_factory = sqlite3.Row
    return DBWrapper(raw_conn, is_pg=False)

def slugify(text: str) -> str:
    """Generate a clean URL slug from title string."""
    text = text.lower().strip()
    text = re.sub(r"[^\w\s-]", "", text)
    text = re.sub(r"[\s_-]+", "-", text)
    return text.strip("-")

# ---------------------------------------------------------------------------
# CRYPTOGRAPHIC PASSWORD HASHING (PBKDF2-HMAC-SHA256, 200,000 Iterations)
# ---------------------------------------------------------------------------

def hash_password(password: str) -> str:
    """Hash password using PBKDF2-HMAC-SHA256 with 200,000 iterations and 16-byte salt."""
    salt = secrets.token_hex(16).encode("utf-8")
    iterations = 200000
    key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2:sha256:{iterations}${salt.decode('utf-8')}${key.hex()}"

def verify_password(password: str, stored_hash: str) -> bool:
    """Safely verify a password against stored PBKDF2 hash using timing-safe comparison."""
    if not stored_hash:
        return False
    try:
        if stored_hash.startswith("pbkdf2:sha256:"):
            parts = stored_hash.split("$")
            header = parts[0]
            iterations = int(header.split(":")[2])
            salt = parts[1].encode("utf-8")
            expected_key = parts[2]
            computed = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
            return hmac.compare_digest(computed.hex(), expected_key)
        return hmac.compare_digest(password, stored_hash)
    except Exception as e:
        print(f"Password verification error: {e}")
        return False

# ---------------------------------------------------------------------------
# DATABASE SCHEMA INITIALIZATION & SEEDING (PostgreSQL + SQLite)
# ---------------------------------------------------------------------------

def init_db():
    """Initialize database schema on PostgreSQL (Neon) or SQLite and seed initial state."""
    conn = get_db_connection()
    cur = conn.cursor()

    if conn.is_pg:
        # PostgreSQL Schema
        cur.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            id SERIAL PRIMARY KEY,
            store_name TEXT DEFAULT 'AURX WEAR',
            tagline TEXT DEFAULT 'Heavyweight Streetwear & Luxury Essentials',
            whatsapp_number TEXT DEFAULT '917851891611',
            email TEXT DEFAULT 'Dheerajgurjar7788@gmail.com',
            currency_symbol TEXT DEFAULT '₹',
            announcement_text TEXT DEFAULT '🔥 FREE SHIPPING ACROSS INDIA ON ALL ORDERS 🔥',
            admin_password TEXT,
            instagram_url TEXT DEFAULT 'https://instagram.com',
            banner_subtitle TEXT DEFAULT 'Premium Oversized Fits, Heavyweight Fabrics & Signature Graphics.'
        );
        CREATE TABLE IF NOT EXISTS categories (
            id SERIAL PRIMARY KEY,
            name TEXT UNIQUE,
            slug TEXT UNIQUE,
            display_order INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS products (
            id SERIAL PRIMARY KEY,
            title TEXT NOT NULL,
            slug TEXT UNIQUE NOT NULL,
            category TEXT NOT NULL,
            price INTEGER NOT NULL,
            original_price INTEGER DEFAULT 0,
            badge TEXT DEFAULT '',
            sizes TEXT DEFAULT 'S,M,L,XL,XXL',
            description TEXT,
            fabric_details TEXT,
            images TEXT DEFAULT '[]',
            is_featured INTEGER DEFAULT 0,
            in_stock INTEGER DEFAULT 1,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS orders (
            id SERIAL PRIMARY KEY,
            order_number TEXT UNIQUE NOT NULL,
            customer_name TEXT NOT NULL,
            customer_phone TEXT NOT NULL,
            customer_email TEXT,
            shipping_address TEXT NOT NULL,
            city TEXT DEFAULT '',
            pincode TEXT DEFAULT '',
            payment_method TEXT DEFAULT 'COD',
            total_price INTEGER NOT NULL,
            status TEXT DEFAULT 'Confirmed',
            notes TEXT,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS order_items (
            id SERIAL PRIMARY KEY,
            order_id INTEGER REFERENCES orders(id) ON DELETE CASCADE,
            product_id INTEGER,
            product_title TEXT NOT NULL,
            size TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            price_per_item INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS returns (
            id SERIAL PRIMARY KEY,
            return_number TEXT UNIQUE NOT NULL,
            order_number TEXT NOT NULL,
            customer_name TEXT NOT NULL,
            customer_phone TEXT NOT NULL,
            customer_email TEXT,
            reason TEXT NOT NULL,
            item_details TEXT NOT NULL,
            amount INTEGER DEFAULT 0,
            status TEXT DEFAULT 'Pending Review',
            admin_notes TEXT,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS site_visits (
            id SERIAL PRIMARY KEY,
            visitor_id TEXT NOT NULL,
            ip_hash TEXT NOT NULL,
            page_url TEXT NOT NULL,
            page_title TEXT,
            referrer TEXT,
            device_type TEXT,
            browser TEXT,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS leads_and_inquiries (
            id SERIAL PRIMARY KEY,
            channel TEXT NOT NULL,
            product_title TEXT DEFAULT '',
            customer_name TEXT DEFAULT '',
            customer_contact TEXT DEFAULT '',
            message TEXT DEFAULT '',
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS login_attempts (
            id SERIAL PRIMARY KEY,
            ip_address TEXT NOT NULL,
            attempted_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            success INTEGER DEFAULT 0
        );
        """)
        conn.commit()
    else:
        # SQLite Schema
        cur.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            id INTEGER PRIMARY KEY,
            store_name TEXT DEFAULT 'AURX WEAR',
            tagline TEXT DEFAULT 'Heavyweight Streetwear & Luxury Essentials',
            whatsapp_number TEXT DEFAULT '917851891611',
            email TEXT DEFAULT 'Dheerajgurjar7788@gmail.com',
            currency_symbol TEXT DEFAULT '₹',
            announcement_text TEXT DEFAULT '🔥 FREE SHIPPING ACROSS INDIA ON ALL ORDERS 🔥',
            admin_password TEXT,
            instagram_url TEXT DEFAULT 'https://instagram.com',
            banner_subtitle TEXT DEFAULT 'Premium Oversized Fits, Heavyweight Fabrics & Signature Graphics.'
        );
        """)
        cur.execute("""
        CREATE TABLE IF NOT EXISTS categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE,
            slug TEXT UNIQUE,
            display_order INTEGER DEFAULT 0
        );
        """)
        cur.execute("""
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            slug TEXT UNIQUE NOT NULL,
            category TEXT NOT NULL,
            price INTEGER NOT NULL,
            original_price INTEGER DEFAULT 0,
            badge TEXT DEFAULT '',
            sizes TEXT DEFAULT 'S,M,L,XL,XXL',
            description TEXT,
            fabric_details TEXT,
            images TEXT DEFAULT '[]',
            is_featured INTEGER DEFAULT 0,
            in_stock INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """)
        cur.execute("""
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_number TEXT UNIQUE NOT NULL,
            customer_name TEXT NOT NULL,
            customer_phone TEXT NOT NULL,
            customer_email TEXT,
            shipping_address TEXT NOT NULL,
            city TEXT DEFAULT '',
            pincode TEXT DEFAULT '',
            payment_method TEXT DEFAULT 'COD',
            total_price INTEGER NOT NULL,
            status TEXT DEFAULT 'Confirmed',
            notes TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """)
        cur.execute("""
        CREATE TABLE IF NOT EXISTS order_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER REFERENCES orders(id) ON DELETE CASCADE,
            product_id INTEGER,
            product_title TEXT NOT NULL,
            size TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            price_per_item INTEGER NOT NULL
        );
        """)
        cur.execute("""
        CREATE TABLE IF NOT EXISTS returns (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            return_number TEXT UNIQUE NOT NULL,
            order_number TEXT NOT NULL,
            customer_name TEXT NOT NULL,
            customer_phone TEXT NOT NULL,
            customer_email TEXT,
            reason TEXT NOT NULL,
            item_details TEXT NOT NULL,
            amount INTEGER DEFAULT 0,
            status TEXT DEFAULT 'Pending Review',
            admin_notes TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """)
        cur.execute("""
        CREATE TABLE IF NOT EXISTS site_visits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            visitor_id TEXT NOT NULL,
            ip_hash TEXT NOT NULL,
            page_url TEXT NOT NULL,
            page_title TEXT,
            referrer TEXT,
            device_type TEXT,
            browser TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """)
        cur.execute("""
        CREATE TABLE IF NOT EXISTS leads_and_inquiries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel TEXT NOT NULL,
            product_title TEXT DEFAULT '',
            customer_name TEXT DEFAULT '',
            customer_contact TEXT DEFAULT '',
            message TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """)
        cur.execute("""
        CREATE TABLE IF NOT EXISTS login_attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ip_address TEXT NOT NULL,
            attempted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            success INTEGER DEFAULT 0
        );
        """)
        conn.commit()

    # Seed Admin Password & Store Settings
    env_admin_pass = os.getenv("ADMIN_PASSWORD", "dheeraj@123")
    default_hash = hash_password(env_admin_pass)
    cur.execute("SELECT COUNT(*) FROM settings")
    settings_count = cur.fetchone()[0]
    if settings_count == 0:
        cur.execute("""
        INSERT INTO settings (id, store_name, tagline, whatsapp_number, email, currency_symbol, announcement_text, admin_password, instagram_url, banner_subtitle)
        VALUES (1, 'AURX WEAR', 'Heavyweight Streetwear & Luxury Essentials', '917851891611', 'Dheerajgurjar7788@gmail.com', '₹', '🔥 FREE SHIPPING ACROSS INDIA ON ALL ORDERS 🔥', ?, 'https://instagram.com', 'Premium Oversized Fits, Heavyweight Fabrics & Signature Graphics.')
        """, (default_hash,))
        conn.commit()
    elif os.getenv("ADMIN_PASSWORD"):
        cur.execute("UPDATE settings SET admin_password = ? WHERE id = 1", (default_hash,))
        conn.commit()

    # Seed Categories
    cur.execute("SELECT COUNT(*) FROM categories")
    if cur.fetchone()[0] == 0:
        initial_cats = [
            ("Oversized T-Shirts", "oversized-t-shirts", 1),
            ("Hoodies & Sweatshirts", "hoodies-sweatshirts", 2),
            ("Acid Wash & Vintage", "acid-wash-vintage", 3),
            ("Cargo & Parachute Pants", "cargo-pants", 4),
            ("Jackets & Outerwear", "jackets-outerwear", 5),
            ("Caps & Accessories", "accessories", 6),
        ]
        cur.executemany("INSERT INTO categories (name, slug, display_order) VALUES (?, ?, ?)", initial_cats)
        conn.commit()

    # Seed Sample Products if empty
    cur.execute("SELECT COUNT(*) FROM products")
    if cur.fetchone()[0] == 0:
        sample_products = [
            (
                "AURX Acid Cross Heavy Thermal - Pitch Black",
                "aurx-acid-cross-heavy-thermal-pitch-black",
                "Hoodies & Sweatshirts",
                1599,
                3199,
                "BESTSELLER",
                "M,L,XL,XXL",
                "Pitch black heavyweight waffle thermal sweatshirt featuring iconic distressed acid-lime Maltese cross front graphic and gothic sleeve calligraphy. Engineered with tailored drop-shoulder cut.",
                "400 GSM Heavyweight Waffle Cotton, Vintage Acid Wash Finish, Pre-Shrunk, Double-Needle Stitched Hem",
                json.dumps(["/uploads/aurx_acid_cross_black.jpg"]),
                1,
                1
            ),
            (
                "AURX Duende Axolotl Thermal - Ecru Cream",
                "aurx-duende-axolotl-thermal-ecru-cream",
                "Hoodies & Sweatshirts",
                1499,
                2999,
                "TRENDING",
                "M,L,XL,XXL",
                "Off-white / cream heavyweight thermal waffle sweatshirt with dual circular dragon axolotl screenprint in crimson red and black, framed by barbed flame sleeve graphics.",
                "380 GSM Heavyweight Waffle Knit, 100% Combed Cotton, Ribbed Mock Collar, Reactive Pigment Dyed",
                json.dumps(["/uploads/aurx_duende_dragon_cream.jpg"]),
                1,
                1
            ),
            (
                "AURX Gothic Cross 777 Thermal - Deep Maroon",
                "aurx-gothic-cross-777-thermal-deep-maroon",
                "Hoodies & Sweatshirts",
                1499,
                2999,
                "NEW DROP",
                "M,L,XL,XXL",
                "Burgundy maroon thermal knit sweatshirt with cyan blue gothic cross and script scripture chest print, highlighted with angel number '777' sleeve graphics.",
                "380 GSM Premium Thermal Waffle Weave, Cyan High-Density Silkscreen, Anti-Shrink Wash",
                json.dumps(["/uploads/aurx_gothic_cross_maroon.jpg"]),
                1,
                1
            ),
            (
                "AURX Praying Hands Rosary Thermal - Crimson Red",
                "aurx-praying-hands-rosary-thermal-crimson-red",
                "Hoodies & Sweatshirts",
                1599,
                3199,
                "LIMITED DROP",
                "M,L,XL,XXL",
                "Statement crimson red thermal long-sleeve sweatshirt with vintage woodcut Praying Hands, crucifix rosary, and gothic scripture lettering on sleeves.",
                "380 GSM Heavy Combed Cotton Waffle Knit, Deep Crimson Reactive Dye, Double Ribbed Cuffs",
                json.dumps(["/uploads/aurx_praying_hands_red.jpg"]),
                1,
                1
            ),
            (
                "AURX Misery Club Racing Thermal - Optic White",
                "aurx-misery-club-racing-thermal-optic-white",
                "Hoodies & Sweatshirts",
                1499,
                2999,
                "MOTORSPORT",
                "M,L,XL,XXL",
                "Clean optic white thermal racing sweatshirt with multi-color Misery Club racing team graphics, checkered speed flags, number 1 emblem, and racing typography.",
                "380 GSM Heavyweight Thermal Weave, Multi-Color Plastisol Print, Reinforced Drop Shoulder Fit",
                json.dumps(["/uploads/aurx_misery_racing_white.jpg"]),
                1,
                1
            ),
            (
                "AURX Warstudios Dagger Skull Thermal - Charcoal",
                "aurx-warstudios-dagger-skull-thermal-charcoal",
                "Hoodies & Sweatshirts",
                1599,
                3199,
                "EXCLUSIVE",
                "M,L,XL,XXL",
                "Washed charcoal thermal sweatshirt featuring lavender purple skull biting tactical combat dagger, 'Warstudios Worldwide' banner, and gothic sleeve crossbones.",
                "400 GSM Ultra-Heavy Vintage Washed Waffle Cotton, Soft Brushed Feel, Raw Edge Bottom Hem",
                json.dumps(["/uploads/aurx_warstudios_skull_charcoal.jpg"]),
                1,
                1
            ),
            (
                "AURX Acid Cross Heavy Thermal - Heather Grey",
                "aurx-acid-cross-heavy-thermal-heather-grey",
                "Hoodies & Sweatshirts",
                1599,
                3199,
                "SIGNATURE",
                "M,L,XL,XXL",
                "Heather grey thermal knit sweatshirt featuring neon lime distressed Maltese cross artwork and sleeve calligraphic detailing. Boxy oversized streetwear cut.",
                "400 GSM Melange Thermal Cotton, Raw Edge Detailing, Reinforced Seams",
                json.dumps(["/uploads/aurx_acid_cross_grey.jpg"]),
                1,
                1
            )
        ]
        cur.executemany("""
        INSERT INTO products (title, slug, category, price, original_price, badge, sizes, description, fabric_details, images, is_featured, in_stock)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, sample_products)
        conn.commit()

    conn.close()

# ---------------------------------------------------------------------------
# SETTINGS & PASSWORD MANAGEMENT
# ---------------------------------------------------------------------------

def get_settings() -> dict:
    conn = get_db_connection()
    row = conn.execute("SELECT * FROM settings WHERE id = 1").fetchone()
    conn.close()
    if row:
        return dict(row)
    return {
        "store_name": "AURX WEAR",
        "tagline": "Heavyweight Streetwear & Luxury Essentials",
        "whatsapp_number": "917851891611",
        "email": "Dheerajgurjar7788@gmail.com",
        "currency_symbol": "₹",
        "announcement_text": "🔥 FREE SHIPPING ACROSS INDIA ON ALL ORDERS 🔥",
        "banner_subtitle": "Premium Oversized Fits, Heavyweight Fabrics & Signature Graphics.",
        "instagram_url": "https://instagram.com"
    }

def update_settings(data: dict):
    conn = get_db_connection()
    conn.execute("""
    UPDATE settings 
    SET store_name = ?, tagline = ?, whatsapp_number = ?, email = ?, 
        currency_symbol = ?, announcement_text = ?, instagram_url = ?, banner_subtitle = ?
    WHERE id = 1
    """, (
        data.get("store_name", "AURX WEAR"),
        data.get("tagline", "Heavyweight Streetwear & Luxury Essentials"),
        data.get("whatsapp_number", "917851891611"),
        data.get("email", "Dheerajgurjar7788@gmail.com"),
        data.get("currency_symbol", "₹"),
        data.get("announcement_text", ""),
        data.get("instagram_url", ""),
        data.get("banner_subtitle", "")
    ))
    conn.commit()
    conn.close()

def check_admin_password(password: str) -> bool:
    env_pass = os.getenv("ADMIN_PASSWORD")
    if env_pass and hmac.compare_digest(password.strip(), env_pass.strip()):
        return True
    settings = get_settings()
    stored_hash = settings.get("admin_password")
    if stored_hash and verify_password(password, stored_hash):
        return True
    return False

def update_admin_password(new_password: str):
    new_hash = hash_password(new_password)
    conn = get_db_connection()
    conn.execute("UPDATE settings SET admin_password = ? WHERE id = 1", (new_hash,))
    conn.commit()
    conn.close()

# ---------------------------------------------------------------------------
# LOGIN ATTEMPTS & BRUTE-FORCE SECURITY (PostgreSQL + SQLite)
# ---------------------------------------------------------------------------

def is_ip_locked(ip_address: str) -> bool:
    conn = get_db_connection()
    time_threshold = (datetime.utcnow() - timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S")
    cursor = conn.execute("""
        SELECT COUNT(*) FROM login_attempts 
        WHERE ip_address = ? AND attempted_at >= ? AND success = 0
    """, (ip_address, time_threshold))
    res = cursor.fetchone()
    count = res[0] if res else 0
    conn.close()
    return count >= 5

def record_login_attempt(ip_address: str, success: bool):
    conn = get_db_connection()
    conn.execute("""
        INSERT INTO login_attempts (ip_address, success)
        VALUES (?, ?)
    """, (ip_address, 1 if success else 0))
    if success:
        conn.execute("DELETE FROM login_attempts WHERE ip_address = ? AND success = 0", (ip_address,))
    conn.commit()
    conn.close()

# ---------------------------------------------------------------------------
# ORDERS & RETURNS CRUD
# ---------------------------------------------------------------------------

def create_order(data: dict) -> str:
    order_num = f"AURX-{secrets.randbelow(89999) + 10000}"
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("""
    INSERT INTO orders (order_number, customer_name, customer_phone, customer_email, shipping_address, city, pincode, payment_method, total_price, status, notes)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'Confirmed', ?)
    """, (
        order_num,
        data.get("customer_name"),
        data.get("customer_phone"),
        data.get("customer_email", ""),
        data.get("shipping_address"),
        data.get("city", ""),
        data.get("pincode", ""),
        data.get("payment_method", "COD"),
        int(data.get("total_price", 0)),
        data.get("notes", "")
    ))
    conn.commit()
    conn.close()
    return order_num

def get_all_orders(status_filter=None, search=None, limit=100):
    conn = get_db_connection()
    query = "SELECT * FROM orders WHERE 1=1"
    params = []
    if status_filter and status_filter.lower() != 'all':
        query += " AND status = ?"
        params.append(status_filter)
    if search:
        query += " AND (order_number LIKE ? OR customer_name LIKE ? OR customer_phone LIKE ?)"
        wildcard = f"%{search}%"
        params.extend([wildcard, wildcard, wildcard])
    query += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    rows = conn.execute(query, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]

def get_order_by_id(order_id: int):
    conn = get_db_connection()
    row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    conn.close()
    return dict(row) if row else None

def update_order_status(order_id: int, new_status: str, notes: str = None):
    conn = get_db_connection()
    if notes:
        conn.execute("UPDATE orders SET status = ?, notes = ? WHERE id = ?", (new_status, notes, order_id))
    else:
        conn.execute("UPDATE orders SET status = ? WHERE id = ?", (new_status, order_id))
    conn.commit()
    conn.close()

def delete_order(order_id: int):
    conn = get_db_connection()
    conn.execute("DELETE FROM orders WHERE id = ?", (order_id,))
    conn.commit()
    conn.close()

def create_return_request(data: dict) -> str:
    ret_num = f"RET-{secrets.randbelow(89999) + 10000}"
    conn = get_db_connection()
    conn.execute("""
    INSERT INTO returns (return_number, order_number, customer_name, customer_phone, customer_email, reason, item_details, amount, status, admin_notes)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'Pending Review', ?)
    """, (
        ret_num,
        data.get("order_number"),
        data.get("customer_name"),
        data.get("customer_phone"),
        data.get("customer_email", ""),
        data.get("reason"),
        data.get("item_details"),
        int(data.get("amount", 0)),
        data.get("admin_notes", "")
    ))
    conn.commit()
    conn.close()
    return ret_num

def get_all_returns(status_filter=None, search=None):
    conn = get_db_connection()
    query = "SELECT * FROM returns WHERE 1=1"
    params = []
    if status_filter and status_filter.lower() != 'all':
        query += " AND status = ?"
        params.append(status_filter)
    if search:
        query += " AND (return_number LIKE ? OR order_number LIKE ? OR customer_name LIKE ?)"
        wildcard = f"%{search}%"
        params.extend([wildcard, wildcard, wildcard])
    query += " ORDER BY id DESC"
    rows = conn.execute(query, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]

def update_return_status(return_id: int, new_status: str, admin_notes: str = None):
    conn = get_db_connection()
    if admin_notes:
        conn.execute("UPDATE returns SET status = ?, admin_notes = ? WHERE id = ?", (new_status, admin_notes, return_id))
    else:
        conn.execute("UPDATE returns SET status = ? WHERE id = ?", (new_status, return_id))
    conn.commit()
    conn.close()

# ---------------------------------------------------------------------------
# VISITOR TRAFFIC & LEADS TRACKING
# ---------------------------------------------------------------------------

def record_site_visit(visitor_id: str, ip_hash: str, page_url: str, page_title: str = "", referrer: str = "", device_type: str = "Desktop", browser: str = "Chrome"):
    try:
        conn = get_db_connection()
        conn.execute("""
        INSERT INTO site_visits (visitor_id, ip_hash, page_url, page_title, referrer, device_type, browser)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (visitor_id, ip_hash, page_url, page_title, referrer, device_type, browser))
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Failed to record site visit: {e}")

def record_inquiry(channel: str, product_title: str = "", customer_name: str = "", customer_contact: str = "", message: str = ""):
    conn = get_db_connection()
    conn.execute("""
    INSERT INTO leads_and_inquiries (channel, product_title, customer_name, customer_contact, message)
    VALUES (?, ?, ?, ?, ?)
    """, (channel, product_title, customer_name, customer_contact, message))
    conn.commit()
    conn.close()

def get_all_inquiries(limit: int = 50):
    conn = get_db_connection()
    rows = conn.execute("SELECT * FROM leads_and_inquiries ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]

def get_dashboard_analytics():
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("""
    SELECT 
        COALESCE(SUM(total_price), 0) AS total_revenue,
        COUNT(*) AS total_orders,
        COALESCE(AVG(total_price), 0) AS aov
    FROM orders 
    WHERE status != 'Cancelled'
    """)
    sales_row = cursor.fetchone()
    total_revenue = sales_row["total_revenue"] if sales_row else 0
    total_orders = sales_row["total_orders"] if sales_row else 0
    aov = round(sales_row["aov"]) if sales_row else 0

    cursor.execute("SELECT COUNT(*) FROM orders WHERE status = 'Delivered'")
    delivered_orders = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM orders WHERE status IN ('Confirmed', 'Processing', 'Dispatched')")
    active_orders = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM orders WHERE status = 'Cancelled'")
    cancelled_orders = cursor.fetchone()[0]

    today_prefix = datetime.now().strftime("%Y-%m-%d")
    cursor.execute("""
    SELECT 
        COALESCE(SUM(total_price), 0) AS today_rev,
        COUNT(*) AS today_count
    FROM orders 
    WHERE CAST(created_at AS TEXT) LIKE ? AND status != 'Cancelled'
    """, (f"{today_prefix}%",))
    today_sales_row = cursor.fetchone()
    today_revenue = today_sales_row["today_rev"] if today_sales_row else 0
    today_orders = today_sales_row["today_count"] if today_sales_row else 0

    cursor.execute("""
    SELECT 
        COALESCE(SUM(amount), 0) AS total_returns_amount,
        COUNT(*) AS total_returns_count
    FROM returns
    """)
    ret_row = cursor.fetchone()
    total_returns_amount = ret_row["total_returns_amount"] if ret_row else 0
    total_returns_count = ret_row["total_returns_count"] if ret_row else 0

    cursor.execute("SELECT COUNT(*) FROM returns WHERE status = 'Pending Review'")
    pending_returns_count = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM returns WHERE status = 'Refund Issued'")
    refunded_returns_count = cursor.fetchone()[0]

    return_rate = round((total_returns_count / total_orders * 100), 1) if total_orders > 0 else 0.0

    cursor.execute("SELECT COUNT(*) FROM site_visits")
    total_page_views = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(DISTINCT visitor_id) FROM site_visits")
    unique_visitors = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(DISTINCT visitor_id) FROM site_visits WHERE CAST(created_at AS TEXT) LIKE ?", (f"{today_prefix}%",))
    today_visitors = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM site_visits WHERE device_type = 'Mobile'")
    mobile_visits = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM site_visits WHERE device_type = 'Desktop'")
    desktop_visits = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM products")
    total_products = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM products WHERE in_stock = 1")
    in_stock_products = cursor.fetchone()[0]
    out_of_stock_count = max(0, total_products - in_stock_products)

    conn.close()

    return {
        "total_revenue": total_revenue,
        "total_orders": total_orders,
        "aov": aov,
        "delivered_orders": delivered_orders,
        "active_orders": active_orders,
        "cancelled_orders": cancelled_orders,
        "today_revenue": today_revenue,
        "today_orders": today_orders,
        "total_returns_amount": total_returns_amount,
        "total_returns_count": total_returns_count,
        "pending_returns_count": pending_returns_count,
        "refunded_returns_count": refunded_returns_count,
        "return_rate": return_rate,
        "total_page_views": total_page_views,
        "unique_visitors": unique_visitors,
        "today_visitors": today_visitors,
        "mobile_visits": mobile_visits,
        "desktop_visits": desktop_visits,
        "total_products": total_products,
        "in_stock_products": in_stock_products,
        "in_stock_count": in_stock_products,
        "out_of_stock_count": out_of_stock_count
    }

# ---------------------------------------------------------------------------
# CATEGORIES & PRODUCTS CRUD
# ---------------------------------------------------------------------------

def get_all_categories():
    conn = get_db_connection()
    rows = conn.execute("SELECT * FROM categories ORDER BY display_order ASC, name ASC").fetchall()
    conn.close()
    return [dict(r) for r in rows]

def add_category(name: str):
    slug = slugify(name)
    conn = get_db_connection()
    conn.execute("INSERT OR IGNORE INTO categories (name, slug) VALUES (?, ?)", (name, slug))
    conn.commit()
    conn.close()

def normalize_image_url(url: str) -> str:
    """Normalize image paths for Vercel Edge CDN, local development, and Cloudinary."""
    if not url:
        return "/images/logo.jpg"
    url = str(url).strip()
    if url.startswith("http://") or url.startswith("https://"):
        return url
    if url.startswith("/static/uploads/"):
        return "/uploads/" + url[len("/static/uploads/"):]
    if url.startswith("static/uploads/"):
        return "/uploads/" + url[len("static/uploads/"):]
    if url.startswith("/static/images/"):
        return "/images/" + url[len("/static/images/"):]
    if url.startswith("static/images/"):
        return "/images/" + url[len("static/images/"):]
    if not url.startswith("/"):
        return "/" + url
    return url

def get_all_products(category=None, search=None, sort=None):
    conn = get_db_connection()
    query = "SELECT * FROM products WHERE 1=1"
    params = []

    if category and category.lower() != 'all':
        query += " AND (LOWER(category) = LOWER(?) OR slug = ?)"
        params.extend([category, category])

    if search:
        query += " AND (title LIKE ? OR description LIKE ? OR category LIKE ?)"
        wildcard = f"%{search}%"
        params.extend([wildcard, wildcard, wildcard])

    if sort == "price_low":
        query += " ORDER BY price ASC"
    elif sort == "price_high":
        query += " ORDER BY price DESC"
    else:
        query += " ORDER BY is_featured DESC, id DESC"

    rows = conn.execute(query, params).fetchall()
    conn.close()

    products = []
    for r in rows:
        p = dict(r)
        try:
            raw_list = json.loads(p['images']) if isinstance(p['images'], str) else list(p['images'])
        except Exception:
            raw_list = [p['images']] if p['images'] else []
        clean_list = [normalize_image_url(img) for img in raw_list if img]
        p['image_list'] = clean_list or ["/images/logo.jpg"]
        p['primary_image'] = p['image_list'][0]
        if p['original_price'] and p['original_price'] > p['price']:
            p['discount_pct'] = round(((p['original_price'] - p['price']) / p['original_price']) * 100)
        else:
            p['discount_pct'] = 0
        p['size_list'] = [s.strip() for s in p['sizes'].split(',') if s.strip()]
        products.append(p)
    return products

def get_product_by_id(product_id: int):
    conn = get_db_connection()
    row = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
    conn.close()
    if not row:
        return None
    p = dict(row)
    try:
        raw_list = json.loads(p['images']) if isinstance(p['images'], str) else list(p['images'])
    except Exception:
        raw_list = [p['images']] if p['images'] else []
    clean_list = [normalize_image_url(img) for img in raw_list if img]
    p['image_list'] = clean_list or ["/images/logo.jpg"]
    p['primary_image'] = p['image_list'][0]
    if p['original_price'] and p['original_price'] > p['price']:
        p['discount_pct'] = round(((p['original_price'] - p['price']) / p['original_price']) * 100)
    else:
        p['discount_pct'] = 0
    p['size_list'] = [s.strip() for s in p['sizes'].split(',') if s.strip()]
    return p

def get_product_by_slug(slug: str):
    conn = get_db_connection()
    row = conn.execute("SELECT * FROM products WHERE slug = ?", (slug,)).fetchone()
    conn.close()
    if not row:
        return None
    p = dict(row)
    try:
        raw_list = json.loads(p['images']) if isinstance(p['images'], str) else list(p['images'])
    except Exception:
        raw_list = [p['images']] if p['images'] else []
    clean_list = [normalize_image_url(img) for img in raw_list if img]
    p['image_list'] = clean_list or ["/images/logo.jpg"]
    p['primary_image'] = p['image_list'][0]
    if p['original_price'] and p['original_price'] > p['price']:
        p['discount_pct'] = round(((p['original_price'] - p['price']) / p['original_price']) * 100)
    else:
        p['discount_pct'] = 0
    p['size_list'] = [s.strip() for s in p['sizes'].split(',') if s.strip()]
    return p

def add_product(data: dict):
    conn = get_db_connection()
    base_slug = slugify(data['title'])
    slug = base_slug
    counter = 1
    while conn.execute("SELECT 1 FROM products WHERE slug = ?", (slug,)).fetchone():
        slug = f"{base_slug}-{counter}"
        counter += 1

    raw_images = data.get('images', '[]')
    images_json = json.dumps(raw_images) if isinstance(raw_images, list) else (raw_images or '[]')

    conn.execute("""
    INSERT INTO products (title, slug, category, price, original_price, badge, sizes, description, fabric_details, images, is_featured, in_stock)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        data['title'],
        slug,
        data['category'],
        int(data['price']),
        int(data.get('original_price', 0) or 0),
        data.get('badge', ''),
        data.get('sizes', 'S,M,L,XL,XXL'),
        data.get('description', ''),
        data.get('fabric_details', ''),
        images_json,
        int(data.get('is_featured', 0)),
        int(data.get('in_stock', 1))
    ))
    conn.commit()
    conn.close()

def update_product(product_id: int, data: dict):
    conn = get_db_connection()
    raw_images = data.get('images', '[]')
    images_json = json.dumps(raw_images) if isinstance(raw_images, list) else (raw_images or '[]')

    conn.execute("""
    UPDATE products 
    SET title = ?, category = ?, price = ?, original_price = ?, badge = ?, sizes = ?, 
        description = ?, fabric_details = ?, images = ?, is_featured = ?, in_stock = ?
    WHERE id = ?
    """, (
        data['title'],
        data['category'],
        int(data['price']),
        int(data.get('original_price', 0) or 0),
        data.get('badge', ''),
        data.get('sizes', 'S,M,L,XL,XXL'),
        data.get('description', ''),
        data.get('fabric_details', ''),
        images_json,
        int(data.get('is_featured', 0)),
        int(data.get('in_stock', 1)),
        product_id
    ))
    conn.commit()
    conn.close()

def delete_product(product_id: int):
    conn = get_db_connection()
    conn.execute("DELETE FROM products WHERE id = ?", (product_id,))
    conn.commit()
    conn.close()

def toggle_product_stock(product_id: int):
    conn = get_db_connection()
    row = conn.execute("SELECT in_stock FROM products WHERE id = ?", (product_id,)).fetchone()
    if row:
        new_status = 0 if row["in_stock"] == 1 else 1
        conn.execute("UPDATE products SET in_stock = ? WHERE id = ?", (new_status, product_id))
        conn.commit()
    conn.close()
