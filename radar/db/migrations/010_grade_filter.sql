-- Классы, посты про которые подписчик не хочет получать: номера через запятую ('1,2,3,4').
-- Пусто — все классы. Пост без указания класса проходит всегда (см. radar/classify/grades.py).
-- 009 — причины отметки «Не достижение».
ALTER TABLE subscribers ADD COLUMN excluded_grades TEXT NOT NULL DEFAULT '';
