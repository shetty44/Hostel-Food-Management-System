import os, sqlite3, secrets, io, time, csv, re, glob, logging, threading
from logging.handlers import RotatingFileHandler
from datetime import datetime, date, timedelta
from functools import wraps
from flask import Flask, request, jsonify, session, send_file, send_from_directory, g, Response
from werkzeug.exceptions import HTTPException
from flask.sessions import SecureCookieSessionInterface
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import generate_password_hash, check_password_hash
import qrcode

BASE = os.path.dirname(os.path.abspath(__file__))


# ---------- configuration (.env file or real environment variables) ----------
def load_env(path):
    if not os.path.exists(path): return
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line: continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

load_env(os.path.join(BASE, ".env"))
if os.getenv("TZ") and hasattr(time, "tzset"): time.tzset()  # run on the hostel's local time

DATA = os.getenv("DATA_DIR", BASE); os.makedirs(DATA, exist_ok=True)
DB = os.path.join(DATA, "mess.db")
BACKUP_DIR = os.path.join(DATA, "backups")
LOG_DIR = os.path.join(DATA, "logs")
MEALS = {"breakfast": "08:00", "lunch": "13:00", "dinner": "20:00"}
CUTOFF_HOURS = float(os.getenv("CUTOFF_HOURS", "2"))      # booking closes this many hours before the meal
BACKUP_HOURS = float(os.getenv("BACKUP_HOURS", "24"))     # 0 turns automatic backups off
BACKUP_KEEP = int(os.getenv("BACKUP_KEEP", "14"))
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "0") == "1"    # set to 1 once you serve over HTTPS
MIN_PASSWORD = 6


def get_secret():
    s = os.getenv("SECRET_KEY")
    if s: return s
    p = os.path.join(DATA, ".secret_key")  # generated once, so logins survive restarts
    if os.path.exists(p): return open(p).read().strip()
    s = secrets.token_hex(32)
    with open(p, "w") as f: f.write(s)
    try: os.chmod(p, 0o600)
    except OSError: pass
    return s


app = Flask(__name__, static_folder=os.path.join(BASE, "static"))
app.secret_key = get_secret()
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=COOKIE_SECURE,
                  PERMANENT_SESSION_LIFETIME=timedelta(days=14), MAX_CONTENT_LENGTH=1024 * 1024)
class _Sess(SecureCookieSessionInterface):
    def get_cookie_secure(self, app):
        return COOKIE_SECURE and request.is_secure  # browsers drop Secure cookies on plain http
app.session_interface = _Sess()
if os.getenv("BEHIND_PROXY", "0") == "1":  # running behind Nginx / Caddy / Cloudflare / Render
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

os.makedirs(LOG_DIR, exist_ok=True)
_h = RotatingFileHandler(os.path.join(LOG_DIR, "app.log"), maxBytes=1_000_000, backupCount=3, encoding="utf-8")
_h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
app.logger.addHandler(_h); app.logger.setLevel(logging.INFO)


# ---------- database ----------
def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB, timeout=10)
        g.db.row_factory = sqlite3.Row
    return g.db

@app.teardown_appcontext
def close_db(_):
    d = g.pop("db", None)
    if d: d.close()

def q(sql, args=(), one=False):
    cur = db().execute(sql, args)
    rows = [dict(r) for r in cur.fetchall()]
    return (rows[0] if rows else None) if one else rows

