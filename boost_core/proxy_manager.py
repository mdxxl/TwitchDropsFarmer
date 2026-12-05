"""
Менеджер пула прокси с динамической ротацией и заменой неработающих прокси на лету.
"""
from pathlib import Path
from typing import Optional, List, Dict, Set
from .models import Account
from .logger import log, _clean_proxy
from config import ACCOUNTS_PER_PROXY, PROXIES_FILE, GAMES_DIR


class ProxyManager:
    """Управление распределением и ротацией прокси для аккаунтов."""

    def __init__(self, proxies: List[str], per_proxy: int = ACCOUNTS_PER_PROXY):
        self.all_proxies: List[str] = [p.strip() for p in proxies if p.strip()]
        self.per_proxy: int = max(1, per_proxy)
        self.assigned: Dict[str, str] = {}  # login -> proxy
        self.dead_proxies: Set[str] = set() # прокси, признанные неработающими

    @property
    def has_proxies(self) -> bool:
        return bool(self.all_proxies)

    def add_proxies(self, proxies: List[str]) -> int:
        """Добавить новые прокси в рабочий пул."""
        count = 0
        for p in proxies:
            p_clean = p.strip()
            if p_clean and p_clean not in self.all_proxies:
                self.all_proxies.append(p_clean)
                count += 1
        return count

    def assign_account(self, account: Account, allow_overload: bool = True) -> Optional[str]:
        """Назначить свободный или наименее загруженный рабочий прокси аккаунту перед запуском."""
        if not self.all_proxies:
            return None
        proxy = self.get_unused_proxy(account.login, allow_overload=allow_overload)
        account.proxy = proxy
        return proxy

    def assign_initial(self, accounts: List[Account]):
        """Начальное распределение прокси по аккаунтам."""
        if not self.all_proxies:
            log.info("Прокси не используются — прямое соединение")
            return

        for acc in accounts:
            self.assign_account(acc)

        log.info(
            f"Прокси распределены: {len(self.all_proxies)} прокси в пуле на {len(accounts)} аккаунтов "
            f"(лимит: {self.per_proxy} акк/прокси)"
        )

    def get_capacity_stats(self) -> Dict[str, int]:
        """
        Возвращает детальную статистику ёмкости пула прокси:
        - live_proxies: количество живых прокси
        - max_capacity: максимальное число аккаунтов (live_proxies * per_proxy)
        - assigned_count: количество сейчас привязанных аккаунтов к живым прокси
        - free_slots: количество свободных мест без превышения лимита per_proxy
        """
        living = [p for p in self.all_proxies if p not in self.dead_proxies]
        counts: Dict[str, int] = {}
        for acc_login, p in self.assigned.items():
            if p and p not in self.dead_proxies:
                counts[p] = counts.get(p, 0) + 1

        free_slots = sum(max(0, self.per_proxy - counts.get(p, 0)) for p in living)
        return {
            "live_proxies": len(living),
            "max_capacity": len(living) * self.per_proxy,
            "assigned_count": sum(counts.values()),
            "free_slots": free_slots,
        }

    def get_unused_proxy(
        self,
        login: str,
        current_proxy: Optional[str] = None,
        allow_overload: bool = True,
    ) -> Optional[str]:
        """
        Найти свободный незанятый прокси (не распределённый на другие активные аккаунты).
        Если все прокси заняты, берёт наименее загруженный (< per_proxy).
        Если все живые прокси достигли per_proxy:
        - при allow_overload=False возвращает None (требуется пополнение).
        - при allow_overload=True временно превышает лимит.
        """
        if not self.all_proxies:
            return None

        # Прокси, которые в данный момент используются другими аккаунтами
        used_by_others = {
            p for acc_login, p in self.assigned.items()
            if acc_login != login and p and p not in self.dead_proxies
        }

        # 1. Приоритет: ищем абсолютно свободный прокси (0 других аккаунтов и не в dead)
        for p in self.all_proxies:
            if p not in self.dead_proxies and p not in used_by_others and p != current_proxy:
                self.assigned[login] = p
                return p

        # 2. Если с 0 занятостью нет, ищем прокси с минимальной нагрузкой (< per_proxy)
        counts: Dict[str, int] = {}
        for acc_login, p in self.assigned.items():
            if acc_login != login and p and p not in self.dead_proxies:
                counts[p] = counts.get(p, 0) + 1

        candidates = [
            p for p in self.all_proxies
            if p not in self.dead_proxies and p != current_proxy and counts.get(p, 0) < self.per_proxy
        ]
        if candidates:
            candidates.sort(key=lambda p: counts.get(p, 0))
            best = candidates[0]
            self.assigned[login] = best
            return best

        # 3. Резерв: если все живые прокси достигли лимита per_proxy
        if not allow_overload:
            return None

        living = [p for p in self.all_proxies if p not in self.dead_proxies and p != current_proxy]
        if living:
            living.sort(key=lambda p: counts.get(p, 0))
            best = living[0]
            self.assigned[login] = best
            log.warning(
                f"[PROXY POOL] Лимит {self.per_proxy} акк/прокси временно превышен из-за замены "
                f"({counts.get(best, 0) + 1} акк. на {_clean_proxy(best)})"
            )
            return best

        return None

    def remove_proxy(self, proxy: Optional[str]) -> bool:
        """Полностью удалить нерабочий прокси из активного пула, памяти и файлов на диске."""
        if not proxy:
            return False
        clean_target = _clean_proxy(proxy).lower()
        self.dead_proxies.add(proxy)

        # 1. Удаляем из self.all_proxies
        initial_len = len(self.all_proxies)
        self.all_proxies = [
            p for p in self.all_proxies
            if _clean_proxy(p).lower() != clean_target and p != proxy
        ]
        removed = len(self.all_proxies) < initial_len

        # 2. Освобождаем аккаунты, использовавшие этот прокси
        for l, p in list(self.assigned.items()):
            if p == proxy or _clean_proxy(p).lower() == clean_target:
                self.assigned.pop(l, None)

        # 3. Удаляем с диска (корневой proxies.txt и папки игр)
        self._remove_from_disk(proxy, clean_target)

        # 4. Синхронизируем с другими менеджерами фермера
        self._sync_with_farmer(proxy, clean_target)

        return removed

    def _remove_from_disk(self, raw_proxy: str, clean_target: str):
        """Удалить строку прокси из proxies.txt и папок games/*/proxies.txt."""
        # 1. Корневой proxies.txt
        root_path = Path(PROXIES_FILE)
        if root_path.exists():
            try:
                with open(root_path, "r", encoding="utf-8") as f:
                    lines = f.readlines()
                new_lines = [
                    l for l in lines
                    if not (
                        l.strip()
                        and not l.strip().startswith(('#', '='))
                        and (_clean_proxy(l).lower() == clean_target or l.strip() == raw_proxy.strip())
                    )
                ]
                if len(new_lines) != len(lines):
                    with open(root_path, "w", encoding="utf-8") as f:
                        f.writelines(new_lines)
            except Exception as e:
                log.warning(f"[PROXY POOL] Ошибка удаления {clean_target} из {PROXIES_FILE}: {e}")

        # 2. Папки игр games/*/proxies.txt
        games_path = Path(GAMES_DIR)
        if games_path.exists() and games_path.is_dir():
            for gf in games_path.iterdir():
                if gf.is_dir():
                    for fname in ("proxies.txt", "proxyes.txt"):
                        gp = gf / fname
                        if gp.exists():
                            try:
                                with open(gp, "r", encoding="utf-8") as f:
                                    lines = f.readlines()
                                new_lines = [
                                    l for l in lines
                                    if not (
                                        l.strip()
                                        and not l.strip().startswith(('#', '='))
                                        and (_clean_proxy(l).lower() == clean_target or l.strip() == raw_proxy.strip())
                                    )
                                ]
                                if len(new_lines) != len(lines):
                                    with open(gp, "w", encoding="utf-8") as f:
                                        f.writelines(new_lines)
                            except Exception:
                                pass

    def _sync_with_farmer(self, raw_proxy: str, clean_target: str):
        """Синхронизировать удаление нерабочего прокси со всеми менеджерами фермера."""
        try:
            from .web.server import _farmer_ref
            farmer = _farmer_ref
            if not farmer:
                return

            # Обновляем глобальный пул фермера
            if getattr(farmer, "global_proxy_mgr", None) and farmer.global_proxy_mgr is not self:
                pm = farmer.global_proxy_mgr
                pm.dead_proxies.add(raw_proxy)
                pm.all_proxies = [p for p in pm.all_proxies if _clean_proxy(p).lower() != clean_target and p != raw_proxy]
                for l, p in list(pm.assigned.items()):
                    if p == raw_proxy or _clean_proxy(p).lower() == clean_target:
                        pm.assigned.pop(l, None)

            # Обновляем резервный пул фермера
            if getattr(farmer, "default_proxy_mgr", None) and farmer.default_proxy_mgr is not self:
                pm = farmer.default_proxy_mgr
                pm.dead_proxies.add(raw_proxy)
                pm.all_proxies = [p for p in pm.all_proxies if _clean_proxy(p).lower() != clean_target and p != raw_proxy]
                for l, p in list(pm.assigned.items()):
                    if p == raw_proxy or _clean_proxy(p).lower() == clean_target:
                        pm.assigned.pop(l, None)

            # Обновляем все менеджеры игр
            if hasattr(farmer, "game_proxy_mgrs"):
                for pm in farmer.game_proxy_mgrs.values():
                    if pm is not self:
                        pm.dead_proxies.add(raw_proxy)
                        pm.all_proxies = [p for p in pm.all_proxies if _clean_proxy(p).lower() != clean_target and p != raw_proxy]
                        for l, p in list(pm.assigned.items()):
                            if p == raw_proxy or _clean_proxy(p).lower() == clean_target:
                                pm.assigned.pop(l, None)

            # Обновляем отображение в таблице для отвязанного логина
            if hasattr(farmer, "account_proxy_map"):
                for l, p_str in list(farmer.account_proxy_map.items()):
                    if clean_target in str(p_str).lower():
                        farmer.account_proxy_map[l] = "—"
        except Exception:
            pass

    def mark_dead(self, proxy: Optional[str]):
        """Пометить прокси как нерабочий, исключить из памяти и удалить из файла пула."""
        if not proxy:
            return
        clean_name = _clean_proxy(proxy)
        self.remove_proxy(proxy)
        log.warning(
            f"[PROXY POOL] ❌ Прокси {clean_name} удалён из пула как нерабочий "
            f"(в пуле осталось рабочих: {len(self.all_proxies)})"
        )

    def release(self, login: str):
        """Освободить прокси при завершении работы воркера."""
        self.assigned.pop(login, None)
