#!/usr/bin/env python3
"""Small Telegram Mini App order service using only Python's standard library."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
import urllib.parse
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def load_local_env():
    env_file = ROOT / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_local_env()
DB_PATH = Path(os.environ.get("DB_PATH", ROOT / "orders.sqlite3"))
BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "").strip()
ADMIN_CHAT_ID = os.environ.get("ADMIN_CHAT_ID", "").strip()
COURIER_USERNAME = os.environ.get("COURIER_USERNAME", "your_courier").strip().lstrip("@")
CHANNEL_ID = os.environ.get("CHANNEL_ID", "").strip()
APP_LAUNCH_URL = os.environ.get("APP_LAUNCH_URL", "").strip()
ALLOW_DEMO = os.environ.get("ALLOW_DEMO", "true").lower() == "true"
PRODUCT_NAME = "Elfbar Duke 30000"
FLAVOR_NAMES = {6: "Sour Grape Ice", 7: "Sour Apple Ice", 8: "Lemon Lime", 9: "Cherry Burst", 10: "Blue Razz Ice"}
PRICE_BY_BUNDLE = {1: 1500, 2: 2700, 3: 4000}
POINTS_PER_PAID_ITEM = 3
FREE_ITEM_POINTS = 9
DELIVERY_TIMES = {"Как можно скорее", "12:00–14:00", "14:00–16:00", "16:00–18:00", "18:00–20:00", "20:00–22:00"}
STATUSES = {"Новый", "Принят", "У курьера", "Доставлен", "Отменён"}


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS customers (
            user_id TEXT PRIMARY KEY, age_confirmed INTEGER NOT NULL DEFAULT 0,
            tokens INTEGER NOT NULL DEFAULT 0)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT NOT NULL,
            flavor INTEGER NOT NULL, flavors TEXT NOT NULL DEFAULT '[]', quantity INTEGER NOT NULL, address TEXT NOT NULL,
            delivery_time TEXT NOT NULL, total_cents INTEGER NOT NULL,
            tokens_spent INTEGER NOT NULL, tokens_earned INTEGER NOT NULL,
            tokens_credited INTEGER NOT NULL DEFAULT 0, tokens_refunded INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'Новый', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(orders)").fetchall()}
        if "flavors" not in columns:
            conn.execute("ALTER TABLE orders ADD COLUMN flavors TEXT NOT NULL DEFAULT '[]'")
        if "tokens_credited" not in columns:
            conn.execute("ALTER TABLE orders ADD COLUMN tokens_credited INTEGER NOT NULL DEFAULT 0")
        if "tokens_refunded" not in columns:
            conn.execute("ALTER TABLE orders ADD COLUMN tokens_refunded INTEGER NOT NULL DEFAULT 0")


def validate_init_data(raw: str) -> str | None:
    """Validate Telegram's signed initData and return its user id."""
    if not BOT_TOKEN or not raw:
        return None
    params = dict(urllib.parse.parse_qsl(raw, keep_blank_values=True))
    received_hash = params.pop("hash", None)
    auth_date = params.get("auth_date")
    user_json = params.get("user")
    if not received_hash or not auth_date or not user_json:
        return None
    try:
        if abs(time.time() - int(auth_date)) > 60 * 60 * 24:
            return None
        user = json.loads(user_json)
        user_id = str(user["id"])
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        return None
    check_string = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret_key, check_string.encode(), hashlib.sha256).hexdigest()
    return user_id if hmac.compare_digest(expected, received_hash) else None


def telegram_send_message(chat_id: str, text: str, reply_markup: dict | None = None):
    if not BOT_TOKEN or not chat_id:
        return False
    payload = {"chat_id": chat_id, "text": text}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
        data=json.dumps(payload, ensure_ascii=False).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as response:
            return response.status == 200
    except Exception as exc:  # Orders remain saved even if notification delivery fails.
        print(f"Telegram notification failed: {exc}")
        return False


