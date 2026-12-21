-- Причина отметки «🙈 Не достижение»: код из radar.classify.hints.REASONS (пусто — причину не указали).
ALTER TABLE achievement_candidates ADD COLUMN reject_reason TEXT;
