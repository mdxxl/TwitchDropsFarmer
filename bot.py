"""
Twitch Drops Farmer — главный модуль.
Асинхронный мультиаккаунтный бот для фарма дропов.

Логика работы:
1. Загружаем N аккаунтов, каждый получает свой воркер
2. Пропускаем аккаунты, уже завершённые (по state.json)
3. Воркер проверяет инвентарь → определяет целевую ИГРУ
4. Ищет стримера этой игры с тегом DropsEnabled
5. Шлёт heartbeat каждые 60с, проверяет прогресс каждые 120с
6. Когда дроп на 100% → клейм → звуковое оповещение → сохранение в state.json
7. Когда ВСЕ дропы кампании заклеймлены → аккаунт → ready_for_sale.txt → стоп
8. При перезапуске — продолжаем с того места, где остановились
"""
import asyncio
import sys
import time
import random
from pathlib import Path
from typing import Optional
from datetime import datetime

PROJECT_ROOT = Path(__file__).resolve().parent

from config import (
    HEARTBEAT_INTERVAL,
    DROP_CHECK_INTERVAL,
    STREAMER_CHECK_INTERVAL,
    RECONNECT_DELAY,
    TARGET_GAME,
    READY_FILE,
    COMPACT_MODE,
    ACCOUNTS_PER_PROXY,
    MAX_CONCURRENT_ACCOUNTS,
    GAMES_DIR,
    ACCOUNTS_FILE,
    PROXIES_FILE,
    MAX_PROXY_RETRIES,
    TOTAL_PROXY_MODE,
    RENDER_MODE,
    WEB_ENABLED,
    WEB_HOST,
    WEB_PORT,
    WEB_USERNAME,
)
from boost_core.web import start_web_server, stop_web_server
from boost_core import (
    Account, StreamerInfo, DropProgress,
    TwitchAPI, DropsPulse, normalize_game_name,
    load_accounts, load_all_game_accounts, load_proxies, load_all_game_proxies, find_game_proxy_file,
    assign_proxies, save_ready_account,
    StateManager, MultiGameStateManager, AccountState,
    log, console, _clean_proxy,
    ProxyManager,
    proxy_auto_replenish_mgr,
)

# Безопасный импорт ClaimResult и matches_game_name с fallback
try:
    from boost_core import ClaimResult
except ImportError:
    try:
        from boost_core.models import ClaimResult
    except ImportError:
        from dataclasses import dataclass
        @dataclass
        class ClaimResult:  # type: ignore
            success: bool
            status: str = ""
            error_code: str = ""
            error_message: str = ""
            is_account_connected: bool = False
            def __bool__(self) -> bool:
                return self.success
            @property
            def is_link_required(self) -> bool:
                return self.error_code == "ACCOUNT_LINK_REQUIRED"

try:
    from boost_core import matches_game_name
except ImportError:
    try:
        from boost_core.twitch_api import matches_game_name
    except ImportError:
        def matches_game_name(name1: str, name2: str) -> bool:  # type: ignore
            if not name1 or not name2:
                return False
            n1 = normalize_game_name(name1)
            n2 = normalize_game_name(name2)
            if not n1 or not n2:
                return False
            if n1 == n2:
                return True
            if len(n1) >= 4 and len(n2) >= 4:
                if n1 in n2 or n2 in n1:
                    return True
            return False


