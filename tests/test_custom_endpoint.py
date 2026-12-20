"""CLASSIFIER_BASE_URL: классификатор ходит на свой шлюз формата Anthropic и работает с упрощёнными шлюзами."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from radar.app import build_classifier
from radar.classify.llm import ClaudeClassifier

VERDICT = {
    "is_achievement": True,
    "confidence": 0.92,
    "about_students": True,
    "kind": "olympiad",
    "headline": "Победа на олимпиаде",
    "summary": "Ученица 10 класса победила",
    "students": ["Иванова Анна"],
    "reason": "победа ученицы",
}


def _message(text: str) -> dict:
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": "claude-haiku-5-5",
        "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 10},
    }


class Gateway:
    """Мини-шлюз: запоминает запросы; strict=True — отвергает output_config, как многие прокси."""

    def __init__(self, *, strict: bool = False, reply: str | None = None) -> None:
        self.requests: list[dict] = []
        self.strict = strict
        self.reply = reply if reply is not None else json.dumps(VERDICT, ensure_ascii=False)
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                gateway.requests.append({"path": self.path, "headers": dict(self.headers), "body": body})
                if gateway.strict and "output_config" in body:
                    status, payload = (
                        400,
                        {
                            "type": "error",
                            "error": {
                                "type": "invalid_request_error",
                                "message": "Unknown field: output_config",
                            },
                        },
                    )
                else:
                    status, payload = 200, _message(gateway.reply)
                raw = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def gateway():
    created: list[Gateway] = []

    def make(**kwargs) -> Gateway:
        created.append(Gateway(**kwargs))
        return created[-1]

    yield make
    for g in created:
        g.close()


async def test_requests_go_to_custom_endpoint_with_key_in_both_headers(gateway):
    gw = gateway()
    # адрес, скопированный вместе с /v1/messages, тоже работает
    llm = ClaudeClassifier(model="claude-opus-5-5", api_key="test-key", base_url=gw.url + "/v1/messages/")
    verdict = await llm.classify("Поздравляем Иванову Анну с победой!", ["Школа №1"])
    await llm.close()
    assert verdict.is_achievement and verdict.students == ["Иванова Анна"]
    [req] = gw.requests
    assert req["path"] == "/v1/messages"
    headers = {k.lower(): v for k, v in req["headers"].items()}
    assert headers["x-api-key"] == "test-key"
    assert headers["authorization"] == "Bearer test-key"
    # бета-fallbacks есть только у Anthropic — на шлюз не отправляем, даже для Opus
    assert "fallbacks" not in req["body"] and "anthropic-beta" not in headers
    assert req["body"]["output_config"]["format"]["type"] == "json_schema"


async def test_gateway_without_structured_outputs_switches_to_plain_json(gateway):
    gw = gateway(
        strict=True, reply="Вот ответ:\n```json\n" + json.dumps(VERDICT, ensure_ascii=False) + "\n```"
    )
    llm = ClaudeClassifier(model="claude-haiku-5-5", api_key="k", base_url=gw.url)
    first = await llm.classify("Победа на олимпиаде", [])
    second = await llm.classify("Ещё одна победа", [])
    await llm.close()
    assert first.kind == second.kind == "olympiad"
    # 400 → повтор без output_config; второй пост сразу идёт упрощённым запросом
    assert ["output_config" in r["body"] for r in gw.requests] == [True, False, False]
    assert "JSON-объект" in gw.requests[1]["body"]["system"]


async def test_build_classifier_uses_base_url_and_its_own_key(gateway, settings):
    gw = gateway()
    s = settings.model_copy(
        update={"classifier_base_url": gw.url, "classifier_api_key": "gw-key", "anthropic_api_key": ""}
    )
    assert s.llm_enabled and s.llm_api_key == "gw-key"
    classifier = build_classifier(s)
    result = await classifier.classify("Поздравляем победителей олимпиады!", [], force_llm=True)
    assert result.is_achievement and result.classifier_version.startswith("llm-")
    assert {k.lower(): v for k, v in gw.requests[0]["headers"].items()}["x-api-key"] == "gw-key"


def test_without_base_url_nothing_changes(settings):
    s = settings.model_copy(update={"anthropic_api_key": "sk-ant-x", "classifier_api_key": "ignored"})
    assert s.llm_api_key == "sk-ant-x"
    llm = ClaudeClassifier(api_key="sk-ant-x")
    assert not llm.custom_endpoint and llm.endpoint == "https://api.anthropic.com"


def test_anthropic_base_url_alias(monkeypatch, tmp_path):
    """Адрес и ключ под привычными для прокси именами ANTHROPIC_BASE_URL / ANTHROPIC_AUTH_TOKEN тоже подхватываются."""
    from radar.config import Settings

    for name in ("CLASSIFIER_BASE_URL", "ANTHROPIC_BASE_URL", "CLASSIFIER_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / ".env"
    env.write_text(
        "ANTHROPIC_API_KEY=sk-old\nANTHROPIC_BASE_URL=https://proxy.example/v1\nANTHROPIC_AUTH_TOKEN=tok\n"
    )
    settings = Settings(_env_file=env)
    assert settings.classifier_base_url == "https://proxy.example/v1"
    assert settings.llm_api_key == "tok"
    llm = ClaudeClassifier(api_key=settings.llm_api_key, base_url=settings.classifier_base_url)
    assert llm.custom_endpoint and llm.endpoint == "https://proxy.example"


def test_classifier_base_url_wins_over_alias(monkeypatch, tmp_path):
    from radar.config import Settings

    for name in ("CLASSIFIER_BASE_URL", "ANTHROPIC_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / ".env"
    env.write_text("CLASSIFIER_BASE_URL=https://a.example\nANTHROPIC_BASE_URL=https://b.example\n")
    assert Settings(_env_file=env).classifier_base_url == "https://a.example"


def test_comment_instead_of_value_is_empty(monkeypatch, tmp_path):
    """Строка из .env.example без значения, но с комментарием, не превращается в адрес или ключ."""
    from radar.config import Settings

    for name in ("CLASSIFIER_BASE_URL", "ANTHROPIC_BASE_URL", "CLASSIFIER_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / ".env"
    env.write_text(
        "ANTHROPIC_API_KEY=sk-x\n"
        "CLASSIFIER_BASE_URL=https://proxy.example\n"
        "CLASSIFIER_API_KEY=                     # ключ для CLASSIFIER_BASE_URL\n"
    )
    settings = Settings(_env_file=env)
    assert settings.classifier_api_key == ""
    assert settings.llm_api_key == "sk-x"


def test_official_address_is_not_custom_endpoint():
    assert not ClaudeClassifier(api_key="k", base_url="https://api.anthropic.com").custom_endpoint


def test_env_keys_hides_values(tmp_path):
    """Режим inspect показывает только имена из .env и что в них лежит, как это прочтёт бот."""
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location("ptero", Path(__file__).parents[1] / "deploy" / "ptero.py")
    ptero = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ptero)
    text = (
        "# комментарий\n"
        "ANTHROPIC_API_KEY=sk-secret\n"
        "CLASSIFIER_BASE_URL=                    # свой адрес https://proxy.example\n"
        "CLASSIFIER_API_KEY='k # not comment'\n"
        "export VK_ACCESS_TOKEN=vk1 # c\n"
        'EMPTY=""\n'
        "BLANK=\n"
    )
    keys = ptero.env_keys(text.encode())
    assert "sk-secret" not in repr(keys)
    assert keys == [
        ("ANTHROPIC_API_KEY", "задано"),
        ("CLASSIFIER_BASE_URL", "комментарий вместо значения"),
        ("CLASSIFIER_API_KEY", "задано"),
        ("VK_ACCESS_TOKEN", "задано"),
        ("EMPTY", "пусто"),
        ("BLANK", "пусто"),
    ]


def test_env_address_hides_credentials():
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location("ptero", Path(__file__).parents[1] / "deploy" / "ptero.py")
    ptero = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ptero)
    text = b"CLASSIFIER_BASE_URL=https://u:secret@proxy.example:8443/api?key=k\nCLASSIFIER_BASE_URL=\n"
    assert ptero.env_address(text, "CLASSIFIER_BASE_URL") is None
    text = b"CLASSIFIER_BASE_URL='https://u:secret@proxy.example:8443/api?key=k'\n"
    assert ptero.env_address(text, "CLASSIFIER_BASE_URL") == "https://proxy.example:8443/api"
    text = b"CLASSIFIER_BASE_URL=sk-secretvalue\n"
    shown = ptero.env_address(text, "CLASSIFIER_BASE_URL")
    assert shown is not None and "secret" not in shown and shown.startswith("<не адрес")


def test_build_classifier_warns_when_base_url_is_not_address(settings, caplog):
    s = settings.model_copy(update={"classifier_base_url": "sk-secretvalue", "classifier_api_key": "k"})
    build_classifier(s)
    assert "CLASSIFIER_BASE_URL не похож на адрес" in caplog.text
    assert "secretvalue" not in caplog.text


def test_swapped_base_url_and_key_are_fixed(monkeypatch, tmp_path, caplog):
    """В адресе ключ, а в ключе адрес (частая ошибка в .env) — бот меняет их местами и пишет об этом."""
    from radar.config import Settings

    for name in ("CLASSIFIER_BASE_URL", "ANTHROPIC_BASE_URL", "CLASSIFIER_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / ".env"
    env.write_text(
        "ANTHROPIC_API_KEY=sk-old\n"
        "CLASSIFIER_BASE_URL=sk-proxysecret                    # свой адрес\n"
        "CLASSIFIER_API_KEY=https://api.proxyapi.ru/anthropic\n"
    )
    settings = Settings(_env_file=env)
    assert settings.classifier_base_url == "https://api.proxyapi.ru/anthropic"
    assert settings.llm_api_key == "sk-proxysecret"
    llm = build_classifier(settings)._llm
    assert llm.custom_endpoint and llm.endpoint == "https://api.proxyapi.ru/anthropic"
    assert "перепутаны" in caplog.text and "proxysecret" not in caplog.text
