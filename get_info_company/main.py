"""
Парсинг всех доступных кампаний Twitch Drops с сортировкой по популярности и ценности игр.
"""
import asyncio
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Set, Tuple

# Настройка UTF-8 для корректного отображения таблицы и русского текста в Windows консоли
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

import httpx
from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

console = Console()

# Константы Twitch API (Android Client ID позволяет запрашивать полный список кампаний)
TWITCH_GQL_URL = "https://gql.twitch.tv/gql"
ANDROID_CLIENT_ID = "kd1unb4b3q4t58fwlpcbzcbnm76a8fp"
ANDROID_USER_AGENT = (
    "Dalvik/2.1.0 (Linux; U; Android 14; Pixel 8 Build/UQ1A.240205.004) "
    "tv.twitch.android.app/18.6.0/1806000"
)

GQL_DROP_CAMPAIGNS_QUERY = """
query {
    currentUser {
        dropCampaigns {
            id
            name
            status
            startAt
            endAt
            game {
                id
                displayName
            }
            timeBasedDrops {
                id
                name
                requiredMinutesWatched
                benefitEdges {
                    benefit {
                        id
                        name
                    }
                }
            }
        }
    }
}
"""

CURRENT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = CURRENT_DIR.parent
POPULAR_GAMES_FILE = CURRENT_DIR / "popular_games.json"

DEFAULT_POPULAR_GAMES = {
    "rust": 1000,
    "tarkov": 950,
    "escape from tarkov": 950,
    "warframe": 900,
    "dead by daylight": 880,
    "apex legends": 870,
    "valorant": 860,
    "rainbow six": 850,
    "world of tanks": 840,
    "world of warships": 835,
    "sea of thieves": 830,
    "hunt: showdown": 825,
    "destiny 2": 820,
    "overwatch": 815,
    "path of exile": 810,
    "arena breakout": 800,
    "marvel rivals": 790,
    "fortnite": 780,
    "genshin": 770,
    "honkai": 760,
    "counter-strike": 750,
    "cs2": 750,
    "dota 2": 740,
    "pubg": 730,
    "the elder scrolls online": 720,
    "black desert": 710,
    "albion online": 700,
    "smite": 690,
    "world of warcraft": 680,
    "final fantasy": 670,
    "palworld": 660,
    "fallout 76": 650,
    "the first descendant": 640,
    "delta force": 630,
    "cyberpunk": 620,
    "brawlhalla": 610,
    "rocket league": 600,
    "elden ring": 590,
    "naraka": 580,
    "night crows": 550,
    "legend of ymir": 540,
    "predecessor": 530,
    "infinity nikki": 520,
    "league of legends": 765,
    "diablo": 755,
    "grand theft auto": 745,
    "gta": 745,
    "zenless zone zero": 735,
    "the division": 655,
    "payday": 625,
}


