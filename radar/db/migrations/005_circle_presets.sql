-- Пресеты «Кружочка»: slot 0 — основные настройки (применяются к каждому новому видео), 1–3 — сохранённые.
-- chat_id — внутренний id подписчика (subscribers.chat_id), data — JSON с положением, зумом, скоростью и т. п.
CREATE TABLE IF NOT EXISTS circle_presets (
    chat_id    INTEGER NOT NULL,
    slot       INTEGER NOT NULL CHECK (slot BETWEEN 0 AND 3),
    data       TEXT    NOT NULL,
    updated_at TEXT    NOT NULL,
    PRIMARY KEY (chat_id, slot)
);
