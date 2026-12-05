"""
Автоматический модуль пополнения пула прокси из внешних динамических списков URL.
При исчерпании рабочих прокси в пуле скачивает свежие списки, проверяет доступность
к Twitch API и автоматически переносит рабочие в общий пул (proxies.txt) и в активную ротацию.
"""

import asyncio
import json
import random
import time
from pathlib import Path
from typing import List, Dict, Any, Optional

import aiohttp

from .logger import log, _clean_proxy
from .proxy_checker import parse_single_proxy_line, check_single_proxy, proxy_checker_mgr
from .proxy_manager import ProxyManager
from config import PROXIES_FILE

DEFAULT_AUTO_SOURCES = [
    "https://raw.githubusercontent.com/TheSpeedX/SOCKS-List/master/socks5.txt",
    "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/refs/heads/master/http.txt",
    "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/refs/heads/master/socks4.txt",
]

CONFIG_FILE_NAME = "proxy_auto_sources.json"


def _get_config_path() -> Path:
    from pathlib import Path
    return Path(__file__).resolve().parent.parent / CONFIG_FILE_NAME


class ProxyAutoReplenishManager:
    """Управление автоматическим пополнением прокси из внешних автообновляемых источников."""

    def __init__(self):
        self.config_path: Path = _get_config_path()
        self.enabled: bool = True
        self.sources: List[str] = list(DEFAULT_AUTO_SOURCES)
        self.max_per_source: int = 100
        self.check_timeout: float = 5.0
        self.concurrency: int = 35
        self.target: str = "twitch"

        self._lock: asyncio.Lock = asyncio.Lock()
        self._last_replenish_time: float = 0.0
        self._last_replenish_success: bool = False
        self._cooldown_seconds: float = 30.0

        self.load_config()

    def load_config(self) -> Dict[str, Any]:
        """Загрузить конфигурацию из файла JSON."""
        if self.config_path.exists():
            try:
                with open(self.config_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    self.enabled = bool(data.get("enabled", True))
                    srcs = data.get("sources", [])
                    if isinstance(srcs, list) and srcs:
                        self.sources = [str(s).strip() for s in srcs if str(s).strip()]
                    else:
                        self.sources = list(DEFAULT_AUTO_SOURCES)
                    self.max_per_source = max(20, min(500, int(data.get("max_per_source", 100))))
                    self.check_timeout = max(2.0, min(15.0, float(data.get("check_timeout", 5.0))))
                    self.concurrency = max(5, min(100, int(data.get("concurrency", 35))))
                    self.target = str(data.get("target", "twitch"))
            except Exception as e:
                log.warning(f"[АВТО-ПРОКСИ] Ошибка чтения {self.config_path}: {e}")
        else:
            self.save_config()

        return self.get_config_dict()

    def save_config(self, new_data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Сохранить настройки в файл JSON."""
        if new_data:
            if "enabled" in new_data:
                self.enabled = bool(new_data["enabled"])
            if "sources" in new_data and isinstance(new_data["sources"], list):
                self.sources = [str(s).strip() for s in new_data["sources"] if str(s).strip()]
            if "max_per_source" in new_data:
                self.max_per_source = max(20, min(500, int(new_data["max_per_source"])))
            if "check_timeout" in new_data:
                self.check_timeout = max(2.0, min(15.0, float(new_data["check_timeout"])))
            if "concurrency" in new_data:
                self.concurrency = max(5, min(100, int(new_data["concurrency"])))

        cfg = self.get_config_dict()
        try:
            with open(self.config_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
        except Exception as e:
            log.error(f"[АВТО-ПРОКСИ] Ошибка записи в {self.config_path}: {e}")

        return cfg

    def get_config_dict(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "sources": list(self.sources),
            "max_per_source": self.max_per_source,
            "check_timeout": self.check_timeout,
            "concurrency": self.concurrency,
            "target": self.target,
            "default_sources": list(DEFAULT_AUTO_SOURCES),
        }

    def is_enabled(self) -> bool:
        return self.enabled

    @staticmethod
    def detect_protocol_for_url(url: str) -> str:
        """Определить протокол прокси по URL или расширению списка."""
        u_lower = url.lower()
        if "socks5" in u_lower:
            return "socks5"
        if "socks4" in u_lower:
            return "socks4"
        if "http" in u_lower:
            return "http"
        return "http"

    async def fetch_source_proxies(self, url: str, limit: int = 100) -> List[Dict[str, Any]]:
        """
        Скачать список прокси по ссылке и разобрать строки с автоопределением протокола.
        Возвращает список распарсенных прокси (dict).
        """
        url = url.strip()
        if not url:
            return []

        default_proto = self.detect_protocol_for_url(url)
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept": "text/plain, */*",
        }

        parsed_items: List[Dict[str, Any]] = []
        try:
            timeout = aiohttp.ClientTimeout(total=12.0)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url, headers=headers, ssl=False) as resp:
                    if resp.status != 200:
                        log.warning(f"[АВТО-ПРОКСИ] Источник {url} вернул HTTP {resp.status}")
                        return []
                    text = await resp.text(errors="ignore")

            lines = [l.strip() for l in text.replace("\r", "").split("\n") if l.strip()]
            if not lines:
                return []

            # Если строк очень много, делаем случайную выборку (shuffle),
            # чтобы не тестировать один и тот же мёртвый срез в начале файла
            if len(lines) > limit * 3:
                sample_lines = random.sample(lines, min(len(lines), limit * 3))
            else:
                sample_lines = list(lines)
                random.shuffle(sample_lines)

            for line in sample_lines:
                if len(parsed_items) >= limit:
                    break
                p_item = parse_single_proxy_line(line, default_protocol=default_proto)
                if p_item:
                    parsed_items.append(p_item)

        except Exception as e:
            log.warning(f"[АВТО-ПРОКСИ] Не удалось загрузить {url}: {e}")

        return parsed_items

    async def fetch_all_sources_candidates(self, limit_per_source: Optional[int] = None) -> List[Dict[str, Any]]:
        """
        Загрузить кандидатов со всех настроенных URL-источников параллельно.
        """
        lim = limit_per_source or self.max_per_source
        tasks = [self.fetch_source_proxies(u, limit=lim) for u in self.sources if u.strip()]
        if not tasks:
            return []

        results = await asyncio.gather(*tasks, return_exceptions=True)
        all_candidates: List[Dict[str, Any]] = []
        seen_cleans = set()

        for res in results:
            if isinstance(res, list):
                for item in res:
                    clean_key = f"{item['protocol']}://{item['clean']}".lower()
                    if clean_key not in seen_cleans:
                        seen_cleans.add(clean_key)
                        all_candidates.append(item)

        random.shuffle(all_candidates)
        return all_candidates

    async def check_candidates(
        self,
        candidates: List[Dict[str, Any]],
        max_working_target: int = 25,
    ) -> List[Dict[str, Any]]:
        """
        Быстрая параллельная проверка кандидатов на доступность к Twitch API.
        Возвращает список успешно прошедших проверку элементов.
        """
        if not candidates:
            return []

        working: List[Dict[str, Any]] = []
        queue: asyncio.Queue = asyncio.Queue()
        for item in candidates:
            queue.put_nowait(item)

        concurrency = min(self.concurrency, len(candidates))
        timeout = self.check_timeout

        async def _worker():
            while not queue.empty():
                if len(working) >= max_working_target:
                    break
                try:
                    p_info = queue.get_nowait()
                except asyncio.QueueEmpty:
                    break

                try:
                    res = await check_single_proxy(
                        proxy_info=p_info,
                        target=self.target,
                        timeout=timeout,
                        allow_fallback=True,
                    )
                    if res.get("alive"):
                        working.append(res)
                except Exception:
                    pass
                finally:
                    queue.task_done()

        workers = [asyncio.create_task(_worker()) for _ in range(concurrency)]
        await asyncio.gather(*workers, return_exceptions=True)

        return working

    async def replenish_working_proxies(
        self,
        proxy_mgr: Optional[ProxyManager] = None,
        target_login: str = "",
        current_proxy: Optional[str] = None,
        min_working_to_find: int = 0,
        force_fetch: bool = False,
        **kwargs,
    ) -> Optional[str]:
        """
        Главный метод автопополнения:
        1. Если авто-режим выключен — сразу возвращает None.
        2. Защищён asyncio.Lock от параллельного запуска несколькими воркерами.
        3. Если force_fetch=False: проверяет, нет ли уже свободных прокси в proxy_mgr.
        4. Скачивает свежие списки со всех URL.
        5. Проверяет кандидатов против Twitch API.
        6. Записывает рабочие прокси в общий пул (proxies.txt).
        7. Добавляет их в proxy_mgr (и уведомляет farmer).
        8. Возвращает новый свободный прокси для target_login.
        """
        if not self.enabled:
            return None

        # Блокировка от одновременных запусков многими воркерами
        async with self._lock:
            # 0. Если proxy_mgr не передан напрямую, пытаемся взять у фермера
            if not proxy_mgr:
                try:
                    from .web.server import _farmer_ref
                    farmer = _farmer_ref
                    if farmer:
                        proxy_mgr = getattr(farmer, "global_proxy_mgr", None) or getattr(farmer, "default_proxy_mgr", None)
                except Exception:
                    pass

            now = time.time()

            # Если не запрошено принудительное скачивание свежих URL — сначала проверяем доступные слоты
            if not force_fetch:
                # 1. СНАЧАЛА проверяем: возможно, пока мы ждали в очереди lock,
                # другой воркер УЖЕ пополнил пул или в proxy_mgr УЖЕ ЕСТЬ свободный прокси!
                if proxy_mgr and proxy_mgr.has_proxies:
                    assigned = proxy_mgr.get_unused_proxy(target_login, current_proxy=current_proxy, allow_overload=False)
                    if assigned:
                        log.info(
                            f"[АВТО-ПРОКСИ] 🎯 Для '{target_login}' взят уже доступный рабочий прокси из пула: {_clean_proxy(assigned)}"
                        )
                        return assigned

                # 2. Проверяем, есть ли уже рабочие прокси в сохранённом пуле proxies.txt (если в proxy_mgr не было)
                if proxy_mgr and not proxy_mgr.has_proxies:
                    from .loader import load_proxies
                    from config import PROXIES_FILE
                    root_proxies = load_proxies(PROXIES_FILE, silent=True)
                    if root_proxies:
                        added_cnt = proxy_mgr.add_proxies(root_proxies)
                        if added_cnt > 0:
                            assigned = proxy_mgr.get_unused_proxy(target_login, current_proxy=current_proxy, allow_overload=False)
                            if assigned:
                                log.info(
                                    f"[АВТО-ПРОКСИ] 📦 Для '{target_login}' взят прокси из сохранённого пула proxies.txt ({len(root_proxies)} шт.): {_clean_proxy(assigned)}"
                                )
                                return assigned

                # 3. Если другой воркер только что успешно пополнил пул (< 60 сек назад),
                # проверяем, появился ли свободный прокси прямо сейчас
                if (now - self._last_replenish_time) < 60.0 and self._last_replenish_success:
                    if proxy_mgr:
                        assigned = proxy_mgr.get_unused_proxy(target_login, current_proxy=current_proxy, allow_overload=False)
                        if assigned:
                            return assigned

                # Проверка кулдауна после недавней неудачной попытки (чтобы не зацикливать при отсутствии сети)
                if (now - self._last_replenish_time) < self._cooldown_seconds and not self._last_replenish_success:
                    log.warning(
                        f"[АВТО-ПРОКСИ] Предыдущее пополнение не нашло рабочих прокси. "
                        f"Кулдаун ещё {int(self._cooldown_seconds - (now - self._last_replenish_time))} сек..."
                    )
                    return None

            self._last_replenish_success = False

            target_info_str = f"'{target_login}'" if target_login else "чекера"
            log.info(
                f"[АВТО-ПРОКСИ] 🤖 Запущен поиск и проверка рабочих прокси для {target_info_str} "
                f"из {len(self.sources)} внешних списков URL..."
            )

            # 1. Скачиваем кандидатов
            candidates = await self.fetch_all_sources_candidates(limit_per_source=self.max_per_source)
            if not candidates:
                log.warning("[АВТО-ПРОКСИ] ❌ Не удалось получить кандидатов ни из одного URL-источника!")
                return None

            log.info(
                f"[АВТО-ПРОКСИ] 📥 Загружено {len(candidates)} кандидатов. "
                f"Проверяем коннект к Twitch API ({self.concurrency} потоков, таймаут {self.check_timeout}с)..."
            )

            # 2. Проверяем кандидатов
            target_alive = max(30, int(min_working_to_find or 0))
            alive_results = await self.check_candidates(candidates, max_working_target=target_alive)
            if not alive_results:
                self._last_replenish_time = time.time()
                log.warning(
                    f"[АВТО-ПРОКСИ] ⚠️ Проверено {len(candidates)} прокси из онлайн-списков, "
                    f"но ни один не ответил успешно на запрос Twitch API."
                )
                return None

            working_pool_lines = [r["pool_line"] for r in alive_results if r.get("pool_line")]
            self._last_replenish_success = True
            self._last_replenish_time = time.time()

            # 3. Переносим в общий пул proxies.txt
            added, skipped, total_pool = proxy_checker_mgr.transfer_working_to_pool(
                selected_proxies=working_pool_lines,
                skip_duplicates=True,
            )

            # 4. Добавляем в локальный менеджер прокси воркера
            if proxy_mgr:
                proxy_mgr.add_proxies(working_pool_lines)

            # 5. Синхронизируем со ВСЕМИ менеджерами фермера и запускаем новые слоты воркеров
            try:
                from .web.server import _farmer_ref
                farmer = _farmer_ref
                if farmer:
                    if getattr(farmer, "global_proxy_mgr", None):
                        farmer.global_proxy_mgr.add_proxies(working_pool_lines)
                    if getattr(farmer, "default_proxy_mgr", None):
                        farmer.default_proxy_mgr.add_proxies(working_pool_lines)
                    if hasattr(farmer, "game_proxy_mgrs"):
                        for pm in farmer.game_proxy_mgrs.values():
                            pm.add_proxies(working_pool_lines)

                    # Сохраняем также в папки игр games/<game>/proxies.txt (если режим папок)
                    from config import GAMES_DIR, TOTAL_PROXY_MODE
                    if not TOTAL_PROXY_MODE:
                        g_path = Path(GAMES_DIR)
                        if g_path.exists():
                            for gf in g_path.iterdir():
                                if gf.is_dir():
                                    gp_file = gf / "proxies.txt"
                                    existing = set()
                                    if gp_file.exists():
                                        with open(gp_file, "r", encoding="utf-8") as f:
                                            existing = {line.strip() for line in f if line.strip()}
                                    new_lines = [p for p in working_pool_lines if p not in existing]
                                    if new_lines:
                                        with open(gp_file, "a", encoding="utf-8") as f:
                                            for p in new_lines:
                                                f.write(f"{p}\n")

                    # Немедленно расширяем рабочие слоты воркеров для ожидающих аккаунтов!
                    if hasattr(farmer, "_ensure_worker_slots"):
                        farmer._ensure_worker_slots()
            except Exception as e_sync:
                log.warning(f"[АВТО-ПРОКСИ] Ошибка синхронизации менеджеров фермера: {e_sync}")

            log.success(
                f"[АВТО-ПРОКСИ] ✅ Найдено {len(working_pool_lines)} рабочих прокси! "
                f"Добавлено в proxies.txt: {added} шт. Всего в пуле: {total_pool}. Прокси распределены по аккаунтам."
            )

            # 6. Возвращаем подходящий прокси для запрашивающего аккаунта
            if proxy_mgr:
                return proxy_mgr.get_unused_proxy(target_login, current_proxy=current_proxy)

            return working_pool_lines[0] if working_pool_lines else None

    async def replenish_for_queue(
        self,
        farmer: Any,
        needed_proxies: int,
        queue_size: int = 0,
        free_slots: int = 0,
    ) -> int:
        """
        Автоматический поиск нужного количества работающих прокси для включения
        всех аккаунтов из очереди ожидания в работу, когда текущий пул заполнен (по 5 акк/прокси).
        """
        if not self.enabled or needed_proxies <= 0:
            return 0

        # Если уже идёт процесс пополнения — не запускаем параллельный дубликат
        if self._lock.locked():
            return 0

        async with self._lock:
            from config import ACCOUNTS_PER_PROXY

            # 1. Повторная проверка: возможно, пока ждали блокировку, слоты уже освободились
            # или другой процесс добавил прокси
            if farmer and hasattr(farmer, "get_total_proxy_capacity_stats"):
                st = farmer.get_total_proxy_capacity_stats()
                cur_free = st.get("free_slots", 0)
                cur_q = farmer.account_queue.qsize() if hasattr(farmer, "account_queue") else 0
                if cur_free >= cur_q or cur_q == 0:
                    return 0
                uncovered = cur_q - cur_free
                needed_proxies = max(1, (uncovered + ACCOUNTS_PER_PROXY - 1) // ACCOUNTS_PER_PROXY)
                queue_size = cur_q
                free_slots = cur_free

            # 2. Кулдаун после недавней неудачной попытки
            now = time.time()
            if (now - self._last_replenish_time) < self._cooldown_seconds and not self._last_replenish_success:
                rem = int(self._cooldown_seconds - (now - self._last_replenish_time))
                log.warning(
                    f"[АВТО-ПРОКСИ] ⏳ В очереди ожидает {queue_size} акк., но предыдущий поиск не нашёл рабочих прокси. "
                    f"Кулдаун ещё {rem} сек..."
                )
                return 0

            log.info(
                f"[АВТО-ПРОКСИ] 🎯 В очереди ожидает {queue_size} акк. (на всех прокси уже по {ACCOUNTS_PER_PROXY} акк., свободных мест: {free_slots}). "
                f"Ищем {needed_proxies} работающих прокси из списков URL, чтобы включить всю очередь в работу..."
            )

            # 3. Скачиваем кандидатов с URL-источников
            candidates_per_source = max(self.max_per_source, min(350, (needed_proxies * 40) // max(1, len(self.sources)) + 30))
            candidates = await self.fetch_all_sources_candidates(limit_per_source=candidates_per_source)
            if not candidates:
                self._last_replenish_time = time.time()
                self._last_replenish_success = False
                log.warning("[АВТО-ПРОКСИ] ❌ Не удалось получить кандидатов ни из одного URL-источника!")
                return 0

            log.info(
                f"[АВТО-ПРОКСИ] 📥 Загружено {len(candidates)} кандидатов. "
                f"Проверяем коннект к Twitch API ({self.concurrency} потоков, цель: {needed_proxies} рабочих прокси)..."
            )

            # 4. Проверяем кандидатов против Twitch API
            # Ограничиваем цель: ровно needed_proxies (или с запасом +1, но не больше 50)
            target_target = min(50, needed_proxies)
            alive_results = await self.check_candidates(candidates, max_working_target=target_target)

            if not alive_results:
                self._last_replenish_time = time.time()
                self._last_replenish_success = False
                log.warning(
                    f"[АВТО-ПРОКСИ] ⚠️ Проверено {len(candidates)} кандидатов, "
                    f"но ни один не ответил успешно на запрос Twitch API для очереди."
                )
                return 0

            working_pool_lines = [r["pool_line"] for r in alive_results if r.get("pool_line")]
            self._last_replenish_success = True
            self._last_replenish_time = time.time()

            # 5. Переносим найденные прокси в общий пул proxies.txt
            added, skipped, total_pool = proxy_checker_mgr.transfer_working_to_pool(
                selected_proxies=working_pool_lines,
                skip_duplicates=True,
            )

            # 6. Добавляем в менеджеры фермера
            try:
                if getattr(farmer, "global_proxy_mgr", None):
                    farmer.global_proxy_mgr.add_proxies(working_pool_lines)
                if getattr(farmer, "default_proxy_mgr", None):
                    farmer.default_proxy_mgr.add_proxies(working_pool_lines)
                if hasattr(farmer, "game_proxy_mgrs"):
                    for pm in farmer.game_proxy_mgrs.values():
                        pm.add_proxies(working_pool_lines)

                # Сохраняем в папки игр (если TOTAL_PROXY_MODE = False)
                from config import GAMES_DIR, TOTAL_PROXY_MODE
                if not TOTAL_PROXY_MODE:
                    g_path = Path(GAMES_DIR)
                    if g_path.exists():
                        for gf in g_path.iterdir():
                            if gf.is_dir():
                                gp_file = gf / "proxies.txt"
                                existing = set()
                                if gp_file.exists():
                                    with open(gp_file, "r", encoding="utf-8") as f:
                                        existing = {line.strip() for line in f if line.strip()}
                                new_lines = [p for p in working_pool_lines if p not in existing]
                                if new_lines:
                                    with open(gp_file, "a", encoding="utf-8") as f:
                                        for p in new_lines:
                                            f.write(f"{p}\n")
            except Exception as e_sync:
                log.warning(f"[АВТО-ПРОКСИ] Ошибка синхронизации менеджеров фермера: {e_sync}")

            # 7. Немедленно расширяем рабочие слоты воркеров фермера!
            if hasattr(farmer, "_ensure_worker_slots"):
                farmer._ensure_worker_slots()
            if hasattr(farmer, "_sync_stats"):
                farmer._sync_stats()

            added_cap = len(working_pool_lines) * ACCOUNTS_PER_PROXY
            log.success(
                f"[АВТО-ПРОКСИ] ⚡ Найдено {len(working_pool_lines)} из {needed_proxies} необходимых прокси "
                f"(+{added_cap} мест для аккаунтов, всего в пуле: {total_pool}). "
                f"Слоты расширены — аккаунты из очереди включаются в работу!"
            )
            return len(working_pool_lines)


# Глобальный синглтон менеджера автопополнения
proxy_auto_replenish_mgr = ProxyAutoReplenishManager()
