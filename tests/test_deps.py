"""Доустановка пакетов при маленьком /tmp на хостинге (radar.utils.deps)."""

from __future__ import annotations

import subprocess
import sys

from radar.utils import deps


def test_nothing_to_do_when_all_installed(tmp_path, monkeypatch):
    monkeypatch.setattr(deps, "missing_modules", lambda: [])
    calls = []
    assert deps.ensure_installed(tmp_path, run=lambda *a, **k: calls.append(a)) == []
    assert calls == []


def test_reinstalls_with_tmpdir_on_disk_and_egg_prefix(tmp_path, monkeypatch):
    (tmp_path / "requirements.txt").write_text("Pillow==13.0.0\n")
    (tmp_path / ".local").mkdir()
    state = {"missing": ["PIL"]}
    monkeypatch.setattr(deps, "missing_modules", lambda: list(state["missing"]))
    seen = {}

    def fake_run(cmd, env, cwd, timeout, check):
        seen.update(cmd=cmd, env=env)
        assert (tmp_path / ".tmp-pip").is_dir()  # временная папка — на диске сервера, не в /tmp
        state["missing"] = []
        return subprocess.CompletedProcess(cmd, 0)

    assert deps.ensure_installed(tmp_path, run=fake_run) == []
    assert seen["env"]["TMPDIR"] == str(tmp_path / ".tmp-pip")
    assert seen["cmd"][:4] == [sys.executable, "-m", "pip", "install"]
    assert seen["cmd"][-2:] == ["--prefix", str(tmp_path / ".local")]
    assert not (tmp_path / ".tmp-pip").exists()


def test_pip_failure_does_not_crash(tmp_path, monkeypatch, capsys):
    (tmp_path / "requirements.txt").write_text("x\n")
    monkeypatch.setattr(deps, "missing_modules", lambda: ["imageio_ffmpeg"])
    still = deps.ensure_installed(tmp_path, run=lambda cmd, **k: subprocess.CompletedProcess(cmd, 1))
    assert still == ["imageio_ffmpeg"] and "кодом 1" in capsys.readouterr().out
    assert deps.pip_command(tmp_path, tmp_path / "requirements.txt")[-1] == "--user"
