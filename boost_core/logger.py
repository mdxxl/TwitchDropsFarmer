"""
Красивый логгер на базе rich.
"""
import collections
import io
import os
import re
import socket
import sys
from datetime import datetime

# Принудительно включаем UTF-8, Virtual Terminal (ANSI VT100) и отключаем QuickEdit в cmd на Windows
if sys.platform == "win32":
    os.system("chcp 65001 >nul 2>&1")
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        # STD_OUTPUT_HANDLE = -11
        h_out = kernel32.GetStdHandle(-11)
        out_mode = ctypes.c_ulong()
        if kernel32.GetConsoleMode(h_out, ctypes.byref(out_mode)):
            # ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
            kernel32.SetConsoleMode(h_out, out_mode.value | 0x0004)

        # STD_INPUT_HANDLE = -10
        h_in = kernel32.GetStdHandle(-10)
        in_mode = ctypes.c_ulong()
        if kernel32.GetConsoleMode(h_in, ctypes.byref(in_mode)):
            # Отключаем ENABLE_QUICK_EDIT_MODE (0x0040), чтобы клик мышью в cmd не замораживал процесс
            kernel32.SetConsoleMode(h_in, (in_mode.value & ~0x0040) | 0x0080)
    except Exception:
        pass

import atexit
from typing import Any, Optional, Set

from rich.console import Console, Group
from rich.live import Live
from rich.theme import Theme
from rich.text import Text

_NO_VALUE = object()


def detect_local_ips() -> list[str]:
    """
    Список IPv4-адресов машины. UDP-connect только выбирает маршрут,
    пакеты наружу не отправляются.
    """
    ips: list[str] = []

    def add(ip: str):
        ip = (ip or "").strip()
        if ip and not ip.startswith(("127.", "169.254.", "0.")) and ip not in ips:
            ips.append(ip)

    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            add(ip)
    except OSError:
        pass

    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("8.8.8.8", 80))
            add(sock.getsockname()[0])
        finally:
            sock.close()
    except OSError:
        pass

    # Домашний LAN обычно 192.168.x.x; 10.x может быть VPN/виртуальным адаптером.
    def rank(ip: str) -> int:
        if ip.startswith("192.168."):
            return 0
        if ip.startswith("10."):
            return 1
        if ip.startswith("172."):
            return 2
        return 3

    ips.sort(key=rank)
    return ips


def detect_local_ip() -> str:
    ips = detect_local_ips()
    return ips[0] if ips else "localhost"


def web_panel_url(host: str, port: int) -> str:
    """URL для лога: 0.0.0.0/:: заменяем на реальный IP, 127.0.0.1 — на localhost."""
    if host in ("0.0.0.0", "::", ""):
        return f"http://{detect_local_ip()}:{port}"
    if host in ("127.0.0.1", "localhost"):
        return f"http://localhost:{port}"
    return f"http://{host}:{port}"

custom_theme = Theme({
    "info": "cyan",
    "success": "bold green",
    "warning": "bold yellow",
    "error": "bold red",
    "drop": "bold magenta",
    "claim": "bold bright_green",
    "watch": "bold blue",
    "account": "bold white",
    "dim": "dim",
})

console = Console(theme=custom_theme, force_terminal=True)


def _clean_proxy(proxy_str: Optional[str]) -> str:
    """Очистить строку прокси от логина и пароля для аккуратного вывода в таблицу."""
    if not proxy_str:
        return "Прямое"
    clean = str(proxy_str).strip()
    if "://" in clean:
        clean = clean.split("://", 1)[1]
    if "@" in clean:
        clean = clean.split("@", 1)[1]
    return clean.rstrip("/")


