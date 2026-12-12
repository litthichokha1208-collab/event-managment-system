"""EventPass - Full Event Management System (Flask + SQLite)
Run:  pip install flask qrcode   then   python app.py
"""
import base64, csv, io, os, secrets, smtplib, sqlite3
from email.message import EmailMessage
from werkzeug.security import check_password_hash, generate_password_hash
from datetime import datetime, timedelta

import qrcode
import qrcode.image.svg
from flask import Flask, Response, abort, flash, g, redirect, render_template, request, session, url_for
from jinja2 import DictLoader

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "change-this-secret")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "admin123")
# Vercel only allows writing inside /tmp
DB = "/tmp/events.db" if os.environ.get("VERCEL") else "events.db"


# Accessibility options and eco points for each travel choice
ACCESS = ["Wheelchair access", "Sign language interpreter", "Reserved front seats", "Large print", "Quiet area"]
POINTS = {"Walk": 30, "Cycle": 30, "Bus": 20, "Carpool": 15, "Car": 0}
app.jinja_env.globals.update(ACCESS=ACCESS, POINTS=POINTS)


# ---------------- DATABASE ----------------
URL = os.environ.get("DATABASE_URL")


class Row(dict):
    """Lets a Postgres row work like row["name"] and row[0]."""
    def __getitem__(self, key):
        return list(self.values())[key] if isinstance(key, int) else super().__getitem__(key)


def row_maker(cursor):
    names = [c.name for c in cursor.description or []]
    return lambda values: Row(zip(names, values))


class Postgres:
    def __init__(self):
        import psycopg
        self.con = psycopg.connect(URL, autocommit=True, row_factory=row_maker, prepare_threshold=None)

    def execute(self, sql, args=()):
        sql = sql.replace("?", "%s").replace("INTEGER PRIMARY KEY", "SERIAL PRIMARY KEY").replace(" LIKE ", " ILIKE ")
        return self.con.execute(sql, args or None)

    def executescript(self, script):
        for part in script.split(";"):
            if part.strip():
                self.execute(part)

    def commit(self):
        pass  # autocommit is on

    def close(self):
        self.con.close()


def connect():
    if URL:
        return Postgres()
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    return con


def db():
    if "db" not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def close_db(error):
    if "db" in g:
        g.db.close()


