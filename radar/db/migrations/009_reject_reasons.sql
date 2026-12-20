-- Причина отметки «🙈 Не достижение»: код из radar.classify.hints.REASONS (пусто — причину не указали).
-- Номер 009, потому что 008 занят веткой «коробки».
ALTER TABLE achievement_candidates ADD COLUMN reject_reason TEXT;
