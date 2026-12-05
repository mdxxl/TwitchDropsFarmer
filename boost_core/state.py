"""
Персистентное хранилище состояния бота.
Сохраняет прогресс каждого аккаунта между запусками.

Файл state.json:
{
    "login1": {
        "drops_claimed": ["drop_name_1", "drop_name_2"],
        "drops_total": 6,
        "target_game": "Rust",
        "current_streamer": "Foolish",
        "last_heartbeat": "2026-09-28 01:00:00",
        "total_watch_minutes": 180,
        "is_complete": false
    },
    ...
}
"""
import json
from pathlib import Path
from datetime import datetime
from typing import Optional

from .logger import log

STATE_FILE = "state.json"


def _normalize_game_name(name: str) -> str:
    """Нормализация имени игры для сопоставления папки и отображаемого названия."""
    import re
    return re.sub(r"[^a-zA-Z0-9а-яА-ЯёЁ]", "", name or "").lower()


class AccountState:
    """Состояние одного аккаунта."""

    def __init__(self, login: str):
        self.login = login
        self.drops_claimed: list[str] = []      # Названия заклеймленных дропов
        self.drops_claimed_ids: list[str] = []  # Уникальные UUID заклеймленных дропов
        self.pending_link_drops: list[str] = [] # Дропы на 100%, требующие привязки игрового аккаунта
        self.drops_total: int = 0                # Всего дропов в кампании
        self.target_game: str = ""               # Целевая игра
        self.current_streamer: str = ""          # Текущий стример
        self.last_heartbeat: str = ""            # Время последнего heartbeat
        self.total_watch_minutes: int = 0        # Всего минут просмотра
        self.is_complete: bool = False           # Все дропы получены?
        self.started_at: str = ""                # Когда начали фармить
        self.completed_at: str = ""              # Когда завершили
        self.drop_progress: dict[str, dict] = {} # {drop_name: {current_minutes, required_minutes, progress_pct, is_claimed, is_ready_to_claim}}

    def to_dict(self) -> dict:
        return {
            "drops_claimed": self.drops_claimed,
            "drops_claimed_ids": self.drops_claimed_ids,
            "pending_link_drops": self.pending_link_drops,
            "drops_total": self.drops_total,
            "target_game": self.target_game,
            "current_streamer": self.current_streamer,
            "last_heartbeat": self.last_heartbeat,
            "total_watch_minutes": self.total_watch_minutes,
            "is_complete": self.is_complete,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "drop_progress": self.drop_progress,
        }

    @classmethod
    def from_dict(cls, login: str, data: dict) -> "AccountState":
        state = cls(login)
        state.drops_claimed = list(data.get("drops_claimed", []))
        state.drops_claimed_ids = list(data.get("drops_claimed_ids", []))
        state.pending_link_drops = list(data.get("pending_link_drops", []))
        state.drops_total = data.get("drops_total", 0)
        state.target_game = data.get("target_game", "")
        state.current_streamer = data.get("current_streamer", "")
        state.last_heartbeat = data.get("last_heartbeat", "")
        state.total_watch_minutes = data.get("total_watch_minutes", 0)
        state.is_complete = data.get("is_complete", False)
        state.started_at = data.get("started_at", "")
        state.completed_at = data.get("completed_at", "")
        state.drop_progress = dict(data.get("drop_progress", {}))

        # Автоматическая ретро-миграция для Arena Breakout: Infinite и игр с составными бандлами
        is_abi = "arena breakout" in (state.target_game or "").lower() or any("skin return" in str(d).lower() for d in state.drops_claimed)
        if is_abi:
            # 1. Если drops_total был 7 (или < 9), обновляем до 9
            if state.drops_total and state.drops_total < 9:
                state.drops_total = 9
            elif not state.drops_total:
                state.drops_total = 9

            # 2. Разворачиваем составные бандлы с '+' в отдельные награды
            new_claimed = []
            for d in state.drops_claimed:
                if "+" in d:
                    for p in [x.strip() for x in d.split("+") if x.strip()]:
                        if p not in new_claimed:
                            new_claimed.append(p)
                else:
                    if d not in new_claimed:
                        new_claimed.append(d)
            state.drops_claimed = new_claimed

            new_pending = []
            for d in state.pending_link_drops:
                if "+" in d:
                    for p in [x.strip() for x in d.split("+") if x.strip()]:
                        if p not in new_pending:
                            new_pending.append(p)
                else:
                    if d not in new_pending:
                        new_pending.append(d)
            state.pending_link_drops = new_pending

            # 3. В Arena Breakout: Infinite без привязки к игре на сервере Twitch забираются
            # ТОЛЬКО первые 3 награды (до 120 минут): Universal Key, Temp Key Choice Box ×1, Premium Quick Kit.
            # Все награды свыше 120 мин (3-Day Elite, x2, x6, 8ч, 10ч, 12ч) Твич физически не даёт
            # забрать без привязки игрового аккаунта к Twitch (требуют привязки).
            tier1_keys = ("universal key", "gift box ×1", "gift box x1", "quick kit")
            final_claimed = []
            for drop_name in new_claimed:
                d_low = drop_name.lower()
                is_t1 = any(k in d_low for k in tier1_keys) and not any(
                    h in d_low for h in ("×2", "x2", "×6", "x6", "8 ч", "10 ч", "12 ч", "bundle", "skin")
                )
                if is_t1:
                    final_claimed.append(drop_name)
                else:
                    if drop_name not in new_pending:
                        new_pending.append(drop_name)

            state.drops_claimed = final_claimed
            state.pending_link_drops = new_pending

            # 4. Проверяем статус завершенности (все 9 наград выфармлены)
            if state.effective_count >= state.drops_total and state.drops_total > 0:
                state.is_complete = True

        return state

    def update_drop_progress(self, drop_name: str, current_mins: int, required_mins: int, is_claimed: bool = False, is_ready: bool = False):
        """Обновить прогресс конкретного дропа."""
        pct = min(100.0, round((current_mins / required_mins * 100.0), 1)) if required_mins > 0 else (100.0 if is_claimed else 0.0)
        self.drop_progress[drop_name] = {
            "current_minutes": current_mins,
            "required_minutes": required_mins,
            "progress_pct": pct,
            "is_claimed": is_claimed,
            "is_ready_to_claim": is_ready,
        }

    def mark_drop_claimed(self, drop_name: str, drop_id: str = ""):
        """Отметить дроп как заклеймленный."""
        if drop_name not in self.drops_claimed:
            self.drops_claimed.append(drop_name)
        if drop_id and drop_id not in self.drops_claimed_ids:
            self.drops_claimed_ids.append(drop_id)
        if drop_name in self.pending_link_drops:
            self.pending_link_drops.remove(drop_name)
        if drop_name in self.drop_progress:
            self.drop_progress[drop_name]["is_claimed"] = True
            self.drop_progress[drop_name]["is_ready_to_claim"] = False

    def remove_drop_claimed(self, drop_name: str, drop_id: str = ""):
        """Удалить дроп из заклеймленных (при рассинхронизации со статусом сервера Twitch)."""
        norm_target = drop_name.strip().lower()
        to_remove = []
        for d in self.drops_claimed:
            if d.strip().lower() == norm_target or ("+" in d and norm_target in [x.strip().lower() for x in d.split("+")]):
                to_remove.append(d)
        for d in to_remove:
            if d in self.drops_claimed:
                self.drops_claimed.remove(d)
        if drop_id and drop_id in self.drops_claimed_ids:
            self.drops_claimed_ids.remove(drop_id)
        if drop_name in self.drop_progress:
            self.drop_progress[drop_name]["is_claimed"] = False

    def mark_drop_pending_link(self, drop_name: str, drop_id: str = ""):
        """Отметить дроп как 100% просмотренный, но требующий привязки игрового аккаунта."""
        # Если дроп ранее ошибочно попал в drops_claimed — убираем его оттуда
        norm_target = drop_name.strip().lower()
        to_remove = [d for d in self.drops_claimed if d.strip().lower() == norm_target]
        for d in to_remove:
            self.drops_claimed.remove(d)
        if drop_name not in self.pending_link_drops:
            self.pending_link_drops.append(drop_name)
        if drop_name in self.drop_progress:
            self.drop_progress[drop_name]["is_ready_to_claim"] = False

    def is_drop_already_claimed(self, drop_name: str, drop_id: str = "") -> bool:
        """Проверить, был ли дроп уже заклеймлен (из прошлого запуска)."""
        if drop_id and drop_id in self.drops_claimed_ids:
            return True
        if drop_name in self.drops_claimed:
            return True
        for c in self.drops_claimed:
            if drop_name == c:
                return True
            if " + " in c:
                if drop_name in [x.strip() for x in c.split("+") if x.strip()]:
                    return True
            if " + " in drop_name:
                parts = [x.strip() for x in drop_name.split("+") if x.strip()]
                if all(p in self.drops_claimed for p in parts):
                    return True
        return False

    def is_drop_pending_link(self, drop_name: str) -> bool:
        """Проверить, ожидает ли дроп привязки аккаунта."""
        if drop_name in self.pending_link_drops:
            return True
        for p in self.pending_link_drops:
            if drop_name == p:
                return True
            if " + " in p:
                if drop_name in [x.strip() for x in p.split("+") if x.strip()]:
                    return True
        return False

    @property
    def claimed_count(self) -> int:
        return len(self.drops_claimed)

    @property
    def effective_count(self) -> int:
        """Количество собранных дропов (заклеймленные + 100% набранные, ожидающие линковки)."""
        return self.claimed_count + len(self.pending_link_drops)

    @property
    def progress_summary(self) -> str:
        """Краткая строка прогресса."""
        base = f"{self.claimed_count}/{self.drops_total}" if self.drops_total > 0 else f"{self.claimed_count}/?"
        if self.pending_link_drops:
            base += f" ({len(self.pending_link_drops)} ждут привязки)"
        return base


