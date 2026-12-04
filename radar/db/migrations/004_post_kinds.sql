-- Типы постов, которые подписчик не хочет получать: kind через запятую ('sport,trip').
-- Заменяет переключатель include_sport: прежнее «спорт выкл» переносится сюда.
ALTER TABLE subscribers ADD COLUMN excluded_kinds TEXT NOT NULL DEFAULT '';
UPDATE subscribers SET excluded_kinds = 'sport' WHERE include_sport = 0;
