"""
Модуль проверки и анализа бесплатных прокси (Proxy Checker) для Twitch Drops Farmer.
Поддерживает проверку протоколов HTTP, HTTPS, SOCKS5, SOCKS4 без авторизации (и с авторизацией).
Проверяет доступность Twitch API (или общих HTTP эндпоинтов), замеряет реальный пинг,
отсекает заблокированные (403), мёртвые прокси и позволяет переносить рабочие в общий пул proxies.txt.
"""

import asyncio
import re
import time
from pathlib import Path
from typing import Optional, List, Dict, Any, Set, Tuple

import aiohttp
from aiohttp_socks import (
    ProxyConnector,
    ProxyError,
    ProxyConnectionError,
    ProxyTimeoutError,
)

from .logger import log, _clean_proxy
from config import PROXIES_FILE

# Целевые эндпоинты для проверки
TARGET_URLS = {
    "twitch": "https://id.twitch.tv/oauth2/validate",
    "httpbin": "https://httpbin.org/ip",
    "cloudflare": "https://1.1.1.1/cdn-cgi/trace",
}

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


def parse_single_proxy_line(raw_line: str, default_protocol: str = "http") -> Optional[Dict[str, Any]]:
    """
    Парсит одну строку прокси любого формата:
    - 185.199.229.156:7492
    - http://185.199.229.156:7492
    - socks5://194.233.69.90:443
    - socks4://194.233.69.90:443
    - 192.168.1.1:8080:user:pass
    - http://user:pass@192.168.1.1:8080
    - 10.0.0.1 3128 (разделитель пробел/табуляция)
    - 1.2.3.4:1080 SOCKS5 (с указанием протокола в конце)
    - [2001:db8::1]:8080 (IPv6)
    """
    s = raw_line.strip().strip(",;'\"")
    if not s or s.startswith(("#", "//", ";", "=")):
        return None

    protocol = None
    if "://" in s:
        proto_part, rest = s.split("://", 1)
        protocol = proto_part.lower().strip()
        s = rest.strip()
    else:
        # Проверяем суффикс протокола в конце строки (например "1.2.3.4:8080 socks5")
        parts = s.split()
        if len(parts) >= 2 and parts[-1].lower() in ("http", "https", "socks5", "socks4"):
            protocol = parts[-1].lower()
            s = parts[0]

    # Извлекаем логин/пароль если есть в формате user:pass@host:port
    user = None
    password = None
    if "@" in s:
        auth_part, host_part = s.split("@", 1)
        if ":" in auth_part:
            user, password = auth_part.split(":", 1)
        s = host_part.strip()

    host = ""
    port = 0

    # Проверка IPv6 в квадратных скобках [2001:db8::1]:8080
    if s.startswith("[") and "]:" in s:
        b_end = s.index("]:")
        host = s[1:b_end].strip()
        port_part = s[b_end + 2:].strip()
        c_parts = port_part.split(":")
        port_str = c_parts[0]
        if len(c_parts) >= 3 and not user:
            user = c_parts[1].strip()
            password = c_parts[2].strip()
    else:
        colon_parts = s.split(":")
        if len(colon_parts) == 4 and not user:
            # host:port:user:pass
            host = colon_parts[0].strip()
            port_str = colon_parts[1].strip()
            user = colon_parts[2].strip()
            password = colon_parts[3].strip()
        elif len(colon_parts) == 2:
            host = colon_parts[0].strip()
            port_str = colon_parts[1].strip()
        elif len(s.split()) == 2:
            # host port через пробел или табуляцию
            host, port_str = s.split()
        else:
            return None

    try:
        port = int(port_str.strip())
        if not (1 <= port <= 65535):
            return None
    except ValueError:
        return None

    host = host.strip()
    if not host or len(host) < 3:
        return None

    # Определение итогового протокола
    explicit_proto = bool(protocol)
    if not protocol:
        p_def = default_protocol.lower().strip()
        protocol = "http" if p_def == "auto" else p_def

    if protocol not in ("http", "https", "socks5", "socks4"):
        protocol = "http"

    clean = f"{host}:{port}"

    # Формируем полный URL для подключения
    if user and password:
        proxy_url = f"{protocol}://{user}:{password}@{host}:{port}"
        pool_line = f"{host}:{port}:{user}:{password}" if protocol in ("http", "https") else proxy_url
    else:
        proxy_url = f"{protocol}://{host}:{port}"
        pool_line = f"{host}:{port}" if protocol in ("http", "https") else f"{protocol}://{host}:{port}"

    return {
        "raw": raw_line.strip(),
        "clean": clean,
        "host": host,
        "port": port,
        "protocol": protocol,
        "explicit_proto": explicit_proto,
        "proxy_url": proxy_url,
        "pool_line": pool_line,
        "user": user,
        "password": password,
        "has_auth": bool(user and password),
    }


