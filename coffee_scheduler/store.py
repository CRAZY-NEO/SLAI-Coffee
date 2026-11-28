"""SQLite storage for one local store. Times in business tables use Shanghai wall time."""
import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta

CHAT = "coffee-shanghai"
TZ = timezone(timedelta(hours=8))
CLOCK = "2026-11-27T20:00:00+08:00"
START = "2026-11-28T07:00"
END = "2026-11-28T11:00"
WEEK = "2026-11-23"
LABEL = "11 月 28 日（周六）07:00–11:00"
LEAD = "持证资深咖啡师"
PART = "兼职"


def uid():
    return uuid.uuid4().hex


def now():
    return datetime.now(TZ).isoformat(timespec="seconds")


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
CREATE TABLE IF NOT EXISTS rules(version INTEGER PRIMARY KEY, threshold INTEGER, cap INTEGER, multiplier TEXT);
CREATE TABLE IF NOT EXISTS employees(id TEXT PRIMARY KEY,name TEXT,role TEXT,senior INTEGER,cert INTEGER,rate INTEGER,free_start TEXT,free_end TEXT);
CREATE TABLE IF NOT EXISTS week_base(employee TEXT REFERENCES employees, week TEXT, minutes INTEGER, PRIMARY KEY(employee,week));
CREATE TABLE IF NOT EXISTS demand(store TEXT,role TEXT,start TEXT,end TEXT,needed INTEGER, PRIMARY KEY(store,role,start,end));
CREATE TABLE IF NOT EXISTS shifts(id TEXT PRIMARY KEY,store TEXT,employee TEXT REFERENCES employees,role TEXT,start TEXT,end TEXT,status TEXT,version INTEGER);
CREATE TABLE IF NOT EXISTS cases(id TEXT PRIMARY KEY,shift TEXT REFERENCES shifts,employee TEXT,role TEXT,status TEXT,reason TEXT,
    before_json TEXT,original_json TEXT,rule INTEGER,order_json TEXT);
CREATE TABLE IF NOT EXISTS offers(id TEXT PRIMARY KEY,case_id TEXT REFERENCES cases,employee TEXT,status TEXT,reason TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS one_offer ON offers(case_id) WHERE status='待回复';
CREATE TABLE IF NOT EXISTS approvals(id TEXT PRIMARY KEY,case_id TEXT UNIQUE REFERENCES cases,status TEXT);
CREATE TABLE IF NOT EXISTS messages(id TEXT PRIMARY KEY,chat TEXT,sender TEXT,sent TEXT,text TEXT,status TEXT,
    binding TEXT,attempt TEXT,source TEXT,model TEXT);
CREATE TABLE IF NOT EXISTS audit(seq INTEGER PRIMARY KEY,case_id TEXT,message TEXT,at TEXT,kind TEXT,data TEXT);
CREATE TABLE IF NOT EXISTS calls(seq INTEGER PRIMARY KEY,message TEXT,source TEXT,model TEXT,ms INTEGER,intent TEXT,result TEXT);
"""


def seed(db):
    db.execute("INSERT INTO rules VALUES(1,2160,2400,'1.5')")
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
                   (uid(), "上海梧桐店", employee, role, START, END, "在岗"))


def initialize(path):
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA)
    with connect(path, True) as db:
        if not db.execute("SELECT 1 FROM rules").fetchone():
            seed(db)
        db.execute("UPDATE messages SET status='待重试',attempt='' WHERE status='处理中'")


def reset(db):
    for table in ("audit", "calls", "messages", "approvals", "offers", "cases", "shifts",
                  "demand", "week_base", "employees", "rules"):
        db.execute(f"DELETE FROM {table}")
    seed(db)


def log(db, case, mid, kind, data):
    if "rule" not in data:
        data = dict(data, rule=db.execute("SELECT MAX(version) FROM rules").fetchone()[0])
    db.execute("INSERT INTO audit(case_id,message,at,kind,data) VALUES(?,?,?,?,?)",
               (case, mid, now(), kind, dump(data)))


def say(db, value):
    db.execute("INSERT INTO messages(id,chat,sender,sent,text,status) VALUES(?,?,?,?,?,?)",
               (uid(), CHAT, "agent", now(), value, "已发送"))
