-- «Вотермарка»: базовое размещение (JSON: mark, pos, size) и режим «сразу ставить базовое» для каждого чата.
-- chat_id — внутренний id подписчика (subscribers.chat_id).
CREATE TABLE IF NOT EXISTS watermark_settings (
    chat_id    INTEGER PRIMARY KEY,
    base       TEXT    NOT NULL DEFAULT '{}',
    auto       INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT    NOT NULL
);