def run(sql, args=()):
    cur = db().execute(sql, args); db().commit(); return cur

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY, name TEXT, password TEXT, role TEXT, must_change INTEGER DEFAULT 0, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS menu(id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT, meal TEXT, slot INTEGER, name TEXT, veg INTEGER DEFAULT 1, UNIQUE(date,meal,slot));
CREATE TABLE IF NOT EXISTS bookings(id INTEGER PRIMARY KEY AUTOINCREMENT, student_id TEXT, date TEXT, meal TEXT, menu_id INTEGER, token TEXT UNIQUE, status TEXT DEFAULT 'booked', served_at TEXT, UNIQUE(student_id,date,meal));
CREATE TABLE IF NOT EXISTS absences(student_id TEXT, date TEXT, PRIMARY KEY(student_id,date));
CREATE TABLE IF NOT EXISTS feedback(booking_id INTEGER PRIMARY KEY, menu_id INTEGER, student_id TEXT, rating INTEGER, comment TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS holidays(date TEXT PRIMARY KEY, reason TEXT);
CREATE TABLE IF NOT EXISTS guests(id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT, meal TEXT, menu_id INTEGER, count INTEGER, note TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, actor TEXT, action TEXT, detail TEXT);
"""
PAIRS = {
    "breakfast": [("Idli Sambar", "Poha"), ("Masala Dosa", "Upma"), ("Puri Bhaji", "Bread Omelette")],
    "lunch": [("Veg Meals", "Chapati & Paneer Curry"), ("Rice & Sambar", "Veg Biryani"), ("Curd Rice", "Chapati & Mixed Veg")],
    "dinner": [("Fried Rice & Manchurian", "Chapati & Dal Tadka"), ("Pulao & Raita", "Chapati & Egg Curry"), ("Ghee Rice & Kurma", "Noodles")],
}

def seed_menu(con, days=7):
    for n in range(days):  # default menu for the next 7 days if missing
        d = date.today() + timedelta(days=n)
        for meal, pairs in PAIRS.items():
            for slot, name in enumerate(pairs[n % 3]):
                con.execute("INSERT OR IGNORE INTO menu(date,meal,slot,name,veg) VALUES(?,?,?,?,?)",
                            (d.isoformat(), meal, slot, name, 0 if "Egg" in name or "Omelette" in name else 1))

def init_db():
    con = sqlite3.connect(DB); con.execute("PRAGMA journal_mode=WAL"); con.executescript(SCHEMA)
    cols = {r[1] for r in con.execute("PRAGMA table_info(users)")}
    for col in ("active", "must_change"):  # upgrade databases made by older versions
        if col not in cols:
            con.execute(f"ALTER TABLE users ADD COLUMN {col} INTEGER DEFAULT {1 if col == 'active' else 0}")
            if col == "must_change":  # anyone still on a demo password must pick a new one
                for uid, pw in con.execute("SELECT id,password FROM users").fetchall():
                    if not pw.startswith(("scrypt:", "pbkdf2:")) or any(check_password_hash(pw, d) for d in ("1234", "admin123")):
                        con.execute("UPDATE users SET must_change=1 WHERE id=?", (uid,))
    if not con.execute("SELECT 1 FROM users").fetchone():
        con.execute("INSERT INTO users(id,name,password,role,must_change,active) VALUES('admin','Mess Manager',?,'manager',1,1)", (generate_password_hash("admin123"),))
        for i in range(1, 6):
            con.execute("INSERT INTO users(id,name,password,role,must_change,active) VALUES(?,?,?,'student',1,1)",
                        (f"S10{i}", f"Student {i}", generate_password_hash("1234")))
    for uid, pw in con.execute("SELECT id,password FROM users").fetchall():  # old plain-text -> hashed
        if not pw.startswith(("scrypt:", "pbkdf2:")):
            con.execute("UPDATE users SET password=?, must_change=1 WHERE id=?", (generate_password_hash(pw), uid))
    seed_menu(con); con.commit(); con.close()


# ---------- helpers ----------
def valid_date(s):
    try: date.fromisoformat(str(s)); return True
    except ValueError: return False

def holiday(d): return q("SELECT reason FROM holidays WHERE date=?", (d,), one=True)

def meal_open(d, meal):
    if holiday(d): return False
    t = datetime.strptime(f"{d} {MEALS[meal]}", "%Y-%m-%d %H:%M")
    return datetime.now() < t - timedelta(hours=CUTOFF_HOURS)

def err(msg, code=400): return jsonify(error=msg), code

def audit(action, detail="", actor=None):
    who = actor or (session.get("user") or {}).get("id", "-")
    run("INSERT INTO audit(ts,actor,action,detail) VALUES(?,?,?,?)", (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), who, action, detail[:300]))

def current_user():
    """Session user, re-checked against the database so disabled accounts are cut off at once."""
    u = session.get("user")
    if not u: return None
    row = q("SELECT id,name,role,must_change,active FROM users WHERE id=?", (u["id"],), one=True)
    if not row or not row["active"]: session.clear(); return None
    u = dict(id=row["id"], name=row["name"], role=row["role"], must_change=row["must_change"])
    session["user"] = u; return u

def auth(role=None):
    def deco(f):
        @wraps(f)
        def w(*a, **k):
            u = current_user()
            if not u: return err("Please log in", 401)
            if u["must_change"] and request.endpoint != "change_password": return err("Please set a new password first", 403)
            if role and u["role"] != role: return err("Not allowed", 403)
            return f(*a, **k)
        return w
    return deco

def safe_cell(c):  # stops spreadsheet formula injection in exported CSVs
    return "'" + c if isinstance(c, str) and c[:1] in ("=", "+", "-", "@") else c

def csv_response(filename, header, rows):
    buf = io.StringIO(); w = csv.writer(buf); w.writerow(header)
    for r in rows: w.writerow([safe_cell(c) for c in r])
    return Response("\ufeff" + buf.getvalue(), mimetype="text/csv", headers={"Content-Disposition": f'attachment; filename="{filename}"'})

@app.after_request
def headers(r):
    r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["X-Frame-Options"] = "DENY"
    r.headers["Referrer-Policy"] = "same-origin"
    r.headers["Content-Security-Policy"] = ("default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                                            "script-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'")
    if COOKIE_SECURE: r.headers["Strict-Transport-Security"] = "max-age=31536000"
    return r

@app.errorhandler(Exception)
def on_error(e):
    if isinstance(e, HTTPException): return jsonify(error=e.description), e.code
    app.logger.exception("Unhandled error on %s %s", request.method, request.path)
    return jsonify(error="Server error. Please try again."), 500


# ---------- pages, health ----------
def page(name, **kw):
    r = send_from_directory(BASE, name, **kw); r.headers["Cache-Control"] = "no-cache"; return r

@app.route("/")
@app.route("/admin")
def index(): return page("index.html")

@app.get("/sw.js")  # served from the root so it can control the whole app
def service_worker():
    r = send_from_directory(app.static_folder, "sw.js", mimetype="application/javascript"); r.headers["Cache-Control"] = "no-cache"; return r

@app.get("/healthz")
def healthz():
    try: q("SELECT 1"); return jsonify(status="ok", time=datetime.now().isoformat(timespec="seconds"))
    except Exception: app.logger.exception("Health check failed"); return jsonify(status="error"), 500


# ---------- auth ----------
FAILS = {}  # (ip, id) -> (count, last_time): simple brute-force guard

def do_login(role):
    b = request.json or {}
    uid = str(b.get("id") or "").strip(); pw = str(b.get("password") or "").strip()
    if not uid or not pw: return err("Enter both ID and password")
    key = (request.remote_addr, uid.upper()); n, t = FAILS.get(key, (0, 0))
    if time.time() - t >= 60: n = 0
    if n >= 5: return err(f"Too many wrong attempts. Try again in {max(1, int(60 - (time.time() - t)))} seconds.", 429)
    u = q("SELECT id,name,role,password,must_change,active FROM users WHERE UPPER(id)=UPPER(?)", (uid,), one=True)
    if not u or not check_password_hash(u["password"], pw):
        FAILS[key] = (n + 1, time.time())
        app.logger.warning("Failed %s login for '%s' from %s", role, uid, request.remote_addr)
        return err("Wrong ID or password", 401)
    if u["role"] != role:
        return err("This is a manager account. Use the Admin login." if role == "student" else "This is a student account. Use the Student login.", 403)
    if not u["active"]: return err("This account is disabled. Contact the mess manager.", 403)
    FAILS.pop(key, None); session.clear(); session.permanent = True
    session["user"] = dict(id=u["id"], name=u["name"], role=u["role"], must_change=u["must_change"])
    audit("login", role, actor=u["id"])
    return jsonify(session["user"])

@app.post("/api/login/student")
def login_student(): return do_login("student")

@app.post("/api/login/admin")
def login_admin(): return do_login("manager")

@app.post("/api/logout")
def logout(): session.clear(); return jsonify(ok=True)

@app.get("/api/me")
def me(): return jsonify(current_user())

@app.post("/api/password")
@auth()
def change_password():
    b = request.json or {}; uid = session["user"]["id"]
    cur, new = str(b.get("current") or "").strip(), str(b.get("new") or "").strip()
    u = q("SELECT password FROM users WHERE id=?", (uid,), one=True)
    if not check_password_hash(u["password"], cur): return err("Current password is wrong", 401)
    if len(new) < MIN_PASSWORD: return err(f"New password must be at least {MIN_PASSWORD} characters")
    if new == cur: return err("New password must be different from the current one")
    run("UPDATE users SET password=?, must_change=0 WHERE id=?", (generate_password_hash(new), uid))
    session["user"] = {**session["user"], "must_change": 0}; audit("password changed")
    return jsonify(ok=True)


# ---------- menu ----------
@app.get("/api/menu")
@auth()
def get_menu():
    u = session["user"]; days = []
    if not q("SELECT 1 FROM menu WHERE date=?", ((date.today() + timedelta(days=6)).isoformat(),), one=True):
        seed_menu(db()); db().commit()  # a long-running server keeps the week filled
    for n in range(7):
        d = (date.today() + timedelta(days=n)).isoformat()
        absent = bool(q("SELECT 1 FROM absences WHERE student_id=? AND date=?", (u["id"], d), one=True))
        hol = holiday(d); meals = []
        for meal, time_ in MEALS.items():
            opts = q("""SELECT m.id,m.name,m.veg,
                (SELECT ROUND(AVG(rating),1) FROM feedback f WHERE f.menu_id IN (SELECT id FROM menu WHERE name=m.name)) avg_rating
                FROM menu m WHERE m.date=? AND m.meal=? ORDER BY m.slot""", (d, meal))
            bk = q("SELECT id,menu_id FROM bookings WHERE student_id=? AND date=? AND meal=?", (u["id"], d, meal), one=True)
            meals.append(dict(meal=meal, time=time_, open=meal_open(d, meal), options=opts, booked_menu_id=bk["menu_id"] if bk else None))
        days.append(dict(date=d, absent=absent, holiday=hol["reason"] if hol else None, meals=meals))
    return jsonify(days)

@app.post("/api/menu")
@auth("manager")
def set_menu():
    b = request.json or {}; d, meal, opts = b.get("date"), b.get("meal"), b.get("options", [])
    if not valid_date(d) or meal not in MEALS or len(opts) != 2 or not all(o.get("name", "").strip() for o in opts):
        return err("Enter a date, a meal and exactly 2 dish names")
    if not meal_open(d, meal): return err("Booking is closed for this meal, so the menu is locked")
    for slot, o in enumerate(opts):
        run("""INSERT INTO menu(date,meal,slot,name,veg) VALUES(?,?,?,?,?)
               ON CONFLICT(date,meal,slot) DO UPDATE SET name=excluded.name, veg=excluded.veg""",
            (d, meal, slot, o["name"].strip()[:80], 1 if o.get("veg", True) else 0))
    audit("menu edited", f"{d} {meal}: {opts[0]['name']} / {opts[1]['name']}")
    return jsonify(ok=True)


# ---------- holidays (mess closed) ----------
@app.get("/api/holidays")
@auth("manager")
def list_holidays():
    return jsonify(q("SELECT date,reason FROM holidays WHERE date>=? ORDER BY date", (date.today().isoformat(),)))

@app.post("/api/holidays")
@auth("manager")
def add_holiday():
    b = request.json or {}; d = b.get("date"); reason = (b.get("reason") or "Mess closed").strip()[:80]
    if not valid_date(d) or d < date.today().isoformat(): return err("Pick today or a future date")
    run("INSERT OR REPLACE INTO holidays VALUES(?,?)", (d, reason))
    n = run("DELETE FROM bookings WHERE date=? AND status='booked'", (d,)).rowcount
    audit("mess closed", f"{d}: {reason} ({n} bookings cancelled)")
    return jsonify(ok=True, cancelled=n)

@app.delete("/api/holidays/<d>")
@auth("manager")
def remove_holiday(d):
    run("DELETE FROM holidays WHERE date=?", (d,)); audit("mess reopened", d); return jsonify(ok=True)


# ---------- student: book / absent ----------
@app.post("/api/book")
@auth("student")
def book():
    u = session["user"]; m = q("SELECT * FROM menu WHERE id=?", ((request.json or {}).get("menu_id"),), one=True)
    if not m: return err("Dish not found", 404)
    if holiday(m["date"]): return err("The mess is closed that day")
    if q("SELECT 1 FROM absences WHERE student_id=? AND date=?", (u["id"], m["date"]), one=True):
        return err("You are marked absent that day. Mark yourself present first.")
    if not meal_open(m["date"], m["meal"]): return err("Booking is closed for this meal")
    old = q("SELECT * FROM bookings WHERE student_id=? AND date=? AND meal=?", (u["id"], m["date"], m["meal"]), one=True)
    if old and old["status"] == "served": return err("Already served")
    if old: run("UPDATE bookings SET menu_id=? WHERE id=?", (m["id"], old["id"]))
    else: run("INSERT INTO bookings(student_id,date,meal,menu_id,token) VALUES(?,?,?,?,?)",
              (u["id"], m["date"], m["meal"], m["id"], secrets.token_urlsafe(16)))
    return jsonify(ok=True)

@app.post("/api/cancel")
@auth("student")
def cancel():
    u = session["user"]; b = request.json or {}
    if b.get("meal") not in MEALS or not valid_date(b.get("date")): return err("Invalid request")
    if not meal_open(b["date"], b["meal"]): return err("Booking is closed for this meal")
    run("DELETE FROM bookings WHERE student_id=? AND date=? AND meal=? AND status='booked'", (u["id"], b["date"], b["meal"]))
    return jsonify(ok=True)

@app.post("/api/absent")
@auth("student")
def absent():
    u = session["user"]; b = request.json or {}; d = b.get("date")
    if not valid_date(d): return err("Invalid date")
    if d < date.today().isoformat(): return err("Cannot change past days")
    if b.get("absent"):
        run("DELETE FROM bookings WHERE student_id=? AND date=? AND status='booked'", (u["id"], d))
        run("INSERT OR IGNORE INTO absences VALUES(?,?)", (u["id"], d))
    else:
        run("DELETE FROM absences WHERE student_id=? AND date=?", (u["id"], d))
    return jsonify(ok=True)

@app.get("/api/my")
@auth("student")
def my():
    return jsonify(q("""SELECT b.id,b.date,b.meal,b.status,b.token,m.name dish,f.rating
        FROM bookings b JOIN menu m ON m.id=b.menu_id LEFT JOIN feedback f ON f.booking_id=b.id
        WHERE b.student_id=? ORDER BY b.date DESC, b.meal""", (session["user"]["id"],)))

@app.get("/qr/<token>.png")
@auth()
def qr(token):
    u = session["user"]; b = q("SELECT student_id FROM bookings WHERE token=?", (token,), one=True)
    if not b or (u["role"] == "student" and b["student_id"] != u["id"]): return err("Not found", 404)
    buf = io.BytesIO(); qrcode.make(token, box_size=8, border=2).save(buf, format="PNG"); buf.seek(0)
    return send_file(buf, mimetype="image/png")


# ---------- manager: scan & serve ----------
@app.post("/api/scan")
@auth("manager")
def scan():
    b = request.json or {}; today = date.today().isoformat()
    if b.get("token"):
        bk = q("SELECT * FROM bookings WHERE token=?", (str(b["token"]).strip(),), one=True)
    else:  # manual fallback: student id + meal
        bk = q("SELECT * FROM bookings WHERE UPPER(student_id)=UPPER(?) AND date=? AND meal=?", (str(b.get("student_id", "")).strip(), today, b.get("meal")), one=True)
    if not bk: return err("No booking found")
    s = q("SELECT name FROM users WHERE id=?", (bk["student_id"],), one=True)["name"]
    dish = q("SELECT name FROM menu WHERE id=?", (bk["menu_id"],), one=True)["name"]
    if bk["date"] != today: return err(f"{s}: booking is for {bk['date']}, not today")
    if q("SELECT 1 FROM absences WHERE student_id=? AND date=?", (bk["student_id"], today), one=True): return err(f"{s} is marked absent today")
    if bk["status"] == "served": return err(f"{s}: already served ({bk['served_at']})")
    run("UPDATE bookings SET status='served', served_at=? WHERE id=?", (datetime.now().strftime("%H:%M:%S"), bk["id"]))
    audit("served", f"{bk['student_id']} {bk['meal']}: {dish}")
    return jsonify(ok=True, message=f"Served {s}: {dish} ({bk['meal']})")


# ---------- feedback ----------
@app.post("/api/rate")
@auth("student")
def rate():
    u = session["user"]; b = request.json or {}
    bk = q("SELECT * FROM bookings WHERE id=? AND student_id=?", (b.get("booking_id"), u["id"]), one=True)
    if not bk or bk["status"] != "served": return err("You can rate only meals you received")
    try: rating = int(b.get("rating", 0))
    except (TypeError, ValueError): return err("Rating must be 1 to 5")
    if not 1 <= rating <= 5: return err("Rating must be 1 to 5")
    try:
        run("INSERT INTO feedback VALUES(?,?,?,?,?,?)", (bk["id"], bk["menu_id"], u["id"], rating, str(b.get("comment", ""))[:300], datetime.now().isoformat()))
    except sqlite3.IntegrityError: return err("You already rated this meal")
    return jsonify(ok=True)


# ---------- kitchen forecast + guest meals ----------
@app.get("/api/forecast")
@auth("manager")
def forecast():
    d = request.args.get("date") or (date.today() + timedelta(days=1)).isoformat()
    if not valid_date(d): return err("Invalid date")
    active = q("SELECT COUNT(*) n FROM users WHERE role='student' AND active=1", one=True)["n"]
    away = q("SELECT COUNT(*) n FROM absences a JOIN users u ON u.id=a.student_id WHERE a.date=? AND u.active=1", (d,), one=True)["n"]
    hol = holiday(d); meals = []
    for meal, t in MEALS.items():
        dishes = q("""SELECT m.id,m.name,m.veg,
            (SELECT COUNT(*) FROM bookings b WHERE b.menu_id=m.id) booked,
            (SELECT COALESCE(SUM(g.count),0) FROM guests g WHERE g.menu_id=m.id) guests
            FROM menu m WHERE m.date=? AND m.meal=? ORDER BY m.slot""", (d, meal))
        booked = sum(x["booked"] for x in dishes)
        meals.append(dict(meal=meal, time=t, dishes=dishes, booked=booked, guests=sum(x["guests"] for x in dishes),
                          pending=0 if hol else max(0, active - away - booked)))
    guests = q("SELECT g.id,g.meal,g.count,g.note,m.name dish FROM guests g JOIN menu m ON m.id=g.menu_id WHERE g.date=? ORDER BY g.id", (d,))
    return jsonify(date=d, holiday=hol["reason"] if hol else None, students=active, away=away, meals=meals, guests=guests)

@app.post("/api/guests")
@auth("manager")
def add_guest():
    b = request.json or {}; m = q("SELECT * FROM menu WHERE id=?", (b.get("menu_id"),), one=True)
    if not m: return err("Pick a dish")
    try: n = int(b.get("count", 0))
    except (TypeError, ValueError): return err("Enter how many guests (1 to 50)")
    if not 1 <= n <= 50: return err("Enter how many guests (1 to 50)")
    if m["date"] < date.today().isoformat(): return err("Cannot add guests to a past day")
    run("INSERT INTO guests(date,meal,menu_id,count,note,created) VALUES(?,?,?,?,?,?)",
        (m["date"], m["meal"], m["id"], n, str(b.get("note", ""))[:80], datetime.now().isoformat()))
    audit("guest meals added", f"{n} x {m['name']} on {m['date']} {m['meal']}")
    return jsonify(ok=True)

@app.delete("/api/guests/<int:gid>")
@auth("manager")
def remove_guest(gid):
    run("DELETE FROM guests WHERE id=?", (gid,)); audit("guest meals removed", str(gid)); return jsonify(ok=True)


# ---------- reports + CSV exports ----------
@app.get("/api/report")
@auth("manager")
def report():
    dishes = q("""SELECT m.date,m.meal,m.name,m.veg,
        (SELECT COUNT(*) FROM bookings b WHERE b.menu_id=m.id) booked,
        (SELECT COUNT(*) FROM bookings b WHERE b.menu_id=m.id AND b.status='served') served,
        (SELECT COALESCE(SUM(g.count),0) FROM guests g WHERE g.menu_id=m.id) guests,
        (SELECT ROUND(AVG(rating),1) FROM feedback f WHERE f.menu_id=m.id) avg_rating,
        (SELECT COUNT(*) FROM feedback f WHERE f.menu_id=m.id) votes
        FROM menu m ORDER BY m.date, CASE m.meal WHEN 'breakfast' THEN 1 WHEN 'lunch' THEN 2 ELSE 3 END, m.slot""")
    absent = q("SELECT date, COUNT(*) n FROM absences GROUP BY date")
    comments = q("""SELECT f.rating,f.comment,m.name dish,m.date FROM feedback f JOIN menu m ON m.id=f.menu_id
                    WHERE f.comment<>'' ORDER BY f.created DESC LIMIT 15""")
    return jsonify(dishes=dishes, absent=absent, comments=comments,
                   students=q("SELECT COUNT(*) n FROM users WHERE role='student' AND active=1", one=True)["n"])

@app.get("/api/export/report.csv")
@auth("manager")
def export_report():
    rows = q("""SELECT m.date,m.meal,m.name,CASE m.veg WHEN 1 THEN 'veg' ELSE 'non-veg' END kind,
        (SELECT COUNT(*) FROM bookings b WHERE b.menu_id=m.id) booked,
        (SELECT COUNT(*) FROM bookings b WHERE b.menu_id=m.id AND b.status='served') served,
        (SELECT COALESCE(SUM(g.count),0) FROM guests g WHERE g.menu_id=m.id) guests,
        (SELECT ROUND(AVG(rating),1) FROM feedback f WHERE f.menu_id=m.id) rating,
        (SELECT COUNT(*) FROM feedback f WHERE f.menu_id=m.id) votes
        FROM menu m ORDER BY m.date, CASE m.meal WHEN 'breakfast' THEN 1 WHEN 'lunch' THEN 2 ELSE 3 END, m.slot""")
    audit("export", "dish report")
    return csv_response("dish-report.csv", ["Date", "Meal", "Dish", "Type", "Booked", "Served", "Guest plates", "Avg rating", "Votes"],
                        [[r["date"], r["meal"], r["name"], r["kind"], r["booked"], r["served"], r["guests"], r["rating"] or "", r["votes"]] for r in rows])

@app.get("/api/export/monthly.csv")
@auth("manager")
def export_monthly():
    month = request.args.get("month") or date.today().strftime("%Y-%m")
    if not re.fullmatch(r"\d{4}-\d{2}", month): return err("Month must look like 2026-12")
    like = month + "-%"
    rows = q("""SELECT u.id,u.name,
        COALESCE(SUM(b.meal='breakfast' AND b.status='served'),0) bf, COALESCE(SUM(b.meal='lunch' AND b.status='served'),0) ln,
        COALESCE(SUM(b.meal='dinner' AND b.status='served'),0) dn, COALESCE(SUM(b.status='served'),0) served, COUNT(b.id) booked
        FROM users u LEFT JOIN bookings b ON b.student_id=u.id AND b.date LIKE ?
        WHERE u.role='student' AND u.active=1 GROUP BY u.id ORDER BY u.id""", (like,))
    away = {r["student_id"]: r["n"] for r in q("SELECT student_id, COUNT(*) n FROM absences WHERE date LIKE ? GROUP BY student_id", (like,))}
    audit("export", f"monthly {month}")
    return csv_response(f"meals-{month}.csv", ["Student ID", "Name", "Breakfasts served", "Lunches served", "Dinners served", "Total served", "Total booked", "Days away"],
                        [[r["id"], r["name"], r["bf"], r["ln"], r["dn"], r["served"], r["booked"], away.get(r["id"], 0)] for r in rows])


# ---------- student management ----------
ID_RE = re.compile(r"^[A-Za-z0-9_-]{2,20}$")

def temp_password():
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"  # no look-alike characters
    return "".join(secrets.choice(alphabet) for _ in range(8))

def add_student(uid, name, pw=None):
    uid, name = str(uid).strip().upper(), str(name).strip()[:60]
    if not ID_RE.match(uid): raise ValueError(f"'{uid}' is not a valid ID (2-20 letters, numbers, - or _)")
    if not name: raise ValueError(f"{uid}: name is missing")
    if q("SELECT 1 FROM users WHERE UPPER(id)=?", (uid,), one=True): raise ValueError(f"{uid} already exists")
    pw = (pw or "").strip() or temp_password()
    run("INSERT INTO users(id,name,password,role,must_change,active) VALUES(?,?,?,'student',1,1)", (uid, name, generate_password_hash(pw)))
    return uid, pw

@app.get("/api/users")
@auth("manager")
def list_users():
    return jsonify(q("SELECT id,name,must_change,active FROM users WHERE role='student' ORDER BY id"))

@app.post("/api/users")
@auth("manager")
def create_user():
    b = request.json or {}
    try: uid, pw = add_student(b.get("id", ""), b.get("name", ""), b.get("password"))
    except ValueError as e: return err(str(e))
    audit("student added", uid); return jsonify(id=uid, password=pw)

@app.post("/api/users/import")
@auth("manager")
def import_users():
    text = str((request.json or {}).get("csv", "")).lstrip("\ufeff")
    rows = [r for r in csv.reader(io.StringIO(text)) if r and any(c.strip() for c in r)]
    if rows and rows[0][0].strip().lower().replace(" ", "_") in ("id", "student_id", "studentid"): rows = rows[1:]
    if not rows: return err("The file has no students. Use columns: id, name, password (optional)")
    if len(rows) > 500: return err("Import up to 500 students at a time")
    added, skipped = [], []
    for i, r in enumerate(rows, 1):
        if len(r) < 2: skipped.append(dict(row=i, reason="needs at least id and name")); continue
        try:
            uid, pw = add_student(r[0], r[1], r[2] if len(r) > 2 else None)
            added.append(dict(id=uid, name=r[1].strip()[:60], password=pw))
        except ValueError as e: skipped.append(dict(row=i, reason=str(e)))
    audit("students imported", f"{len(added)} added, {len(skipped)} skipped")
    return jsonify(added=added, skipped=skipped)

@app.post("/api/users/<uid>/reset")
@auth("manager")
def reset_user(uid):
    u = q("SELECT id FROM users WHERE id=? AND role='student'", (uid,), one=True)
    if not u: return err("Student not found", 404)
    pw = temp_password(); run("UPDATE users SET password=?, must_change=1 WHERE id=?", (generate_password_hash(pw), uid))
    audit("password reset", uid); return jsonify(id=uid, password=pw)

@app.post("/api/users/<uid>/active")
@auth("manager")
def set_active(uid):
    u = q("SELECT id FROM users WHERE id=? AND role='student'", (uid,), one=True)
    if not u: return err("Student not found", 404)
    on = 1 if (request.json or {}).get("active") else 0
    run("UPDATE users SET active=? WHERE id=?", (on, uid)); audit("student enabled" if on else "student disabled", uid)
    return jsonify(ok=True)


# ---------- backups + activity log ----------
BACKUP_RE = re.compile(r"^mess-\d{8}-\d{6}\.db$")

def backup_files(): return sorted(os.path.basename(p) for p in glob.glob(os.path.join(BACKUP_DIR, "mess-*.db")))

def make_backup():
    os.makedirs(BACKUP_DIR, exist_ok=True)
    name = f"mess-{datetime.now():%Y%m%d-%H%M%S}.db"
    src, out = sqlite3.connect(DB), sqlite3.connect(os.path.join(BACKUP_DIR, name))
    try: src.backup(out)  # safe even while the app is running
    finally: out.close(); src.close()
    for old in backup_files()[:-BACKUP_KEEP]: os.remove(os.path.join(BACKUP_DIR, old))
    return name

def backup_loop():
    while True:
        try:
            files = backup_files()
            if not files or time.time() - os.path.getmtime(os.path.join(BACKUP_DIR, files[-1])) >= BACKUP_HOURS * 3600:
                app.logger.info("Automatic backup: %s", make_backup())
        except Exception: app.logger.exception("Automatic backup failed")
        time.sleep(600)

@app.get("/api/backups")
@auth("manager")
def list_backups():
    out = []
    for n in reversed(backup_files()):
        p = os.path.join(BACKUP_DIR, n)
        out.append(dict(name=n, kb=round(os.path.getsize(p) / 1024), time=datetime.fromtimestamp(os.path.getmtime(p)).strftime("%Y-%m-%d %H:%M")))
    return jsonify(backups=out, every_hours=BACKUP_HOURS, keep=BACKUP_KEEP)

@app.post("/api/backups")
@auth("manager")
def create_backup():
    n = make_backup(); audit("backup created", n); return jsonify(name=n)

@app.get("/api/backups/<name>")
@auth("manager")
def download_backup(name):
    if not BACKUP_RE.match(name) or name not in backup_files(): return err("Not found", 404)
    audit("backup downloaded", name)
    return send_from_directory(BACKUP_DIR, name, as_attachment=True)

@app.get("/api/audit")
@auth("manager")
def get_audit():
    return jsonify(q("SELECT ts,actor,action,detail FROM audit ORDER BY id DESC LIMIT 100"))


# Make sure tables exist even when started by gunicorn / flask run instead of `python app.py`
init_db()

if __name__ == "__main__":
    host, port = os.getenv("HOST", "0.0.0.0"), int(os.getenv("PORT", "5000"))
    if BACKUP_HOURS > 0: threading.Thread(target=backup_loop, daemon=True).start()
    try:
        from waitress import serve
        app.logger.info("Starting production server on %s:%s", host, port)
        import socket
        try:  # find this computer's address on the Wi-Fi/LAN so phones know what to type
            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); probe.connect(("10.255.255.255", 1)); lan = probe.getsockname()[0]; probe.close()
        except OSError: lan = None
        print("\nHostel Mess is running. Open one of these in your browser:")
        print(f"  This computer : http://localhost:{port}   (admin: http://localhost:{port}/admin)")
        if lan: print(f"  Phones on Wi-Fi: http://{lan}:{port}")
        print("Press Ctrl+C to stop.\n")
        serve(app, host=host, port=port, threads=8)
    except ImportError:
        print("waitress not installed: using Flask's development server (pip install waitress)")
        app.run(host=host, port=port)