def load_popular_games_map() -> Dict[str, int]:
    """Загрузить словарь приоритетов популярных игр."""
    if POPULAR_GAMES_FILE.exists():
        try:
            with open(POPULAR_GAMES_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return {k.lower().strip(): int(v) for k, v in data.items()}
        except Exception as e:
            console.print(f"[yellow]Предупреждение: Не удалось прочитать {POPULAR_GAMES_FILE.name}: {e}[/yellow]")
    else:
        try:
            with open(POPULAR_GAMES_FILE, "w", encoding="utf-8") as f:
                json.dump(DEFAULT_POPULAR_GAMES, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
    return DEFAULT_POPULAR_GAMES


def get_game_priority(game_name: str, priority_map: Dict[str, int]) -> int:
    """Определить приоритет популярности игры по подстроке и ключевым словам."""
    norm = game_name.lower().strip()
    # 1. Точное совпадение
    if norm in priority_map:
        return priority_map[norm]
    # 2. Поиск по подстроке ключа
    best_score = 0
    for key, score in priority_map.items():
        if key in norm or norm in key:
            if score > best_score:
                best_score = score
    return best_score


def find_oauth_token() -> str:
    """Найти OAuth токен из settings.json или accounts.txt."""
    # 0. Проверяем сохраненные настройки веб-панели (settings.json)
    try:
        settings_file = CURRENT_DIR / "settings.json"
        if settings_file.exists():
            with open(settings_file, "r", encoding="utf-8") as f:
                sdata = json.load(f)
                tok = sdata.get("oauth_token") or ""
                if tok:
                    return tok.replace("oauth:", "").strip()
    except Exception:
        pass

    # 1. Попробуем через boost_core.loader, если модуль доступен
    try:
        if str(PROJECT_ROOT) not in sys.path:
            sys.path.insert(0, str(PROJECT_ROOT))
        from boost_core.loader import load_accounts
        accs = load_accounts(str(PROJECT_ROOT / "accounts.txt"))
        if not accs:
            accs = load_accounts("accounts.txt")
        if accs and accs[0].oauth_token:
            return accs[0].oauth_token
    except Exception:
        pass

    # 2. Прямой поиск в файлах
    search_paths = [
        CURRENT_DIR / "accounts.txt",
        PROJECT_ROOT / "accounts.txt",
        CURRENT_DIR / "accounts_pool.txt",
        PROJECT_ROOT / "accounts_pool.txt",
        Path("accounts.txt"),
        Path("accounts_pool.txt"),
    ]
    games_dir = PROJECT_ROOT / "games"
    if games_dir.exists():
        for g_acc in games_dir.glob("*/accounts.txt"):
            search_paths.append(g_acc)

    for path in search_paths:
        if path.exists():
            try:
                with open(path, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line or line.startswith("#") or line.startswith("="):
                            continue
                        parts = line.split(":")
                        # Формат: email:login:password:oauth_token[:user_ID:device_ID]
                        if len(parts) >= 4 and "@" in parts[0]:
                            token = parts[3].strip()
                            if token:
                                return token.replace("oauth:", "")
                        # Формат: login:oauth_token
                        elif len(parts) == 2:
                            token = parts[1].strip()
                            if token:
                                return token.replace("oauth:", "")
                        # Одиночный токен
                        elif len(parts) == 1 and len(line) >= 20:
                            return line.replace("oauth:", "")
            except Exception:
                pass
    return ""


async def fetch_campaigns(token: str) -> List[dict]:
    """Запросить все кампании через GQL API Twitch."""
    headers = {
        "Client-ID": ANDROID_CLIENT_ID,
        "User-Agent": ANDROID_USER_AGENT,
        "Content-Type": "application/json",
    }
    if token:
        headers["Authorization"] = f"OAuth {token}"

    payload = {"query": GQL_DROP_CAMPAIGNS_QUERY}

    async with httpx.AsyncClient(timeout=20.0) as client:
        response = await client.post(TWITCH_GQL_URL, json=payload, headers=headers)
        if response.status_code != 200:
            raise RuntimeError(f"Twitch GQL вернул ошибку HTTP {response.status_code}: {response.text}")
        data = response.json()
        if "errors" in data and not data.get("data"):
            raise RuntimeError(f"Twitch GQL вернул ошибки: {data['errors']}")
        camps = data.get("data", {}).get("currentUser", {}).get("dropCampaigns") or []
        return camps


MONTHS_RU = {
    1: "янв.", 2: "февр.", 3: "мар.", 4: "апр.",
    5: "мая", 6: "июн.", 7: "июл.", 8: "авг.",
    9: "сент.", 10: "окт.", 11: "нояб.", 12: "дек."
}


def format_date_str(iso_str: str) -> str:
    """Форматировать дату из ISO строки в вид '28 сент.'."""
    if not iso_str:
        return "?"
    try:
        clean_str = iso_str.replace("Z", "+00:00")
        dt = datetime.fromisoformat(clean_str).astimezone()
        return f"{dt.day} {MONTHS_RU.get(dt.month, '')}"
    except Exception:
        return iso_str[:10]


def parse_and_sort_games(campaigns: List[dict], priority_map: Dict[str, int]) -> List[Tuple[str, int, int, str]]:
    """
    Группирует активные кампании по играм, вычисляет уникальное количество предметов (дропов),
    сроки проведения и сортирует по: (приоритет популярности DESC, количество предметов DESC, имя игры ASC).
    Возвращает список кортежей: (game_name, drop_count, priority_score, period_str).
    """
    games_data: Dict[str, dict] = {}

    for camp in campaigns:
        if camp.get("status") != "ACTIVE":
            continue

        game_data = camp.get("game") or {}
        game_name = game_data.get("displayName") or "Неизвестная игра"
        if not game_name.strip():
            game_name = "Неизвестная игра"

        # Фильтруем timeBasedDrops: исключаем платные подписки и дропы с 0 мин
        valid_drops = []
        for drop in camp.get("timeBasedDrops") or []:
            req_min = drop.get("requiredMinutesWatched") or 0
            if req_min <= 0:
                continue
            drop_id = drop.get("id") or drop.get("name") or ""
            drop_name = drop.get("name") or ""
            benefit_edges = drop.get("benefitEdges") or []
            parts = [p.strip() for p in drop_name.split("+") if p.strip()]

            if len(benefit_edges) > 1:
                for idx, b in enumerate(benefit_edges):
                    b_id = (b.get("benefit") or {}).get("id") or f"{drop_id}_{idx}"
                    valid_drops.append(b_id)
            elif len(parts) > 1:
                for idx in range(len(parts)):
                    valid_drops.append(f"{drop_id}_{idx}")
            elif drop_id:
                valid_drops.append(drop_id)

        if not valid_drops:
            continue

        if game_name not in games_data:
            games_data[game_name] = {
                "drops": set(),
                "starts": [],
                "ends": [],
            }

        start_at = camp.get("startAt")
        end_at = camp.get("endAt")
        if start_at:
            games_data[game_name]["starts"].append(start_at)
        if end_at:
            games_data[game_name]["ends"].append(end_at)

        for drop_id in valid_drops:
            games_data[game_name]["drops"].add(drop_id)

    # Превращаем в список с оценкой приоритета и периодом
    game_list = []
    for g_name, data in games_data.items():
        count = len(data["drops"])
        if count <= 0:
            continue
        priority = get_game_priority(g_name, priority_map)

        starts = data["starts"]
        ends = data["ends"]
        s_min = min(starts) if starts else None
        e_max = max(ends) if ends else None

        if s_min and e_max:
            period_str = f"{format_date_str(s_min)} - {format_date_str(e_max)}"
        elif s_min:
            period_str = f"с {format_date_str(s_min)}"
        elif e_max:
            period_str = f"до {format_date_str(e_max)}"
        else:
            period_str = "—"

        game_list.append((g_name, count, priority, period_str))

    # Сортировка:
    # 1. Приоритет популярности (descending)
    # 2. Количество предметов (descending)
    # 3. Название игры (alphabetical)
    game_list.sort(key=lambda item: (-item[2], -item[1], item[0].lower()))
    return game_list


def render_table(sorted_games: List[Tuple[str, int, int, str]]):
    """Отрисовать стильную таблицу с кампаниями в консоли."""
    table = Table(
        title="[bold yellow]Активные кампании Twitch Drops[/bold yellow]",
        box=box.ROUNDED,
        header_style="bold cyan",
        show_lines=False,
    )

    table.add_column("№", justify="center", style="cyan", width=6)
    table.add_column("Игра", justify="left", style="white", min_width=30)
    table.add_column("Количество предметов", justify="center", style="bold green", min_width=22)
    table.add_column("Даты проведения", justify="center", style="bold magenta", min_width=22)

    total_drops = 0
    for idx, (game_name, drop_count, priority, period_str) in enumerate(sorted_games, start=1):
        total_drops += drop_count

        # Выделяем самые популярные и прибыльные игры
        if priority >= 900:
            game_styled = f"[bold yellow]★ {game_name}[/bold yellow]"
            items_styled = f"[bold yellow]{drop_count}[/bold yellow]"
            num_styled = f"[bold yellow]{idx}[/bold yellow]"
            period_styled = f"[bold yellow]{period_str}[/bold yellow]"
        elif priority >= 700:
            game_styled = f"[bold white]◆ {game_name}[/bold white]"
            items_styled = f"[bold white]{drop_count}[/bold white]"
            num_styled = f"[bold white]{idx}[/bold white]"
            period_styled = f"[white]{period_str}[/white]"
        elif priority > 0:
            game_styled = f"[white]{game_name}[/white]"
            items_styled = f"[cyan]{drop_count}[/cyan]"
            num_styled = f"[cyan]{idx}[/cyan]"
            period_styled = f"[dim cyan]{period_str}[/dim cyan]"
        else:
            game_styled = f"[dim white]{game_name}[/dim white]"
            items_styled = f"[green]{drop_count}[/green]"
            num_styled = f"[dim]{idx}[/dim]"
            period_styled = f"[dim]{period_str}[/dim]"

        table.add_row(num_styled, game_styled, items_styled, period_styled)

    console.print()
    console.print(table)
    console.print(
        f"\n[bold green]✔ Всего активных игр:[/bold green] [bold white]{len(sorted_games)}[/bold white] | "
        f"[bold green]Всего доступно предметов:[/bold green] [bold white]{total_drops}[/bold white]"
    )
    console.print("[dim]Легенда: [bold yellow]★ Топ-игры (Rust, Tarkov, Warframe...)[/bold yellow] | [bold white]◆ Популярные игры[/bold white][/dim]")


async def main_async():
    console.print(
        Panel(
            "[bold cyan]Twitch Drops — Парсер и аналитика активных кампаний[/bold cyan]\n"
            "[dim]Сортировка по популярности и ценности игр для продажи аккаунтов[/dim]",
            border_style="cyan",
            expand=False,
        )
    )

    token = find_oauth_token()
    if not token:
        console.print("[bold red]Ошибка:[/bold red] Не найден OAuth-токен в файле accounts.txt!")
        console.print("[yellow]Добавьте хотя бы один рабочий аккаунт в accounts.txt (формат login:oauth_token).[/yellow]")
        return

    priority_map = load_popular_games_map()

    with console.status("[bold green]Подключение к Twitch и загрузка кампаний...[/bold green]", spinner="dots"):
        try:
            campaigns = await fetch_campaigns(token)
        except Exception as e:
            console.print(f"[bold red]Ошибка при запросе кампаний:[/bold red] {e}")
            return

    sorted_games = parse_and_sort_games(campaigns, priority_map)

    if not sorted_games:
        console.print("[yellow]Сейчас нет активных кампаний Twitch Drops или не удалось их получить.[/yellow]")
        return

    render_table(sorted_games)


def main():
    try:
        asyncio.run(main_async())
    except KeyboardInterrupt:
        console.print("\n[yellow]Прервано пользователем.[/yellow]")
    except Exception as e:
        console.print(f"\n[bold red]Непредвиденная ошибка:[/bold red] {e}")
    finally:
        # Консоль не должна закрываться автоматически
        try:
            input("\nНажмите Enter, чтобы закрыть окно...")
        except (KeyboardInterrupt, EOFError):
            pass


if __name__ == "__main__":
    main()
