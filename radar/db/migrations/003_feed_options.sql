-- Настройки выдачи подписчику.
-- include_sport: 0 — не присылать спортивные достижения (kind = 'sport').
-- list_style: вид компактного дайджеста (digest_format = 'list'):
--   'titles' — заголовок-ссылка, школа и время; 'links' — «Школа: ссылка» по одной строке.
ALTER TABLE subscribers ADD COLUMN include_sport INTEGER NOT NULL DEFAULT 1 CHECK (include_sport IN (0, 1));
ALTER TABLE subscribers ADD COLUMN list_style TEXT NOT NULL DEFAULT 'titles' CHECK (list_style IN ('titles', 'links'));
