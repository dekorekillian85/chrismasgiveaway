import functools
import hmac
import os
import re
import time

import psycopg
from psycopg.rows import dict_row
from flask import Flask, Response, jsonify, request, send_from_directory

DATABASE_URL = os.environ.get("DATABASE_URL", "")
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")

app = Flask(__name__, static_folder="static")


def connect():
    return psycopg.connect(DATABASE_URL, row_factory=dict_row)


def init_db():
    last = None
    for _ in range(15):
        try:
            with connect() as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS visits (
                        id BIGSERIAL PRIMARY KEY,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                        ip TEXT,
                        lat DOUBLE PRECISION,
                        lng DOUBLE PRECISION,
                        accuracy DOUBLE PRECISION,
                        momo_number TEXT,
                        momo_name TEXT,
                        phone TEXT,
                        submitted_at TIMESTAMPTZ,
                        user_agent TEXT
                    )
                    """
                )
            return
        except Exception as exc:
            last = exc
            print(f"[db] not ready ({exc}); retrying...", flush=True)
            time.sleep(2)
    raise RuntimeError(f"Could not initialise database: {last}")


init_db()


def client_ip():
    forward = request.headers.get("X-Forwarded-For", "")
    if forward:
        return forward.split(",")[0].strip()
    return request.remote_addr or ""


def parse_coords(data):
    lat, lng, acc = data.get("lat"), data.get("lng"), data.get("accuracy")
    if lat is None or lng is None:
        return None
    try:
        lat, lng = float(lat), float(lng)
        acc = float(acc) if acc is not None else None
    except (TypeError, ValueError):
        return None
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return None
    return lat, lng, acc


def clean_name(value):
    return re.sub(r"\s+", " ", str(value or "")).strip()[:80]


def clean_number(value):
    value = re.sub(r"[\s\-()]", "", str(value or "")).strip()
    if re.fullmatch(r"\+?\d{7,15}", value):
        return value
    return ""


def require_admin(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        auth = request.authorization
        ok = (
            auth is not None
            and bool(ADMIN_PASSWORD)
            and hmac.compare_digest(auth.username or "", ADMIN_USER)
            and hmac.compare_digest(auth.password or "", ADMIN_PASSWORD)
        )
        if not ok:
            return Response(
                "Login required", 401,
                {"WWW-Authenticate": 'Basic realm="Giveaway Admin"'},
            )
        return fn(*args, **kwargs)
    return wrapper


@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/admin")
@require_admin
def admin_page():
    return send_from_directory(app.static_folder, "admin.html")


@app.post("/api/location")
def log_location():
    """Records the visit (IP + device coordinates when granted). Returns a visit id."""
    data = request.get_json(silent=True) or {}
    coords = parse_coords(data)
    visit_id = data.get("visit_id")

    with connect() as conn:
        if isinstance(visit_id, int) and coords:
            row = conn.execute(
                "UPDATE visits SET lat=%s, lng=%s, accuracy=%s WHERE id=%s RETURNING id",
                (coords[0], coords[1], coords[2], visit_id),
            ).fetchone()
            if row:
                return jsonify(id=row["id"])

        row = conn.execute(
            """
            INSERT INTO visits (ip, lat, lng, accuracy, user_agent)
            VALUES (%s, %s, %s, %s, %s) RETURNING id
            """,
            (
                client_ip(),
                coords[0] if coords else None,
                coords[1] if coords else None,
                coords[2] if coords else None,
                request.headers.get("User-Agent", "")[:300],
            ),
        ).fetchone()

    return jsonify(id=row["id"])


@app.post("/api/submit")
def submit_entry():
    """Saves the MoMo name/number and phone number onto the visit row."""
    data = request.get_json(silent=True) or {}
    momo_name = clean_name(data.get("momo_name"))
    momo_number = clean_number(data.get("momo_number"))
    phone = clean_number(data.get("phone"))

    if len(momo_name) < 2:
        return jsonify(error="Please enter the name on your MoMo number."), 400
    if not momo_number:
        return jsonify(error="Please enter a valid MoMo number."), 400
    if not phone:
        return jsonify(error="Please enter a valid phone number."), 400

    visit_id = data.get("visit_id")
    with connect() as conn:
        row = None
        if isinstance(visit_id, int):
            row = conn.execute(
                """
                UPDATE visits
                SET momo_name=%s, momo_number=%s, phone=%s, submitted_at=now()
                WHERE id=%s AND submitted_at IS NULL
                RETURNING id
                """,
                (momo_name, momo_number, phone, visit_id),
            ).fetchone()
        if row is None:
            row = conn.execute(
                """
                INSERT INTO visits (ip, momo_name, momo_number, phone, submitted_at, user_agent)
                VALUES (%s, %s, %s, %s, now(), %s) RETURNING id
                """,
                (
                    client_ip(), momo_name, momo_number, phone,
                    request.headers.get("User-Agent", "")[:300],
                ),
            ).fetchone()

    return jsonify(ok=True, id=row["id"])


@app.get("/admin/api/entries")
@require_admin
def admin_entries():
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT id, created_at, ip, lat, lng, accuracy,
                   momo_name, momo_number, phone, submitted_at, user_agent
            FROM visits
            ORDER BY created_at DESC
            LIMIT 500
            """
        ).fetchall()

    entries = []
    for r in rows:
        r["created_at"] = r["created_at"].isoformat() if r["created_at"] else None
        r["submitted_at"] = r["submitted_at"].isoformat() if r["submitted_at"] else None
        entries.append(r)

    return jsonify(
        total=len(entries),
        submitted=sum(1 for r in entries if r["submitted_at"]),
        entries=entries,
    )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 3000)))