def notify_admin(order: dict):
    if not BOT_TOKEN or not ADMIN_CHAT_ID:
        return
    flavors = ", ".join(FLAVOR_NAMES.get(int(value), "Неизвестный вкус") for value in order["flavors"])
    msg = (f"Новый заказ #{order['id']}\n{PRODUCT_NAME} · вкусы: {flavors}\n"
           f"Количество: {order['quantity']}\nАдрес: {order['address']}\n"
           f"Время: {order['delivery_time']}\nСумма: {order['total_cents'] / 100:.2f} €")
    telegram_send_message(ADMIN_CHAT_ID, msg)


def notify_customer(order: dict):
    flavors = ", ".join(FLAVOR_NAMES.get(int(value), "Неизвестный вкус") for value in order["flavors"])
    msg = (f"Ваш заказ оформлен, детали можно обсудить с доставщиком.\n{PRODUCT_NAME} · вкусы: {flavors}\n"
           f"Количество: {order['quantity']}\nВремя: {order['delivery_time']}\n"
           f"Сумма: {order['total_cents'] / 100:.2f} €\nБаллы будут начислены после доставки.")
    telegram_send_message(str(order["user_id"]), msg)


class Handler(BaseHTTPRequestHandler):
    server_version = "PiffPuff/1.0"

    def log_message(self, fmt, *args):
        print("%s - %s" % (self.address_string(), fmt % args))

    def send_json(self, payload, status=HTTPStatus.OK):
        raw = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def read_json(self):
        length = min(int(self.headers.get("Content-Length", "0")), 20000)
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length))

    def get_user_id(self, body=None):
        init_data = self.headers.get("X-Telegram-Init-Data", "")
        if body:
            init_data = body.get("initData", init_data)
        telegram_id = validate_init_data(init_data)
        if telegram_id:
            return telegram_id
        demo_id = (body or {}).get("demoId") or self.headers.get("X-Demo-Id", "")
        if ALLOW_DEMO and not BOT_TOKEN and demo_id and len(str(demo_id)) <= 80:
            return "demo:" + str(demo_id)
        return None

    def require_user(self, body=None):
        user_id = self.get_user_id(body)
        if not user_id:
            self.send_json({"error": "Открой приложение через Telegram или включи локальный демо-режим."}, HTTPStatus.UNAUTHORIZED)
        return user_id

    def require_admin(self):
        if not ADMIN_PASSWORD:
            self.send_error(HTTPStatus.SERVICE_UNAVAILABLE, "Set ADMIN_PASSWORD in environment")
            return False
        auth = self.headers.get("Authorization", "")
        scheme = ""
        try:
            scheme, encoded = auth.split(" ", 1)
            username, password = base64.b64decode(encoded).decode().split(":", 1)
        except Exception:
            username, password = "", ""
        if scheme.lower() != "basic" or username != "admin" or not hmac.compare_digest(password, ADMIN_PASSWORD):
            self.send_response(HTTPStatus.UNAUTHORIZED)
            self.send_header("WWW-Authenticate", 'Basic realm="PIFF PUFF orders"')
            self.end_headers()
            return False
        return True

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/":
            return self.serve_file("index.html")
        if path == "/elfbar-duke-30000.png":
            return self.serve_file("elfbar-duke-30000.png", "image/png")
        if path == "/admin":
            if self.require_admin():
                return self.serve_file("admin.html")
            return
        if path == "/api/config":
            return self.send_json({"courierUsername": COURIER_USERNAME, "currency": "€", "productName": PRODUCT_NAME,
                                   "flavors": FLAVOR_NAMES, "priceByBundle": PRICE_BY_BUNDLE, "demo": not bool(BOT_TOKEN)})
        if path == "/api/me":
            user_id = self.require_user()
            if not user_id:
                return
            with db() as conn:
                row = conn.execute("SELECT age_confirmed, tokens FROM customers WHERE user_id=?", (user_id,)).fetchone()
            return self.send_json({"ageConfirmed": bool(row["age_confirmed"]) if row else False,
                                   "tokens": row["tokens"] if row else 0})
        if path == "/api/admin/orders":
            if not self.require_admin():
                return
            with db() as conn:
                rows = conn.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 500").fetchall()
            orders = []
            for row in rows:
                item = dict(row)
                try:
                    item["flavors"] = json.loads(item.get("flavors") or "[]") or [item["flavor"]]
                except json.JSONDecodeError:
                    item["flavors"] = [item.get("flavor", 1)]
                item["product_name"] = PRODUCT_NAME if item["flavor"] in FLAVOR_NAMES else "Лимонад"
                orders.append(item)
            return self.send_json(orders)
        return self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        try:
            body = self.read_json()
        except Exception:
            return self.send_json({"error": "Не удалось прочитать данные."}, HTTPStatus.BAD_REQUEST)
        if path == "/api/age":
            user_id = self.require_user(body)
            if not user_id:
                return
            if body.get("confirmed") is not True:
                return self.send_json({"error": "Подтверждение возраста не получено."}, HTTPStatus.BAD_REQUEST)
            with db() as conn:
                conn.execute("INSERT INTO customers(user_id, age_confirmed) VALUES(?,1) ON CONFLICT(user_id) DO UPDATE SET age_confirmed=1", (user_id,))
            return self.send_json({"ok": True})
        if path == "/api/orders":
            user_id = self.require_user(body)
            if not user_id:
                return
            try:
                quantity = int(body.get("bundle"))
                flavors = [int(value) for value in body.get("flavors", [])]
                address = str(body.get("address", "")).strip()
                delivery_time = str(body.get("deliveryTime", ""))
                redeem = body.get("redeem") is True
            except (ValueError, TypeError):
                return self.send_json({"error": "Проверь вкус и количество."}, HTTPStatus.BAD_REQUEST)
            if quantity not in PRICE_BY_BUNDLE or len(flavors) != quantity or any(flavor not in FLAVOR_NAMES for flavor in flavors) or not 4 <= len(address) <= 500 or delivery_time not in DELIVERY_TIMES:
                return self.send_json({"error": "Проверь адрес, вкус, количество и время доставки."}, HTTPStatus.BAD_REQUEST)
            with db() as conn:
                customer = conn.execute("SELECT age_confirmed,tokens FROM customers WHERE user_id=?", (user_id,)).fetchone()
                if not customer:
                    conn.execute("INSERT INTO customers(user_id, age_confirmed, tokens) VALUES(?,0,0)", (user_id,))
                    customer = conn.execute("SELECT age_confirmed,tokens FROM customers WHERE user_id=?", (user_id,)).fetchone()
                balance = customer["tokens"]
                if redeem and balance < FREE_ITEM_POINTS:
                    return self.send_json({"error": "Для бесплатного товара нужно 9 токенов."}, HTTPStatus.BAD_REQUEST)
                free_items = 1 if redeem else 0
                paid_items = quantity - free_items
                total_cents = PRICE_BY_BUNDLE[quantity] - (PRICE_BY_BUNDLE[1] if redeem else 0)
                tokens_spent = FREE_ITEM_POINTS if redeem else 0
                earned = paid_items * POINTS_PER_PAID_ITEM
                conn.execute("UPDATE customers SET tokens=tokens-? WHERE user_id=?", (tokens_spent, user_id))
                cur = conn.execute("INSERT INTO orders(user_id,flavor,flavors,quantity,address,delivery_time,total_cents,tokens_spent,tokens_earned) VALUES(?,?,?,?,?,?,?,?,?)",
                                   (user_id, flavors[0], json.dumps(flavors), quantity, address, delivery_time, total_cents, tokens_spent, earned))
                order_id = cur.lastrowid
                remaining = conn.execute("SELECT tokens FROM customers WHERE user_id=?", (user_id,)).fetchone()["tokens"]
            order = {"id": order_id, "user_id": user_id, "flavors": flavors, "quantity": quantity, "address": address,
                     "delivery_time": delivery_time, "total_cents": total_cents}
            notify_admin(order)
            notify_customer(order)
            return self.send_json({"ok": True, "orderId": order_id, "totalCents": total_cents,
                                   "tokensSpent": tokens_spent, "tokensEarned": earned, "tokens": remaining})
        if path == "/api/admin/channel-post":
            if not self.require_admin():
                return
            message = str(body.get("text", "")).strip()
            if not message or len(message) > 4000:
                return self.send_json({"error": "Добавь текст поста (до 4000 символов)."}, HTTPStatus.BAD_REQUEST)
            if not BOT_TOKEN or not CHANNEL_ID or not APP_LAUNCH_URL:
                return self.send_json({"error": "В Railway добавь TELEGRAM_BOT_TOKEN, CHANNEL_ID и APP_LAUNCH_URL."}, HTTPStatus.SERVICE_UNAVAILABLE)
            keyboard = {"inline_keyboard": [[{"text": "Открыть магазин", "url": APP_LAUNCH_URL}]]}
            payload = {"chat_id": CHANNEL_ID, "text": message, "reply_markup": keyboard}
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                data=json.dumps(payload, ensure_ascii=False).encode(),
                headers={"Content-Type": "application/json"},
            )
            try:
                with urllib.request.urlopen(req, timeout=8) as response:
                    result = json.loads(response.read())
                if not result.get("ok"):
                    return self.send_json({"error": "Telegram не принял пост. Проверь CHANNEL_ID и права бота в канале."}, HTTPStatus.BAD_GATEWAY)
            except Exception as exc:
                print(f"Channel post failed: {exc}")
                return self.send_json({"error": "Не удалось отправить пост. Проверь настройки бота и канала."}, HTTPStatus.BAD_GATEWAY)
            return self.send_json({"ok": True})
        if path.startswith("/api/admin/orders/"):
            if not self.require_admin():
                return
            try:
                order_id = int(path.rsplit("/", 1)[1])
            except ValueError:
                return self.send_error(HTTPStatus.BAD_REQUEST)
            status = body.get("status")
            if status not in STATUSES:
                return self.send_json({"error": "Неизвестный статус."}, HTTPStatus.BAD_REQUEST)
            with db() as conn:
                order = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
                if not order:
                    return self.send_error(HTTPStatus.NOT_FOUND)
                conn.execute("UPDATE orders SET status=? WHERE id=?", (status, order_id))
                if status == "Доставлен" and not order["tokens_credited"]:
                    conn.execute("UPDATE customers SET tokens=tokens+? WHERE user_id=?", (order["tokens_earned"], order["user_id"]))
                    conn.execute("UPDATE orders SET tokens_credited=1 WHERE id=?", (order_id,))
                if status == "Отменён" and order["status"] != "Доставлен" and order["tokens_spent"] and not order["tokens_refunded"]:
                    conn.execute("UPDATE customers SET tokens=tokens+? WHERE user_id=?", (order["tokens_spent"], order["user_id"]))
                    conn.execute("UPDATE orders SET tokens_refunded=1 WHERE id=?", (order_id,))
            if not order:
                return self.send_error(HTTPStatus.NOT_FOUND)
            return self.send_json({"ok": True})
        return self.send_error(HTTPStatus.NOT_FOUND)

    def serve_file(self, filename, content_type="text/html; charset=utf-8"):
        path = ROOT / filename
        if not path.is_file():
            return self.send_error(HTTPStatus.NOT_FOUND)
        raw = path.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)


if __name__ == "__main__":
    init_db()
    port = int(os.environ.get("PORT", "8000"))
    print(f"PIFF PUFF: http://127.0.0.1:{port} (admin password must be configured for /admin)")
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