def parse_free_proxies_input(text: str, default_protocol: str = "http") -> List[Dict[str, Any]]:
    """
    Разбирает многострочный ввод прокси, фильтрует дубликаты и невалидные строки.
    """
    if not text:
        return []

    lines = [l.strip() for l in text.replace("\r", "").split("\n")]
    seen_keys: Set[str] = set()
    result: List[Dict[str, Any]] = []

    for idx, line in enumerate(lines, 1):
        if not line or line.startswith(("#", "//", ";", "=")):
            continue
        parsed = parse_single_proxy_line(line, default_protocol=default_protocol)
        if not parsed:
            continue

        # Уникальный ключ для дедупликации в рамках списка
        unique_key = f"{parsed['protocol']}://{parsed['clean']}".lower()
        if unique_key in seen_keys:
            continue
        seen_keys.add(unique_key)

        parsed["index"] = len(result) + 1
        result.append(parsed)

    return result


async def _execute_proxy_request(
    protocol: str,
    proxy_url: str,
    target_url: str,
    timeout_sec: float,
) -> Tuple[int, int]:
    """
    Выполняет HTTP-запрос через прокси и возвращает (http_status, ping_ms).
    """
    t0 = time.perf_counter()
    timeout_obj = aiohttp.ClientTimeout(
        total=timeout_sec,
        connect=min(timeout_sec, 4.0),
        sock_read=timeout_sec,
    )
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "*/*",
        "Connection": "close",
    }

    if protocol in ("socks5", "socks4"):
        connector = ProxyConnector.from_url(proxy_url, ssl=False)
        async with aiohttp.ClientSession(connector=connector, timeout=timeout_obj) as session:
            async with session.get(target_url, headers=headers, ssl=False) as resp:
                ping_ms = max(1, int((time.perf_counter() - t0) * 1000))
                return resp.status, ping_ms
    else:
        # Стандартный HTTP/HTTPS прокси
        async with aiohttp.ClientSession(timeout=timeout_obj) as session:
            async with session.get(target_url, proxy=proxy_url, headers=headers, ssl=False) as resp:
                ping_ms = max(1, int((time.perf_counter() - t0) * 1000))
                return resp.status, ping_ms


