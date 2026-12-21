-- «Вотермарка»: свои настройки из экрана «Настроить» (JSON: mark, pos, size). Колонка auto больше не используется:
-- фото сразу получают знак — стандартный или из «Настроить».
ALTER TABLE watermark_settings ADD COLUMN custom TEXT NOT NULL DEFAULT '{}';
