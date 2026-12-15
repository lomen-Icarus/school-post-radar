-- Счётчик запросов бота к VK API по периодам лимита VK (месяц 'YYYY-MM' или сутки 'YYYY-MM-DD').
-- requests — HTTP-запросы к API (каждый повтор тоже); methods — вызовы методов с учётом вложенных
-- в execute; rate_limited — ответы с ошибкой 29 «достигнут количественный лимит».
CREATE TABLE IF NOT EXISTS vk_usage (
    period       TEXT PRIMARY KEY,
    requests     INTEGER NOT NULL DEFAULT 0,
    methods      INTEGER NOT NULL DEFAULT 0,
    rate_limited INTEGER NOT NULL DEFAULT 0,
    updated_at   TEXT NOT NULL
);