async def check_single_proxy(
    proxy_info: Dict[str, Any],
    target: str = "twitch",
    timeout: float = 5.0,
    allow_fallback: bool = True,
    allow_auto_fallback: bool = True,
) -> Dict[str, Any]:
    """
    Проверяет отдельный прокси на доступность выбранного целевого сервиса.
    """
    target_url = TARGET_URLS.get(target, TARGET_URLS["twitch"])
    current_proto = proxy_info["protocol"]
    current_proxy_url = proxy_info["proxy_url"]
    pool_line = proxy_info["pool_line"]

    status_code: Optional[int] = None
    ping_ms: Optional[int] = None
    alive = False
    status_text = ""
    error_desc = ""

    enable_fallback = bool(allow_fallback and allow_auto_fallback)
    protocols_to_try = [current_proto]
    # Если пользователь выбрал Авто-протокол и протокол не был явно указан в строке,
    # пробуем fallback на альтернативный протокол при сбое
    if enable_fallback and not proxy_info.get("explicit_proto"):
        if current_proto == "http":
            protocols_to_try.append("socks5")
        elif current_proto == "socks5":
            protocols_to_try.append("http")

    for try_proto in protocols_to_try:
        test_url = current_proxy_url
        if try_proto != current_proto:
            host, port = proxy_info["host"], proxy_info["port"]
            if proxy_info.get("has_auth"):
                u, p = proxy_info["user"], proxy_info["password"]
                test_url = f"{try_proto}://{u}:{p}@{host}:{port}"
            else:
                test_url = f"{try_proto}://{host}:{port}"

        try:
            code, ping = await _execute_proxy_request(
                protocol=try_proto,
                proxy_url=test_url,
                target_url=target_url,
                timeout_sec=timeout,
            )
            status_code = code
            ping_ms = ping

            # Анализ ответа целевого сервера
            if target == "twitch":
                # Twitch validate без OAuth токена возвращает 401 ("missing authorization token")
                # или 200/400. Любой из них подтверждает успешное прохождение через прокси к серверам Twitch!
                if status_code in (401, 200, 400):
                    alive = True
                    status_text = f"Работает (Twitch OK, {ping_ms} ms)"
                elif status_code == 403:
                    alive = False
                    status_text = "Блокировка Twitch (403 Forbidden)"
                    error_desc = "IP заблокирован Twitch или Cloudflare"
                elif status_code == 429:
                    alive = False
                    status_text = "Лимит запросов Twitch (429 Rate Limit)"
                    error_desc = "Слишком много запросов с этого IP"
                else:
                    alive = False
                    status_text = f"HTTP {status_code} от Twitch"
                    error_desc = f"Неожиданный ответ сервера: {status_code}"
            else:
                # Общий HTTP (httpbin, cloudflare)
                if 200 <= status_code < 400:
                    alive = True
                    status_text = f"Работает (HTTP {status_code}, {ping_ms} ms)"
                else:
                    alive = False
                    status_text = f"HTTP {status_code}"
                    error_desc = f"Код ошибки: {status_code}"

            if alive:
                # Если успешно подключились по SOCKS5 после сбоя HTTP, обновляем протокол
                if try_proto != current_proto:
                    current_proto = try_proto
                    if not proxy_info.get("has_auth"):
                        pool_line = f"{try_proto}://{proxy_info['clean']}"
                    else:
                        pool_line = test_url
                break

        except (asyncio.TimeoutError, TimeoutError, ProxyTimeoutError):
            alive = False
            status_text = f"Таймаут (>{timeout:.1f} сек)"
            error_desc = "Прокси не ответил вовремя"
        except ProxyConnectionError as e:
            alive = False
            status_text = "Отказ соединения SOCKS"
            error_desc = str(e)
        except ProxyError as e:
            alive = False
            status_text = "Ошибка SOCKS протокола"
            error_desc = str(e)
        except aiohttp.ClientHttpProxyError as e:
            alive = False
            status_text = f"Ошибка прокси (HTTP {e.status})"
            error_desc = str(e.message or e)
        except aiohttp.ClientProxyConnectionError as e:
            alive = False
            status_text = "Отказ подключения к прокси"
            error_desc = "Прокси-сервер сбросил соединение"
        except aiohttp.ClientConnectorError as e:
            alive = False
            status_text = "Не удалось подключиться к прокси"
            error_desc = str(e)
        except aiohttp.ClientSSLError as e:
            alive = False
            status_text = "Ошибка SSL рукопожатия"
            error_desc = "SSL Handshake Failed"
        except Exception as e:
            alive = False
            err_name = type(e).__name__
            err_str = str(e)
            if "socks" in err_str.lower() or "socks" in err_name.lower():
                status_text = "Ошибка SOCKS прокси"
            elif "timeout" in err_str.lower() or "timeout" in err_name.lower():
                status_text = f"Таймаут (>{timeout:.1f} сек)"
            else:
                status_text = "Ошибка соединения"
            error_desc = f"{err_name}: {err_str[:80]}"

        # Если упало по таймауту на первой попытке, не имеет смысла тратить еще таймаут на SOCKS5
        if not alive and "Таймаут" in status_text:
            break

    return {
        "index": proxy_info.get("index", 1),
        "raw": proxy_info["raw"],
        "clean": proxy_info["clean"],
        "protocol": current_proto.upper(),
        "pool_line": pool_line,
        "alive": alive,
        "ping_ms": ping_ms,
        "status_code": status_code,
        "status_text": status_text,
        "error": error_desc,
        "has_auth": proxy_info.get("has_auth", False),
    }


