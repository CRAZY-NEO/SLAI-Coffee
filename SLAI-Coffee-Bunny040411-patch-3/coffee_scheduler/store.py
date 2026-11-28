"""SQLite storage for one local store. Times in business tables use Shanghai wall time."""
import json
import math
import sqlite3
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone, timedelta

CHAT = "coffee-shanghai"
MANAGER_CHAT = "coffee-manager"
TZ = timezone(timedelta(hours=8))
CLOCK = "2026-11-27T20:00:00+08:00"
START = "2026-11-28T07:00"
END = "2026-11-28T11:00"
WEEK = "2026-11-23"
LABEL = "11 月 28 日（周六）07:00–11:00"
STORE = "上海梧桐店"
LEAD = "持证资深咖啡师"
PART = "兼职"
LATER_WINDOWS = (
    ("2026-11-28T17:00", "2026-11-28T21:00"),
    ("2026-11-29T07:00", "2026-11-29T11:00"),
    ("2026-11-29T13:00", "2026-11-29T17:00"),
)


def uid():
    return uuid.uuid4().hex


def demo_time(db):
    return db.execute("SELECT at FROM demo_clock WHERE id=1").fetchone()[0]


def set_demo_time(db, timestamp):
    db.execute("UPDATE demo_clock SET at=? WHERE id=1", (timestamp,))


def shift_timestamp(start):
    return datetime.fromisoformat(start).replace(tzinfo=TZ).isoformat(timespec="seconds")


def offer_deadline(invited_at, shift_start):
    invited = datetime.fromisoformat(invited_at)
    opening = datetime.fromisoformat(shift_timestamp(shift_start))
    remaining = (opening - invited).total_seconds()
    # Reserve the remaining time for another invitation or a manager decision.
    wait_minutes = max(1, math.ceil(remaining / (3 * 60)))
    return min(invited + timedelta(minutes=wait_minutes), opening).isoformat(timespec="seconds")


def dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def rows(db, sql, args=()):
    return [dict(r) for r in db.execute(sql, args)]