class AccountWorker:
    """
    Воркер для одного аккаунта.
    
    Жизненный цикл:
    - Валидация токена
    - Загрузка сохранённого состояния (из state.json)
    - Определение целевой игры (из инвентаря или конфига)
    - Поиск стримера с DropsEnabled для этой игры
    - Цикл: heartbeat → проверка дропов → клейм → проверка стримера
    - Когда все дропы собраны → ready_for_sale.txt → остановка
    """

    def __init__(
        self,
        account: Account,
        state_mgr: StateManager,
        worker_id: int = 0,
        proxy_mgr: Optional[ProxyManager] = None,
        on_stats_update=None,
        farmer=None,
    ):
        self.account = account
        self.state_mgr = state_mgr
        self.worker_id = worker_id
        self.proxy_mgr = proxy_mgr
        self._on_stats_update = on_stats_update
        self.farmer = farmer
        self.api = TwitchAPI(account, proxy=account.proxy, on_proxy_dead=self.rotate_proxy)
        self.current_streamer: Optional[StreamerInfo] = None
        self.available_streamers: list[StreamerInfo] = []
        self._running = True
        self._last_heartbeat = 0.0
        self._last_drop_check = 0.0
        self._last_streamer_check = 0.0
        self._last_state_save = 0.0
        self._heartbeat_count = 0
        self._target_game: str = account.target_game or TARGET_GAME
        self._all_drops_done = False
        self._start_time = 0.0
        self._catalog: dict = {}
        self._active_exclusive_target: str = ""
        self._active_drop_eta: Optional[int] = None
        self._active_drop_progress_pct: float = 0.0
        self._active_drop_req: int = 60
        self._active_drop_cur: int = 0
        self._is_rotating_proxy: bool = False
        self._next_heartbeat_interval = HEARTBEAT_INTERVAL + random.uniform(-2.0, 3.0)
        self._next_drop_check_interval = DROP_CHECK_INTERVAL + random.uniform(-5.0, 5.0)
        self._next_streamer_check_interval = STREAMER_CHECK_INTERVAL + random.uniform(-10.0, 10.0)

        # Drops Pulse — playback-сессия, без которой Twitch не засчитывает минуты
        self._pulse = DropsPulse()
        self._last_pulse = time.time()
        self._next_pulse_interval = 10.0 + random.uniform(0.0, 4.0)
        self._pulse_active_logged = False
        self._pulse_network_errors = 0
        self._pulse_transport_errors = 0
        self._last_pulse_error_log: Optional[float] = None

        # Загружаем сохранённое состояние
        self._state: AccountState = state_mgr.get(account.login)

    async def rotate_proxy(self, reason: str = "") -> Optional[str]:
        """
        Немедленная замена неработающего или заблокированного прокси:
        1. Исключает неработающий прокси из пула и с диска (proxies.txt).
        2. Ищет доступный незанятый прокси в пуле (< 5 акк).
        3. Если свободных прокси в пуле нет и включено автопополнение — скачивает и проверяет из URL.
        4. Если автопополнение не нашло прокси — берёт наименее загруженный существующий.
        5. Переключает сессию TwitchAPI и обновляет таблицу.
        """
        if self._is_rotating_proxy:
            return self.account.proxy

        self._is_rotating_proxy = True
        try:
            dead_p = self.account.proxy
            p_mgr = self.proxy_mgr
            if not p_mgr and self.farmer:
                p_mgr = self.farmer.get_proxy_manager(self.account.target_game)
                self.proxy_mgr = p_mgr

            new_p = None
            if p_mgr and dead_p:
                p_mgr.mark_dead(dead_p)
                new_p = p_mgr.get_unused_proxy(
                    self.account.login,
                    current_proxy=dead_p,
                    allow_overload=not proxy_auto_replenish_mgr.is_enabled()
                )

            if not new_p and proxy_auto_replenish_mgr.is_enabled():
                new_p = await proxy_auto_replenish_mgr.replenish_working_proxies(
                    proxy_mgr=p_mgr,
                    target_login=self.account.login,
                    current_proxy=dead_p,
                )

            if not new_p and p_mgr and p_mgr.has_proxies:
                new_p = p_mgr.get_unused_proxy(
                    self.account.login,
                    current_proxy=dead_p,
                    allow_overload=True
                )

            if new_p:
                reason_str = f" ({reason})" if reason else ""
                log.warning(
                    f"[{self.account.login}] [СМЕНА ПРОКСИ] Неработающий прокси {_clean_proxy(dead_p)} заменён на {_clean_proxy(new_p)}{reason_str}."
                )
                await self.api.set_proxy(new_p)
                self.account.proxy = new_p
                self.account.errors = 0
                if self.farmer and hasattr(self.farmer, "account_proxy_map"):
                    self.farmer.account_proxy_map[self.account.login.lower()] = _clean_proxy(new_p)
                self._update_table_proxy()
                if self.farmer and hasattr(self.farmer, "trigger_queue_replenish_check"):
                    self.farmer.trigger_queue_replenish_check()
                return new_p
            else:
                log.error(f"[{self.account.login}] ❌ Нет доступных прокси для замены {_clean_proxy(dead_p)}")
                return None
        finally:
            self._is_rotating_proxy = False

    @property
    def is_actively_watching(self) -> bool:
        """Действительно ли аккаунт сейчас подключен к стриму и фармит дроп."""
        return bool(self.current_streamer and not self._all_drops_done)

    def _update_table_proxy(self):
        """Немедленно синхронизировать обновлённый статус и прокси с живой таблицей консоли."""
        watching = self.is_actively_watching
        eta_val = self._active_drop_eta if watching else "AFK"
        log.update_account_state(
            self.account.login,
            self._target_game or "Rust",
            self._state.progress_summary,
            self._state.total_watch_minutes,
            self._state.is_complete,
            eta_minutes=eta_val,
            proxy=self.account.proxy,
            is_watching=watching,
        )

    async def start(self):
        """Запуск воркера."""
        self._start_time = time.time()
        tag = f"[{self.account.login}]"
        log.info(f"{tag} Запуск воркера #{self.worker_id}...")

        # Проверяем — может аккаунт уже завершён?
        if self._state.is_complete:
            log.success(
                f"{tag} Уже завершён! "
                f"Дропов: {self._state.progress_summary} ({self._state.target_game}). "
                "Пропускаем."
            )
            return

        # Показываем сохранённый прогресс
        if self._state.claimed_count > 0:
            log.info(
                f"{tag} Продолжаем с прошлого запуска! "
                f"Уже получено: {self._state.progress_summary} "
                f"({', '.join(self._state.drops_claimed)})"
            )

        # 1. Проверяем валидность токена (с автозаменой прокси если он мёртв со старта)
        login = None
        max_proxy_attempts = MAX_PROXY_RETRIES
        for proxy_attempt in range(max_proxy_attempts):
            login = await self.api.validate_token()
            if login:
                break

            # Если токен не прошёл валидацию, меняем неработающий прокси
            new_p = await self.rotate_proxy(f"Токен не прошёл валидацию со старта (попытка {proxy_attempt + 1}/{max_proxy_attempts})")
            if new_p:
                await asyncio.sleep(1)
                continue
            break

        if not login:
            log.error(f"{tag} Не удалось подключиться к аккаунту (невалидный токен или мёртвый прокси), пропускаем")
            if self.proxy_mgr:
                self.proxy_mgr.release(self.account.login)
            await self.api.close()
            return
        log.success(f"{tag} Токен валиден (login: {login})")

        # 2. Запоминаем время старта
        if not self._state.started_at:
            self._state.started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        # 3. Определяем целевую игру
        await self._detect_target_game()

        # 4. Ищем стримера
        await self._find_streamer()

        if not self.current_streamer:
            log.warning(f"{tag} Стримеры не найдены. Повтор каждые 3 мин...")

        # 5. Главный цикл
        try:
            while self._running and not self._all_drops_done:
                await self._tick()
                await asyncio.sleep(random.uniform(0.5, 1.5))
        except asyncio.CancelledError:
            pass
        finally:
            # Сохраняем состояние при выходе, только если воркер не был отменён
            if not getattr(self, "_cancelled", False):
                try:
                    self.state_mgr.save()
                except Exception:
                    pass
            try:
                await self.api.close()
            except Exception:
                pass
            elapsed = time.time() - self._start_time
            mins = int(elapsed // 60)
            log.info(
                f"{tag} Воркер остановлен. "
                f"Сессия: {mins} мин. "
                f"Дропов: {self._state.progress_summary}"
            )

    async def stop(self, cancelled: bool = False):
        self._running = False
        if cancelled:
            self._cancelled = True
        if self.proxy_mgr:
            self.proxy_mgr.release(self.account.login)
        log.clear_account_statuses(self.account.login)

    def _sync_compact_stats(self):
        """Синхронизация глобальной статистики для компактного режима."""
        if self._on_stats_update:
            self._on_stats_update()
        elif log.is_compact_mode:
            stats = self.state_mgr.get_summary()
            stats["total_drops_needed"] = sum(s.drops_total for s in self.state_mgr._states.values())
            log.update_compact_stats(stats)

    # ─── Определение целевой игры ─────────────────────────

    async def _detect_target_game(self):
        """
        Определяем для какой игры фармить дропы.
        Приоритет:
        1. TARGET_GAME из конфига (если задана)
        2. Сохранённая игра из state.json (если был прошлый запуск)
        3. Игра из незавершённых дропов в инвентаре
        4. Любая (автопоиск стримеров с DropsEnabled)
        """
        tag = f"[{self.account.login}]"

        # Приоритет 1: игра из папки games/<GameName> (высший приоритет!)
        if self.account.target_game:
            self._target_game = self.account.target_game
            self._state.target_game = self.account.target_game
            log.info(f"{tag} Целевая игра (папка games/{self.account.target_game}): {self._target_game}")
        # Приоритет 2: конфиг (если был задан)
        elif TARGET_GAME:
            self._target_game = TARGET_GAME
            self._state.target_game = TARGET_GAME
            log.info(f"{tag} Целевая игра (конфиг): {TARGET_GAME}")
        # Приоритет 3: сохранённая игра
        elif self._state.target_game:
            self._target_game = self._state.target_game
            log.info(f"{tag} Целевая игра (из state.json): {self._target_game}")
        # Приоритет 3: инвентарь
        else:
            inventory = await self.api.get_inventory()
            if inventory:
                active_drops = [d for d in inventory if not d.is_claimed]
                if active_drops:
                    game_counts: dict[str, int] = {}
                    for d in active_drops:
                        game_counts[d.game_name] = game_counts.get(d.game_name, 0) + 1

                    best_game = max(game_counts, key=game_counts.get)
                    self._target_game = best_game
                    self._state.target_game = best_game
                    log.info(
                        f"{tag} Незавершённые дропы! Игра: {best_game}"
                    )
            if not self._target_game:
                log.info(f"{tag} Целевая игра: автопоиск")

        # Загружаем полный каталог кампаний для целевой игры (все дропы кампании из таблицы)
        if self._target_game:
            self._catalog = await self.api.get_game_campaigns_catalog(self._target_game)
            if self._catalog and self._catalog.get("total_drops"):
                if self._catalog.get("game_name"):
                    self._target_game = self._catalog["game_name"]
                    self._state.target_game = self._catalog["game_name"]
                    self.account.target_game = self._catalog["game_name"]
                self._state.drops_total = self._catalog["total_drops"]
                if hasattr(self, "farmer") and self.farmer and hasattr(self.farmer, "game_catalogs"):
                    self.farmer.game_catalogs[self._target_game] = self._catalog
                try:
                    cat_file = Path(GAMES_DIR) / self._target_game / "catalog.json"
                    cat_file.parent.mkdir(parents=True, exist_ok=True)
                    with open(cat_file, "w", encoding="utf-8") as f:
                        json.dump(self._catalog, f, ensure_ascii=False, indent=2)
                except Exception:
                    pass
                log.info(
                    f"{tag} [КАТАЛОГ] Активна кампания '{self._target_game}': "
                    f"ВСЕГО НАГРАД {self._catalog['total_drops']} "
                    f"(Эксклюзивов: {len(self._catalog['exclusive_drops'])}, Общих: {len(self._catalog['general_drops'])})"
                )

    # ─── Тик основного цикла ─────────────────────────────

    async def _tick(self):
        """Один тик основного цикла."""
        now = time.time()

        # 1. Drops Pulse (playback-сессия каждые ~10-14 сек)
        if self.current_streamer and (now - self._last_pulse) >= self._next_pulse_interval:
            await self._send_drops_pulse()
            self._last_pulse = time.time()
            self._next_pulse_interval = 10.0 + random.uniform(0.0, 4.0)

        # 2. Heartbeat (каждые ~60 сек с джиттером)
        if self.current_streamer and (now - self._last_heartbeat) >= self._next_heartbeat_interval:
            await self._send_heartbeat()
            self._last_heartbeat = now
            self._next_heartbeat_interval = HEARTBEAT_INTERVAL + random.uniform(-2.0, 3.0)

        # 3. Проверка дропов (каждые ~120 сек с джиттером)
        if (now - self._last_drop_check) >= self._next_drop_check_interval:
            await self._check_drops()
            self._last_drop_check = now
            self._next_drop_check_interval = DROP_CHECK_INTERVAL + random.uniform(-5.0, 5.0)

        # 4. Проверка стримера (каждые ~180 сек с джиттером)
        if (now - self._last_streamer_check) >= self._next_streamer_check_interval:
            await self._check_streamer()
            self._last_streamer_check = now
            self._next_streamer_check_interval = STREAMER_CHECK_INTERVAL + random.uniform(-10.0, 10.0)

        # 5. Автосохранение state.json (каждые 5 мин)
        if (now - self._last_state_save) >= 300:
            self.state_mgr.save()
            self._last_state_save = now

    # ─── Drops Pulse ──────────────────────────────────────

    async def _send_drops_pulse(self):
        """Держать playback-сессию стрима: Twitch засчитывает минуты только при ней."""
        if not self.current_streamer:
            return

        streamer = self.current_streamer
        tag = f"[{self.account.login}]"
        login = (streamer.login or "").strip().lower()

        if self._pulse.channel != login:
            self._pulse_active_logged = False
            self._pulse_network_errors = 0
            self._pulse_transport_errors = 0
            self._last_pulse_error_log = None

        try:
            result = await self._pulse.beat(self.api, login)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning(f"{tag} [DROPS PULSE] непредвиденная ошибка: {type(e).__name__}: {e}")
            return

        def should_log_error() -> bool:
            now_mono = time.monotonic()
            if self._last_pulse_error_log is None or now_mono - self._last_pulse_error_log >= 60.0:
                self._last_pulse_error_log = now_mono
                return True
            return False

        if result.kind == "active":
            self._pulse_network_errors = 0
            self._pulse_transport_errors = 0
            self._last_pulse_error_log = None
            if not self._pulse_active_logged:
                self._pulse_active_logged = True
                log.success(
                    f"{tag} [DROPS PULSE] сессия просмотра активна: "
                    f"{streamer.display_name} (новых сегментов: {result.new_segments})"
                )
        elif result.kind == "waiting":
            pass
        elif result.kind == "refused":
            self._pulse_active_logged = False
            self._pulse_transport_errors = 0
            if should_log_error():
                log.warning(
                    f"{tag} [DROPS PULSE] Twitch не подтвердил сессию: "
                    f"{result.reason}. Повтор..."
                )
        elif result.kind == "offline":
            self._pulse_active_logged = False
            self._pulse_transport_errors = 0
            self._pulse.reset()
            log.warning(
                f"{tag} [DROPS PULSE] стрим {streamer.display_name} завершился. Ищем другой..."
            )
            self.current_streamer = None
            self._active_drop_eta = None
            self._update_table_proxy()
            self._last_streamer_check = time.time() - STREAMER_CHECK_INTERVAL
        elif result.kind == "network":
            self._pulse_active_logged = False
            self._pulse_network_errors += 1
            if result.transport_failure:
                self._pulse_transport_errors += 1
            else:
                self._pulse_transport_errors = 0
            if should_log_error():
                log.warning(
                    f"{tag} [DROPS PULSE] нет доступа к сегментам "
                    f"(прокси {_clean_proxy(self.account.proxy)}): {result.reason}"
                )
            errors = (
                self._pulse_transport_errors
                if result.transport_failure and self.account.proxy
                else self._pulse_network_errors
            )
            if errors >= 3:
                self._pulse_network_errors = 0
                self._pulse_transport_errors = 0
                new_p = await self.rotate_proxy(f"сбой Drops Pulse ({errors})")
                if new_p:
                    self._pulse.reset()
                    self._last_pulse_error_log = None
                    self._last_pulse = time.time() - 10.0
        else:  # error
            self._pulse_active_logged = False
            self._pulse_transport_errors = 0
            if should_log_error():
                log.warning(f"{tag} [DROPS PULSE] ошибка сессии: {result.reason}")

    # ─── Heartbeat ────────────────────────────────────────

    async def _send_heartbeat(self):
        """Отправить heartbeat = 'смотрим стрим'."""
        if not self.current_streamer:
            return

        login = self.current_streamer.login
        self._heartbeat_count += 1

        # Отправляем minute-watched через Spade Events
        res = await self.api.send_minute_watched(self.current_streamer)

        if res:
            self.account.errors = 0
            self.account.is_watching = True
            self._state.total_watch_minutes += 1
            self._state.last_heartbeat = datetime.now().strftime("%H:%M:%S")
            self._state.current_streamer = self.current_streamer.display_name

            # Синхронизация реального времени напрямую с серверов Twitch
            ready_to_claim_now = False
            session_info = ""
            try:
                if self.current_streamer.channel_id:
                    session = await self.api.get_current_drop_session(self.current_streamer.channel_id)
                    if session and session.get("dropID"):
                        cur_m = session.get("currentMinutesWatched", 0)
                        req_m = session.get("requiredMinutesWatched", 0)
                        session_info = f" | Twitch: {cur_m}/{req_m}м"
                        if req_m > 0:
                            rem_m = max(0, req_m - cur_m)
                            self._active_drop_eta = rem_m
                            self._active_drop_cur = cur_m
                            self._active_drop_req = req_m
                            self._active_drop_progress_pct = min(100.0, max(0.0, round(cur_m / req_m * 100.0, 1)))
                            if rem_m == 0:
                                ready_to_claim_now = True
                    elif self._active_drop_progress_pct > 0 and getattr(self, "_active_drop_req", 0) > 0:
                        # Если сессия временно не вернулась от API, мягко продвигаем минуты без скачков на 0%
                        self._active_drop_cur = getattr(self, "_active_drop_cur", 0) + 1
                        self._active_drop_progress_pct = min(100.0, max(self._active_drop_progress_pct, round(self._active_drop_cur / self._active_drop_req * 100.0, 1)))
                        if self._active_drop_eta is not None and self._active_drop_eta > 1:
                            self._active_drop_eta = max(1, self._active_drop_eta - 1)
            except Exception:
                pass

            self._sync_compact_stats()
            self._update_table_proxy()

            eta_str = f"{self._active_drop_eta}м" if self._active_drop_eta is not None else "-"
            spade_st = getattr(res, "spade_status", 204)
            gql_st = getattr(res, "gql_status", 204)
            spade_err = getattr(res, "error", "")
            spade_disp = f"Spade={spade_st}"
            if spade_st == 0 and spade_err:
                spade_disp = f"Spade=0 [bold red]({spade_err})[/bold red]"

            # Выводим в консоль только при отклонениях от нормы (если не 204/200 или есть ошибка)
            is_normal_204 = (spade_st in (200, 204) and gql_st in (200, 204) and not spade_err)
            if not is_normal_204:
                log.watch(
                    f"[{self.account.login}] Heartbeat #{self._heartbeat_count} > "
                    f"{self.current_streamer.display_name} "
                    f"({self.current_streamer.game_name}) | "
                    f"HTTP: {spade_disp}, GQL={gql_st}{session_info} | "
                    f"[{eta_str}]"
                )

            if ready_to_claim_now:
                await self._check_drops()
        else:
            self.account.errors += 1
            err_msg = getattr(res, "error", "")
            err_str = f": {err_msg}" if err_msg else ""
            log.warning(
                f"[{self.account.login}] Heartbeat failed{err_str} "
                f"(ошибок: {self.account.errors})"
            )
            if self.account.errors >= 3:
                # 3 ошибки подряд: немедленно меняем прокси на рабочий
                new_p = await self.rotate_proxy(f"{self.account.errors} ошибок heartbeat подряд")
                if new_p:
                    return
                log.warning(f"[{self.account.login}] Много ошибок, меняем стримера")
                await self._switch_streamer()
                self.account.errors = 0

    # ─── Проверка и клейм дропов ──────────────────────────

    async def _check_drops(self):
        """
        Проверить прогресс дропов и заклеймить готовые.
        Отслеживает каждый дроп по имени через state.json.
        """
        tag = f"[{self.account.login}]"
        inventory = await self.api.get_inventory()

        if not inventory:
            if not getattr(self, "_has_logged_no_drops", False):
                self._has_logged_no_drops = True
                log.info(
                    f"{tag} Нет активных дропов "
                    f"(стример: {self.current_streamer.display_name if self.current_streamer else '-'})"
                )
            return
        self._has_logged_no_drops = False

        # Фильтруем по целевой игре (с учетом нормализации и сопоставления названий)
        if self._target_game:
            relevant = [
                d for d in inventory
                if matches_game_name(d.game_name, self._target_game)
            ]
            if not relevant:
                relevant = []
            elif relevant[0].game_name != self._target_game and matches_game_name(relevant[0].game_name, self._target_game):
                self._target_game = relevant[0].game_name
                self._state.target_game = relevant[0].game_name
                self.account.target_game = relevant[0].game_name
        else:
            relevant = inventory

        # Обновляем общее кол-во дропов из полного каталога (все дропы кампании из таблицы)
        if self._catalog and self._catalog.get("total_drops"):
            self._state.drops_total = self._catalog["total_drops"]
        elif not self._state.drops_total:
            self._state.drops_total = len(relevant)

        # Считаем заклеймленные (из API + из нашего state)
        api_claimed = [d for d in relevant if d.is_claimed]
        unclaimed = [d for d in relevant if not d.is_claimed]

        # Синхронизируем с API: если Twitch говорит что дроп заклеймлен — запоминаем
        for d in api_claimed:
            self._state.mark_drop_claimed(d.name)

        # Синхронизируем незаклеймленные на стороне Twitch:
        for d in unclaimed:
            # Если на сервере Twitch дроп НЕ заклеймлен (is_claimed == False),
            # но в локальном state он ошибочно числился в drops_claimed:
            if self._state.is_drop_already_claimed(d.name):
                if hasattr(self._state, "remove_drop_claimed"):
                    self._state.remove_drop_claimed(d.name)
                if d.current_minutes >= d.required_minutes and d.required_minutes > 0:
                    self._state.mark_drop_pending_link(d.name)
                    d.is_link_required = True
                d.is_claimed = False
            elif self._state.is_drop_pending_link(d.name):
                d.is_link_required = True

        self._sync_compact_stats()
        self._update_table_proxy()

        # Показываем полный статус кампании (только при изменении или на старте)
        campaign_summary = f"{self._state.claimed_count}/{self._state.drops_total}"
        if getattr(self, "_last_campaign_summary", None) != campaign_summary:
            self._last_campaign_summary = campaign_summary
            log.info(
                f"{tag} Кампания {self._target_game}: "
                f"{self._state.claimed_count}/{self._state.drops_total} дропов получено"
            )

        # Реально незавершенные дропы (исключаем уже полученные ранее)
        truly_unclaimed = [
            d for d in unclaimed
            if not d.is_claimed and not self._state.is_drop_already_claimed(d.name)
        ]

        # Сортируем: сначала готовые к клейму, затем по убыванию процента прогресса
        unclaimed_sorted = sorted(
            truly_unclaimed,
            key=lambda d: (d.is_ready_to_claim, d.progress_pct),
            reverse=True,
        )
        self._last_unclaimed_sorted = unclaimed_sorted

        # Запись в viewer.log (актуальная сессия с серверов Twitch)
        if self.current_streamer:
            current_streamer_name = self.current_streamer.display_name
            try:
                session = None
                if self.current_streamer.channel_id:
                    session = await self.api.get_current_drop_session(self.current_streamer.channel_id)

                if session and session.get("dropID"):
                    d_id = session.get("dropID", "")
                    cur_m = session.get("currentMinutesWatched", 0)
                    req_m = session.get("requiredMinutesWatched", 0)
                    g_name = session.get("game", {}).get("displayName", "")
                    # Синхронизируем минуты напрямую из реалтайм-сессии Twitch (без задержки кэша инвентаря)
                    matched_any = False
                    for d in unclaimed_sorted:
                        if d.drop_id == d_id:
                            d.current_minutes = max(d.current_minutes, cur_m)
                            matched_any = True
                    if not matched_any and unclaimed_sorted and cur_m > 0:
                        unclaimed_sorted[0].current_minutes = max(unclaimed_sorted[0].current_minutes, cur_m)
                    
                    log.viewer_log(
                        account=self.account.login,
                        streamer=current_streamer_name,
                        drop_id=d_id,
                        current_mins=cur_m,
                        required_mins=req_m,
                        game=g_name,
                    )
                    # ДЕТЕКТ СМЕНЫ ИГРЫ: если стример сменил игру во время стрима
                    if self._target_game and g_name:
                        if g_name.lower() != self._target_game.lower() and normalize_game_name(g_name) != normalize_game_name(self._target_game):
                            log.warning(
                                f"{tag} [СМЕНА ИГРЫ] {current_streamer_name} сейчас играет в '{g_name}' "
                                f"(ожидали '{self._target_game}')! Срочно меняем стримера..."
                            )
                            await self._switch_streamer()
                            return
                        elif g_name != self._target_game and normalize_game_name(g_name) == normalize_game_name(self._target_game):
                            self._target_game = g_name
                            self._state.target_game = g_name
                            self.account.target_game = g_name
                elif unclaimed_sorted:
                    top_drop = unclaimed_sorted[0]
                    log.viewer_log(
                        account=self.account.login,
                        streamer=current_streamer_name,
                        drop_id=top_drop.drop_id,
                        current_mins=top_drop.current_minutes,
                        required_mins=top_drop.required_minutes,
                        game=top_drop.game_name,
                    )
            except Exception:
                pass

        # Данные каталога для определения фармящихся прямо сейчас наград [+]
        exclusive_drops = self._catalog.get("exclusive_drops", {}) if self._catalog else {}
        general_drops = self._catalog.get("general_drops", []) if self._catalog else []

        current_streamer_login = self.current_streamer.login.lower() if self.current_streamer else ""
        is_streamer_exclusive = bool(self.current_streamer and self.current_streamer.is_exclusive)
        exclusive_drop_name = (self.current_streamer.exclusive_drop_name or "").lower() if self.current_streamer else ""

        if not hasattr(self, "_drop_progress_map"):
            self._drop_progress_map = {}

        active_drop_names = set()
        active_candidates = []
        for drop in unclaimed_sorted:
            # Проверяем — может мы уже заклеймили это в прошлом запуске?
            if self._state.is_drop_already_claimed(drop.name):
                log.info(f"{tag}   [OK] {drop.name} — уже получен ранее")
                continue

            active_drop_names.add(drop.name)

            # Сохраняем прогресс дропа в карту воркера и состояние аккаунта
            self._drop_progress_map[drop.name] = {
                "current_minutes": drop.current_minutes,
                "required_minutes": drop.required_minutes,
                "progress_pct": round(drop.progress_pct, 1),
                "is_claimed": drop.is_claimed,
                "is_ready_to_claim": drop.is_ready_to_claim,
            }
            if hasattr(self._state, "update_drop_progress"):
                self._state.update_drop_progress(
                    drop.name,
                    drop.current_minutes,
                    drop.required_minutes,
                    drop.is_claimed,
                    drop.is_ready_to_claim
                )

            # Определяем, фармится ли ЭТОТ дроп прямо сейчас
            is_active_now = False
            if self.current_streamer:
                d_name_lower = drop.name.lower()
                if is_streamer_exclusive:
                    # На эксклюзивной трансляции фармится только эксклюзив этого стримера
                    allowed_channels = [ch.lower() for ch in exclusive_drops.get(drop.name, [])]
                    if (
                        (exclusive_drop_name and (exclusive_drop_name in d_name_lower or d_name_lower in exclusive_drop_name))
                        or current_streamer_login in allowed_channels
                    ):
                        is_active_now = True
                else:
                    # На трансляции общих предметов (не эксклюзив) фармятся все общие дропы
                    if drop.name in general_drops or drop.name not in exclusive_drops:
                        is_active_now = True

            # Показываем статус
            if drop.is_ready_to_claim:
                status = ">> ГОТОВ К КЛЕЙМУ!"
            elif is_active_now:
                status = ">> В процессе [bold green]\\[+][/bold green]"
            else:
                status = ">> В процессе"

            # Название стримера выводим только на той вещи, которую мы получаем прямо сейчас (с меткой [+])
            streamer_display = (
                self.current_streamer.display_name
                if (self.current_streamer and is_active_now) else ""
            )

            log.account_status(
                login=self.account.login,
                streamer=streamer_display,
                progress=drop.progress_pct,
                status=f"{drop.name} ({drop.game_name}) {status}",
                drop_name=drop.name,
            )

            # Клеймим если готово
            if drop.is_ready_to_claim and drop.drop_instance_id:
                await self._claim_drop(drop)

            # Вычисляем оставшееся время ожидания для фармящегося дропа
            if (
                is_active_now
                and not drop.is_claimed
                and not drop.is_link_required
                and not self._state.is_drop_already_claimed(drop.name)
                and not self._state.is_drop_pending_link(drop.name)
            ):
                rem_m = max(0, drop.required_minutes - drop.current_minutes)
                active_candidates.append((rem_m, drop))
                
                # Логируем изменение прогресса в консоль (каждые +1 мин или на старте)
                if not hasattr(self, "_last_drop_prog"):
                    self._last_drop_prog = {}
                prev_prog = self._last_drop_prog.get(drop.name)
                if prev_prog != drop.current_minutes:
                    self._last_drop_prog[drop.name] = drop.current_minutes
                    if prev_prog is not None:
                        log.info(
                            f"{tag} [ПРОГРЕСС] {drop.name}: "
                            f"{drop.current_minutes}/{drop.required_minutes} мин ({drop.progress_pct:.1f}%) | "
                            f"осталось ~{rem_m} мин"
                        )

        # Синхронизируем: убираем из live дропы, которых уже нет в списке активных
        log.sync_account_drops(self.account.login, active_drop_names)

        claimable_ready = [
            d for d in unclaimed_sorted
            if d.is_ready_to_claim
            and not d.is_claimed
            and not d.is_link_required
            and not self._state.is_drop_already_claimed(d.name)
            and not self._state.is_drop_pending_link(d.name)
        ]
        if claimable_ready:
            self._active_drop_eta = 0
            self._active_drop_progress_pct = 100.0
            ready_drop = claimable_ready[0]
            self._active_drop_name = ready_drop.name
            self._active_drop_cur = ready_drop.current_minutes
            self._active_drop_req = ready_drop.required_minutes
        elif active_candidates:
            # Выбираем ближайший к завершению дроп (минимальный ETA, затем наибольший % прогресса)
            active_candidates.sort(key=lambda x: (x[0], -x[1].progress_pct))
            nearest_rem, nearest_drop = active_candidates[0]
            cand_pct = round(nearest_drop.progress_pct, 1)
            # ВАЖНО: Никогда не сбрасываем существующий прогресс в 0% из-за запаздывающего кэша инвентаря Twitch!
            if cand_pct > 0:
                self._active_drop_progress_pct = cand_pct
            self._active_drop_eta = nearest_rem
            self._active_drop_cur = max(getattr(self, "_active_drop_cur", 0), nearest_drop.current_minutes)
            self._active_drop_req = nearest_drop.required_minutes or getattr(self, "_active_drop_req", 60)
            self._active_drop_name = nearest_drop.name
        else:
            # Если активных кандидатов в инвентаре временно нет (кэш Twitch, задержка GQL),
            # но мы активно смотрим стрим и у нас есть предыдущий ETA/прогресс — НЕ сбрасываем в 0%!
            if not self.is_actively_watching:
                self._active_drop_eta = None
                self._active_drop_progress_pct = 0.0
                self._active_drop_name = ""

        self._update_table_proxy()

        # Проверяем: собраны ли абсолютно ВСЕ дропы кампании (например, все дропы из таблицы)?
        all_completed = (
            self._state.effective_count >= self._state.drops_total
            and self._state.drops_total > 0
        )

        if all_completed:
            await self._on_all_drops_complete()

    async def _claim_drop(self, drop: DropProgress):
        """Заклеймить один дроп с оповещением и сохранением."""
        tag = f"[{self.account.login}]"

        log.drop(f"{tag} Клеймим: {drop.name} ({drop.game_name})")
        claimed = await self.api.claim_drop(drop.drop_instance_id)

        if claimed:
            self.account.drops_claimed += 1
            drop.is_claimed = True
            log.remove_account_status(self.account.login, drop.name)

            # Сохраняем в state
            self._state.mark_drop_claimed(drop.name)

            # Если это составной дроп с общим drop_instance_id, помечаем и остальные части
            if drop.drop_instance_id and hasattr(self, "_last_unclaimed_sorted"):
                for other in getattr(self, "_last_unclaimed_sorted", []):
                    if other != drop and other.drop_instance_id == drop.drop_instance_id:
                        other.is_claimed = True
                        self._state.mark_drop_claimed(other.name)
                        log.remove_account_status(self.account.login, other.name)

            self.state_mgr.save()  # Немедленное сохранение!
            self._sync_compact_stats()
            self._update_table_proxy()

            # ═══ ЯРКОЕ ОПОВЕЩЕНИЕ ═══
            log.separator()
            log.claim(
                f"{tag} === ДРОП #{self._state.claimed_count} ПОЛУЧЕН! === "
                f"{drop.name} ({drop.game_name}) | "
                f"Прогресс кампании: {self._state.progress_summary}"
            )
            log.separator()

            # Звуковой сигнал
            _beep()

            # Если заклеймлен эксклюзив текущего стримера — сразу ищем следующего эксклюзивного стримера!
            if self.current_streamer and self.current_streamer.is_exclusive:
                ex_name = self.current_streamer.exclusive_drop_name
                if ex_name and (drop.name == ex_name or ex_name in drop.name):
                    self._active_exclusive_target = ""  # Сбрасываем цель, так как скин получен!
                    log.success(
                        f"{tag} [ВЫПОЛНЕНО] Эксклюзив '{drop.name}' стримера "
                        f"{self.current_streamer.display_name} собран! "
                        f"Переключаемся на следующего эксклюзивного стримера..."
                    )
                    await self._find_streamer()
        else:
            if hasattr(claimed, "is_link_required") and claimed.is_link_required:
                drop.is_link_required = True
                self._state.mark_drop_pending_link(drop.name)
                if drop.drop_instance_id and hasattr(self, "_last_unclaimed_sorted"):
                    for other in getattr(self, "_last_unclaimed_sorted", []):
                        if other != drop and other.drop_instance_id == drop.drop_instance_id:
                            other.is_link_required = True
                            self._state.mark_drop_pending_link(other.name)
                self.state_mgr.save()
                self._sync_compact_stats()
                self._update_table_proxy()
                log.warning(
                    f"{tag} [ТРЕБУЕТСЯ ПРИВЯЗКА] Дроп '{drop.name}' набран на 100%, "
                    f"но требует привязки игрового аккаунта к Twitch ({getattr(claimed, 'error_message', '') or 'ACCOUNT_LINK_REQUIRED'}). "
                    f"Дроп сохранён в ожидающие привязки!"
                )
            else:
                err_msg = getattr(claimed, "error_message", "") or getattr(claimed, "status", "")
                log.error(f"{tag} Не удалось заклеймить {drop.name}: {err_msg}")

    async def _on_all_drops_complete(self):
        """
        Все дропы кампании заклеймлены (или набрано 100% времени для требующих привязки).
        Сохраняем аккаунт и останавливаем воркер.
        """
        tag = f"[{self.account.login}]"

        # ЖЁСТКАЯ ЗАЩИТА: Аккаунт может быть завершён ТОЛЬКО если собраны ВСЕ награды!
        if self._state.effective_count < self._state.drops_total or self._state.drops_total <= 0:
            log.error(
                f"{tag} [ОТМЕНА ЗАВЕРШЕНИЯ] Попытка завершить аккаунт без всех наград! "
                f"Прогресс: {self._state.progress_summary}. "
                f"Отмена, продолжаем фарм."
            )
            return

        game = self._target_game or "Unknown"
        elapsed = time.time() - self._start_time
        mins = int(elapsed // 60)

        # Обновляем state
        self._state.is_complete = True
        self._state.completed_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.state_mgr.save()
        if self.proxy_mgr:
            self.proxy_mgr.release(self.account.login)
        log.clear_account_statuses(self.account.login)
        self._sync_compact_stats()
        log.update_account_state(
            self.account.login,
            self._target_game or "Rust",
            self._state.progress_summary,
            self._state.total_watch_minutes,
            True,
        )

        log.separator()
        # Сохраняем в файл готовых (в папку соответствующей игры)
        target_ready = getattr(self.account, "ready_file", None) or READY_FILE
        save_ready_account(self.account, target_ready)

        pending_info = f"\n  Ожидают привязки: {', '.join(self._state.pending_link_drops)}" if self._state.pending_link_drops else ""
        console.print(
            f"[bold bright_green]"
            f"  *** АККАУНТ ЗАВЕРШЁН ***\n"
            f"  Аккаунт:     {self.account.login}\n"
            f"  Игра:        {game}\n"
            f"  Дропов:      {self._state.progress_summary}\n"
            f"  Получено:    {', '.join(self._state.drops_claimed)}"
            f"{pending_info}\n"
            f"  Время:       {self._state.total_watch_minutes} мин\n"
            f"  Сохранён в:  {target_ready}"
            f"[/bold bright_green]"
        )
        log.separator()

        # Тройной звуковой сигнал
        for _ in range(3):
            _beep()
            await asyncio.sleep(0.3)

        self._all_drops_done = True

    # ─── Стримеры ─────────────────────────────────────────

    async def _check_streamer(self):
        """Проверить, жив ли текущий стример и играет ли в целевую игру."""
        if not self.current_streamer:
            await self._find_streamer()
            return

        details = await self.api.get_streamer_details(self.current_streamer.login)
        if not details or not details.get("is_live"):
            log.warning(
                f"[{self.account.login}] {self.current_streamer.display_name} "
                "ушёл оффлайн! Ищем замену..."
            )
            self._pulse.reset()
            self.current_streamer = None
            self._active_drop_eta = None
            self._update_table_proxy()
            await self._switch_streamer()
            return

        # Проверка смены категории/игры
        current_game = details.get("game_name", "")
        if self._target_game and current_game:
            if current_game.lower() != self._target_game.lower() and normalize_game_name(current_game) != normalize_game_name(self._target_game):
                log.warning(
                    f"[{self.account.login}] [СМЕНА ИГРЫ] {self.current_streamer.display_name} "
                    f"сменил игру на '{current_game}' (ожидали '{self._target_game}')! "
                    "Ищем другого стримера..."
                )
                await self._switch_streamer()
            elif current_game != self._target_game and normalize_game_name(current_game) == normalize_game_name(self._target_game):
                self._target_game = current_game
                self._state.target_game = current_game
                self.account.target_game = current_game

    async def _find_streamer(self):
        """
        Умный подбор стримера (Стратегия 22/22 Full Round):
        1. Проверяет каталог: какие эксклюзивы еще не заклеймлены?
        2. Батч-запросом проверяет онлайн именно нужных стримеров.
        3. Если стример онлайн — выбирает с наибольшим % прогресса (добивание), затем по зрителям.
        4. Если эксклюзивные стримеры оффлайн — дофармливает оставшиеся общие награды на топ-стримере.
        5. Если общие награды собраны, а оставшиеся эксклюзивные стримеры спят — переходит в режим
           AFK ОЖИДАНИЯ и каждые 3 минуты перепроверяет их онлайн, пока не соберет все 22 награды.
        """
        tag = f"[{self.account.login}]"

        # Загружаем / обновляем каталог при необходимости
        if not self._catalog or not self._catalog.get("total_drops"):
            # 1. Сначала проверяем локальный кэш catalog.json в папке игры
            game_dir = getattr(self.account, "game_dir", None)
            candidates_cat = []
            if game_dir:
                candidates_cat.append(Path(game_dir) / "catalog.json")

            # Case-insensitive поиск папки игры в games/ (важно для Linux-сервера)
            if self._target_game:
                target_norm = normalize_game_name(self._target_game)
                games_path = PROJECT_ROOT / GAMES_DIR
                if games_path.exists():
                    for folder in games_path.iterdir():
                        if folder.is_dir() and (
                            normalize_game_name(folder.name) == target_norm
                            or folder.name.lower() == self._target_game.lower()
                            or matches_game_name(folder.name, self._target_game)
                        ):
                            candidates_cat.append(folder / "catalog.json")

            for cat_path in candidates_cat:
                if cat_path.exists():
                    try:
                        with open(cat_path, "r", encoding="utf-8") as f_cat:
                            cached_cat = json.load(f_cat)
                            if cached_cat and cached_cat.get("total_drops"):
                                self._catalog = cached_cat
                                log.info(f"{tag} Каталог наград для '{self._target_game}' мгновенно загружен из {cat_path} ({cached_cat['total_drops']} наград)")
                                break
                    except Exception:
                        pass

            # 2. Если в файле нет, скачиваем из Twitch API
            if not self._catalog or not self._catalog.get("total_drops"):
                self._catalog = await self.api.get_game_campaigns_catalog(self._target_game)

            if self._catalog and self._catalog.get("total_drops"):
                self._state.drops_total = self._catalog["total_drops"]
                resolved_game = self._catalog.get("game_name")
                if resolved_game and resolved_game != self._target_game:
                    log.info(f"{tag} [ИМЯ ИГРЫ] Папка '{self._target_game}' -> Официальная игра Twitch: '{resolved_game}'")
                    self._target_game = resolved_game
                    self._state.target_game = resolved_game
                    self.account.target_game = resolved_game

                # Сохраняем catalog.json в папку игры, если ещё не сохранён
                if game_dir:
                    cat_path = Path(game_dir) / "catalog.json"
                    if not cat_path.exists():
                        try:
                            with open(cat_path, "w", encoding="utf-8") as f_cat:
                                json.dump(self._catalog, f_cat, ensure_ascii=False, indent=2)
                        except Exception:
                            pass
                elif self._target_game:
                    auto_cat_dir = PROJECT_ROOT / GAMES_DIR / self._target_game
                    if auto_cat_dir.exists():
                        auto_cat_file = auto_cat_dir / "catalog.json"
                        if not auto_cat_file.exists():
                            try:
                                with open(auto_cat_file, "w", encoding="utf-8") as f_cat:
                                    json.dump(self._catalog, f_cat, ensure_ascii=False, indent=2)
                            except Exception:
                                pass
            else:
                log.warning(
                    f"{tag} Не удалось загрузить каталог наград для игры '{self._target_game}'. "
                    f"Проверяем замену прокси..."
                )
                await self.rotate_proxy("Не удалось загрузить каталог наград")
                self.current_streamer = None
                self._active_drop_eta = None
                self._update_table_proxy()
                self._last_streamer_check = time.time() - STREAMER_CHECK_INTERVAL + 15
                return

        # Получаем актуальный прогресс дропов из инвентаря
        try:
            inventory = await self.api.get_inventory()
            progress_map = {d.name: d.progress_pct for d in inventory}
        except Exception:
            progress_map = {}

        # 1. Какие эксклюзивные дропы еще не заклеймлены?
        exclusive_drops = self._catalog.get("exclusive_drops", {})
        unclaimed_exclusives = {
            drop_name: channels
            for drop_name, channels in exclusive_drops.items()
            if not self._state.is_drop_already_claimed(drop_name)
        }

        # 2. Ищем онлайн среди стримеров с недостающими эксклюзивами
        candidate_logins = []
        for ch_list in unclaimed_exclusives.values():
            candidate_logins.extend(ch_list)
        candidate_logins = list(set(candidate_logins))

        live_exclusive_streamers = []
        if candidate_logins:
            live_streamers = await self.api.get_streamers_live_status(
                candidate_logins,
                game_name=self._target_game
            )
            for s in live_streamers:
                # Находим, какой неполученный эксклюзив дает этот стример
                for drop_name, channels in unclaimed_exclusives.items():
                    if s.login.lower() in [ch.lower() for ch in channels]:
                        s.is_exclusive = True
                        s.exclusive_drop_name = drop_name
                        s_pct = 0.0
                        for d_name, pct in progress_map.items():
                            if drop_name in d_name or d_name in drop_name:
                                s_pct = max(s_pct, pct)
                        setattr(s, "_progress_pct", s_pct)
                        live_exclusive_streamers.append(s)
                        break

        # ВЫБОР СТРИМЕРА:
        # ПРИОРИТЕТ 1: Эксклюзивные стримеры онлайн
        if live_exclusive_streamers:
            # 1.1 УДЕРЖАНИЕ ТЕКУЩЕЙ ВЕЩИ (Drop Persistence):
            # Если мы уже фармили конкретную вещь (например, 'Rust Isles Facemask') и стример ушёл оффлайн / сменил игру,
            # сначала ищем альтернативного стримера по ЭТОЙ ЖЕ САМОЙ вещи (например, cyr вместо mrwobblestwitch)!
            target_drop_streamers = []
            if self._active_exclusive_target and not self._state.is_drop_already_claimed(self._active_exclusive_target):
                target_drop_streamers = [
                    s for s in live_exclusive_streamers
                    if s.exclusive_drop_name == self._active_exclusive_target
                ]

            if target_drop_streamers:
                target_drop_streamers.sort(key=lambda s: s.viewer_count, reverse=True)
                self.current_streamer = target_drop_streamers[0]
                curr_pct = getattr(self.current_streamer, "_progress_pct", 0.0)
                log.success(
                    f"{tag} [УДЕРЖАНИЕ ВЕЩИ] Продолжаем добивать '{self._active_exclusive_target}' "
                    f"через стримера {self.current_streamer.display_name} ({curr_pct:.1f}%) "
                    f"[{self.current_streamer.viewer_count} зр.]"
                )
            else:
                if self._active_exclusive_target and not self._state.is_drop_already_claimed(self._active_exclusive_target):
                    log.info(
                        f"{tag} Все стримеры по вещи '{self._active_exclusive_target}' сейчас оффлайн/сменили игру. "
                        f"Переключаемся на другую эксклюзивную вещь..."
                    )

                # Сортируем: наибольший % прогресса (добиваем 98% -> 50% -> 0%), затем зрители
                live_exclusive_streamers.sort(
                    key=lambda s: (getattr(s, "_progress_pct", 0.0), s.viewer_count),
                    reverse=True
                )
                self.current_streamer = live_exclusive_streamers[0]
                self._active_exclusive_target = self.current_streamer.exclusive_drop_name or ""
                curr_pct = getattr(self.current_streamer, "_progress_pct", 0.0)
                log.success(
                    f"{tag} [ЭКСКЛЮЗИВ] Смотрим: {self.current_streamer.display_name} "
                    f"-> Цель: '{self.current_streamer.exclusive_drop_name}' ({curr_pct:.1f}%) "
                    f"[{self.current_streamer.viewer_count} зр.] (общие дропы капают параллельно!)"
                )

            if len(live_exclusive_streamers) > 1:
                next_ex = [
                    f"{s.display_name} ({s.exclusive_drop_name}: {getattr(s, '_progress_pct', 0.0):.0f}%)"
                    for s in live_exclusive_streamers[1:4]
                ]
                log.info(f"{tag} В очереди следующие эксклюзивы онлайн: {', '.join(next_ex)}")

            self.account.current_streamer = self.current_streamer.display_name
            self.account.current_streamer_login = self.current_streamer.login
            self._state.current_streamer = self.current_streamer.display_name
            self._last_streamer_check = time.time()
            if self._active_drop_eta is None:
                curr_pct = getattr(self.current_streamer, "_progress_pct", 0.0)
                self._active_drop_eta = max(1, int(round(60 * (1.0 - curr_pct / 100.0))))
            self._update_table_proxy()
            return

        # ПРИОРИТЕТ 2: Если нужных эксклюзивов онлайн нет — проверяем общие награды (General Drops)
        general_drops = self._catalog.get("general_drops", [])
        unclaimed_general = [
            d for d in general_drops
            if not self._state.is_drop_already_claimed(d)
        ]

        if unclaimed_general:
            log.info(
                f"{tag} Эксклюзивные стримеры сейчас оффлайн. "
                f"Добиваем общие награды ({len(unclaimed_general)} ост.) на топ-стримере..."
            )
            general_streamers = await self.api.find_streamers_with_drops(game_name=self._target_game)
            if general_streamers:
                self.current_streamer = general_streamers[0]
                log.info(
                    f"{tag} [ОБЩИЕ ДРОПЫ] Смотрим: {self.current_streamer.display_name} "
                    f"[{self.current_streamer.viewer_count} зр.]"
                )
                self.account.current_streamer = self.current_streamer.display_name
                self.account.current_streamer_login = self.current_streamer.login
                self._state.current_streamer = self.current_streamer.display_name
                self._last_streamer_check = time.time()
                if self._active_drop_eta is None:
                    self._active_drop_eta = 60
                self._update_table_proxy()
                return

        # ПРИОРИТЕТ 3: Проверка реального завершения раунда или ожидание стримеров
        if (
            self._state.claimed_count >= self._state.drops_total
            and self._state.drops_total > 0
        ):
            # Все награды действительно заклеймлены!
            log.success(f"{tag} Все {self._state.drops_total} наград раунда успешно заклеймлены!")
            await self._on_all_drops_complete()
            return

        remaining_count = len(unclaimed_exclusives) + len(unclaimed_general)
        if remaining_count > 0:
            log.warning(
                f"{tag} [AFK ОЖИДАНИЕ] Общие награды получены или стримеры оффлайн! "
                f"Осталось наград: {remaining_count}. Стримеры оффлайн: "
                f"{', '.join(candidate_logins[:5])}..."
            )
            log.info(f"{tag} Дежурим на посту (проверка онлайна каждые 3 мин)...")
            self.current_streamer = None
            self.account.current_streamer = "AFK (Ожидание стримеров)"
            self._state.current_streamer = "AFK (Ожидание)"
            self._last_streamer_check = time.time()
            self._active_drop_eta = None
            self._update_table_proxy()
        else:
            log.warning(
                f"{tag} [ОЖИДАНИЕ] Стримеры для '{self._target_game}' сейчас оффлайн. "
                f"Прогресс: {self._state.progress_summary}. Повторная проверка через 60 сек..."
            )
            self.current_streamer = None
            self.account.current_streamer = "Ожидание стримеров"
            self._state.current_streamer = "Ожидание"
            self._last_streamer_check = time.time() - STREAMER_CHECK_INTERVAL + 60
            self._active_drop_eta = None
            self._update_table_proxy()

    async def _switch_streamer(self):
        """Переключиться на следующего стримера."""
        log.info(f"[{self.account.login}] Ищем нового стримера...")
        self._pulse.reset()
        self.current_streamer = None
        self._active_drop_eta = None
        self._update_table_proxy()
        await self._find_streamer()



def _beep():
    """Звуковой сигнал (Windows)."""
    try:
        import winsound
        winsound.Beep(1000, 200)
    except Exception:
        print("\a", end="", flush=True)


class TwitchDropsFarmer:
    """Главный оркестратор бота с пулом воркеров и динамической очередью аккаунтов."""

    def __init__(self):
        self.active_workers: dict[str, AccountWorker] = {}
        self.state_mgr = MultiGameStateManager(GAMES_DIR)
        self.global_proxy_mgr: Optional[ProxyManager] = None
        self.game_proxy_mgrs: dict[str, ProxyManager] = {}
        self.default_proxy_mgr: Optional[ProxyManager] = None
        self.account_queue: asyncio.Queue[Account] = asyncio.Queue()
        self.total_accounts_count: int = 0
        self.all_accounts: list[Account] = []
        self.account_proxy_map: dict[str, str] = {}
        self.game_catalogs: dict[str, dict] = {}
        self._running = True
        self._web_server_started: bool = False
        self._slot_tasks: list[asyncio.Task] = []
        self._file_watcher_task: Optional[asyncio.Task] = None
        self._replenish_queue_task: Optional[asyncio.Task] = None
        self._known_account_keys: set[tuple[str, str]] = set()

    def ensure_game_proxy_manager(self, game_name: Optional[str] = None) -> Optional[ProxyManager]:
        """Убедиться, что для игры существует менеджер прокси, или вернуть глобальный/резервный."""
        import config
        if config.TOTAL_PROXY_MODE:
            if not self.global_proxy_mgr:
                proxies = load_proxies(PROXIES_FILE, silent=True)
                self.global_proxy_mgr = ProxyManager(proxies, per_proxy=ACCOUNTS_PER_PROXY)
            return self.global_proxy_mgr

        if not game_name:
            if not self.default_proxy_mgr:
                root_proxies = load_proxies(PROXIES_FILE, silent=True)
                self.default_proxy_mgr = ProxyManager(root_proxies, per_proxy=ACCOUNTS_PER_PROXY)
            return self.default_proxy_mgr

        if game_name not in self.game_proxy_mgrs:
            folder = Path(GAMES_DIR) / game_name
            p_file = find_game_proxy_file(folder)
            p_list = load_proxies(str(p_file), silent=True) if p_file else []
            if not p_list:
                # Резерв из корневого proxies.txt или default_proxy_mgr
                if self.default_proxy_mgr and self.default_proxy_mgr.has_proxies:
                    p_list = list(self.default_proxy_mgr.all_proxies)
                else:
                    p_list = load_proxies(PROXIES_FILE, silent=True)
            self.game_proxy_mgrs[game_name] = ProxyManager(p_list, per_proxy=ACCOUNTS_PER_PROXY)

        # Если менеджер игры уже существовал, но пуст, а в корне есть прокси — синхронизируем
        g_mgr = self.game_proxy_mgrs[game_name]
        if not g_mgr.has_proxies:
            root_p = load_proxies(PROXIES_FILE, silent=True)
            if root_p:
                g_mgr.add_proxies(root_p)

        return g_mgr

    def get_proxy_manager(self, game_name: Optional[str] = None) -> Optional[ProxyManager]:
        """Получить соответствующий ProxyManager в зависимости от TOTAL_PROXY_MODE."""
        return self.ensure_game_proxy_manager(game_name)

    def get_total_proxy_capacity_stats(self) -> dict:
        """
        Сводная статистика ёмкости прокси по всем активным менеджерам:
        - live_proxies: общее количество живых прокси
        - max_capacity: общая вместимость (live_proxies * ACCOUNTS_PER_PROXY)
        - assigned_count: сколько аккаунтов сейчас привязано к живым прокси
        - free_slots: сколько ещё аккаунтов можно принять без превышения ACCOUNTS_PER_PROXY
        """
        import config
        from config import ACCOUNTS_PER_PROXY

        if config.TOTAL_PROXY_MODE:
            if self.global_proxy_mgr:
                return self.global_proxy_mgr.get_capacity_stats()
            root_proxies = load_proxies(PROXIES_FILE, silent=True)
            return {
                "live_proxies": len(root_proxies),
                "max_capacity": len(root_proxies) * ACCOUNTS_PER_PROXY,
                "assigned_count": 0,
                "free_slots": len(root_proxies) * ACCOUNTS_PER_PROXY,
            }
        else:
            total_live = 0
            total_cap = 0
            total_assigned = 0
            total_free = 0

            active_pms = list(self.game_proxy_mgrs.values())
            if self.default_proxy_mgr and not active_pms:
                active_pms.append(self.default_proxy_mgr)

            for pm in active_pms:
                st = pm.get_capacity_stats()
                total_live += st.get("live_proxies", 0)
                total_cap += st.get("max_capacity", 0)
                total_assigned += st.get("assigned_count", 0)
                total_free += st.get("free_slots", 0)

            return {
                "live_proxies": total_live,
                "max_capacity": total_cap,
                "assigned_count": total_assigned,
                "free_slots": total_free,
            }

    async def check_and_replenish_for_queue(self):
        """
        Проверить, есть ли аккаунты в очереди при исчерпании лимита (5 акк/прокси).
        Если на каждом прокси уже сидит по 5 аккаунтов (free_slots == 0) и в очереди
        висят аккаунты — находит ровно то количество работающих прокси, которое
        потребуется чтобы включить в работу все аккаунты из очереди.
        """
        if not self._running:
            return
        if not proxy_auto_replenish_mgr.is_enabled():
            return

        q_size = self.account_queue.qsize()
        if q_size <= 0:
            return

        stats = self.get_total_proxy_capacity_stats()
        free_slots = stats.get("free_slots", 0)

        # Если свободных слотов на существующих прокси хватает на всех из очереди — пополнение не требуется
        if free_slots >= q_size:
            return

        uncovered = q_size - free_slots
        needed_proxies = (uncovered + ACCOUNTS_PER_PROXY - 1) // ACCOUNTS_PER_PROXY
        if needed_proxies <= 0:
            return

        await proxy_auto_replenish_mgr.replenish_for_queue(
            farmer=self,
            needed_proxies=needed_proxies,
            queue_size=q_size,
            free_slots=free_slots,
        )

    def trigger_queue_replenish_check(self):
        """Неблокирующий вызов проверки нехватки прокси для очереди ожидания."""
        if not self._running:
            return
        if not proxy_auto_replenish_mgr.is_enabled():
            return
        if self._replenish_queue_task and not self._replenish_queue_task.done():
            return
        if self.account_queue.qsize() <= 0:
            return

        self._replenish_queue_task = asyncio.create_task(self.check_and_replenish_for_queue())

    def calculate_concurrency_limit(self) -> int:
        """Расчёт максимально допустимого количества параллельных слотов."""
        if MAX_CONCURRENT_ACCOUNTS > 0:
            return MAX_CONCURRENT_ACCOUNTS
        import config
        if config.TOTAL_PROXY_MODE:
            if self.global_proxy_mgr and self.global_proxy_mgr.has_proxies:
                return max(1, len(self.global_proxy_mgr.all_proxies) * ACCOUNTS_PER_PROXY)
            root_proxies = load_proxies(PROXIES_FILE, silent=True)
            if root_proxies:
                return max(1, len(root_proxies) * ACCOUNTS_PER_PROXY)
            return max(5, len(self.all_accounts) if self.all_accounts else 5)
        else:
            total_cap = 0
            for pm in self.game_proxy_mgrs.values():
                if pm.has_proxies:
                    total_cap += len(pm.all_proxies) * ACCOUNTS_PER_PROXY
            if total_cap > 0:
                return max(1, total_cap)
            if self.default_proxy_mgr and self.default_proxy_mgr.has_proxies:
                return max(1, len(self.default_proxy_mgr.all_proxies) * ACCOUNTS_PER_PROXY)
            root_proxies = load_proxies(PROXIES_FILE, silent=True)
            if root_proxies:
                return max(1, len(root_proxies) * ACCOUNTS_PER_PROXY)
            return max(5, len(self.all_accounts) if self.all_accounts else 5)

    @property
    def workers(self) -> list[AccountWorker]:
        return list(self.active_workers.values())

    def _sync_stats(self):
        """Синхронизация глобальной статистики компактного режима с учётом очереди."""
        if not log.is_compact_mode:
            return
        stats = self.state_mgr.get_summary()
        stats["total_accounts"] = self.total_accounts_count
        stats["complete"] = sum(1 for s in self.state_mgr._states.values() if s.is_complete)
        stats["in_progress"] = len(self.active_workers)
        stats["queue"] = self.account_queue.qsize()
        stats["total_drops_needed"] = sum(s.drops_total for s in self.state_mgr._states.values())
        log.update_compact_stats(stats)

    def _ensure_worker_slots(self):
        """Убедиться, что запущено достаточное количество рабочих слотов."""
        if not self._running:
            return
        self._slot_tasks = [t for t in self._slot_tasks if not t.done()]
        limit = self.calculate_concurrency_limit()

        active_or_queued = len(self.active_workers) + self.account_queue.qsize()
        if active_or_queued > 0:
            needed_slots = max(1, min(limit, active_or_queued))
        else:
            needed_slots = max(1, min(limit, 3))

        current_slots = len(self._slot_tasks)
        if current_slots < needed_slots:
            for slot_id in range(current_slots + 1, needed_slots + 1):
                task = asyncio.create_task(self._worker_slot(slot_id))
                self._slot_tasks.append(task)

        # Если в очереди есть аккаунты, проверяем, не переполнен ли пул прокси (по 5 акк/прокси)
        if self.account_queue.qsize() > 0:
            self.trigger_queue_replenish_check()

    async def _worker_slot(self, slot_id: int):
        """Один рабочий слот пула, непрерывно берущий аккаунты из очереди."""
        while self._running:
            try:
                acc = await asyncio.wait_for(self.account_queue.get(), timeout=2.0)
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break

            # Получаем соответствующий менеджер прокси (общий или изолированный для этой игры)
            p_mgr = self.get_proxy_manager(acc.target_game)
            if p_mgr and p_mgr.has_proxies:
                # Назначаем прокси без превышения лимита 5 акк/прокси (если автопополнение активно)
                assigned_p = p_mgr.assign_account(acc, allow_overload=not proxy_auto_replenish_mgr.is_enabled())
                if assigned_p:
                    self.account_proxy_map[acc.login.lower()] = _clean_proxy(assigned_p)
                elif proxy_auto_replenish_mgr.is_enabled():
                    # Все имеющиеся прокси переполнены (по 5 акк) — ищем свежий прокси для аккаунта
                    new_p = await proxy_auto_replenish_mgr.replenish_working_proxies(
                        proxy_mgr=p_mgr,
                        target_login=acc.login,
                    )
                    if new_p:
                        acc.proxy = new_p
                        self.account_proxy_map[acc.login.lower()] = _clean_proxy(new_p)
            elif proxy_auto_replenish_mgr.is_enabled():
                new_p = await proxy_auto_replenish_mgr.replenish_working_proxies(
                    proxy_mgr=p_mgr,
                    target_login=acc.login,
                )
                if new_p:
                    acc.proxy = new_p
                    self.account_proxy_map[acc.login.lower()] = _clean_proxy(new_p)

            # Fallback: если прокси так и не получен, но прокси в менеджере есть — берём наименее загруженный
            if not acc.proxy and p_mgr and p_mgr.has_proxies:
                fallback_p = p_mgr.assign_account(acc, allow_overload=True)
                if fallback_p:
                    self.account_proxy_map[acc.login.lower()] = _clean_proxy(fallback_p)

            # Получаем менеджер состояния именно для этой игры (games/<GameName>/state.json)
            game_state_mgr = self.state_mgr.get_manager(acc.target_game)
            state_for_acc = game_state_mgr.get(acc.login)
            if not state_for_acc.target_game and acc.target_game:
                state_for_acc.target_game = acc.target_game

            worker = AccountWorker(
                acc,
                state_mgr=game_state_mgr,
                worker_id=slot_id,
                proxy_mgr=p_mgr,
                on_stats_update=self._sync_stats,
                farmer=self,
            )
            self.active_workers[acc.login] = worker
            worker._update_table_proxy()
            self._sync_stats()

            try:
                await worker.start()
            except asyncio.CancelledError:
                break
            except Exception as e:
                log.error(f"[{acc.login}] Непредвиденная ошибка в воркере #{slot_id}: {e}")
            finally:
                self.active_workers.pop(acc.login, None)
                if p_mgr:
                    p_mgr.release(acc.login)
                self.account_queue.task_done()
                self._sync_stats()
                # Если в очереди ждут другие аккаунты, сразу проверяем слоты
                if self.account_queue.qsize() > 0:
                    self._ensure_worker_slots()

            # Небольшая пауза перед взятием следующего аккаунта из очереди
            if self._running:
                await asyncio.sleep(random.uniform(0.5, 1.5))

    def _scan_for_new_accounts(self) -> list[Account]:
        """Проверить папки games/ и accounts.txt на появление новых аккаунтов."""
        new_active = []
        games_path = Path(GAMES_DIR)

        files_to_check = []
        if games_path.exists() and games_path.is_dir():
            for folder in games_path.iterdir():
                if folder.is_dir():
                    f = folder / ACCOUNTS_FILE
                    if f.exists():
                        files_to_check.append((f, folder.name, str(folder)))

        root_f = Path(ACCOUNTS_FILE)
        if root_f.exists():
            files_to_check.append((root_f, TARGET_GAME or "", ""))

        for filepath, game_name, game_dir in files_to_check:
            try:
                with open(filepath, "r", encoding="utf-8") as f:
                    for line in f:
                        acc = Account.from_line(line)
                        if not acc:
                            continue
                        key = (acc.login.lower(), (game_name or "").lower())
                        if key in self._known_account_keys:
                            continue

                        self._known_account_keys.add(key)
                        acc.target_game = game_name
                        if game_dir:
                            acc.ready_file = str(Path(game_dir) / READY_FILE)
                            acc.state_file = str(Path(game_dir) / "state.json")
                            acc.game_dir = game_dir
                        else:
                            acc.ready_file = READY_FILE
                            acc.state_file = "state.json"

                        self.all_accounts.append(acc)
                        self.total_accounts_count = len(self.all_accounts)

                        if self.state_mgr.is_account_complete(acc.login, acc.target_game):
                            log.info(f"[СКАНЕР ФАЙЛОВ] Аккаунт {acc.login} ({game_name or 'общий'}) уже завершён (22/22), пропуск.")
                        else:
                            new_active.append(acc)
                            log.success(f"[СКАНЕР ФАЙЛОВ] Обнаружен новый аккаунт: {acc.login} ({game_name or 'общий'}) -> добавлен в очередь фарма!")
            except Exception:
                pass

        return new_active

    def _scan_for_new_proxies(self):
        """Проверить папки games/ и proxies.txt на появление новых прокси."""
        try:
            import config
            if config.TOTAL_PROXY_MODE:
                if self.global_proxy_mgr and Path(PROXIES_FILE).exists():
                    fresh_proxies = load_proxies(PROXIES_FILE, silent=True)
                    added = self.global_proxy_mgr.add_proxies(fresh_proxies)
                    if added > 0:
                        log.info(f"[СКАНЕР ПРОКСИ] В общий пул добавлено {added} новых прокси из {PROXIES_FILE}")
                        self._ensure_worker_slots()
            else:
                games_path = Path(GAMES_DIR)
                if games_path.exists() and games_path.is_dir():
                    for folder in games_path.iterdir():
                        if folder.is_dir():
                            game_name = folder.name
                            p_file = find_game_proxy_file(folder)
                            if p_file:
                                fresh_proxies = load_proxies(str(p_file), silent=True)
                                p_mgr = self.ensure_game_proxy_manager(game_name)
                                if p_mgr:
                                    added = p_mgr.add_proxies(fresh_proxies)
                                    if added > 0:
                                        log.info(f"[СКАНЕР ПРОКСИ] Для игры '{game_name}' добавлено {added} новых прокси из {p_file.name}")
                                        self._ensure_worker_slots()
        except Exception:
            pass

    async def _file_watcher_loop(self):
        """Фоновое отслеживание появления новых аккаунтов и прокси в папках games/ и корневых файлах."""
        while self._running:
            try:
                await asyncio.sleep(5.0)
                if not self._running:
                    break

                new_accs = self._scan_for_new_accounts()
                if new_accs:
                    for acc in new_accs:
                        self.account_queue.put_nowait(acc)
                    self._ensure_worker_slots()
                    self._sync_stats()

                self._scan_for_new_proxies()
                self.trigger_queue_replenish_check()
            except asyncio.CancelledError:
                break
            except Exception:
                pass

    async def run(self):
        """Главная точка входа."""
        # Определяем режим работы (console / duo / server)
        mode = str(RENDER_MODE).lower().strip()
        is_server_mode = (mode == "server")
        is_web_enabled = (mode in ("duo", "server")) or WEB_ENABLED

        # Загружаем данные из папок игр games/<GameName>/accounts.txt (или корневого accounts.txt)
        accounts = load_all_game_accounts(games_dir=GAMES_DIR, fallback_file=ACCOUNTS_FILE)

        self.all_accounts = accounts if accounts else []
        self.total_accounts_count = len(self.all_accounts)
        for acc in self.all_accounts:
            self._known_account_keys.add((acc.login.lower(), (acc.target_game or "").lower()))
            if acc.proxy:
                self.account_proxy_map[acc.login.lower()] = _clean_proxy(acc.proxy)

        # Вывод стартовой информации в зависимости от режима
        if is_server_mode:
            log.server_startup_banner(
                host=WEB_HOST,
                port=WEB_PORT,
                user=WEB_USERNAME,
                accs_count=len(self.all_accounts),
            )
        else:
            log.banner()
            log.separator()
            # Показываем сохранённое состояние (если есть)
            self.state_mgr.print_status_table()

        # Запуск веб-панели управления (если включена)
        if is_web_enabled:
            try:
                await start_web_server(self, host=WEB_HOST, port=WEB_PORT)
                self._web_server_started = True
            except Exception as e:
                log.error(f"Не удалось запустить веб-панель: {e}")

        # Фильтруем уже завершённые аккаунты (22/22)
        active_accounts = []
        skipped = 0
        for acc in self.all_accounts:
            self.state_mgr.get(acc.login, acc.target_game)
            if self.state_mgr.is_account_complete(acc.login, acc.target_game):
                skipped += 1
            else:
                active_accounts.append(acc)

        if skipped > 0:
            log.info(f"Пропущено уже завершённых аккаунтов (22/22): {skipped}")

        unique_games = sorted(list({acc.target_game for acc in self.all_accounts if acc.target_game}))
        games_str = ", ".join(unique_games) if unique_games else (TARGET_GAME or "Автопоиск")

        # Инициализация менеджеров прокси согласно TOTAL_PROXY_MODE
        if TOTAL_PROXY_MODE:
            proxies = load_proxies(PROXIES_FILE, silent=True)
            self.global_proxy_mgr = ProxyManager(proxies, per_proxy=ACCOUNTS_PER_PROXY)
            total_proxies_count = len(self.global_proxy_mgr.all_proxies)
        else:
            # Изолированный режим: прокси берутся из папки каждой игры (games/<GameName>/proxies.txt или proxyes.txt)
            game_proxies_map = load_all_game_proxies(games_dir=GAMES_DIR, fallback_file=PROXIES_FILE)
            total_proxies_count = 0
            for g_name in unique_games:
                p_list = game_proxies_map.get(g_name, [])
                p_mgr = ProxyManager(p_list, per_proxy=ACCOUNTS_PER_PROXY)
                self.game_proxy_mgrs[g_name] = p_mgr
                total_proxies_count += len(p_mgr.all_proxies)

            # Резервный менеджер прокси для аккаунтов вне папок
            root_proxies = load_proxies(PROXIES_FILE, silent=True)
            self.default_proxy_mgr = ProxyManager(root_proxies, per_proxy=ACCOUNTS_PER_PROXY)

        concurrency_limit = self.calculate_concurrency_limit()
        max_concurrent = max(1, min(concurrency_limit, len(active_accounts))) if active_accounts else min(concurrency_limit, 3)
        queue_count = max(0, len(active_accounts) - max_concurrent)

        log.separator()
        if not self.all_accounts:
            log.warning("Внимание: Аккаунтов для фарма пока не найдено.")
            log.info("Бот запущен и ожидает добавления аккаунтов (через веб-панель или в файлы games/)...")
        elif not active_accounts:
            log.success(f"Все найденные аккаунты ({len(self.all_accounts)}) уже завершены (22/22)!")
            log.info("Бот ожидает добавления новых аккаунтов...")
        else:
            log.info(f"Игры в работе ({len(unique_games)}): {games_str}")
            log.info(f"Всего аккаунтов: {len(self.all_accounts)} (активных: {len(active_accounts)}, завершено ранее: {skipped})")

        if TOTAL_PROXY_MODE:
            log.info(f"Режим распределения прокси: ОБЩИЙ ПУЛ (TOTAL_PROXY_MODE = True)")
            log.info(f"Прокси в общем пуле: {total_proxies_count} (лимит: {ACCOUNTS_PER_PROXY} акк/прокси, общий пул для всех игр)")
        else:
            log.info(f"Режим распределения прокси: ИЗОЛИРОВАННЫЙ ПО ИГРАМ (TOTAL_PROXY_MODE = False)")
            for g_name, pm in self.game_proxy_mgrs.items():
                p_cnt = len(pm.all_proxies)
                if p_cnt > 0:
                    log.info(f"  • [{g_name}] Прокси: {p_cnt} шт. (ёмкость: {p_cnt * ACCOUNTS_PER_PROXY} акк, из games/{g_name}/proxies.txt)")
                else:
                    log.warning(f"  • [{g_name}] Прокси: НЕТ (прямое подключение без прокси)")
        log.info(f"Параллельных слотов в работе: {max_concurrent} (в очереди ожидания: {queue_count})")

        # Настройка компактного режима
        is_compact = (
            COMPACT_MODE is True
            or (COMPACT_MODE == "auto" and max_concurrent > 5)
        )
        log.set_compact_mode(is_compact)
        mode_label = "Компактный (сводная панель)" if is_compact else "Подробный (отдельные строки)"
        log.info(f"Режим консоли: {mode_label}")

        # Заполняем очередь активными аккаунтами
        for acc in active_accounts:
            self.account_queue.put_nowait(acc)

        if is_compact:
            self._sync_stats()

        log.separator()

        # Запускаем пул рабочих слотов
        self._ensure_worker_slots()

        # Запускаем фоновый мониторинг файлов
        self._file_watcher_task = asyncio.create_task(self._file_watcher_loop())

        log.separator()
        log.success(f"Бот успешно запущен! Ожидание/фарм дропов активен... (Ctrl+C для остановки)")
        log.separator()

        try:
            while self._running:
                await asyncio.sleep(1.0)
        except (asyncio.CancelledError, KeyboardInterrupt):
            log.info("Получен сигнал остановки...")

        # Финальное сохранение и статистика
        self.state_mgr.save()
        await self._print_summary()

    async def _print_summary(self):
        """Итоговая статистика."""
        log.stop_live()
        stats = self.state_mgr.get_summary()
        log.separator()
        console.print(
            f"\n[bold cyan]"
            f"  === ИТОГИ СЕССИИ ===\n"
            f"  Всего аккаунтов:    {self.total_accounts_count}\n"
            f"  Завершено (22/22):  {stats['complete']}\n"
            f"  Осталось в очереди: {self.account_queue.qsize()}\n"
            f"  Всего дропов:       {stats['total_drops_claimed']}\n"
            f"  Всего минут:        {stats['total_watch_minutes']}\n"
            f"[/bold cyan]"
        )
        log.separator()

        # Показываем таблицу
        self.state_mgr.print_status_table()

    async def shutdown(self):
        """Корректное завершение."""
        self._running = False
        if self._file_watcher_task:
            self._file_watcher_task.cancel()
        for t in self._slot_tasks:
            t.cancel()
        if self._web_server_started:
            await stop_web_server()
        log.stop_live()
        log.info("Завершаем работу... Сохраняем состояние...")
        self.state_mgr.save()
        stop_tasks = [worker.stop() for worker in list(self.active_workers.values())]
        if stop_tasks:
            await asyncio.gather(*stop_tasks, return_exceptions=True)
        log.info("Все активные сессии корректно закрыты.")


async def main():
    farmer = TwitchDropsFarmer()
    try:
        await farmer.run()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await farmer.shutdown()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        console.print("\n[bold yellow]Бот остановлен пользователем.[/bold yellow]")