class Logger:
    """Логгер с rich-форматированием и живым обновлением прогресс-баров."""

    def __init__(self):
        self._statuses: dict[str, str] = {}
        self._live: Optional[Live] = None
        self._compact_mode: bool = False
        self._account_table_states: dict = {}
        self._compact_stats: dict = {
            "total_accounts": 0,
            "complete": 0,
            "in_progress": 0,
            "total_drops_claimed": 0,
            "total_drops_needed": 0,
            "total_minutes": 0,
        }
        self._compact_last_activity: str = "Инициализация воркеров..."
        self._log_history: collections.deque = collections.deque(maxlen=600)
        self._log_subscribers: set = set()

    def add_log_subscriber(self, q):
        """Добавить очередь подписчика для получения логов в реальном времени (Web UI)."""
        self._log_subscribers.add(q)

    def remove_log_subscriber(self, q):
        """Удалить очередь подписчика."""
        self._log_subscribers.discard(q)

    def get_recent_logs(self, limit: int = 300) -> list[dict]:
        """Получить последние логи для первоначальной загрузки веб-панели."""
        return list(self._log_history)[-limit:]

    def emit_log_event(self, level: str, msg: str):
        """Отправить событие лога всем активным подписчикам (веб-сокет)."""
        # Очищаем разметку rich для веб-интерфейса
        clean = re.sub(r"\[/?(bold|dim|italic|underline|cyan|green|yellow|red|magenta|blue|white|bright_green|drop|claim|watch|info|success|warning|error|account).*?\]", "", str(msg))
        clean = clean.replace(r"\[", "[").replace(r"\]", "]")
        entry = {
            "time": self._ts(),
            "level": level,
            "msg": clean.strip(),
            "raw": str(msg),
        }
        self._log_history.append(entry)
        for q in list(self._log_subscribers):
            try:
                q.put_nowait(entry)
            except Exception:
                pass

    def _ts(self) -> str:
        return datetime.now().strftime("%H:%M:%S")

    def get_render_mode(self) -> str:
        try:
            from config import RENDER_MODE
            return str(RENDER_MODE).lower().strip()
        except Exception:
            return "duo"

    @property
    def is_server_mode(self) -> bool:
        return self.get_render_mode() == "server"

    def set_compact_mode(self, enabled: bool):
        """Включить или выключить компактный режим (для большого числа аккаунтов)."""
        self._compact_mode = enabled

    @property
    def is_compact_mode(self) -> bool:
        return self._compact_mode

    def update_compact_stats(self, stats: dict):
        """Обновить сводную статистику для компактного режима."""
        self._compact_stats.update(stats)
        if not self.is_server_mode:
            self._ensure_live()
            self._refresh_live()

    def update_account_state(
        self, login: str, game: str, drops: str, mins: int, is_complete: bool,
        eta_minutes: Any = _NO_VALUE,
        proxy: Any = _NO_VALUE,
        is_watching: Any = _NO_VALUE,
    ):
        """
        Обновить статус аккаунта в живой сводной таблице.
        Если аккаунт завершён (is_complete=True), он удаляется из таблицы,
        уступая место следующему работающему аккаунту.
        """
        if is_complete:
            self._account_table_states.pop(login, None)
        else:
            prev = self._account_table_states.get(login, {})
            curr_eta = prev.get("eta_minutes") if eta_minutes is _NO_VALUE else eta_minutes
            curr_proxy = prev.get("proxy", "Прямое") if proxy is _NO_VALUE else _clean_proxy(proxy)
            curr_watching = prev.get("is_watching", False) if is_watching is _NO_VALUE else bool(is_watching)
            self._account_table_states[login] = {
                "game": game,
                "drops": drops,
                "mins": mins,
                "is_complete": False,
                "eta_minutes": curr_eta,
                "proxy": curr_proxy,
                "is_watching": curr_watching,
            }
        self._ensure_live()
        self._refresh_live()

    def sync_state_table(self, state_mgr, accounts: Optional[list] = None):
        """Синхронизировать живую таблицу из StateManager (только незавершённые аккаунты)."""
        self._account_table_states.clear()
        proxy_map = {}
        if accounts:
            for acc in accounts:
                proxy_map[acc.login] = _clean_proxy(getattr(acc, "proxy", None))

        for login, s in state_mgr._states.items():
            if not s.is_complete:
                if accounts is not None and login not in proxy_map:
                    continue
                self._account_table_states[login] = {
                    "game": s.target_game or "",
                    "drops": s.progress_summary,
                    "mins": s.total_watch_minutes,
                    "is_complete": False,
                    "eta_minutes": "AFK",
                    "proxy": proxy_map.get(login, "Прямое"),
                    "is_watching": False,
                }
        self._ensure_live()
        self._refresh_live()

    def _ensure_live(self):
        if self.is_server_mode:
            return
        if self._live is None:
            self._live = Live(
                self._render_statuses(),
                console=console,
                auto_refresh=False,
                transient=False,
            )
            self._live.start()

    def _render_statuses(self):
        now = self._ts()
        renderables = []

        # 1. Закреплённая динамическая живая таблица (только аккаунты в работе)
        working_items = [
            (login, s) for login, s in self._account_table_states.items()
            if not s.get("is_complete", False)
        ]
        if working_items:
            renderables.append(Text.from_markup("  [bold cyan]СОСТОЯНИЕ АККАУНТОВ[/bold cyan]"))
            renderables.append(Text.from_markup(f"  {'Аккаунт':20s} | {'Игра':10s} | {'Дропы':8s} | {'Минут':7s} | {'Прокси':21s} | {'Статус':16s}"))
            renderables.append(Text.from_markup("  [dim]" + "-" * 94 + "[/dim]"))

            max_show = 8
            for login, s in working_items[:max_show]:
                is_watching = s.get("is_watching", False)
                eta = s.get("eta_minutes")

                if not is_watching or eta == "AFK":
                    status_str = "[magenta]Ожидание стрима[/magenta]"
                elif eta == 0:
                    status_str = "[yellow]В работе[/yellow] [bold green][ГОТОВ][/bold green]"
                elif isinstance(eta, int) and eta > 0:
                    status_str = f"[yellow]В работе[/yellow] [bold cyan][{eta}м][/bold cyan]"
                else:
                    status_str = "[yellow]В работе[/yellow]"

                p_str = s.get("proxy", "Прямое")
                if p_str == "Прямое":
                    p_disp = f"[dim]{p_str:21s}[/dim]"
                else:
                    p_disp = f"[cyan]{p_str:21s}[/cyan]"

                renderables.append(Text.from_markup(
                    f"  [bold white]{login:20s}[/bold white] | {s['game']:10s} | "
                    f"[bold cyan]{s['drops']:8s}[/bold cyan] | {s['mins']:5d}м | "
                    f"{p_disp} | "
                    f"{status_str}"
                ))
            if len(working_items) > max_show:
                hidden = len(working_items) - max_show
                renderables.append(Text.from_markup(f"  [dim]... и ещё {hidden} аккаунтов в работе (всего {len(working_items)})[/dim]"))
            renderables.append(Text.from_markup("  [dim]" + "=" * 94 + "[/dim]"))

        # 2. Компактный режим
        if self._compact_mode:
            s = self._compact_stats
            needed = s.get("total_drops_needed", 0)
            claimed = s.get("total_drops_claimed", 0)
            if needed > 0:
                pct = min(100.0, (claimed / needed) * 100)
                drops_str = f"{claimed}/{needed}"
            else:
                pct = 0.0
                drops_str = f"{claimed}"

            bar_len = 20
            filled = int(pct / 100 * bar_len)
            bar = "#" * filled + "-" * (bar_len - filled)

            queue_count = s.get("queue", 0)
            queue_str = f", в очереди: [bold cyan]{queue_count}[/bold cyan]" if queue_count > 0 else ""
            line1 = (
                f"[dim]{now}[/dim] [bold cyan][СВОДКА ФАРМА][/bold cyan] "
                f"Аккаунтов: [bold white]{s.get('total_accounts', 0)}[/bold white] "
                f"(готово: [bold green]{s.get('complete', 0)}[/bold green], "
                f"в работе: [bold yellow]{s.get('in_progress', 0)}[/bold yellow]"
                f"{queue_str}) | "
                f"Время: [bold white]{s.get('total_minutes', 0)} мин[/bold white]"
            )
            line2 = (
                f"[dim]{now}[/dim] [bold magenta][ОБЩИЙ ПРОГРЕСС][/bold magenta] "
                f"Дропы: [bold white]{drops_str}[/bold white] "
                f"[cyan]\\[{bar}][/cyan] [bold]{pct:5.1f}%[/bold]"
            )
            renderables.extend([
                Text.from_markup(line1),
                Text.from_markup(line2),
            ])
            return Group(*renderables)

        # 3. Подробный режим: группировка строк по аккаунтам с разделителями
        if self._statuses:
            acc_groups = {}
            for key, line in self._statuses.items():
                login = key.split(":")[0]
                acc_groups.setdefault(login, []).append(line)

            for idx, (login, lines) in enumerate(acc_groups.items()):
                if idx > 0:
                    renderables.append(Text.from_markup("[dim]" + "-" * 75 + "[/dim]"))
                for line in lines:
                    renderables.append(Text.from_markup(line))

        if not renderables:
            return Text("")
        return Group(*renderables)

    def _refresh_live(self):
        if self.is_server_mode:
            return
        if self._live is not None:
            self._live.update(self._render_statuses(), refresh=True)

    def _print(self, msg: Any, force: bool = False):
        """Печать в консоль с безопасным обновлением поверх активного Live-отображения."""
        if self.is_server_mode and not force:
            return
        if self._live is not None and getattr(self._live, "is_started", False):
            self._live.console.print(msg)
        else:
            console.print(msg)

    def info(self, msg: str):
        self.emit_log_event("info", msg)
        self._print(f"[dim]{self._ts()}[/dim] [info][i][/info] {msg}")

    def success(self, msg: str):
        self.emit_log_event("success", msg)
        self._print(f"[dim]{self._ts()}[/dim] [success][+][/success] {msg}")

    def warning(self, msg: str):
        self.emit_log_event("warning", msg)
        self._print(f"[dim]{self._ts()}[/dim] [warning][!][/warning] {msg}")

    def error(self, msg: str):
        self.emit_log_event("error", msg)
        self._print(f"[dim]{self._ts()}[/dim] [error][X][/error] {msg}", force=True)

    def drop(self, msg: str):
        self.emit_log_event("drop", msg)
        self._print(f"[dim]{self._ts()}[/dim] [drop][DROP][/drop] {msg}")

    def claim(self, msg: str):
        self.emit_log_event("claim", msg)
        self._print(f"[dim]{self._ts()}[/dim] [claim][CLAIM][/claim] {msg}")

    def watch(self, msg: str):
        self.emit_log_event("watch", msg)
        self._print(f"[dim]{self._ts()}[/dim] [watch][WATCH][/watch] {msg}")

    def banner(self):
        banner_text = (
            "+==============================================================+\n"
            "|            TWITCH DROPS FARMER                               |\n"
            "|            Async Multi-Account Bot v1.0                      |\n"
            "+==============================================================+"
        )
        self._print(f"[bold cyan]{banner_text}[/bold cyan]")

    def server_startup_banner(self, host: str, port: int, user: str, accs_count: int):
        """Информационный баннер при старте в режиме SERVER (только веб-сервер)."""
        banner_text = (
            "+==============================================================+\n"
            "|            TWITCH DROPS FARMER [SERVER MODE]                 |\n"
            "|            Async Multi-Account Bot v1.0                      |\n"
            "+==============================================================+"
        )
        self._print(f"[bold cyan]{banner_text}[/bold cyan]", force=True)
        self._print(f"[bold green][OK][/bold green] Режим: [bold white]SERVER[/bold white] (консольная таблица отключена, максимальная производительность)", force=True)
        panel_url = web_panel_url(host, port)
        bind_note = " (все интерфейсы)" if host in ("0.0.0.0", "::", "") else ""
        self._print(f"[bold green][OK][/bold green] Веб-панель: [bold cyan]{panel_url}[/bold cyan]{bind_note}  (пользователь: [bold white]{user}[/bold white])", force=True)
        if host in ("0.0.0.0", "::", ""):
            ips = detect_local_ips()
            if len(ips) > 1:
                self._print(f"[dim]     Доступные IP: {', '.join(ips)}[/dim]", force=True)
        self._print(f"[bold green][OK][/bold green] Аккаунтов в пуле: [bold cyan]{accs_count}[/bold cyan]. Все логи и живая таблица транслируются на сайт.", force=True)
        self._print("[dim]" + "=" * 64 + "[/dim]\n", force=True)

    def separator(self):
        self._print("[dim]" + "-" * 62 + "[/dim]")

    def account_status(
        self,
        login: str,
        streamer: str,
        progress: float,
        status: str,
        drop_name: str = "",
    ):
        """
        Статус аккаунта с обновлением на месте (live progress bar).
        В обычном режиме обновляет индивидуальную строку аккаунта.
        В компактном режиме обновляет строку последней активности в сводной панели.
        """
        if self._compact_mode:
            short_bar_len = 14
            s_filled = int(progress / 100 * short_bar_len)
            s_bar = "#" * s_filled + "-" * (short_bar_len - s_filled)
            title = drop_name or status.split(" >>")[0].strip()
            tag_suffix = ""
            if "\\[+]" in status or "[+]" in status:
                tag_suffix = " [bold green]\\[+][/bold green]"
            elif "ГОТОВ" in status:
                tag_suffix = " [bold yellow]ГОТОВ![/bold yellow]"
            streamer_part = f"> [watch]{streamer:14s}[/watch]" if streamer and streamer != "-" else " " * 16
            self._compact_last_activity = (
                f"[account]{login:16s}[/account] {streamer_part} "
                f"[cyan]\\[{s_bar}][/cyan] [bold]{progress:5.1f}%[/bold] | {title}{tag_suffix}"
            )
            self._ensure_live()
            self._refresh_live()
            return

        bar_len = 20
        filled = int(progress / 100 * bar_len)
        bar = "#" * filled + "-" * (bar_len - filled)

        streamer_part = f"> [watch]{streamer:18s}[/watch]" if streamer and streamer != "-" else " " * 20

        line = (
            f"[dim]{self._ts()}[/dim] "
            f"[account]{login:18s}[/account] "
            f"{streamer_part} "
            f"[cyan]\\[{bar}][/cyan] "
            f"[bold]{progress:5.1f}%[/bold] "
            f"| {status}"
        )
        key = f"{login}:{drop_name}" if drop_name else f"{login}:{status.split(' >>')[0].strip()}"
        self._statuses[key] = line
        self._ensure_live()
        self._refresh_live()

    def remove_account_status(self, login: str, drop_name: str = ""):
        """Удалить статус конкретного дропа (например, после клейма)."""
        if drop_name:
            key = f"{login}:{drop_name}"
            self._statuses.pop(key, None)
        else:
            self.clear_account_statuses(login)
        self._refresh_live()

    def clear_account_statuses(self, login: str = ""):
        """Удалить все статусы для аккаунта (или все, если login пустой)."""
        if login:
            prefix = f"{login}:"
            to_del = [k for k in self._statuses if k.startswith(prefix)]
            for k in to_del:
                del self._statuses[k]
        else:
            self._statuses.clear()
        self._refresh_live()

    def sync_account_drops(self, login: str, current_drop_names: Set[str]):
        """Оставить в статусе только реально активные дропы аккаунта."""
        prefix = f"{login}:"
        to_del = [
            k for k in self._statuses
            if k.startswith(prefix) and k[len(prefix):] not in current_drop_names
        ]
        for k in to_del:
            del self._statuses[k]
        if to_del:
            self._refresh_live()

    def stop_live(self):
        """Остановить live-отображение."""
        if self._live is not None:
            try:
                self._live.stop()
            except Exception:
                pass
            self._live = None

    def viewer_log(
        self,
        account: str,
        streamer: str,
        drop_id: str,
        current_mins: int = 0,
        required_mins: int = 0,
        game: str = "",
    ):
        """Запись факта просмотра и деталей сессии в viewer.log."""
        try:
            from config import ENABLE_VIEWER_LOG
            if not ENABLE_VIEWER_LOG:
                return
        except ImportError:
            pass

        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        prog_str = f" | {current_mins}/{required_mins} мин" if required_mins else ""
        game_str = f" ({game})" if game else ""
        line = f"[{now}] Аккаунт: {account} | Стример: {streamer} | DropID: {drop_id}{prog_str}{game_str}\n"
        try:
            with open("viewer.log", "a", encoding="utf-8") as f:
                f.write(line)
        except Exception:
            pass


log = Logger()
atexit.register(log.stop_live)