@contextmanager
def connect(path, write=False):
    db = sqlite3.connect(path, timeout=15)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS demo_clock(id INTEGER PRIMARY KEY CHECK(id=1), at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rules(version INTEGER PRIMARY KEY, threshold INTEGER, cap INTEGER, multiplier TEXT,
    senior_covers_part INTEGER NOT NULL DEFAULT 1 CHECK(senior_covers_part IN (0,1)));
CREATE TABLE IF NOT EXISTS employees(id TEXT PRIMARY KEY,name TEXT,role TEXT,senior INTEGER,cert INTEGER,rate INTEGER,free_start TEXT,free_end TEXT);
CREATE TABLE IF NOT EXISTS availability(employee TEXT REFERENCES employees,start TEXT,end TEXT,PRIMARY KEY(employee,start,end));
CREATE TABLE IF NOT EXISTS week_base(employee TEXT REFERENCES employees, week TEXT, minutes INTEGER, PRIMARY KEY(employee,week));
CREATE TABLE IF NOT EXISTS demand(store TEXT,role TEXT,start TEXT,end TEXT,needed INTEGER, PRIMARY KEY(store,role,start,end));
CREATE TABLE IF NOT EXISTS shifts(id TEXT PRIMARY KEY,store TEXT,employee TEXT REFERENCES employees,role TEXT,start TEXT,end TEXT,status TEXT,version INTEGER);
CREATE TABLE IF NOT EXISTS cases(id TEXT PRIMARY KEY,shift TEXT REFERENCES shifts,employee TEXT,role TEXT,status TEXT,reason TEXT,
    before_json TEXT,original_json TEXT,rule INTEGER,order_json TEXT,requested_start TEXT,requested_end TEXT,shift_version INTEGER);
CREATE TABLE IF NOT EXISTS leave_questions(employee TEXT PRIMARY KEY REFERENCES employees, body TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'date');
CREATE TABLE IF NOT EXISTS offers(id TEXT PRIMARY KEY,case_id TEXT REFERENCES cases,employee TEXT,status TEXT,reason TEXT,
    invited_at TEXT,replied_at TEXT,expires_at TEXT,closed_at TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS one_offer ON offers(case_id) WHERE status='待回复';
CREATE TABLE IF NOT EXISTS volunteers(case_id TEXT REFERENCES cases,employee TEXT REFERENCES employees,status TEXT,
    message TEXT NOT NULL DEFAULT '',registered_at TEXT NOT NULL DEFAULT '',reason TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(case_id,employee));
CREATE TABLE IF NOT EXISTS approvals(id TEXT PRIMARY KEY,case_id TEXT UNIQUE REFERENCES cases,status TEXT);
CREATE TABLE IF NOT EXISTS messages(id TEXT PRIMARY KEY,chat TEXT,sender TEXT,sent TEXT,text TEXT,status TEXT,
    binding TEXT,attempt TEXT,source TEXT,model TEXT);
CREATE TABLE IF NOT EXISTS audit(seq INTEGER PRIMARY KEY,case_id TEXT,message TEXT,at TEXT,kind TEXT,data TEXT);
CREATE TABLE IF NOT EXISTS calls(seq INTEGER PRIMARY KEY,message TEXT,source TEXT,model TEXT,ms INTEGER,intent TEXT,result TEXT);
"""


def seed(db):
    db.execute("INSERT INTO rules(version,threshold,cap,multiplier) VALUES(1,2160,2400,'1.5')")
    people = [
        ("E01", "林晓", LEAD, 3600, 28), ("E02", "许宁", LEAD, 3200, 28),
        ("E03", "苏晴", LEAD, 3400, 34), ("E04", "方远", LEAD, 3000, 38),
        ("E05", "叶青", PART, 2200, 10), ("E06", "陈晨", PART, 2200, 16),
        ("E07", "周禾", PART, 2400, 20), ("E08", "顾安", PART, 2300, 12),
    ]
    for eid, name, role, rate, hours in people:
        db.execute("INSERT INTO employees VALUES(?,?,?,?,?,?,?,?)",
                   (eid, name, role, int(role == LEAD), int(role == LEAD), rate, START, END))
        db.execute("INSERT INTO week_base VALUES(?,?,?)", (eid, WEEK, hours * 60))
    for role, needed in [(LEAD, 1), (PART, 2)]:
        db.execute("INSERT INTO demand VALUES('上海梧桐店',?,?,?,?)", (role, START, END, needed))
    for employee, role in [("E01", LEAD), ("E06", PART), ("E07", PART)]:
        db.execute("INSERT INTO shifts VALUES(?,?,?,?,?,?,?,1)",
                   (uid(), STORE, employee, role, START, END, "在岗"))
    seed_later_windows(db)


def seed_later_windows(db):
    staff = [("E09", "周宁", LEAD, 3500), ("E10", "林安", PART, 2200), ("E11", "陈禾", PART, 2300)]
    start, end = LATER_WINDOWS[0]
    for employee, name, role, rate in staff:
        db.execute("INSERT OR IGNORE INTO employees VALUES(?,?,?,?,?,?,?,?)",
                   (employee, name, role, int(role == LEAD), int(role == LEAD), rate, start, end))
        db.execute("INSERT OR IGNORE INTO week_base VALUES(?,?,?)", (employee, WEEK, 12 * 60))
    for start, end in LATER_WINDOWS:
        db.execute("INSERT OR IGNORE INTO availability SELECT id,?,? FROM employees", (start, end))
        if db.execute("SELECT 1 FROM demand WHERE store=? AND start=? AND end=?", (STORE, start, end)).fetchone():
            continue
        for role, needed in [(LEAD, 1), (PART, 2)]:
            db.execute("INSERT INTO demand VALUES(?,?,?,?,?)", (STORE, role, start, end, needed))
        for employee, _, role, _ in staff:
            db.execute("INSERT INTO shifts VALUES(?,?,?,?,?,?,'在岗',1)", (uid(), STORE, employee, role, start, end))


def initialize(path):
    with closing(sqlite3.connect(path)) as db:
        db.executescript(SCHEMA)
    with connect(path, True) as db:
        db.execute("INSERT OR IGNORE INTO demo_clock VALUES(1,?)", (CLOCK,))
        rule_columns = {row["name"] for row in db.execute("PRAGMA table_info(rules)")}
        if "senior_covers_part" not in rule_columns:
            db.execute("""ALTER TABLE rules ADD COLUMN senior_covers_part INTEGER NOT NULL DEFAULT 1
                          CHECK(senior_covers_part IN (0,1))""")
        columns = {row["name"] for row in db.execute("PRAGMA table_info(offers)")}
        for column in ("invited_at", "replied_at", "expires_at", "closed_at"):
            if column not in columns:
                db.execute(f"ALTER TABLE offers ADD COLUMN {column} TEXT")
        pending = rows(db, """SELECT o.id,o.invited_at,s.start FROM offers o JOIN cases c ON c.id=o.case_id
                              JOIN shifts s ON s.id=c.shift WHERE o.status='待回复' AND o.expires_at IS NULL""")
        for offer in pending:
            invited = offer["invited_at"] or demo_time(db)
            db.execute("UPDATE offers SET invited_at=?,expires_at=? WHERE id=?",
                       (invited, offer_deadline(invited, offer["start"]), offer["id"]))
        if not db.execute("SELECT 1 FROM rules").fetchone():
            seed(db)
        else:
            seed_later_windows(db)
        case_columns = {row["name"] for row in db.execute("PRAGMA table_info(cases)")}
        for column, kind in (("requested_start", "TEXT"), ("requested_end", "TEXT"), ("shift_version", "INTEGER")):
            if column not in case_columns:
                db.execute(f"ALTER TABLE cases ADD COLUMN {column} {kind}")
        question_columns = {row["name"] for row in db.execute("PRAGMA table_info(leave_questions)")}
        if "kind" not in question_columns:
            db.execute("ALTER TABLE leave_questions ADD COLUMN kind TEXT NOT NULL DEFAULT 'date'")
        volunteer_columns = {row["name"] for row in db.execute("PRAGMA table_info(volunteers)")}
        for column in ("message", "registered_at", "reason"):
            if column not in volunteer_columns:
                db.execute(f"ALTER TABLE volunteers ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
        for entry in rows(db, "SELECT case_id,employee FROM volunteers WHERE registered_at=''"):
            for event in rows(db, "SELECT message,at,data FROM audit WHERE case_id=? AND kind='主动顶班报名' ORDER BY seq DESC",
                              (entry["case_id"],)):
                if json.loads(event["data"]).get("employee") == entry["employee"]:
                    db.execute("UPDATE volunteers SET message=?,registered_at=? WHERE case_id=? AND employee=?",
                               (event["message"], event["at"], entry["case_id"], entry["employee"]))
                    break
        db.execute("UPDATE messages SET status='待重试',attempt='' WHERE status='处理中'")
        db.execute("""UPDATE messages SET chat=? WHERE chat=? AND (sender='manager' OR
                      (sender='agent' AND (text LIKE '已由%接班，周工时为%' OR text LIKE '%已提交跨店借调申请。'
                       OR text LIKE '借调已批准，待落实%' OR text LIKE '借调未批准，仍待补%')))""",
                   (MANAGER_CHAT, CHAT))


def reset(db):
    for table in ("audit", "calls", "messages", "approvals", "volunteers", "offers", "cases", "shifts",
                  "leave_questions", "availability", "demand", "week_base", "employees", "rules"):
        db.execute(f"DELETE FROM {table}")
    seed(db)
    set_demo_time(db, CLOCK)


def log(db, case, mid, kind, data):
    if "rule" not in data:
        data = dict(data, rule=db.execute("SELECT MAX(version) FROM rules").fetchone()[0])
    db.execute("INSERT INTO audit(case_id,message,at,kind,data) VALUES(?,?,?,?,?)",
               (case, mid, demo_time(db), kind, dump(data)))


def say(db, value, chat=CHAT):
    db.execute("INSERT INTO messages(id,chat,sender,sent,text,status) VALUES(?,?,?,?,?,?)",
               (uid(), chat, "agent", demo_time(db), value, "已发送"))