class StateManager:
    """Менеджер состояния — чтение/запись state.json."""

    def __init__(self, filepath: str = STATE_FILE):
        self.filepath = Path(filepath)
        self._states: dict[str, AccountState] = {}
        self._load()

    def _load(self):
        """Загрузить состояние из файла."""
        if not self.filepath.exists():
            log.info("Файл состояния не найден — первый запуск")
            return

        try:
            with open(self.filepath, "r", encoding="utf-8") as f:
                data = json.load(f)

            for login, state_data in data.items():
                self._states[login] = AccountState.from_dict(login, state_data)

            # Статистика загрузки
            total = len(self._states)
            complete = sum(1 for s in self._states.values() if s.is_complete)
            in_progress = total - complete

            if total > 0:
                log.info(
                    f"Загружено состояние: {total} аккаунтов "
                    f"({complete} завершены, {in_progress} в процессе)"
                )
        except (json.JSONDecodeError, Exception) as e:
            log.warning(f"Ошибка чтения state.json: {e}. Начинаем с нуля.")

    def save(self):
        """Сохранить состояние в файл."""
        data = {
            login: state.to_dict()
            for login, state in self._states.items()
        }
        try:
            with open(self.filepath, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
        except Exception as e:
            log.error(f"Ошибка записи state.json: {e}")

    def get(self, login: str) -> AccountState:
        """Получить состояние аккаунта (создаёт если нет)."""
        if login in self._states:
            return self._states[login]
        login_lower = login.lower()
        for k, st in self._states.items():
            if k.lower() == login_lower:
                return st
        new_state = AccountState(login)
        self._states[login] = new_state
        return new_state

    def is_account_complete(self, login: str) -> bool:
        """Проверить завершён ли аккаунт."""
        state = self._states.get(login)
        return state is not None and state.is_complete

    def get_all_states(self) -> dict[str, AccountState]:
        """Получить копию всех состояний аккаунтов."""
        return dict(self._states)

    def get_summary(self) -> dict:
        """Общая статистика."""
        total = len(self._states)
        complete = sum(1 for s in self._states.values() if s.is_complete)
        total_drops = sum(s.claimed_count for s in self._states.values())
        total_minutes = sum(s.total_watch_minutes for s in self._states.values())
        return {
            "total_accounts": total,
            "complete": complete,
            "in_progress": total - complete,
            "total_drops_claimed": total_drops,
            "total_watch_minutes": total_minutes,
        }

    def print_status_table(self):
        """Вывести таблицу статусов всех аккаунтов."""
        from .logger import console

        if not self._states:
            return

        console.print("\n[bold cyan]  СОСТОЯНИЕ АККАУНТОВ[/bold cyan]")
        console.print(
            f"  {'Аккаунт':20s} | {'Игра':15s} | {'Дропы':10s} | "
            f"{'Минут':8s} | {'Статус':12s}"
        )
        console.print("  " + "-" * 75)

        for login, state in self._states.items():
            status = "[bold green]Готов[/bold green]" if state.is_complete else "[yellow]В работе[/yellow]"
            console.print(
                f"  {login:20s} | {state.target_game:15s} | "
                f"{state.progress_summary:10s} | "
                f"{state.total_watch_minutes:6d}м | "
                f"{status}"
            )
        console.print()


class MultiGameStateManager:
    """
    Менеджер состояний для мульти-игрового режима.
    Для каждой папки игры (games/<GameName>/) ведётся отдельный независимый state.json.
    """

    def __init__(self, games_dir: str = "games"):
        self.games_dir = Path(games_dir)
        self.managers: dict[str, StateManager] = {}  # game_name -> StateManager
        self.root_manager = StateManager("state.json")  # fallback для корня
        # Сразу подгружаем существующие папки игр
        if self.games_dir.exists() and self.games_dir.is_dir():
            for folder in self.games_dir.iterdir():
                if folder.is_dir():
                    state_path = folder / "state.json"
                    if state_path.exists():
                        self.managers[folder.name] = StateManager(str(state_path))

    def _sync_game_folders(self):
        """Синхронизировать менеджеры с реально существующими папками игр в games/."""
        if self.games_dir.exists() and self.games_dir.is_dir():
            existing_folders = {d.name for d in self.games_dir.iterdir() if d.is_dir()}
        else:
            existing_folders = set()

        # Удаляем менеджеры для папок, которые были удалены пользователем
        for name in list(self.managers.keys()):
            if name not in existing_folders:
                self.managers.pop(name, None)

        # Добавляем менеджеры для новых папок
        for name in existing_folders:
            if name not in self.managers:
                state_path = self.games_dir / name / "state.json"
                if state_path.exists():
                    self.managers[name] = StateManager(str(state_path))

    def get_manager(self, game_name: Optional[str] = None) -> StateManager:
        """Получить StateManager для конкретной игры."""
        self._sync_game_folders()
        if not game_name:
            if len(self.managers) == 1:
                return next(iter(self.managers.values()))
            return self.root_manager
        if game_name in self.managers:
            return self.managers[game_name]

        # Название из catalog.json может отличаться от имени папки
        # (например, "Arena Breakout: Infinite" vs "Arena Breakout - Infinite").
        key = game_name
        norm = _normalize_game_name(game_name)
        if norm and self.games_dir.exists():
            for folder in self.games_dir.iterdir():
                if folder.is_dir() and _normalize_game_name(folder.name) == norm:
                    key = folder.name
                    break

        if key not in self.managers:
            folder = self.games_dir / key
            folder.mkdir(parents=True, exist_ok=True)
            self.managers[key] = StateManager(str(folder / "state.json"))
        return self.managers[key]

    def get(self, login: str, game_name: Optional[str] = None) -> AccountState:
        self._sync_game_folders()
        login_lower = login.lower()
        if game_name:
            manager = self.get_manager(game_name)
            state = manager.get(login)
            # Плейсхолдеры, созданные до старта воркера, иначе остаются с пустой игрой
            # и на дашборде приклеиваются к первой попавшейся игре.
            if not state.target_game:
                state.target_game = game_name
            return state

        # 1. Ищем в актуальных менеджерах игр (регистронезависимо)
        for mgr in self.managers.values():
            for k, st in mgr._states.items():
                if k.lower() == login_lower:
                    return st

        # 2. Ищем в root_manager только если есть корневой accounts.txt
        if Path("accounts.txt").exists():
            for k, st in self.root_manager._states.items():
                if k.lower() == login_lower:
                    return st

        # 3. Если аккаунт новый и нигде не найден — создаем в игре (если есть) или root
        if self.managers:
            return next(iter(self.managers.values())).get(login)
        return self.root_manager.get(login)

    def is_account_complete(self, login: str, game_name: Optional[str] = None) -> bool:
        self._sync_game_folders()
        if game_name:
            return self.get_manager(game_name).is_account_complete(login)
        for mgr in self.managers.values():
            if mgr.is_account_complete(login):
                return True
        if Path("accounts.txt").exists():
            return self.root_manager.is_account_complete(login)
        return False

    def save(self):
        self._sync_game_folders()
        for mgr in self.managers.values():
            mgr.save()
        if Path("accounts.txt").exists():
            self.root_manager.save()

    def print_status_table(self):
        self._sync_game_folders()
        from .logger import console
        printed_any = False
        for game_name, mgr in self.managers.items():
            if mgr._states:
                console.print(f"\n[bold cyan]  === СОСТОЯНИЕ ИГРЫ: {game_name} ===[/bold cyan]")
                mgr.print_status_table()
                printed_any = True
        if not printed_any and Path("accounts.txt").exists() and self.root_manager._states:
            self.root_manager.print_status_table()

    def get_summary(self) -> dict:
        self._sync_game_folders()
        total = 0
        complete = 0
        total_drops = 0
        total_minutes = 0
        all_mgrs = list(self.managers.values())
        if Path("accounts.txt").exists() and self.root_manager._states:
            all_mgrs.append(self.root_manager)

        for mgr in all_mgrs:
            s = mgr.get_summary()
            total += s["total_accounts"]
            complete += s["complete"]
            total_drops += s["total_drops_claimed"]
            total_minutes += s["total_watch_minutes"]

        return {
            "total_accounts": total,
            "complete": complete,
            "in_progress": total - complete,
            "total_drops_claimed": total_drops,
            "total_watch_minutes": total_minutes,
        }

    @property
    def _states(self) -> dict[str, AccountState]:
        self._sync_game_folders()
        combined = {}
        # Корень используется ТОЛЬКО если есть корневой accounts.txt
        if Path("accounts.txt").exists():
            combined.update(self.root_manager._states)
        for mgr in self.managers.values():
            combined.update(mgr._states)
        return combined

    def get_all_states(self) -> dict[str, AccountState]:
        """Получить все состояния всех аккаунтов из актуальных существующих игр."""
        return dict(self._states)