def init_db():
    con = connect()
    con.executescript("""
    CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, title TEXT, category TEXT,
        venue TEXT, start TEXT, end TEXT, seats INTEGER, description TEXT);
    CREATE TABLE IF NOT EXISTS regs(id INTEGER PRIMARY KEY, event_id INTEGER, name TEXT,
        email TEXT, phone TEXT, code TEXT UNIQUE, status TEXT, checked INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS organisers(name TEXT PRIMARY KEY, password TEXT);
    CREATE TABLE IF NOT EXISTS news(id INTEGER PRIMARY KEY, event_id INTEGER, message TEXT, posted TEXT);
    """)
    for table, column in [("events", "access"), ("regs", "travel"), ("regs", "needs"), ("events", "owner")]:
        try:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT DEFAULT ''")
        except Exception:
            pass  # column already exists
    if con.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0:
        day = datetime.now().replace(hour=10, minute=0) + timedelta(days=7)
        samples = [("AI Workshop", "Tech", "Lab 1", 0, 40), ("Coding Contest", "Tech", "Lab 2", 1, 2),
                   ("Cultural Night", "Cultural", "Auditorium", 24, 200)]
        for title, category, venue, later, seats in samples:
            start = day + timedelta(hours=later)
            con.execute("INSERT INTO events(title,category,venue,start,end,seats,description) VALUES(?,?,?,?,?,?,?)",
                        (title, category, venue, start.strftime("%Y-%m-%dT%H:%M"),
                         (start + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M"), seats,
                         "Join us for " + title + ". Open to all students."))
        con.execute("UPDATE events SET access='Wheelchair access,Quiet area'")
    con.commit()
    con.close()


def get_event(event_id):
    event = db().execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
    if not event:
        abort(404)
    return event


def count(event_id, status):
    return db().execute("SELECT COUNT(*) FROM regs WHERE event_id=? AND status=?",
                        (event_id, status)).fetchone()[0]


def promote(event_id):
    """Move people from the waitlist into free seats, oldest first."""
    free = get_event(event_id)["seats"] - count(event_id, "confirmed")
    if free > 0:
        db().execute("""UPDATE regs SET status='confirmed' WHERE id IN
            (SELECT id FROM regs WHERE event_id=? AND status='waitlist' ORDER BY id LIMIT ?)""",
                     (event_id, free))
        db().commit()


# ---------------- SECURITY ----------------
@app.before_request
def check_form_token():
    session.setdefault("token", secrets.token_hex(16))
    if request.method == "POST" and request.form.get("token") != session["token"]:
        abort(400)


def owns(event_id):
    org = session.get("org")  # empty means main admin
    return not org or get_event(event_id)["owner"] == org


@app.before_request
def protect_events():
    event_id = (request.view_args or {}).get("event_id")
    if request.path.startswith("/admin/") and session.get("admin") and event_id and not owns(event_id):
        abort(403)


def require_admin():
    if not session.get("admin"):
        abort(redirect(url_for("login")))


@app.template_filter("nice")
def nice(value):
    return datetime.strptime(value, "%Y-%m-%dT%H:%M").strftime("%d %b %Y, %I:%M %p")


@app.template_filter("countdown")
def countdown(value):
    days = (datetime.strptime(value, "%Y-%m-%dT%H:%M").date() - datetime.now().date()).days
    return "today" if days == 0 else f"in {days} days" if days > 0 else "finished"


# ---------------- PARTICIPANT SIDE ----------------
@app.route("/")
def home():
    q = request.args.get("q", "").strip()
    events = db().execute("""SELECT * FROM events WHERE title LIKE ? OR category LIKE ?
                             ORDER BY start""", (f"%{q}%", f"%{q}%")).fetchall()
    left = {e["id"]: max(e["seats"] - count(e["id"], "confirmed"), 0) for e in events}
    saved = db().execute("SELECT COUNT(*) FROM regs WHERE status='confirmed'").fetchone()[0]
    return render_template("home.html", events=events, left=left, q=q, saved=saved)


@app.route("/event/<int:event_id>", methods=["GET", "POST"])
def event_page(event_id):
    event = get_event(event_id)
    if request.method == "POST":
        name = request.form["name"].strip()
        email = request.form["email"].strip().lower()
        phone = request.form["phone"].strip()
        mine = db().execute("""SELECT events.* FROM regs JOIN events ON events.id=regs.event_id
                               WHERE regs.email=?""", (email,)).fetchall()
        clash = [e for e in mine if e["id"] != event_id
                 and e["start"] < event["end"] and event["start"] < e["end"]]
        if not name or not email:
            flash("Enter your name and email.")
        elif any(e["id"] == event_id for e in mine):
            flash("This email is already registered for this event.")
        elif clash:
            flash(f"Time clash: you are already registered for {clash[0]['title']} at this time.")
        else:
            status = "confirmed" if count(event_id, "confirmed") < event["seats"] else "waitlist"
            code = secrets.token_hex(4).upper()
            db().execute("INSERT INTO regs(event_id,name,email,phone,code,status) VALUES(?,?,?,?,?,?)",
                         (event_id, name, email, phone, code, status))
            db().execute("UPDATE regs SET travel=?, needs=? WHERE code=?",
                         (request.form.get("travel", ""), ",".join(request.form.getlist("needs")), code))
            db().commit()
            session["codes"] = session.get("codes", []) + [code]
            return redirect(url_for("ticket", code=code))
    updates = db().execute("SELECT * FROM news WHERE event_id=? ORDER BY id DESC", (event_id,)).fetchall()
    left = max(event["seats"] - count(event_id, "confirmed"), 0)
    return render_template("event.html", e=event, left=left, updates=updates)


def find_reg(code):
    return db().execute("""SELECT regs.*, events.title, events.venue, events.start FROM regs
        JOIN events ON events.id=regs.event_id WHERE code=?""", (code.strip().upper(),)).fetchone()


@app.route("/ticket/<code>")
def ticket(code):
    reg = find_reg(code)
    if not reg:
        abort(404)
    image = qrcode.make(url_for("checkin", code=reg["code"], _external=True),
                        image_factory=qrcode.image.svg.SvgPathImage)
    buffer = io.BytesIO()
    image.save(buffer)
    qr = base64.b64encode(buffer.getvalue()).decode()
    updates = db().execute("SELECT * FROM news WHERE event_id=? ORDER BY id DESC",
                           (reg["event_id"],)).fetchall()
    return render_template("ticket.html", r=reg, qr=qr, updates=updates)


@app.route("/calendar/<code>")
def calendar(code):
    reg = find_reg(code)
    if not reg:
        abort(404)
    start = datetime.strptime(reg["start"], "%Y-%m-%dT%H:%M").strftime("%Y%m%dT%H%M00")
    clean = lambda text: " ".join(text.split()).replace(",", " ").replace(";", " ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//EventPass//EN", "BEGIN:VEVENT",
             "UID:" + reg["code"] + "@eventpass", "DTSTAMP:" + start, "DTSTART:" + start,
             "SUMMARY:" + clean(reg["title"]), "LOCATION:" + clean(reg["venue"]),
             "END:VEVENT", "END:VCALENDAR"]
    return Response("\r\n".join(lines), mimetype="text/calendar",
                    headers={"Content-Disposition": "attachment; filename=event.ics"})


@app.route("/certificate/<code>")
def certificate(code):
    reg = find_reg(code)
    if not reg or not reg["checked"]:
        abort(404)
    return render_template("certificate.html", r=reg)


@app.route("/my", methods=["GET", "POST"])
def my_tickets():
    if request.method == "POST":
        reg = find_reg(request.form["code"])
        if reg:
            return redirect(url_for("ticket", code=reg["code"]))
        flash("No ticket found with that code.")
    tickets = [r for r in map(find_reg, session.get("codes", [])) if r]
    points = sum(POINTS.get(t["travel"], 0) for t in tickets if t["checked"])
    level = "Tree" if points >= 60 else "Sapling" if points >= 20 else "Seed"
    return render_template("my.html", tickets=tickets, points=points, level=level)


@app.post("/cancel/<code>")
def cancel(code):
    reg = find_reg(code)
    if reg:
        db().execute("DELETE FROM regs WHERE id=?", (reg["id"],))
        db().commit()
        promote(reg["event_id"])
        flash("Registration cancelled.")
    return redirect(url_for("my_tickets"))


# ---------------- ORGANISER SIDE ----------------
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        name = request.form["username"].strip().lower()
        password = request.form["password"]
        user = db().execute("SELECT * FROM organisers WHERE name=?", (name,)).fetchone()
        ok = not name and password == ADMIN_PASSWORD
        if request.form.get("action") == "signup":
            if name and len(password) >= 6 and not user:
                db().execute("INSERT INTO organisers VALUES(?,?)", (name, generate_password_hash(password)))
                db().commit()
                ok = True
        elif user:
            ok = check_password_hash(user["password"], password)
        if ok:
            session["admin"], session["org"] = True, name
            return redirect(url_for("admin"))
        flash("Login failed. New accounts need an unused name and 6+ character password.")
    return render_template("login.html")


@app.post("/logout")
def logout():
    session.pop("admin", None)
    session.pop("org", None)
    return redirect(url_for("home"))


@app.route("/admin")
def admin():
    require_admin()
    events = db().execute("SELECT * FROM events ORDER BY start").fetchall()
    events = [e for e in events if owns(e["id"])]
    stats = {}
    for e in events:
        present = db().execute("SELECT COUNT(*) FROM regs WHERE event_id=? AND checked=1", (e["id"],)).fetchone()[0]
        confirmed = count(e["id"], "confirmed")
        stats[e["id"]] = (confirmed, count(e["id"], "waitlist"), present,
                          min(100, confirmed * 100 // e["seats"]))
    needs = {}
    for e in events:
        rows = db().execute("SELECT needs FROM regs WHERE event_id=?", (e["id"],)).fetchall()
        picked = [n for r in rows for n in (r["needs"] or "").split(",") if n]
        needs[e["id"]] = {n: picked.count(n) for n in set(picked)}
    return render_template("admin.html", events=events, stats=stats, needs=needs)


@app.route("/admin/new", methods=["GET", "POST"])
@app.route("/admin/edit/<int:event_id>", methods=["GET", "POST"])
def edit_event(event_id=None):
    require_admin()
    event = get_event(event_id) if event_id else {}
    chosen = (request.form.getlist("access") if request.method == "POST"
              else (event["access"] or "").split(",") if event_id else [])
    if request.method == "POST":
        fields = ["title", "category", "venue", "start", "end", "seats", "description"]
        values = [request.form[f].strip() for f in fields]
        if not all(values) or not values[5].isdigit() or int(values[5]) < 1 or values[4] <= values[3]:
            flash("Fill every field. Seats must be 1 or more and the end must be after the start.")
            return render_template("form.html", e=request.form, chosen=chosen)
        if event_id:
            sets = ",".join(f + "=?" for f in fields)
            db().execute(f"UPDATE events SET {sets} WHERE id=?", values + [event_id])
            db().commit()
            promote(event_id)
        else:
            event_id = db().execute(f"INSERT INTO events({','.join(fields)}) VALUES(?,?,?,?,?,?,?) RETURNING id", values).fetchone()[0]
            db().execute("UPDATE events SET owner=? WHERE id=?", (session.get("org", ""), event_id))
        db().execute("UPDATE events SET access=? WHERE id=?", (",".join(chosen), event_id))
        db().commit()
        flash("Event saved and published.")
        return redirect(url_for("admin"))
    return render_template("form.html", e=event, chosen=chosen)


@app.post("/admin/delete/<int:event_id>")
def delete_event(event_id):
    require_admin()
    for table, column in [("regs", "event_id"), ("news", "event_id"), ("events", "id")]:
        db().execute(f"DELETE FROM {table} WHERE {column}=?", (event_id,))
    db().commit()
    return redirect(url_for("admin"))


@app.route("/admin/people/<int:event_id>", methods=["GET", "POST"])
def people(event_id):
    require_admin()
    event = get_event(event_id)
    if request.method == "POST":
        message = request.form["message"].strip()
        if message:
            db().execute("INSERT INTO news(event_id,message,posted) VALUES(?,?,?)",
                         (event_id, message, datetime.now().strftime("%d %b")))
            db().commit()
            flash("Update posted.")
    regs = db().execute("SELECT * FROM regs WHERE event_id=? ORDER BY id", (event_id,)).fetchall()
    return render_template("people.html", e=event, regs=regs)


@app.post("/admin/remove/<code>")
def remove(code):
    require_admin()
    reg = find_reg(code)
    if not reg:
        abort(404)
    if not owns(reg["event_id"]):
        abort(403)
    db().execute("DELETE FROM regs WHERE id=?", (reg["id"],))
    db().commit()
    promote(reg["event_id"])
    return redirect(url_for("people", event_id=reg["event_id"]))


@app.post("/admin/draw/<int:event_id>")
def lucky_draw(event_id):
    require_admin()
    winner = db().execute("SELECT name FROM regs WHERE event_id=? AND checked=1 ORDER BY RANDOM() LIMIT 1",
                          (event_id,)).fetchone()
    flash(f"\U0001F389 Lucky winner: {winner['name']}" if winner else "Check in at least one person first.")
    return redirect(url_for("admin"))


@app.post("/admin/remind/<int:event_id>")
def remind(event_id):
    require_admin()
    sender, key = os.environ.get("SMTP_USER"), os.environ.get("SMTP_PASSWORD")
    if not sender or not key:
        flash("Email is not set up. Add SMTP_USER and SMTP_PASSWORD.")
        return redirect(url_for("admin"))
    event = get_event(event_id)
    people = db().execute("SELECT name, email FROM regs WHERE event_id=? AND status='confirmed'", (event_id,)).fetchall()
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=8) as server:
            server.login(sender, key)
            for person in people:
                mail = EmailMessage()
                mail["From"], mail["To"] = sender, person["email"]
                mail["Subject"] = "Reminder: " + " ".join(event["title"].split())
                mail.set_content(f"Hello {person['name']},\n{event['title']} is on {nice(event['start'])} at {event['venue']}.")
                server.send_message(mail)
        flash(f"Reminder sent to {len(people)} people.")
    except Exception:
        flash("Could not send email. Check the Gmail app password.")
    return redirect(url_for("admin"))


@app.route("/admin/csv/<int:event_id>")
def export_csv(event_id):
    require_admin()
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Name", "Email", "Phone", "Code", "Status", "Present"])
    for r in db().execute("SELECT * FROM regs WHERE event_id=?", (event_id,)):
        row = [r["name"], r["email"], r["phone"], r["code"], r["status"], "Yes" if r["checked"] else "No"]
        # stop Excel from running typed text as a formula
        writer.writerow(["'" + v if v.startswith(("=", "+", "-", "@")) else v for v in row])
    return Response(out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=participants.csv"})


@app.route("/checkin", methods=["GET", "POST"])
@app.route("/checkin/<code>", methods=["GET", "POST"])
def checkin(code=""):
    require_admin()
    if request.method == "POST":
        reg = find_reg(request.form["code"])
        if not reg:
            flash("Invalid ticket.")
        elif not owns(reg["event_id"]):
            flash("This ticket belongs to another organiser.")
        elif reg["status"] != "confirmed":
            flash(f"{reg['name']} is on the waitlist. Entry not allowed.")
        elif reg["checked"]:
            flash(f"{reg['name']} has already checked in.")
        else:
            db().execute("UPDATE regs SET checked=1 WHERE id=?", (reg["id"],))
            db().commit()
            flash(f"Welcome {reg['name']}! Checked in for {reg['title']}.")
        return redirect(url_for("checkin"))
    return render_template("checkin.html", code=code)


HINDI = {"Events": "कार्यक्रम", "My tickets": "मेरे टिकट", "Organiser login": "आयोजक लॉगिन",
         "Find your next event": "अपना अगला कार्यक्रम खोजें", "View and register": "देखें और पंजीकरण करें",
         "Go paperless. Every ticket is digital.": "कागज़ छोड़ें। हर टिकट डिजिटल है।",
         "Register": "पंजीकरण करें", "Cancel registration": "पंजीकरण रद्द करें"}
app.jinja_env.globals["t"] = lambda text: HINDI.get(text, text) if session.get("hindi") else text


@app.route("/language")
def language():
    session["hindi"] = not session.get("hindi")
    return redirect(url_for("home"))


# ---------------- PAGES (HTML) ----------------
TOKEN = '<input type="hidden" name="token" value="{{ session.token }}">'
PAGES = {
"base.html": """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>EventPass</title>
<style>
:root{--bg:#07170f;--card:#0f2a1d;--card2:#143625;--ink:#ecfff2;--muted:#a3cab3;--main:#15804e;--main2:#1ea364;--leaf:#a6ff4d;--soft:#1a422d;--border:#26593e;--danger:#b91c1c;--warn:#f59e0b}
body.contrast{--bg:#000;--card:#000;--card2:#111;--ink:#fff;--muted:#fff;--main:#006633;--main2:#008040;--leaf:#ffe600;--soft:#222;--border:#ffe600;--danger:#c81e1e;--warn:#ffe600}
*{box-sizing:border-box}
body{margin:0;background:radial-gradient(circle at top,#0d2e1e 0%,var(--bg) 55%);color:var(--ink);font:1rem/1.6 system-ui,-apple-system,Segoe UI,sans-serif;min-height:100vh}
body.contrast{background:#000}
html.big{font-size:125%}
.skip{position:absolute;left:-9999px;background:var(--leaf);color:#000;padding:8px 14px;border-radius:8px;font-weight:700}
.skip:focus{left:12px;top:12px;z-index:50}
nav{position:sticky;top:0;z-index:20;background:rgba(12,56,35,.94);backdrop-filter:blur(10px);border-bottom:1px solid var(--border);padding:12px 5%;display:flex;gap:10px;flex-wrap:wrap;align-items:center}
body.contrast nav{background:var(--main)}
nav a{color:#fff;text-decoration:none;padding:6px 12px;border-radius:99px;font-weight:500;transition:background .15s}
nav a:hover{background:rgba(255,255,255,.14)}
nav a:first-child{font-weight:800;font-size:1.25rem;margin-right:auto;padding-left:0;background:none;letter-spacing:-.02em}
nav button{border:1px solid rgba(255,255,255,.45);background:rgba(255,255,255,.1);color:#fff;margin:0;padding:5px 12px;border-radius:99px;font-size:.9rem}
main{max-width:960px;margin:auto;padding:24px 18px 56px}
h1,h2,h3{line-height:1.25;margin:0 0 10px}
.muted{color:var(--muted)}
.hero{background:linear-gradient(125deg,#0b6b45 0%,#0b5563 55%,#352770 100%);color:#fff;border:1px solid rgba(166,255,77,.35);border-radius:26px;padding:34px;margin-bottom:24px;box-shadow:0 16px 40px rgba(0,0,0,.45)}
.hero h1{font-size:2.2rem;letter-spacing:-.02em;margin-bottom:10px}
.hero .stat-line{font-size:1.05rem;margin:0 0 18px;opacity:.95}
.hero b{color:var(--leaf);font-size:1.4rem}
.actions{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(275px,1fr));gap:16px}
.kpi-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:16px}
.kpi{background:var(--card);border:1px solid var(--border);border-radius:16px;padding:16px;text-align:center}
.kpi b{display:block;font-size:1.8rem;color:var(--leaf);line-height:1.2}
.card{background:var(--card);border:1px solid var(--border);border-left:6px solid var(--leaf);border-radius:18px;padding:20px;margin:14px 0;overflow-x:auto;box-shadow:0 10px 26px rgba(0,0,0,.35);transition:transform .18s,border-color .18s}
.grid .card{margin:0;display:flex;flex-direction:column;justify-content:space-between}
.card:hover{transform:translateY(-2px);border-color:var(--leaf)}
.row-between{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}
.pill{display:inline-block;padding:3px 10px;border-radius:99px;font-size:.82rem;font-weight:700;background:var(--soft);color:var(--leaf);border:1px solid var(--border)}
.pill-yes{background:#124d2c;color:#b8ff85;border-color:#2e8555}
.pill-no{background:#332613;color:#fcd34d;border-color:#92400e}
.pill-warn{background:#451a03;color:#fde68a;border-color:#d97706}
.access-row{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:8px 0;border-bottom:1px solid var(--soft)}
.access-row:last-child{border-bottom:0}
.search-bar{display:flex;gap:10px;flex-wrap:wrap;margin:12px 0 18px}
.search-bar input{flex:1;min-width:210px;margin:0}
label{display:block;font-weight:600;margin-top:8px}
label.check{display:flex;align-items:center;gap:9px;font-weight:400;margin:6px 0;cursor:pointer}
input,textarea,select{width:100%;padding:11px 13px;margin:5px 0 8px;border:1px solid var(--border);border-radius:12px;font:inherit;background:var(--card2);color:var(--ink)}
input[type=checkbox]{width:auto;margin:0;accent-color:var(--leaf)}
button,.btn{background:var(--main);color:#fff;border:1px solid transparent;border-radius:99px;padding:9px 18px;font:inherit;font-weight:600;cursor:pointer;text-decoration:none;display:inline-block;margin:4px 0;transition:background .15s,box-shadow .15s}
button:hover,.btn:hover{background:var(--main2);box-shadow:0 0 14px rgba(166,255,77,.35)}
.btn-outline{background:transparent;border:1px solid var(--leaf);color:var(--ink)}
.btn-outline:hover{background:rgba(166,255,77,.14)}
.btn-danger{background:var(--danger)}
.btn-danger:hover{background:#dc2626;box-shadow:0 0 14px rgba(220,38,38,.4)}
:focus-visible{outline:3px solid #ff9800;outline-offset:2px}
a{color:inherit}
img{max-width:100%;background:#fff;border-radius:12px;padding:10px}
table{width:100%;border-collapse:collapse}
td,th{padding:10px 8px;border-bottom:1px solid var(--soft);text-align:left}
th{color:var(--muted);font-size:.9rem}
.flash{background:var(--soft);border-left:5px solid var(--leaf);border-radius:12px;padding:12px 16px;margin:10px 0;font-weight:500}
form.inline{display:inline}
.bar{background:var(--soft);border-radius:99px;overflow:hidden;margin:10px 0}
.bar div{background:linear-gradient(90deg,var(--main2),var(--leaf));height:11px;border-radius:99px}
.code-box{background:var(--card2);border:1px dashed var(--leaf);border-radius:12px;padding:10px 14px;display:inline-block;font-family:ui-monospace,monospace;font-size:1.15rem;letter-spacing:.08em}
@media(max-width:640px){.hero{padding:22px;border-radius:18px}.hero h1{font-size:1.65rem}main{padding:16px 12px 40px}}
@media(prefers-reduced-motion:reduce){.card,nav a,button,.btn{transition:none}.card:hover{transform:none}}
@media print{body{background:#fff;--bg:#fff;--card:#fff;--ink:#000} .card{box-shadow:none;border:2px solid #1b5e3a} nav,.no-print{display:none}}
</style></head><body>
<a class="skip" href="#main">Skip to content</a>
<nav><a href="/">🌿 EventPass</a>{% if session.admin %}<a href="/admin">Dashboard</a><a href="/admin/new">Create event</a>
<a href="/checkin">Check-in</a><a href="/">View site</a>
{% else %}<a href="/">{{ t('Events') }}</a><a href="/my">{{ t('My tickets') }}</a><a href="/login">{{ t('Organiser login') }}</a>{% endif %}
<a href="/language">हिन्दी / English</a>
<button type="button" onclick="document.documentElement.classList.toggle('big')">Text size</button>
<button type="button" onclick="document.body.classList.toggle('contrast')">Contrast</button></nav>
<main id="main">{% for m in get_flashed_messages() %}<p class="flash" role="status">{{ m }}</p>{% endfor %}
{% block body %}{% endblock %}</main></body></html>""",

"home.html": """{% extends "base.html" %}{% block body %}
<div class="hero">
  <span class="pill" style="margin-bottom:12px">Eco-Friendly Digital Passes</span>
  <h1>{{ t('Go paperless. Every ticket is digital.') }}</h1>
  <p class="stat-line"><b>{{ saved }}</b> paper tickets saved so far</p>
  <div class="actions">
    <a class="btn" href="#events">I am a participant</a>
    <a class="btn btn-outline" href="/admin">I am an organiser</a>
  </div>
</div>
<h2 id="events">{{ t('Find your next event') }}</h2>
<form class="search-bar">
  <input name="q" value="{{ q }}" aria-label="Search events" placeholder="Search by name or category, then press Enter">
  <button>Search</button>
  {% if q %}<a class="btn btn-outline" href="/">Clear</a>{% endif %}
</form>
<div class="grid">
{% for e in events %}<div class="card">
  <div>
    <div class="row-between" style="margin-bottom:10px">
      <span class="pill">{{ e.category }}</span>
      <span class="muted">{{ e.start|countdown }}</span>
    </div>
    <h2>{{ e.title }}</h2>
    <p class="muted">{{ e.venue }}<br>{{ e.start|nice }}</p>
  </div>
  <div>
    <p style="margin:8px 0 12px">
      <span class="pill {{ 'pill-yes' if left[e.id] else 'pill-no' }}">
        {{ left[e.id] ~ ' seats left' if left[e.id] else 'Full, waitlist open' }}
      </span>
    </p>
    <a class="btn" href="/event/{{ e.id }}">{{ t('View and register') }}</a>
  </div>
</div>
{% else %}<div class="card"><p>No events found.</p></div>{% endfor %}
</div>{% endblock %}""",

"event.html": """{% extends "base.html" %}{% block body %}
<div class="card">
  <div class="row-between" style="margin-bottom:8px">
    <span class="pill">{{ e.category }}</span>
    <span class="pill {{ 'pill-yes' if left else 'pill-no' }}">{{ left ~ ' seats left' if left else 'Waitlist open' }}</span>
  </div>
  <h1>{{ e.title }}</h1>
  <p class="muted">{{ e.venue }} &bull; {{ e.start|nice }} to {{ e.end|nice }}</p>
  <p>{{ e.description }}</p>
  <div class="actions">
    <a class="btn btn-outline" href="https://wa.me/?text={{ (e.title ~ ' ' ~ request.url)|urlencode }}">Share on WhatsApp</a>
  </div>
</div>
{% for u in updates %}<p class="flash"><b>Update ({{ u.posted }}):</b> {{ u.message }}</p>{% endfor %}
<div class="grid">
  <div class="card">
    <h3>Access Match</h3>
    <p class="muted" style="margin-top:0">Check what this event provides before registering:</p>
    {% for a in ACCESS %}
    <div class="access-row">
      <span>{{ a }}</span>
      <span class="pill {{ 'pill-yes' if a in (e.access or '') else 'pill-no' }}">{{ 'Available' if a in (e.access or '') else 'Not available' }}</span>
    </div>
    {% endfor %}
  </div>
  <div class="card">
    <h3>{{ 'Register (' ~ left ~ ' seats left)' if left else 'Join the waitlist' }}</h3>
    <form method="post">""" + TOKEN + """
      <label for="reg-name">Full name</label>
      <input id="reg-name" name="name" placeholder="Full name" required>
      <label for="reg-email">Email</label>
      <input id="reg-email" name="email" type="email" placeholder="Email" required>
      <label for="reg-phone">Phone</label>
      <input id="reg-phone" name="phone" placeholder="Phone">
      <label for="reg-travel">How will you travel?</label>
      <select id="reg-travel" name="travel">{% for t, p in POINTS.items() %}<option value="{{ t }}">{{ t }} (+{{ p }} eco points)</option>{% endfor %}</select>
      <p style="margin:12px 0 4px"><b>Do you need any of these? (optional)</b></p>
      {% for a in ACCESS %}<label class="check"><input type="checkbox" name="needs" value="{{ a }}"> {{ a }}</label>{% endfor %}
      <button style="margin-top:12px;width:100%">{{ t('Register') }}</button>
    </form>
  </div>
</div>{% endblock %}""",

"ticket.html": """{% extends "base.html" %}{% block body %}
<div class="card" style="max-width:560px;margin:auto">
  <div class="row-between">
    <span class="pill {{ 'pill-yes' if r.status == 'confirmed' else 'pill-no' }}">{{ r.status|title }}{% if r.checked %} &bull; Checked in{% endif %}</span>
    <span class="pill">+{{ POINTS.get(r.travel, 0) }} eco points</span>
  </div>
  <h1 style="margin-top:12px">{{ r.title }}</h1>
  <p class="muted">{{ r.name }} &bull; {{ r.venue }}<br>{{ r.start|nice }}</p>
  {% if r.status == 'confirmed' %}
  <div style="text-align:center;margin:16px 0">
    <img width="210" alt="Ticket QR code" src="data:image/svg+xml;base64,{{ qr }}">
  </div>
  {% endif %}
  <p>Ticket code: <span class="code-box">{{ r.code }}</span></p>
  <p class="muted">Travel choice: <b>{{ r.travel or 'Not given' }}</b></p>
  <div class="actions">
    <a class="btn" href="/calendar/{{ r.code }}">Add to calendar</a>
    {% if r.checked %}<a class="btn btn-outline" href="/certificate/{{ r.code }}">Get certificate</a>{% endif %}
    <form class="inline" method="post" action="/cancel/{{ r.code }}">""" + TOKEN + """<button class="btn-danger">{{ t('Cancel registration') }}</button></form>
  </div>
</div>
{% for u in updates %}<p class="flash"><b>Update ({{ u.posted }}):</b> {{ u.message }}</p>{% endfor %}{% endblock %}""",

"my.html": """{% extends "base.html" %}{% block body %}<h1>My tickets</h1>
<div class="hero">
  <h2>Eco passport: {{ {'Seed':'🌰','Sapling':'🌱','Tree':'🌳'}[level] }} {{ level }}</h2>
  <p style="margin:6px 0">{{ points }} eco points from events you attended. Sapling at 20, Tree at 60.</p>
  <div class="bar"><div style="width:{{ [100, (points * 100 // 60)]|min }}%"></div></div>
</div>
<div class="grid">
{% for t in tickets %}<div class="card">
  <div>
    <span class="pill {{ 'pill-yes' if t.status == 'confirmed' else 'pill-no' }}">{{ t.status|title }}</span>
    <h3 style="margin-top:10px">{{ t.title }}</h3>
    <p class="muted">{{ t.venue }} &bull; {{ t.start|nice }}</p>
  </div>
  <a class="btn" href="/ticket/{{ t.code }}">Open ticket ({{ t.code }})</a>
</div>
{% else %}<div class="card"><p>No tickets in this browser yet.</p></div>{% endfor %}
</div>
<div class="card">
  <h3>Find a ticket by code</h3>
  <form method="post" class="search-bar" style="margin-bottom:0">""" + TOKEN + """
    <input id="find-code" name="code" aria-label="Ticket code" placeholder="Enter ticket code" required>
    <button>Find ticket</button>
  </form>
</div>{% endblock %}""",

"login.html": """{% extends "base.html" %}{% block body %}
<div class="card" style="max-width:480px;margin:24px auto">
  <h1>Organiser login</h1>
  <p class="muted">Leave organiser name empty for main admin, or enter your name to sign in or create an account.</p>
  <form method="post">""" + TOKEN + """
    <label for="org-user">Organiser name</label>
    <input id="org-user" name="username" placeholder="Organiser name (leave empty for main admin)">
    <label for="org-pass">Password</label>
    <input id="org-pass" type="password" name="password" placeholder="Password" required>
    <div class="actions" style="margin-top:10px">
      <button>Log in</button>
      <button class="btn-outline" name="action" value="signup">Create account</button>
    </div>
  </form>
</div>{% endblock %}""",

"admin.html": """{% extends "base.html" %}{% block body %}
<div class="row-between" style="margin-bottom:14px">
  <h1>Organiser dashboard</h1>
  <div class="actions">
    <a class="btn" href="/admin/new">+ Create event</a>
    <form class="inline" method="post" action="/logout">""" + TOKEN + """<button class="btn-outline">Log out</button></form>
  </div>
</div>
<div class="kpi-grid">
  <div class="kpi"><b>{{ events|length }}</b><span>Events</span></div>
  <div class="kpi"><b>{{ stats.values()|sum(attribute='0') }}</b><span>Confirmed</span></div>
  <div class="kpi"><b>{{ stats.values()|sum(attribute='1') }}</b><span>Waiting</span></div>
  <div class="kpi"><b>{{ stats.values()|sum(attribute='2') }}</b><span>Attended</span></div>
</div>
{% for e in events %}{% set s = stats[e.id] %}<div class="card">
  <div class="row-between">
    <h3 style="margin:0">{{ e.title }}</h3>
    <span class="pill">{{ e.category }} &bull; {{ e.start|nice }}</span>
  </div>
  <p class="muted" style="margin:8px 0 4px">Confirmed {{ s[0] }} of {{ e.seats }} &bull; Waitlist {{ s[1] }} &bull; Present {{ s[2] }}</p>
  <div class="bar"><div style="width:{{ s[3] }}%"></div></div>
  {% if needs[e.id] %}
  <div style="margin:10px 0">
    {% for n, total in needs[e.id].items() %}
    <div class="access-row">
      <span>{{ n }}: <b>{{ total }}</b> requested</span>
      {% if n not in (e.access or '') %}<span class="pill pill-warn">Not arranged yet</span>{% else %}<span class="pill pill-yes">Offered</span>{% endif %}
    </div>
    {% endfor %}
  </div>
  {% endif %}
  <div class="actions" style="margin-top:10px">
    <a class="btn" href="/admin/people/{{ e.id }}">Participants &amp; updates</a>
    <a class="btn btn-outline" href="/admin/edit/{{ e.id }}">Edit</a>
    <form class="inline" method="post" action="/admin/draw/{{ e.id }}">""" + TOKEN + """<button class="btn-outline">Lucky draw</button></form>
    <form class="inline" method="post" action="/admin/remind/{{ e.id }}">""" + TOKEN + """<button class="btn-outline">Email reminder</button></form>
    <form class="inline" method="post" action="/admin/delete/{{ e.id }}">""" + TOKEN + """<label class="check" style="display:inline-flex;margin:0 6px">
      <input type="checkbox" required> confirm</label> <button class="btn-danger">Delete</button></form>
  </div>
</div>{% else %}<div class="card"><p>No events yet. Click <b>+ Create event</b> to publish your first one.</p></div>{% endfor %}{% endblock %}""",

"form.html": """{% extends "base.html" %}{% block body %}
<div class="card" style="max-width:660px;margin:auto">
  <h1>Event details</h1>
  <form method="post">""" + TOKEN + """
    <label for="f-title">Title</label>
    <input id="f-title" name="title" placeholder="Title" value="{{ e.title }}" required>
    <div class="grid">
      <div><label for="f-cat">Category</label><input id="f-cat" name="category" placeholder="Category" value="{{ e.category }}" required></div>
      <div><label for="f-venue">Venue</label><input id="f-venue" name="venue" placeholder="Venue" value="{{ e.venue }}" required></div>
    </div>
    <div class="grid">
      <div><label for="f-start">Starts</label><input id="f-start" type="datetime-local" name="start" value="{{ e.start }}" required></div>
      <div><label for="f-end">Ends</label><input id="f-end" type="datetime-local" name="end" value="{{ e.end }}" required></div>
    </div>
    <label for="f-seats">Total seats</label>
    <input id="f-seats" type="number" min="1" name="seats" placeholder="Total seats" value="{{ e.seats }}" required>
    <label for="f-desc">Description</label>
    <textarea id="f-desc" name="description" rows="3" placeholder="Description" required>{{ e.description }}</textarea>
    <p style="margin:12px 0 4px"><b>Accessibility offered</b></p>
    {% for a in ACCESS %}<label class="check"><input type="checkbox" name="access" value="{{ a }}" {% if a in chosen %}checked{% endif %}> {{ a }}</label>{% endfor %}
    <button style="margin-top:12px">Publish event</button>
  </form>
</div>{% endblock %}""",

"people.html": """{% extends "base.html" %}{% block body %}
<div class="row-between">
  <h1>{{ e.title }}</h1>
  <a class="btn btn-outline" href="/admin/csv/{{ e.id }}">Download CSV</a>
</div>
<div class="card">
  <form method="post" class="search-bar" style="margin:0">""" + TOKEN + """
    <input id="news-msg" name="message" aria-label="Update message" placeholder="Write an update for participants" required>
    <button>Post update</button>
  </form>
</div>
<div class="card"><table><tr><th>Name</th><th>Email</th><th>Code</th><th>Status</th><th></th></tr>
{% for r in regs %}<tr><td>{{ r.name }}<br><span class="muted">{{ r.phone }}</span></td><td>{{ r.email }}</td><td><span class="pill">{{ r.code }}</span></td>
<td><span class="pill {{ 'pill-yes' if r.checked or r.status == 'confirmed' else 'pill-no' }}">{{ 'present' if r.checked else r.status }}</span></td>
<td><form method="post" action="/admin/remove/{{ r.code }}">""" + TOKEN + """
<button class="btn-danger">Remove</button></form></td></tr>{% endfor %}</table></div>{% endblock %}""",

"certificate.html": """{% extends "base.html" %}{% block body %}
<div class="card" style="text-align:center;padding:52px 28px;border:3px double var(--leaf)">
  <span class="pill">Official Attendance Record</span>
  <h1 style="margin-top:14px">Certificate of participation</h1>
  <p class="muted">This is to certify that</p>
  <h2 style="font-size:1.9rem;color:var(--leaf)">{{ r.name }}</h2>
  <p>attended <b>{{ r.title }}</b><br>{{ r.start|nice }} at {{ r.venue }}</p>
  <p class="muted" style="margin-top:18px">Certificate ID: <span class="code-box">{{ r.code }}</span></p>
</div>
<div class="no-print" style="text-align:center;margin-top:12px">
  <button onclick="window.print()">Print or save as PDF</button>
</div>{% endblock %}""",

"checkin.html": """{% extends "base.html" %}{% block body %}
<div class="card" style="max-width:460px;margin:24px auto">
  <h1>Gate check-in</h1>
  <form method="post" action="/checkin">""" + TOKEN + """
    <label for="checkin-code">Ticket code</label>
    <input id="checkin-code" name="code" value="{{ code }}" placeholder="Ticket code" required autofocus>
    <button style="width:100%;margin-top:8px">Check in</button>
  </form>
</div>{% endblock %}""",
}
app.jinja_loader = DictLoader(PAGES)

init_db()

if __name__ == "__main__":
    app.run(debug=True)
