CREATE TABLE IF NOT EXISTS slot (
    id INTEGER PRIMARY KEY,
    shift_id TEXT NOT NULL,
    role TEXT NOT NULL,
    employee_id TEXT,
    start_at TEXT,
    end_at TEXT
);
CREATE TABLE IF NOT EXISTS leave_event (
    id INTEGER PRIMARY KEY,
    shift_id TEXT NOT NULL,
    employee_id TEXT NOT NULL,
    note TEXT NOT NULL,
    UNIQUE (shift_id, employee_id)
);
CREATE TABLE IF NOT EXISTS leave_period (
    leave_id INTEGER NOT NULL REFERENCES leave_event(id),
    start_at TEXT NOT NULL,
    end_at TEXT NOT NULL CHECK (end_at > start_at),
    note TEXT NOT NULL,
    PRIMARY KEY (leave_id, start_at, end_at)
);
CREATE TABLE IF NOT EXISTS demo_clock (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    now_at TEXT NOT NULL,
    generation INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS vacancy (
    id INTEGER PRIMARY KEY,
    slot_id INTEGER NOT NULL REFERENCES slot(id),
    leave_id INTEGER NOT NULL REFERENCES leave_event(id),
    status TEXT NOT NULL DEFAULT 'searching',
    baseline TEXT NOT NULL,
    departed_minutes INTEGER NOT NULL,
    change_order TEXT,
    start_at TEXT,
    end_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_vacancy_per_slot
ON vacancy(slot_id) WHERE status <> 'filled';

CREATE TABLE IF NOT EXISTS invitation (
    id INTEGER PRIMARY KEY,
    vacancy_id INTEGER NOT NULL REFERENCES vacancy(id),
    employee_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    note TEXT NOT NULL DEFAULT '',
    invited_at TEXT,
    expires_at TEXT,
    closed_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_invitation_per_vacancy
ON invitation(vacancy_id) WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS cover_volunteer (
    vacancy_id INTEGER NOT NULL REFERENCES vacancy(id),
    employee_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'assigned', 'invalid', 'closed')),
    PRIMARY KEY (vacancy_id, employee_id)
);

CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY,
    time TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    vacancy_id INTEGER REFERENCES vacancy(id),
    kind TEXT NOT NULL,
    message TEXT NOT NULL,
    detail TEXT
);

CREATE TABLE IF NOT EXISTS chat_message (
    id INTEGER PRIMARY KEY,
    sender_id TEXT NOT NULL,
    text TEXT NOT NULL,
    time TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    request_id TEXT UNIQUE,
    request_data TEXT,
    shift_id TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT 'group' CHECK (channel IN ('group', 'manager'))
);

CREATE TABLE IF NOT EXISTS chat_leave_draft (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id TEXT NOT NULL UNIQUE,
    shift_id TEXT NOT NULL,
    note TEXT NOT NULL,
    expected_slots TEXT NOT NULL,
    start_at TEXT,
    end_at TEXT
);
CREATE TABLE IF NOT EXISTS chat_leave_question (
    employee_id TEXT PRIMARY KEY,
    text TEXT NOT NULL
);
