#!/usr/bin/env python3
"""Управление сервером Pterodactyl через Client API (используется GitHub Actions).

Режимы:
  inspect    — показать состояние сервера, переменные Startup и файлы (ничего не меняет);
  bootstrap  — прописать переменные Startup для автодеплоя из git и залить код, если его ещё нет
               (git clone выполняется в самом контейнере через временный файл запуска);
  deploy     — перезапустить сервер (при старте яйцо делает git pull + pip install) и дождаться запуска;
  servers    — перечислить серверы, доступные ключу, и отметить подходящие для бота (ничего не меняет);
  logs       — показать последние строки консоли сервера (ничего не меняет; нужен пакет websockets).

Окружение: SERVER_URL (ссылка на сервер в панели, например https://panel.example/server/1a2b3c4d)
или пара PANEL_URL + SERVER_ID; API_KEY. Только стандартная библиотека.
Логи Actions в публичном репозитории видны всем: значения переменных печатаются только из белого списка,
содержимое файлов не читается.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

REPO_URL = os.environ.get("REPO_URL", "https://github.com/lomen-Icarus/school-post-radar")
BRANCH = os.environ.get("DEPLOY_BRANCH") or "main"
SHA = (os.environ.get("GITHUB_SHA") or "")[:7]

# Переменные яйца Python Generic, которые нужны для автодеплоя.
WANTED_VARS = {
    "GIT_ADDRESS": REPO_URL,
    "BRANCH": BRANCH,
    "AUTO_UPDATE": "1",
    "USER_UPLOAD": "0",
    "PY_FILE": "bot.py",
    "REQUIREMENTS_FILE": "requirements.txt",
}
# Значения этих переменных безопасно печатать в публичный лог.
PRINTABLE_VARS = set(WANTED_VARS) | {"PY_PACKAGES"}
# Файлы, которые нельзя терять при переустановке кода.
PRECIOUS = (".env", "data/radar.sqlite")


class ApiError(RuntimeError):
    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"HTTP {status}: {body[:500]}")
        self.status = status


class Panel:
    def __init__(self, url: str, server_id: str, key: str) -> None:
        self.root = f"{url.rstrip('/')}/api/client"
        self.base = f"{self.root}/servers/{server_id}"
        self.key = key

    def request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        retries: int = 3,
        *,
        raw_body: bytes | None = None,
        raw_response: bool = False,
    ) -> Any:
        data = raw_body if raw_body is not None else (json.dumps(body).encode() if body is not None else None)
        content_type = "text/plain" if raw_body is not None else "application/json"
        for attempt in range(1, retries + 1):
            req = urllib.request.Request(
                (path if path.startswith("http") else self.base + path),
                data=data,
                method=method,
                headers={
                    "Authorization": f"Bearer {self.key}",
                    "Accept": "application/json",
                    "Content-Type": content_type,
                    "User-Agent": "school-post-radar-deploy",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    payload = resp.read()
                    if raw_response:
                        return payload
                    raw = payload.decode() or "null"
                    return json.loads(raw) if raw.strip().startswith(("{", "[")) else None
            except urllib.error.HTTPError as exc:
                text = exc.read().decode(errors="replace")
                if exc.code in (429, 502, 503, 504) and attempt < retries:
                    time.sleep(3 * attempt)
                    continue
                raise ApiError(exc.code, text) from None
            except (urllib.error.URLError, TimeoutError) as exc:
                if attempt < retries:
                    time.sleep(3 * attempt)
                    continue
                raise ApiError(-1, str(exc)) from None
        raise AssertionError("unreachable")

    # ---------------------------------------------------------------- reads
    def info(self) -> dict[str, Any]:
        return self.request("GET", "")["attributes"]

    def state(self) -> str:
        try:
            return self.request("GET", "/resources")["attributes"]["current_state"]
        except ApiError as exc:
            print(f"  resources: {exc}")
            return "unknown"

    def startup(self) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
        data = self.request("GET", "/startup")
        variables = {v["attributes"]["env_variable"]: v["attributes"] for v in data.get("data", [])}
        return variables, data.get("meta", {})

    def ls(self, directory: str = "/") -> list[dict[str, Any]]:
        q = urllib.parse.quote(directory, safe="")
        return [f["attributes"] for f in self.request("GET", f"/files/list?directory={q}")["data"]]

    def servers(self) -> list[dict[str, Any]]:
        """Все серверы, к которым у ключа есть доступ (свои и как subuser)."""
        out: list[dict[str, Any]] = []
        page = 1
        while True:
            data = self.request("GET", f"{self.root}?per_page=100&page={page}")
            out.extend(s["attributes"] for s in data.get("data", []))
            pagination = (data.get("meta") or {}).get("pagination") or {}
            if page >= int(pagination.get("total_pages") or 1):
                return out
            page += 1

    # --------------------------------------------------------------- writes
    def set_var(self, key: str, value: str) -> None:
        self.request("PUT", "/startup/variable", {"key": key, "value": value})

    def power(self, signal: str) -> None:
        self.request("POST", "/power", {"signal": signal})

    def reinstall(self) -> None:
        self.request("POST", "/settings/reinstall")

    # Содержимое файлов никогда не печатается: в .env лежат токены.
    def read_file(self, path: str) -> bytes:
        q = urllib.parse.quote(path, safe="")
        return self.request("GET", f"/files/contents?file={q}", raw_response=True)

    def write_file(self, path: str, content: bytes) -> None:
        q = urllib.parse.quote(path, safe="")
        self.request("POST", f"/files/write?file={q}", raw_body=content)

    def delete(self, names_: list[str]) -> None:
        self.request("POST", "/files/delete", {"root": "/", "files": names_})


def names(files: list[dict[str, Any]]) -> list[str]:
    return sorted(f["name"] + ("" if f.get("is_file", True) else "/") for f in files)


def show_vars(variables: dict[str, dict[str, Any]]) -> None:
    for env, v in sorted(variables.items()):
        value = v.get("server_value")
        shown = repr(value) if env in PRINTABLE_VARS else ("<задано>" if value else "<пусто>")
        editable = "" if v.get("is_editable") else "  (только админ)"
        print(f"  {env:18} = {shown}{editable}")


def env_keys(content: bytes) -> list[tuple[str, str]]:
    """Имена переменных из .env и что в них лежит: задано / пусто / комментарий. Сами значения не возвращаются."""
    out: list[tuple[str, str]] = []
    for raw in content.decode("utf-8", "replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.removeprefix("export ").strip()
        value = value.strip()
        if value.startswith("#"):
            # python-dotenv отдаст «# …» как значение; бот такие значения считает пустыми.
            out.append((key, "комментарий вместо значения"))
            continue
        if value and value[0] not in "'\"":
            value = (
                value.split(" #", 1)[0].split("\t#", 1)[0].strip()
            )  # как python-dotenv: « #» — комментарий
        out.append((key, "задано" if value.strip("'\"") else "пусто"))
    return out


# Адреса без секретов: их показываем как схема://хост:порт/путь, без логина, пароля и параметров.
ENV_SHOW_ADDRESS = {"CLASSIFIER_BASE_URL", "ANTHROPIC_BASE_URL"}
# Ключ печатаем, только если в нём по ошибке оказался адрес (и тогда только хост) — так видно перепутанные строки.
ENV_SHOW_ADDRESS_IF_URL = {"CLASSIFIER_API_KEY"}


def env_address(content: bytes, key: str) -> str | None:
    """Последнее значение адреса из .env в безопасном виде (как его видит бот), либо None."""
    value = None
    for raw in content.decode("utf-8", "replace").splitlines():
        line = raw.strip()
        if line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        if k.removeprefix("export ").strip() != key:
            continue
        v = v.strip()
        if v[:1] in ("'", '"'):
            v = v[1:].split(v[0], 1)[0]
        elif v.startswith("#"):
            v = ""
        else:
            v = v.split(" #", 1)[0].split("\t#", 1)[0].strip()
        value = v
    if not value:
        return None
    parts = urllib.parse.urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        # Это не адрес (например, туда по ошибке вставлен ключ) — само значение не печатаем.
        return "<не адрес: должно начинаться с http:// или https://>"
    host = parts.hostname
    try:
        if parts.port:
            host += f":{parts.port}"
    except ValueError:
        return "<не адрес: неверный порт>"
    return f"{parts.scheme}://{host}{parts.path}"


def show_env_keys(content: bytes) -> None:
    print("Переменные в .env (значения не показываются):")
    keys = env_keys(content)
    counts: dict[str, int] = {}
    for key, _ in keys:
        counts[key] = counts.get(key, 0) + 1
    seen: dict[str, int] = {}
    for key, state in keys:
        seen[key] = seen.get(key, 0) + 1
        note = ""
        if counts[key] > 1:
            note = "  ← действует эта строка" if seen[key] == counts[key] else "  ← повтор ниже перекрывает"
        print(f"  {key:24} = <{state}>{note}")
    for key in sorted(ENV_SHOW_ADDRESS & counts.keys()):
        address = env_address(content, key)
        if address:
            print(f"  {key} → {address}")
    for key in sorted(ENV_SHOW_ADDRESS_IF_URL & counts.keys()):
        address = env_address(content, key)
        if address and not address.startswith("<"):
            print(f"  ::warning::{key} похож на адрес ({address}), а не на ключ — строки перепутаны?")
    dups = sorted(k for k, n in counts.items() if n > 1)
    if dups:
        print(f"::warning::В .env повторяются {', '.join(dups)}: бот берёт последнюю строку каждой из них")


def inspect(p: Panel) -> dict[str, Any]:
    info = p.info()
    print(f"Сервер: {info.get('name')!r}, node={info.get('node')!r}, image={info.get('docker_image')!r}")
    print(f"Состояние: {p.state()}")
    variables, meta = p.startup()
    print(f"Startup: {meta.get('raw_startup_command')!r}")
    print("Переменные:")
    show_vars(variables)
    root = p.ls("/")
    print(f"Файлы в /: {names(root) or '(пусто)'}")
    has = {f["name"] for f in root}
    if "data" in has:
        print(f"Файлы в /data: {names(p.ls('/data'))}")
    if ".env" in has:
        show_env_keys(p.read_file("/.env"))
    return {"variables": variables, "root": root}


def wait_running(p: Panel, *, require_down: bool, timeout: int = 300) -> bool:
    """Дождаться запуска. running засчитывается после того, как сервер был остановлен/запускался."""
    seen_down = not require_down
    starting = 0
    deadline = time.monotonic() + timeout
    i = 0
    while time.monotonic() < deadline:
        time.sleep(5)
        i += 1
        state = p.state()
        print(f"  [{i}] state={state}")
        if state == "running" and (seen_down or i >= 12):
            return True
        if state == "starting":
            seen_down = True
            starting += 1
            if starting >= 12:
                print(
                    "::warning::Сервер больше минуты в starting. Если бот работает — "
                    "попросите админа задать в яйце строку готовности «Бот запущен»."
                )
                return True
        else:
            starting = 0
            if state in ("stopping", "offline"):
                seen_down = True
    return False


def looks_like_python(invocation: str, env_names: set[str]) -> bool:
    return "PY_FILE" in env_names and "python" in invocation.lower()


def list_servers(p: Panel) -> list[str]:
    """Печатает серверы ключа; возвращает идентификаторы тех, что подходят для бота."""
    suitable: list[str] = []
    try:
        servers = p.servers()
    except ApiError as exc:
        print(f"  список серверов недоступен: {exc}")
        return suitable
    print(f"Серверы, доступные ключу ({len(servers)}):")
    for srv in servers:
        env_names = {
            v["attributes"]["env_variable"]
            for v in ((srv.get("relationships") or {}).get("variables") or {}).get("data", [])
        }
        invocation = str(srv.get("invocation") or "")
        ok = looks_like_python(invocation, env_names)
        if ok:
            suitable.append(str(srv.get("identifier")))
        mark = "✅ Python" if ok else "  —     "
        print(f"  {mark}  {srv.get('identifier')}  {srv.get('name')!r}  ({invocation[:60]!r})")
    if suitable:
        print(f"Подходят для бота: {suitable} — укажите один из них в переменной PTERODACTYL_SERVER_ID.")
    else:
        print("Python-серверов нет: создайте сервер на яйце Python Generic (или попросите админа панели).")
    return suitable


def is_python_server(p: Panel) -> bool:
    """Защита от ошибки в SERVER_ID: перезапускать можно только сервер на яйце Python с нашим bot.py."""
    variables, meta = p.startup()
    startup = str(meta.get("raw_startup_command") or "")
    if not looks_like_python(startup, set(variables)):
        print(
            f"::error::Сервер не похож на Python-бота (startup: {startup[:120]!r}, "
            f"переменные: {sorted(variables)}). Ничего не трогаю — проверьте PTERODACTYL_SERVER_ID."
        )
        list_servers(p)
        return False
    return True


def deploy(p: Panel) -> int:
    if not is_python_server(p):
        return 1
    has_git = any(f["name"] == ".git" for f in p.ls("/"))
    if not has_git:
        print(
            "::error::В контейнере нет .git — git pull не сработает. Запустите workflow в режиме bootstrap."
        )
        return 1
    try:
        p.power("restart")
        print("restart отправлен")
    except ApiError as exc:
        if exc.status not in (409, 412):
            raise
        print(f"restart -> {exc.status}, сервер выключен — запускаю")
        time.sleep(3)
        p.power("start")
    if wait_running(p, require_down=True):
        print(f"Готово: сервер запущен, ожидаемый коммит {SHA}")
        return 0
    print("::error::Сервер не запустился за 5 минут — смотрите консоль панели")
    return 1


def bootstrap(p: Panel) -> int:
    state = inspect(p)
    variables: dict[str, dict[str, Any]] = state["variables"]
    missing = [k for k in ("GIT_ADDRESS", "AUTO_UPDATE", "PY_FILE") if k not in variables]
    if missing or not is_python_server(p):
        print(f"::error::У яйца нет переменных {missing} — это не Python Generic. Нужна смена яйца админом.")
        return 1
    print("Настраиваю переменные Startup:")
    for key, value in WANTED_VARS.items():
        var = variables.get(key)
        if var is None:
            print(f"  {key}: нет в яйце — пропуск")
            continue
        if str(var.get("server_value") or "") == value:
            print(f"  {key}: уже {value!r}")
            continue
        if not var.get("is_editable"):
            print(f"::error::{key} нельзя менять с клиентского ключа (не editable). Нужен админ панели.")
            return 1
        p.set_var(key, value)
        print(f"  {key}: -> {value!r}")

    root = p.ls("/")
    present = {f["name"] for f in root}
    if ".git" in present:
        print("Код уже получен через git — обычный деплой.")
        return deploy(p)
    # Допускаем служебные файлы панели/pip, корзину файлового менеджера и заранее положенный .env.
    ignorable = {".local", ".cache", ".config", ".pip", ".bash_history", ".python_history", ".trash", ".env"}
    leftover = sorted(present - ignorable)
    if leftover:
        print(
            "::error::Каталог сервера не пуст и в нём нет .git: "
            f"{leftover}. Автоматически ничего не удаляю. Сохраните {list(PRECIOUS)} (если есть), "
            "очистите каталог в Files и запустите bootstrap снова."
        )
        return 1
    return clone_via_startup(p, variables)


CLONE_SCRIPT = """\
# Временный файл bootstrap (deploy/ptero.py): клонирует репозиторий бота в каталог сервера.
import os
import shutil
import subprocess

