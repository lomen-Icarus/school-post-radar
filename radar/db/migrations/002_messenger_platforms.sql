-- Подписчики из нескольких мессенджеров (Telegram и MAX) в одной таблице.
--
-- subscribers.chat_id остаётся внутренним ключом (на него ссылаются deliveries и расписание):
--   * у Telegram он совпадает с id чата Telegram (по документации Bot API — не больше 52 значащих бит);
--   * подписчикам MAX выдаются отрицательные id ниже -2^62, поэтому пересечение с Telegram невозможно.
-- Настоящий адрес в мессенджере хранится в platform + platform_chat_id (+ platform_chat_type для MAX:
-- 'dialog' — личный диалог, адресуется по user_id; 'chat' — групповой чат, адресуется по chat_id).
ALTER TABLE subscribers ADD COLUMN platform TEXT NOT NULL DEFAULT 'telegram';
ALTER TABLE subscribers ADD COLUMN platform_chat_id INTEGER;
ALTER TABLE subscribers ADD COLUMN platform_chat_type TEXT;
UPDATE subscribers SET platform_chat_id = chat_id WHERE platform_chat_id IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS subscribers_platform_idx ON subscribers(platform, platform_chat_id);