class ProxyCheckerManager:
    """Управляющий класс чекера бесплатных прокси с асинхронным пулом воркеров."""

    def __init__(self):
        self.running: bool = False
        self.should_stop: bool = False
        self.task: Optional[asyncio.Task] = None
        self.started_at: float = 0.0
        self.finished_at: float = 0.0
        self.total: int = 0
        self.checked: int = 0
        self.working_count: int = 0
        self.failed_count: int = 0
        self.target: str = "twitch"
        self.protocol_mode: str = "http"
        self.timeout: float = 5.0
        self.concurrency: int = 30
        self.results: List[Dict[str, Any]] = []
        self.working_proxies: List[str] = []  # Список валидных pool_line

    def get_status(self, since_index: int = 0) -> Dict[str, Any]:
        """Возвращает текущее состояние чекера и результаты."""
        elapsed = 0.0
        if self.started_at > 0:
            end_time = self.finished_at if (not self.running and self.finished_at > 0) else time.time()
            elapsed = round(max(0.0, end_time - self.started_at), 1)

        pct = 0
        if self.total > 0:
            pct = int(min(100, round((self.checked / self.total) * 100)))

        # Вычисляем средний пинг среди живых прокси
        alive_pings = [r["ping_ms"] for r in self.results if r.get("alive") and r.get("ping_ms")]
        avg_ping = int(sum(alive_pings) / len(alive_pings)) if alive_pings else 0

        # Возвращаем порцию результатов (или все)
        if since_index > 0:
            res_slice = self.results[since_index:]
        else:
            res_slice = self.results

        return {
            "ok": True,
            "running": self.running,
            "total": self.total,
            "checked": self.checked,
            "working_count": self.working_count,
            "failed_count": self.failed_count,
            "progress_pct": pct,
            "avg_ping": avg_ping,
            "elapsed_sec": elapsed,
            "target": self.target,
            "results": res_slice,
            "total_results_count": len(self.results),
            "working_proxies": self.working_proxies,
        }

    async def start(
        self,
        raw_text: str,
        protocol: str = "http",
        target: str = "twitch",
        timeout: float = 5.0,
        concurrency: int = 30,
    ) -> Dict[str, Any]:
        """Запускает проверку списка прокси в фоновой задаче."""
        if self.running:
            return {"ok": False, "error": "Чекер прокси уже запущен! Дождитесь окончания или остановите его."}

        parsed_items = parse_free_proxies_input(raw_text, default_protocol=protocol)
        if not parsed_items:
            return {"ok": False, "error": "Не найдено ни одного валидного прокси в введённом тексте!"}

        self.running = True
        self.should_stop = False
        self.started_at = time.time()
        self.finished_at = 0.0
        self.total = len(parsed_items)
        self.checked = 0
        self.working_count = 0
        self.failed_count = 0
        self.target = target
        self.protocol_mode = protocol
        self.timeout = max(1.0, min(20.0, float(timeout)))
        self.concurrency = max(1, min(100, int(concurrency)))
        self.results = []
        self.working_proxies = []

        self.task = asyncio.create_task(self._run_checker(parsed_items))
        log.info(
            f"[ЧЕКЕР ПРОКСИ] Запуск проверки: {self.total} прокси, цель={self.target}, "
            f"протокол={self.protocol_mode}, потоков={self.concurrency}, таймаут={self.timeout}с"
        )
        return {
            "ok": True,
            "message": f"Чекер запущен для {self.total} прокси",
            "total": self.total,
        }

    def stop(self) -> Dict[str, Any]:
        """Останавливает выполняющуюся проверку."""
        if not self.running:
            return {"ok": True, "message": "Чекер не был запущен"}

        self.should_stop = True
        if self.task and not self.task.done():
            self.task.cancel()

        self.running = False
        self.finished_at = time.time()
        log.warning(f"[ЧЕКЕР ПРОКСИ] Проверка остановлена пользователем ({self.checked}/{self.total} проверено)")
        return {"ok": True, "message": "Чекер остановлен"}

    async def _run_checker(self, items: List[Dict[str, Any]]):
        """Внутренний воркер проверки прокси с ограничением параллельности через очередь воркеров."""
        queue: asyncio.Queue = asyncio.Queue()
        for it in items:
            queue.put_nowait(it)

        allow_fallback = (self.protocol_mode == "auto")
        worker_count = min(max(1, self.concurrency), len(items)) if items else 1

        async def _worker():
            while not self.should_stop:
                try:
                    p_item = queue.get_nowait()
                except asyncio.QueueEmpty:
                    break

                try:
                    res = await check_single_proxy(
                        proxy_info=p_item,
                        target=self.target,
                        timeout=self.timeout,
                        allow_fallback=allow_fallback,
                    )
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    res = {
                        "index": p_item.get("index", 1),
                        "raw": p_item["raw"],
                        "clean": p_item["clean"],
                        "protocol": p_item["protocol"].upper(),
                        "pool_line": p_item["pool_line"],
                        "alive": False,
                        "ping_ms": None,
                        "status_code": None,
                        "status_text": "Внутренняя ошибка",
                        "error": str(e),
                        "has_auth": p_item.get("has_auth", False),
                    }

                if self.should_stop:
                    break

                self.checked += 1
                if res["alive"]:
                    self.working_count += 1
                    self.working_proxies.append(res["pool_line"])
                else:
                    self.failed_count += 1

                self.results.append(res)
                queue.task_done()

        worker_tasks = [asyncio.create_task(_worker()) for _ in range(worker_count)]
        try:
            await asyncio.gather(*worker_tasks)
        except asyncio.CancelledError:
            self.should_stop = True
            for wt in worker_tasks:
                if not wt.done():
                    wt.cancel()
            await asyncio.gather(*worker_tasks, return_exceptions=True)
        finally:
            self.running = False
            self.finished_at = time.time()
            log.success(
                f"[ЧЕКЕР ПРОКСИ] Проверка завершена: {self.working_count} рабочих из {self.checked} проверенных "
                f"({self.failed_count} нерабочих)"
            )

    def transfer_working_to_pool(
        self,
        selected_proxies: Optional[List[str]] = None,
        skip_duplicates: bool = True,
    ) -> Tuple[int, int, int]:
        """
        Переносит найденные рабочие прокси в общий пул proxies.txt.
        Возвращает: (добавлено_новых, пропущено_дубликатов, всего_в_пуле).
        """
        proxies_to_add = selected_proxies if selected_proxies is not None else self.working_proxies
        if not proxies_to_add:
            from .web.server import _get_proxies_pool_count
            return 0, 0, _get_proxies_pool_count()

        p_file = Path(PROXIES_FILE)
        existing_lines: List[str] = []
        existing_cleans: Set[str] = set()

        if p_file.exists():
            try:
                with open(p_file, "r", encoding="utf-8") as f:
                    for line in f:
                        existing_lines.append(line)
                        s = line.strip()
                        if s and not s.startswith(("#", "=")):
                            existing_cleans.add(_clean_proxy(s).lower())
            except Exception as e:
                log.error(f"[ПУЛ ПРОКСИ] Ошибка чтения {PROXIES_FILE} при переносе: {e}")

        added_lines: List[str] = []
        skipped_dup = 0

        for p_str in proxies_to_add:
            s = p_str.strip()
            if not s:
                continue
            c_key = _clean_proxy(s).lower()
            if skip_duplicates and c_key in existing_cleans:
                skipped_dup += 1
                continue
            existing_cleans.add(c_key)
            added_lines.append(s)

        if added_lines:
            try:
                exists = p_file.exists() and p_file.stat().st_size > 0
                with open(p_file, "a", encoding="utf-8") as f:
                    if not exists:
                        f.write("# Общий пул прокси (proxies.txt)\n")
                        f.write("# Формат: ip:port (или http://user:pass@host:port)\n\n")
                    for l in added_lines:
                        f.write(f"{l}\n")
            except Exception as e:
                log.error(f"[ПУЛ ПРОКСИ] Ошибка записи в {PROXIES_FILE}: {e}")

            # Оповещаем работающего бота об обновлении пула
            from .web.server import _notify_farmer_proxies_updated
            _notify_farmer_proxies_updated()

        from .web.server import _get_proxies_pool_count
        total_count = _get_proxies_pool_count()

        log.success(
            f"[ЧЕКЕР ПРОКСИ] Перенос в общий пул: добавлено {len(added_lines)} шт., "
            f"дубликатов пропущено: {skipped_dup}. Всего в пуле: {total_count}"
        )
        return len(added_lines), skipped_dup, total_count


# Глобальный экземпляр менеджера чекера прокси
proxy_checker_mgr = ProxyCheckerManager()