HOME = os.path.dirname(os.path.abspath(__file__))
TMP = os.path.join(HOME, ".radar_clone")
shutil.rmtree(TMP, ignore_errors=True)
subprocess.run(["git", "clone", "--single-branch", "--branch", {branch!r}, {repo!r}, TMP], check=True)
for name in os.listdir(TMP):
    target = os.path.join(HOME, name)
    if os.path.lexists(target):
        print("пропускаю, уже есть:", name)
        continue
    shutil.move(os.path.join(TMP, name), target)
shutil.rmtree(TMP, ignore_errors=True)
print("RADAR_CLONE_DONE")
"""
CLONE_FILE = "_radar_clone.py"


def stop_and_wait(p: Panel) -> None:
    if p.state() == "offline":
        return
    try:
        p.power("stop")
    except ApiError as exc:
        print(f"  stop: {exc}")
    for _ in range(40):
        time.sleep(3)
        if p.state() == "offline":
            return
    p.power("kill")
    time.sleep(3)


def clone_via_startup(p: Panel, variables: dict[str, dict[str, Any]]) -> int:
    """Получить код без переустановки сервера.

    Установщик яйца клонирует только в пустой каталог, а на некоторых панелях в нём всегда есть корзина
    .trash (удаление файлов переносит их туда). Поэтому на один запуск подменяем PY_FILE маленьким
    скриптом, который делает git clone прямо в контейнере, затем возвращаем bot.py.
    """
    if not variables.get("PY_FILE", {}).get("is_editable"):
        print("::error::PY_FILE нельзя менять с клиентского ключа — нужен админ панели.")
        return 1
    print("Каталог без кода — клонирую репозиторий через временный файл запуска.")
    stop_and_wait(p)
    repo = REPO_URL if REPO_URL.endswith(".git") else REPO_URL + ".git"
    p.write_file(f"/{CLONE_FILE}", CLONE_SCRIPT.format(branch=BRANCH, repo=repo).encode())
    p.set_var("PY_FILE", CLONE_FILE)
    try:
        p.power("start")
        for i in range(1, 37):
            time.sleep(5)
            present = {f["name"] for f in p.ls("/")}
            if {".git", "bot.py", "radar"} <= present and ".radar_clone" not in present:
                print(f"  [{i}] код загружен")
                break
            print(f"  [{i}] ждём git clone… state={p.state()}")
        else:
            print("::error::git clone не завершился за 3 минуты — смотрите консоль панели")
            return 1
    finally:
        stop_and_wait(p)
        p.set_var("PY_FILE", WANTED_VARS["PY_FILE"])
        try:
            p.delete([CLONE_FILE])
        except ApiError as exc:
            print(f"  {CLONE_FILE} не удалён: {exc}")
    print("PY_FILE возвращён на bot.py, запускаю бота (первый старт ставит зависимости).")
    p.power("start")
    has_env = any(f["name"] == ".env" for f in p.ls("/"))
    if wait_running(p, require_down=False):
        print(f"Сервер запущен, коммит {SHA}")
        if not has_env:
            print(
                "::warning::Создайте .env в Files (BOT_TOKEN, ADMIN_IDS, VK_ACCESS_TOKEN, …): "
                "без него бот завершится с ошибкой конфигурации."
            )
        return 0
    print("::error::Сервер не запустился — смотрите консоль панели (скорее всего нет .env)")
    return 1


def parse_server_url(link: str) -> tuple[str, str]:
    """Ссылка из адресной строки панели -> (адрес панели, идентификатор сервера).

    Понимает https://panel.example/server/1a2b3c4d, а также хвосты вида /files, /console и т.п.
    """
    parsed = urllib.parse.urlsplit(link.strip())
    parts = [x for x in parsed.path.split("/") if x]
    if parsed.scheme not in ("http", "https") or not parsed.netloc or "server" not in parts:
        raise ValueError("ожидается ссылка вида https://<панель>/server/<id>")
    idx = parts.index("server")
    if idx + 1 >= len(parts):
        raise ValueError("в ссылке нет идентификатора сервера после /server/")
    prefix = "/".join(parts[:idx])
    panel = f"{parsed.scheme}://{parsed.netloc}" + (f"/{prefix}" if prefix else "")
    return panel, parts[idx + 1]


# Строки консоли попадают в публичный лог Actions: всё, похожее на секрет, закрываем.
SECRET_PATTERNS = [
    re.compile(r"\b\d{5,}:[A-Za-z0-9_-]{30,}\b"),  # токен Telegram
    re.compile(r"\bvk1\.a\.[A-Za-z0-9_.-]+"),  # ключ VK
    re.compile(r"\bsk-ant-[A-Za-z0-9_-]+"),  # ключ Anthropic
    re.compile(r"\bptl[ac]_[A-Za-z0-9]+"),  # ключи Pterodactyl
    re.compile(r"(?i)(token|secret|key|password)\s*=\s*\S+"),
]
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def redact(line: str) -> str:
    line = ANSI_RE.sub("", line)
    for pattern in SECRET_PATTERNS:
        line = pattern.sub("***", line)
    return line


def console_logs(
    p: Panel, url: str, quiet_seconds: float = 4.0, limit: int = 150, total_seconds: float = 30.0
) -> int:
    """Последние строки консоли через websocket панели (то же, что видно во вкладке Console)."""
    import asyncio

    try:
        import websockets
    except ImportError:
        print("::error::Для режима logs нужен пакет websockets (pip install websockets)")
        return 1
    creds = p.request("GET", "/websocket")["data"]
    lines: list[str] = []

    async def collect() -> None:
        # Пока сервер работает, Wings каждую секунду шлёт «stats», поэтому ждём не тишины в сокете,
        # а паузы в строках консоли, и в любом случае не дольше total_seconds.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + total_seconds
        last_line = loop.time()
        async with websockets.connect(
            creds["socket"], additional_headers={"Origin": url.rstrip("/")}, max_size=None
        ) as ws:
            await ws.send(json.dumps({"event": "auth", "args": [creds["token"]]}))
            while True:
                now = loop.time()
                if now >= deadline or now - last_line >= quiet_seconds:
                    return
                wait = min(deadline, last_line + quiet_seconds) - now
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=wait)
                except TimeoutError:
                    return
                msg = json.loads(raw)
                event, args = msg.get("event"), msg.get("args") or []
                if event == "auth success":
                    await ws.send(json.dumps({"event": "send logs", "args": [None]}))
                elif event == "console output" and args:
                    lines.append(str(args[0]))
                    last_line = loop.time()
                elif event == "status" and args:
                    print(f"Состояние: {args[0]}")
                elif event in ("jwt error", "token expired"):
                    raise RuntimeError(f"websocket: {event} {args}")

    asyncio.run(collect())
    print(f"Последние строки консоли ({min(len(lines), limit)} из {len(lines)}):")
    for line in lines[-limit:]:
        print("  " + redact(line))
    return 0


def main() -> int:
    mode = (sys.argv[1] if len(sys.argv) > 1 else "deploy").strip()
    url = os.environ.get("PANEL_URL") or "https://panel.frienworld.space"
    server = os.environ.get("SERVER_ID") or "75511c5e"
    link = (os.environ.get("SERVER_URL") or "").strip()
    if link:
        try:
            url, server = parse_server_url(link)
        except ValueError as exc:
            print(f"::error::PTERODACTYL_SERVER_URL: {exc}")
            return 1
    print(f"Панель: {url}, сервер: {server}")
    key = os.environ.get("API_KEY") or ""
    if not key:
        print("::error::Не задан секрет PTERODACTYL_API_KEY (Client API key панели)")
        return 1
    p = Panel(url, server, key)
    try:
        if mode == "logs":
            return console_logs(p, url)
        if mode == "servers":
            list_servers(p)
            return 0
        if mode == "inspect":
            inspect(p)
            return 0
        if mode == "bootstrap":
            return bootstrap(p)
        if mode == "deploy":
            return deploy(p)
    except ApiError as exc:
        hint = ""
        if exc.status in (401, 403):
            hint = " — ключ неверный, не клиентский (нужен ptlc_…) или у пользователя нет доступа к серверу"
        elif exc.status == 404:
            hint = " — проверьте SERVER_ID и PANEL_URL"
        print(f"::error::Ошибка API панели: {exc}{hint}")
        return 1
    print(f"::error::Неизвестный режим {mode!r}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
