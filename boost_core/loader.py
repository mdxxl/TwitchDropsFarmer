"""
Загрузчик аккаунтов и прокси.
"""
import json
from pathlib import Path
from typing import Optional

from .models import Account
from config import (
    ACCOUNTS_FILE,
    PROXIES_FILE,
    READY_FILE,
    MAX_ACCOUNTS,
    ACCOUNTS_PER_PROXY,
    GAMES_DIR,
    TARGET_GAME,
)
from .logger import log


def clean_duplicates_in_file(filepath) -> int:
    """Удалить дубликаты строк в файле, сохраняя исходный порядок первых вхождений."""
    p = Path(filepath)
    if not p.exists() or not p.is_file():
        return 0
    try:
        seen = set()
        clean_lines = []
        has_duplicates = False
        with open(p, "r", encoding="utf-8") as f:
            for line in f:
                stripped = line.strip()
                if not stripped or stripped.startswith("#") or stripped.startswith("="):
                    continue
                parts = stripped.split(":")
                key = parts[1].strip().lower() if len(parts) >= 2 else parts[0].strip().lower()
                if key not in seen:
                    seen.add(key)
                    clean_lines.append(stripped)
                else:
                    has_duplicates = True

        if has_duplicates:
            with open(p, "w", encoding="utf-8") as f:
                for cl in clean_lines:
                    f.write(cl + "\n")
            log.info(f"[ОЧИСТКА ДУБЛИКАТОВ] {p} успешно очищен от дубликатов ({len(clean_lines)} аккаунтов)")
            return len(clean_lines)
    except Exception as e:
        log.warning(f"Ошибка очистки дубликатов в {p}: {e}")
    return 0


def load_all_game_accounts(
    games_dir: str = GAMES_DIR,
    fallback_file: str = ACCOUNTS_FILE,
    limit: int = MAX_ACCOUNTS,
) -> list[Account]:
    """
    Загрузить аккаунты из всех папок игр внутри games/ (например games/Rust/accounts.txt).
    Если папка games пуста, загружает из корневого accounts.txt как fallback.
    Возвращает список аккаунтов, чередуя игры (round-robin), чтобы все игры фармились одновременно!
    """
    games_path = Path(games_dir)
    games_path.mkdir(parents=True, exist_ok=True)

    game_folders = [d for d in games_path.iterdir() if d.is_dir()]
    accounts_by_game: dict[str, list[Account]] = {}

    for folder in game_folders:
        game_name = folder.name
        # Проверяем, сохранено ли официальное имя игры в catalog.json
        cat_file = folder / "catalog.json"
        if cat_file.exists():
            try:
                with open(cat_file, "r", encoding="utf-8") as f_cat:
                    c_data = json.load(f_cat)
                    if c_data.get("game_name"):
                        game_name = c_data["game_name"]
            except Exception:
                pass

        # Очищаем ready_for_sale.txt от возможных дубликатов при каждом запуске
        clean_duplicates_in_file(folder / READY_FILE)

        acc_file = folder / ACCOUNTS_FILE
        if not acc_file.exists():
            continue

        accs = []
        with open(acc_file, "r", encoding="utf-8") as f:
            for line in f:
                acc = Account.from_line(line)
                if acc:
                    acc.target_game = game_name
                    acc.ready_file = str(folder / READY_FILE)
                    acc.state_file = str(folder / "state.json")
                    acc.game_dir = str(folder)
                    accs.append(acc)
                    if limit and len(accs) >= limit:
                        break

        if accs:
            accounts_by_game[game_name] = accs
            log.info(f"[ПАПКА ИГРЫ: {game_name}] Загружено аккаунтов: {len(accs)} (из {acc_file})")

    # Очищаем корневой ready_for_sale.txt, если есть
    clean_duplicates_in_file(READY_FILE)

    # Если в games/ ничего не найдено, пробуем корневой accounts.txt
    if not accounts_by_game:
        root_path = Path(fallback_file)
        if root_path.exists():
            log.info(f"Папки в {games_dir}/ пусты. Загружаем аккаунты из корневого {fallback_file}...")
            root_accs = load_accounts(fallback_file, limit=limit)
            for acc in root_accs:
                acc.target_game = TARGET_GAME or ""
                acc.ready_file = READY_FILE
                acc.state_file = "state.json"
            return root_accs
        else:
            log.warning(f"Не найдены аккаунты ни в папке {games_dir}/, ни в корневом {fallback_file}.")
            return []

    # Чередование (round-robin) между играми для одновременного параллельного фарма:
    interleaved: list[Account] = []
    max_len = max(len(lst) for lst in accounts_by_game.values())
    game_names = list(accounts_by_game.keys())

    for idx in range(max_len):
        for g in game_names:
            lst = accounts_by_game[g]
            if idx < len(lst):
                interleaved.append(lst[idx])

    total_accs = len(interleaved)
    log.info(
        f"Всего загружено: {total_accs} аккаунтов для {len(game_names)} игр "
        f"({', '.join(f'{g}: {len(accounts_by_game[g])}' for g in game_names)})"
    )
    return interleaved


def load_accounts(filepath: str = ACCOUNTS_FILE, limit: int = MAX_ACCOUNTS) -> list[Account]:
    """Загрузить аккаунты из файла."""
    path = Path(filepath)
    if not path.exists():
        log.error(f"Файл аккаунтов не найден: {filepath}")
        return []

    accounts = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            acc = Account.from_line(line)
            if acc:
                accounts.append(acc)
                if limit and len(accounts) >= limit:
                    break

    log.info(f"Загружено аккаунтов: {len(accounts)}")
    return accounts


def find_game_proxy_file(folder: Path | str) -> Optional[Path]:
    """Найти файл прокси в папке игры (proxies.txt или proxyes.txt)."""
    p = Path(folder)
    candidates = [
        p / PROXIES_FILE,
        p / "proxies.txt",
        p / "proxyes.txt",
    ]
    for c in candidates:
        if c.exists() and c.is_file():
            return c
    return None


def load_all_game_proxies(games_dir: str = GAMES_DIR, fallback_file: str = PROXIES_FILE) -> dict[str, list[str]]:
    """
    Загрузить прокси отдельно для каждой игры из папок games/<GameName>/proxies.txt (или proxyes.txt).
    Если в папке игры файл не найден или пуст, берётся резерв из fallback_file (корневой proxies.txt).
    Возвращает словарь: {game_name: [proxy_urls]}
    """
    base = Path(games_dir)
    proxies_by_game: dict[str, list[str]] = {}
    fallback_proxies = load_proxies(fallback_file, silent=True)

    if base.exists() and base.is_dir():
        for folder in sorted(base.iterdir()):
            if not folder.is_dir():
                continue
            game_name = folder.name
            proxy_file = find_game_proxy_file(folder)
            p_list = []
            if proxy_file:
                p_list = load_proxies(str(proxy_file), silent=True)

            if p_list:
                proxies_by_game[game_name] = p_list
                log.info(f"[ПРОКСИ ИГРЫ: {game_name}] Загружено {len(p_list)} прокси из {proxy_file.name}")
            elif fallback_proxies:
                proxies_by_game[game_name] = list(fallback_proxies)
                log.info(
                    f"[ПРОКСИ ИГРЫ: {game_name}] В папке игры нет proxies.txt — взят общий пул "
                    f"({len(fallback_proxies)} шт. из {fallback_file})"
                )
            else:
                proxies_by_game[game_name] = []
                log.warning(f"[ПРОКСИ ИГРЫ: {game_name}] Файл прокси не найден и общий пул пуст.")

    return proxies_by_game


def load_proxies(filepath: str = PROXIES_FILE, silent: bool = False) -> list[str]:
    """Загрузить прокси из файла (по 1 на строку)."""
    path = Path(filepath)
    if not path.exists():
        if not silent:
            log.warning(f"Файл прокси не найден: {filepath}. Работаем без прокси.")
        return []

    proxies = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#"):
                # Поддерживаем форматы:
                # http://user:pass@host:port
                # socks5://user:pass@host:port
                # host:port:user:pass
                # host:port
                # host:port socks5
                try:
                    from .proxy_checker import parse_single_proxy_line
                    parsed = parse_single_proxy_line(line)
                    if parsed and parsed.get("proxy_url"):
                        proxies.append(parsed["proxy_url"])
                        continue
                except Exception:
                    pass

                if not line.startswith(("http://", "https://", "socks5://", "socks4://", "socks://")):
                    parts = line.split(":")
                    if len(parts) == 4:
                        # host:port:user:pass
                        line = f"http://{parts[2]}:{parts[3]}@{parts[0]}:{parts[1]}"
                    elif len(parts) == 2:
                        line = f"http://{parts[0]}:{parts[1]}"
                    else:
                        line = f"http://{line}"
                proxies.append(line)

    if not silent:
        log.info(f"Загружено прокси: {len(proxies)}")
    return proxies


def assign_proxies(
    accounts: list[Account],
    proxies: list[str],
    per_proxy: int = ACCOUNTS_PER_PROXY,
):
    """Привязать прокси к аккаунтам."""
    if not proxies:
        log.info("Прокси не используются — прямое соединение")
        return

    for i, acc in enumerate(accounts):
        proxy_idx = i // per_proxy
        if proxy_idx < len(proxies):
            acc.proxy = proxies[proxy_idx]
        else:
            # Циклически переиспользуем прокси
            acc.proxy = proxies[proxy_idx % len(proxies)]

    log.info(
        f"Прокси назначены: {len(proxies)} прокси на {len(accounts)} аккаунтов "
        f"(~{per_proxy} акк/прокси)"
    )


def save_ready_account(account: Account, filepath: str = "ready_for_sale.txt"):
    """Сохранить аккаунт как готовый к продаже (без дубликатов)."""
    p = Path(filepath)
    # Если файл существует, проверяем наличие и сразу очищаем от возможных старых дубликатов
    if p.exists():
        try:
            seen_logins = set()
            clean_lines = []
            has_duplicates = False
            with open(p, "r", encoding="utf-8") as f:
                for existing_line in f:
                    stripped = existing_line.strip()
                    if not stripped or stripped.startswith("#") or stripped.startswith("="):
                        continue
                    parts = stripped.split(":")
                    acc_login = parts[1].strip().lower() if len(parts) >= 2 else parts[0].strip().lower()
                    if acc_login not in seen_logins:
                        seen_logins.add(acc_login)
                        clean_lines.append(stripped)
                    else:
                        has_duplicates = True

            # Если были дубликаты, переписываем файл чистым списком
            if has_duplicates:
                with open(p, "w", encoding="utf-8") as f:
                    for cl in clean_lines:
                        f.write(cl + "\n")

            # Если текущий аккаунт уже есть в файле, повторно не добавляем
            if account.login.lower() in seen_logins:
                return
        except Exception as e:
            log.warning(f"Ошибка проверки дубликатов в {filepath}: {e}")

    line = f"{account.email}:{account.login}:{account.password}:{account.oauth_token}\n"
    with open(filepath, "a", encoding="utf-8") as f:
        f.write(line)
    log.claim(f"[{account.login}] → Сохранён в {filepath}")
