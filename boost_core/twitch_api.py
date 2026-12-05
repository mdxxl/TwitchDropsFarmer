"""
Twitch GQL API клиент.
Асинхронная работа через aiohttp. Raw GQL запросы.
"""
import asyncio
import json
import time
import base64
import gzip
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from typing import Optional, Union, Callable, Any
from urllib.parse import quote, urlencode, urljoin, urlparse

import aiohttp
from aiohttp_socks import ProxyConnector

from config import TWITCH_GQL_URL, BASE_HEADERS, MAX_PROXY_RETRIES
from .gql_queries import (
    CURRENT_USER_QUERY,
    TOP_DROPS_STREAMS_QUERY,
    GAME_STREAMS_QUERY,
    INVENTORY_QUERY,
    CLAIM_DROP_QUERY,
    CHANNEL_QUERY,
    SEND_SPADE_EVENTS_MUTATION,
    PLAYBACK_TOKEN_QUERY,
    CHANNEL_DROPS_QUERY,
    ALL_DROP_CAMPAIGNS_QUERY,
    BATCH_USERS_STREAM_QUERY,
)
from .models import Account, StreamerInfo, DropProgress, ClaimResult
from .logger import log, _clean_proxy

USHER_BASE = "https://usher.ttvnw.net/api/channel/hls/"


def format_drop_display_name(raw_name: str, req_mins: int = 0, is_duplicate: bool = False, disambiguation_counter: int = 0) -> str:
    """
    Формирует уникальное отображаемое имя для дропа.
    Если имя уникально в рамках игры (is_duplicate=False), возвращает исходное имя.
    Если есть повторяющиеся названия наград на разных этапах (например, '100 Comp Points'),
    добавляет время просмотра (например, '100 Comp Points (2 ч)').
    """
    if not is_duplicate:
        return raw_name
    time_lbl = ""
    if req_mins >= 60 and req_mins % 60 == 0:
        time_lbl = f"{req_mins // 60} ч"
    elif req_mins > 0:
        time_lbl = f"{req_mins} мин"
    
    res = f"{raw_name} ({time_lbl})" if time_lbl else raw_name
    if disambiguation_counter > 1:
        res = f"{res} #{disambiguation_counter}"
    return res


def normalize_game_name(name: str) -> str:
    """Удаляет пробелы, знаки препинания и приводит к нижнему регистру для надежного сопоставления названий игр."""
    import re
    return re.sub(r'[^a-zA-Z0-9а-яА-ЯёЁ]', '', name or "").lower()


def matches_game_name(name1: str, name2: str) -> bool:
    """
    Проверяет совпадение двух названий игр с учетом нормализации,
    вариаций (например, 'Arena Breakout' vs 'Arena Breakout: Infinite')
    и подстрок.
    """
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


class WatchResult:
    """Результат отправки минуты просмотра."""
    def __init__(self, success: bool, spade_status: int = 0, gql_status: int = 0, error: str = ""):
        self.success = success
        self.spade_status = spade_status
        self.gql_status = gql_status
        self.error = error

    def __bool__(self) -> bool:
        return self.success

    def __repr__(self) -> str:
        return f"WatchResult(success={self.success}, spade={self.spade_status}, gql={self.gql_status})"


# ─── Drops Pulse: playback-сессия, без которой Twitch не засчитывает минуты ───

class PulseIssue(Exception):
    """Ошибка получения/обновления playback-сессии."""

    def __init__(self, kind: str, reason: str = "", transport_failure: bool = False):
        super().__init__(reason)
        self.kind = kind
        self.reason = reason
        self.transport_failure = transport_failure


@dataclass
class PulseResult:
    """Результат одного такта Drops Pulse."""
    kind: str = "waiting"  # active | waiting | refused | offline | network | error
    new_segments: int = 0
    reason: str = ""
    transport_failure: bool = False


def _url_host(url: str) -> Optional[str]:
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    if parsed.scheme != "https":
        return None
    host = (parsed.hostname or "").lower()
    return host or None


def _is_playlist_url(url: str) -> bool:
    host = _url_host(url)
    if not host:
        return False
    return (
        host in ("playlist.ttvnw.net", "hls.ttvnw.net")
        or host.endswith(".playlist.ttvnw.net")
        or host.endswith(".hls.ttvnw.net")
    )


def _is_twitch_cdn_url(url: str) -> bool:
    host = _url_host(url)
    if not host:
        return False
    return any(
        host == suffix or host.endswith("." + suffix)
        for suffix in ("ttvnw.net", "twitchcdn.net", "jtvnw.net", "twitchsvc.net")
    )


def _join_url(base: str, reference: str) -> Optional[str]:
    reference = (reference or "").strip()
    if not reference:
        return None
    url = urljoin(base, reference)
    if not url.startswith("https://"):
        return None
    return url


def _parse_lowest_variant(master: str, base: str) -> Optional[str]:
    last = None
    expect_uri = False
    for raw in master.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-STREAM-INF"):
            expect_uri = True
            continue
        if line.startswith("#") or not expect_uri:
            continue
        expect_uri = False
        last = _join_url(base, line)
    return last


class DropsPulse:
    """
    Держит playback-сессию аккаунта на канале.

    Twitch больше не засчитывает Drops по одному minute-watched: аккаунт должен
    реально загрузить playback-токен канала, открыть master-плейлист, выбрать
    вариант и запрашивать новые сегменты. Класс повторяет клиентский heartbeat:
    fetch_lowest_variant() -> poll_variant_playlist() каждые ~10-14 секунд.
    """

    def __init__(self):
        self.channel: str = ""
        self.variant: Optional[str] = None
        self.seen: list[str] = []
        self.failures: int = 0
        self.refusals: int = 0
        self.offline_hits: int = 0
        self.retry_at: Optional[float] = None

    def reset(self):
        self.channel = ""
        self.variant = None
        self.seen.clear()
        self.failures = 0
        self.refusals = 0
        self.offline_hits = 0
        self.retry_at = None

    async def beat(self, api: "TwitchAPI", channel_login: str) -> PulseResult:
        channel_login = (channel_login or "").strip().lower()
        if not channel_login:
            return PulseResult("waiting")

        if self.channel != channel_login:
            self.reset()
            self.channel = channel_login

        now = time.monotonic()
        if self.retry_at is not None:
            if now < self.retry_at:
                return PulseResult("waiting")
            self.retry_at = None

        if self.variant is None:
            try:
                self.variant = await api.fetch_lowest_variant(channel_login)
                self.failures = 0
                self.refusals = 0
                self.offline_hits = 0
            except PulseIssue as issue:
                if issue.kind == "offline":
                    self.variant = None
                    self.offline_hits += 1
                    return self._offline_outcome(now)
                if issue.kind in ("refused", "integrity"):
                    self.refusals += 1
                    if issue.kind == "integrity" or self.refusals > 2:
                        self.retry_at = now + 60.0
                    return PulseResult("refused", reason=issue.reason)
                if issue.kind == "network":
                    self.failures += 1
                    if self.failures > 2:
                        self.retry_at = now + 60.0
                    return PulseResult(
                        "network",
                        reason=issue.reason,
                        transport_failure=issue.transport_failure,
                    )
                self.failures += 1
                if self.failures > 2:
                    self.retry_at = now + 60.0
                return PulseResult("error", reason=issue.reason)

        variant = self.variant
        if not variant:
            return PulseResult("waiting")

        try:
            new_segments = await api.poll_variant_playlist(variant, self.seen)
            self.failures = 0
            self.refusals = 0
            self.offline_hits = 0
            return PulseResult("active", new_segments=new_segments)
        except PulseIssue as issue:
            if issue.kind == "offline":
                self.variant = None
                self.offline_hits += 1
                return self._offline_outcome(now)
            if issue.kind in ("refused", "integrity"):
                self.variant = None
                self.refusals += 1
                if issue.kind == "integrity" or self.refusals > 2:
                    self.retry_at = now + 60.0
                return PulseResult("refused", reason=issue.reason)
            if issue.kind == "network":
                self.failures += 1
                if self.failures > 5:
                    self.retry_at = now + 30.0
                return PulseResult(
                    "network",
                    reason=issue.reason,
                    transport_failure=issue.transport_failure,
                )
            self.variant = None
            self.failures += 1
            if self.failures > 2:
                self.retry_at = now + 60.0
            return PulseResult("error", reason=issue.reason)

    def _offline_outcome(self, now: float) -> PulseResult:
        if self.offline_hits >= 3:
            self.variant = None
            self.seen.clear()
            self.offline_hits = 0
            self.retry_at = now + 60.0
            return PulseResult("offline")
        return PulseResult("waiting")


class TwitchAPI:
    """Клиент для работы с Twitch GQL API."""

    _time_offset: timedelta = timedelta(0)
    _time_offset_logged: bool = False

    @classmethod
    def sync_time_from_header(cls, date_str: Optional[str]):
        """Синхронизация локальных часов с серверами Twitch для Spade telemetry."""
        if not date_str:
            return
        try:
            tw_dt = parsedate_to_datetime(date_str)
            now = datetime.now(timezone.utc)
            cls._time_offset = tw_dt - now
            diff_sec = cls._time_offset.total_seconds()
            if abs(diff_sec) >= 15 and not cls._time_offset_logged:
                cls._time_offset_logged = True
                log.warning(
                    f"[СИНХРОНИЗАЦИЯ ВРЕМЕНИ] Системные часы сервера рассинхронизированы на {diff_sec:+.1f} сек! "
                    f"Автоматически корректируем время запросов под UTC серверов Twitch."
                )
        except Exception:
            pass

    def __init__(
        self,
        account: Account,
        proxy: Optional[str] = None,
        on_proxy_dead: Optional[Callable[[str], Any]] = None,
    ):
        self.account = account
        self.proxy = self._normalize_proxy(proxy)
        self.on_proxy_dead = on_proxy_dead
        self._session: Optional[aiohttp.ClientSession] = None
        self._media_session: Optional[aiohttp.ClientSession] = None
        self._request_sem: Optional[asyncio.Semaphore] = None
        self._rotate_lock: Optional[asyncio.Lock] = None

    @property
    def _sem(self) -> asyncio.Semaphore:
        if self._request_sem is None:
            self._request_sem = asyncio.Semaphore(2)
        return self._request_sem

    @property
    def _rot_lock(self) -> asyncio.Lock:
        if self._rotate_lock is None:
            self._rotate_lock = asyncio.Lock()
        return self._rotate_lock


    @staticmethod
    def _normalize_proxy(proxy_raw: Optional[str]) -> Optional[str]:
        """Привести строку прокси любого формата к валидному URL."""
        if not proxy_raw:
            return None
        p = str(proxy_raw).strip()
        if not p:
            return None
        try:
            from .proxy_checker import parse_single_proxy_line
            parsed = parse_single_proxy_line(p)
            if parsed and parsed.get("proxy_url"):
                return parsed["proxy_url"]
        except Exception:
            pass
        if p.startswith(("http://", "https://", "socks5://", "socks4://", "socks://")):
            return p
        parts = p.split(":")
        if len(parts) == 4:
            return f"http://{parts[2]}:{parts[3]}@{parts[0]}:{parts[1]}"
        elif len(parts) == 2:
            return f"http://{parts[0]}:{parts[1]}"
        return f"http://{p}"

    @property
    def _request_proxy(self) -> Optional[str]:
        """
        Прокси для передачи в session.post(..., proxy=...).
        Если сессия использует ProxyConnector, туннелирование уже настроено в коннекторе
        и на уровне запроса параметр proxy передавать нельзя (должен быть None).
        Если используется стандартный TCPConnector с HTTP-прокси, передаём URL.
        """
        if self._session and hasattr(self._session, "connector"):
            if isinstance(self._session.connector, ProxyConnector):
                return None
        if self.proxy and self.proxy.startswith(("http://", "https://")):
            return self.proxy
        return None

    def _headers(self) -> dict:
        """Заголовки с авторизацией."""
        h = dict(BASE_HEADERS)
        h["Authorization"] = self.account.auth_header
        h["X-Device-Id"] = self.account.device_id
        return h

    def _build_connector(self, clean_proxy: Optional[str]) -> aiohttp.BaseConnector:
        """Создать коннектор с поддержкой SOCKS5/HTTP-прокси."""
        if clean_proxy:
            if clean_proxy.startswith(("socks5://", "socks4://", "socks://")):
                try:
                    return ProxyConnector.from_url(clean_proxy, ssl=False)
                except Exception as e:
                    log.warning(f"[{self.account.login}] Ошибка создания ProxyConnector для {clean_proxy}: {e}")
                    return aiohttp.TCPConnector(ssl=False)
            if clean_proxy.startswith(("http://", "https://")):
                try:
                    return ProxyConnector.from_url(clean_proxy, ssl=False)
                except Exception:
                    return aiohttp.TCPConnector(ssl=False)
        return aiohttp.TCPConnector(ssl=False)

    async def _ensure_session(self):
        """Создаёт/пересоздаёт сессию если нужно с поддержкой SOCKS5/HTTP прокси."""
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=30)
            clean_proxy = self._normalize_proxy(self.proxy)
            self.proxy = clean_proxy

            self._session = aiohttp.ClientSession(
                headers=self._headers(),
                timeout=timeout,
                connector=self._build_connector(clean_proxy),
            )

    async def _ensure_media_session(self):
        """Отдельная сессия для CDN без Authorization: она не должна утекать на сегменты."""
        if self._media_session is None or self._media_session.closed:
            clean_proxy = self._normalize_proxy(self.proxy)
            self._media_session = aiohttp.ClientSession(
                headers={
                    "User-Agent": BASE_HEADERS.get("User-Agent", "Mozilla/5.0"),
                    "Accept": "*/*",
                },
                timeout=aiohttp.ClientTimeout(total=15, connect=8),
                connector=self._build_connector(clean_proxy),
            )

    @property
    def _media_request_proxy(self) -> Optional[str]:
        if self._media_session and isinstance(self._media_session.connector, ProxyConnector):
            return None
        if self.proxy and self.proxy.startswith(("http://", "https://")):
            return self.proxy
        return None

    async def media_request(self, url: str, head: bool = False) -> tuple[int, str]:
        """GET/HEAD к Twitch CDN. Возвращает (status, body); сетевые ошибки -> PulseIssue."""
        await self._ensure_media_session()
        timeout = aiohttp.ClientTimeout(total=6 if head else 12)
        try:
            async with self._media_session.request(
                "HEAD" if head else "GET",
                url,
                proxy=self._media_request_proxy,
                timeout=timeout,
                allow_redirects=True,
            ) as resp:
                if head:
                    return resp.status, ""
                return resp.status, await resp.text()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            raise PulseIssue(
                "network",
                f"CDN: {type(e).__name__}: {e}",
                transport_failure=True,
            )

    async def close(self):
        """Закрываем сессии."""
        for session in (self._session, self._media_session):
            if session and not session.closed:
                await session.close()
        self._session = None
        self._media_session = None

    async def set_proxy(self, new_proxy: Optional[str]):
        """Сменить прокси и сбросить текущие HTTP-сессии для немедленного переподключения."""
        formatted = self._normalize_proxy(new_proxy)
        self.proxy = formatted
        self.account.proxy = formatted
        for session in (self._session, self._media_session):
            if session and not session.closed:
                await session.close()
        self._session = None
        self._media_session = None

    async def _gql(
        self,
        payload: dict | list,
        retries: Optional[int] = None,
        rotate_on_dead: bool = True,
    ) -> Optional[dict | list]:
        """Выполнить GQL-запрос с ретраями и автоматической заменой прокси при сбое."""
        import config
        max_retries = int(retries if retries is not None else getattr(config, "MAX_PROXY_RETRIES", 5))
        max_retries = max(1, max_retries)

        async with self._sem:
            for attempt in range(max_retries):
                try:
                    await self._ensure_session()
                    async with self._session.post(
                        TWITCH_GQL_URL,
                        json=payload,
                        proxy=self._request_proxy,
                    ) as resp:
                        if resp.status == 200:
                            self.sync_time_from_header(resp.headers.get("Date"))
                            try:
                                data = await resp.json(content_type=None)
                                return data
                            except Exception:
                                # Сервер ответил 200 OK, но вернул HTML-страницу (капча, Cloudflare или заглушка прокси)
                                raw_text = await resp.text()
                                title = ""
                                if "<title>" in raw_text.lower():
                                    import re
                                    m = re.search(r"<title>(.*?)</title>", raw_text, re.IGNORECASE | re.DOTALL)
                                    if m:
                                        title = m.group(1).strip()
                                reason = f"HTML ({title})" if title else f"HTML: {raw_text[:120].strip()}"
                                log.warning(
                                    f"[{self.account.login}] [БЛОКИРОВКА/ЗАГЛУШКА] Twitch GQL ответил 200 OK, но пришёл {reason}. Попытка {attempt + 1}/{max_retries}"
                                )
                                # Если это Cloudflare / Captcha / Access Denied, прокси заблокирован антифродом Twitch.
                                is_blocked = any(k in raw_text.lower() for k in ("challenge", "cloudflare", "turnstile", "captcha", "access denied", "blocked", "just a moment"))
                                if is_blocked or attempt >= 1:
                                    log.error(
                                        f"[{self.account.login}] [ПРОКСИ ЗАБЛОКИРОВАН] Прокси {_clean_proxy(self.proxy)} отдаёт HTML-капчу/заглушку Twitch. Запускаем смену прокси..."
                                    )
                                    if rotate_on_dead and self.on_proxy_dead and self.proxy:
                                        async with self._rot_lock:
                                            new_p = await self.on_proxy_dead("HTML-капча/блокировка Twitch")
                                            if new_p:
                                                continue
                                    return None
                                await asyncio.sleep(2)
                                continue
                        elif resp.status == 401:
                            log.error(
                                f"[{self.account.login}] Токен невалидный (401)"
                            )
                            return None
                        elif resp.status == 429:
                            wait = min(20, 4 * (attempt + 1))
                            log.warning(
                                f"[{self.account.login}] Rate limit. Ждём {wait}с..."
                            )
                            await asyncio.sleep(wait)
                        else:
                            log.warning(
                                f"[{self.account.login}] GQL {resp.status}. "
                                f"Попытка {attempt + 1}/{max_retries}"
                            )
                            await asyncio.sleep(2)
                except asyncio.CancelledError:
                    raise
                except (aiohttp.ClientError, asyncio.TimeoutError, OSError, Exception) as e:
                    err_str = str(e).lower()
                    is_fatal_proxy_err = any(pat in err_str for pat in (
                        "network unreachable",
                        "host unreachable",
                        "0 bytes read",
                        "invalid reply code",
                        "connection refused",
                        "connection reset by peer",
                        "remotedisconnected",
                        "proxyconnectionerror",
                        "proxyerror",
                        "couldn't connect to proxy",
                        "could not connect to proxy",
                        "cannot connect to proxy",
                        "failed to connect to proxy",
                        "semaphore timeout",
                        "proxy connection",
                        "socks",
                        "handshake",
                        "tunnel connection failed",
                        "connect to proxy",
                        "errno 22",
                        "errno 10060",
                        "errno 10061",
                        "errno 10054",
                        "timed out",
                        "timeout",
                    ))
                    log.warning(
                        f"[{self.account.login}] Сеть: {e}. "
                        f"Попытка {attempt + 1}/{max_retries}"
                    )

                    # Исчерпаны все попытки подключения через этот прокси:
                    if attempt + 1 >= max_retries:
                        log.error(
                            f"[{self.account.login}] [СБОЙ СЕТИ] Исчерпаны все {max_retries} попыток подключения "
                            f"через прокси {_clean_proxy(self.proxy)}: {e}. Запускаем смену прокси..."
                        )
                        if rotate_on_dead and self.on_proxy_dead and self.proxy:
                            async with self._rot_lock:
                                new_p = await self.on_proxy_dead(f"Сбой сети (исчерпаны все {max_retries} попыток): {e}")
                                if new_p:
                                    continue
                        return None

                    await asyncio.sleep(2)
            return None

    # ─── Проверка аккаунта ────────────────────────────────

    async def validate_token(self) -> Optional[str]:
        """Проверить токен, вернуть login или None."""
        data = await self._gql(CURRENT_USER_QUERY)
        if not data:
            return None
        try:
            user = data["data"]["currentUser"]
            if user:
                if not self.account.user_id and user.get("id"):
                    self.account.user_id = str(user.get("id"))
                return user.get("login")
        except (KeyError, TypeError):
            pass
        return None

    # ─── Дроп-инвентарь ──────────────────────────────────

    async def get_inventory(self) -> list[DropProgress]:
        """Получить текущий инвентарь дропов."""
        data = await self._gql(INVENTORY_QUERY)
        if not data:
            return []

        drops = []
        try:
            user = data.get("data", {}).get("currentUser")
            if not user:
                return []
            inventory = user.get("inventory")
            if not inventory:
                return []

            campaigns = inventory.get("dropCampaignsInProgress") or []
            for campaign in campaigns:
                campaign_id = campaign.get("id", "")
                game = campaign.get("game") or {}
                game_name = game.get("displayName", "")

                drops_raw = campaign.get("timeBasedDrops") or []
                
                # Считаем количество вхождений для формирования дубликатов (с учетом разделения составных дропов)
                name_counts = {}
                parsed_drops = []
                for drop in drops_raw:
                    drop_id = drop.get("id", "")
                    raw_name = drop.get("name", "Unknown Drop")
                    required = drop.get("requiredMinutesWatched", 0)
                    self_edge = drop.get("self")
                    
                    parts = [p.strip() for p in raw_name.split("+") if p.strip()]
                    b_edges = drop.get("benefitEdges") or []
                    
                    sub_items = []
                    if len(b_edges) > 1:
                        for idx, b in enumerate(b_edges):
                            b_info = b.get("benefit") or {}
                            b_id = b_info.get("id") or f"{drop_id}_{idx}"
                            if len(parts) == len(b_edges):
                                item_name = parts[idx]
                            else:
                                item_name = b_info.get("name") or f"{raw_name} #{idx+1}"
                            sub_items.append((b_id, item_name))
                            name_counts[item_name] = name_counts.get(item_name, 0) + 1
                    elif len(parts) > 1:
                        for idx, part in enumerate(parts):
                            sub_items.append((f"{drop_id}_{idx}", part))
                            name_counts[part] = name_counts.get(part, 0) + 1
                    else:
                        sub_items.append((drop_id, raw_name))
                        name_counts[raw_name] = name_counts.get(raw_name, 0) + 1
                    
                    parsed_drops.append((drop, required, self_edge, sub_items))

                # Сортируем дропы по требуемым минутам
                parsed_drops.sort(key=lambda x: x[1])

                seen_in_camp = set()
                for drop, required, self_edge, sub_items in parsed_drops:
                    cur_watched = self_edge.get("currentMinutesWatched", 0) if self_edge else 0
                    is_claimed = self_edge.get("isClaimed", False) if self_edge else False
                    drop_inst_id = self_edge.get("dropInstanceID") if self_edge else None

                    for sub_id, sub_name in sub_items:
                        is_dup = name_counts.get(sub_name, 0) > 1
                        display_name = format_drop_display_name(sub_name, required, is_duplicate=is_dup)
                        counter = 2
                        while display_name in seen_in_camp:
                            display_name = format_drop_display_name(sub_name, required, is_duplicate=True, disambiguation_counter=counter)
                            counter += 1
                        seen_in_camp.add(display_name)

                        drops.append(DropProgress(
                            drop_id=sub_id,
                            drop_instance_id=drop_inst_id,
                            campaign_id=campaign_id,
                            name=display_name,
                            game_name=game_name,
                            current_minutes=cur_watched,
                            required_minutes=required,
                            is_claimed=is_claimed,
                        ))
        except (KeyError, TypeError, AttributeError) as e:
            log.warning(f"[{self.account.login}] Ошибка парсинга инвентаря: {e}")

        return drops

    async def claim_drop(self, drop_instance_id: str) -> ClaimResult:
        """Заклеймить дроп через мобильный клиент (обходит Client-Integrity check)."""
        await self._ensure_session()
        payload = {
            "operationName": "DropsPage_ClaimDropRewards",
            "extensions": {
                "persistedQuery": {
                    "version": 1,
                    "sha256Hash": "3b8a08f5a35dc95d7de229dea731a106a9aa9fa2e84c8f693fd159943f273e4f"
                }
            },
            "variables": {
                "input": {
                    "dropInstanceID": drop_instance_id
                }
            }
        }
        claim_headers = {
            "Client-ID": "kd1unb4b3q4t58fwlpcbzcbnm76a8fp",
            "Authorization": self.account.auth_header,
            "User-Agent": (
                "Dalvik/2.1.0 (Linux; U; Android 14; Pixel 8 Build/UQ1A.240205.004) "
                "tv.twitch.android.app/18.6.0/1806000"
            ),
            "Content-Type": "application/json",
        }
        try:
            async with self._session.post(
                TWITCH_GQL_URL,
                json=payload,
                headers=claim_headers,
                proxy=self._request_proxy,
            ) as resp:
                if resp.status == 200:
                    try:
                        data = await resp.json(content_type=None)
                    except Exception:
                        data = {}
                    # Если persistedQuery не найден, пробуем через сырую мутацию
                    if "errors" in data and any(e.get("message") == "PersistedQueryNotFound" for e in data.get("errors", [])):
                        fallback_payload = {
                            "query": CLAIM_DROP_QUERY,
                            "variables": {"input": {"dropInstanceID": drop_instance_id}}
                        }
                        async with self._session.post(
                            TWITCH_GQL_URL,
                            json=fallback_payload,
                            headers=claim_headers,
                            proxy=self._request_proxy,
                        ) as fb_resp:
                            if fb_resp.status == 200:
                                try:
                                    data = await fb_resp.json(content_type=None)
                                except Exception:
                                    data = {}

                    res_obj = (data.get("data") or {}).get("claimDropRewards") or {}
                    status = res_obj.get("status") or ""
                    is_connected = bool(res_obj.get("isUserAccountConnected", False))
                    err = res_obj.get("error") or {}
                    err_code = err.get("code") or ""
                    err_msg = err.get("message") or ""

                    # Если Twitch вернул ошибку внутри ответа (например, ACCOUNT_LINK_REQUIRED)
                    is_link_err = (
                        err_code in ("ACCOUNT_LINK_REQUIRED", "USER_ACCOUNT_NOT_LINKED", "LINK_REQUIRED")
                        or any(w in err_msg.lower() for w in ("привяж", "link", "connect", "учетн"))
                    )
                    if err_code or is_link_err:
                        final_code = "ACCOUNT_LINK_REQUIRED" if is_link_err else err_code
                        log.warning(
                            f"[{self.account.login}] Ошибка клейма дропа: {final_code} - {err_msg}"
                        )
                        return ClaimResult(
                            success=False,
                            status=status,
                            error_code=final_code,
                            error_message=err_msg,
                            is_account_connected=is_connected,
                        )

                    # Успешный клейм (дроп подтвержден сервером Twitch)
                    if status in ("ELIGIBLE_FOR_ALL", "DROP_INSTANCE_ALREADY_CLAIMED"):
                        return ClaimResult(
                            success=True,
                            status=status,
                            is_account_connected=is_connected,
                        )

                    errors = data.get("errors")
                    if errors:
                        log.warning(f"[{self.account.login}] Claim GQL errors: {errors}")
                        first_err = errors[0].get("message", "") if isinstance(errors, list) and errors else str(errors)
                        is_link = any(w in first_err.lower() for w in ("привяж", "link", "connect", "учетн"))
                        return ClaimResult(
                            success=False,
                            status=status,
                            error_code="ACCOUNT_LINK_REQUIRED" if is_link else "GQL_ERROR",
                            error_message=first_err,
                            is_account_connected=is_connected,
                        )
                    return ClaimResult(
                        success=False,
                        status=status,
                        error_code="UNKNOWN_STATUS",
                        error_message=f"Twitch вернул статус: {status}",
                    )
                return ClaimResult(
                    success=False,
                    status=f"HTTP_{resp.status}",
                    error_code=f"HTTP_{resp.status}",
                    error_message=f"HTTP status {resp.status}",
                )
        except Exception as e:
            log.warning(f"[{self.account.login}] Ошибка клейма дропа: {e}")
            return ClaimResult(
                success=False,
                error_code="EXCEPTION",
                error_message=str(e),
            )

    async def get_current_drop_session(self, channel_id: str) -> Optional[dict]:
        """Получить текущую сессию начисления дропа с серверов Twitch."""
        payload = {
            "operationName": "DropCurrentSessionContext",
            "extensions": {
                "persistedQuery": {
                    "version": 1,
                    "sha256Hash": "4d06b702d25d652afb9ef835d2a550031f1cf762b193523a92166f40ea3d142b"
                }
            },
            "variables": {
                "channelID": str(channel_id),
                "channelLogin": ""
            }
        }
        data = await self._gql(payload)
        if not data:
            return None
        return data.get("data", {}).get("currentUser", {}).get("dropCurrentSession")

    # ─── Стримеры ─────────────────────────────────────────

    async def find_streamers_with_drops(self, game_name: str = "") -> list[StreamerInfo]:
        """Найти онлайн стримеров с дропами."""
        if game_name:
            return await self._find_streamers_for_game(game_name)
        else:
            return await self._find_any_drop_streamers()

    async def _find_streamers_for_game(self, game_name: str) -> list[StreamerInfo]:
        """Стримеры конкретной игры, фильтруем по тегу DropsEnabled."""
        payload = {
            "query": GAME_STREAMS_QUERY,
            "variables": {"gameName": game_name}
        }
        data = await self._gql(payload)
        game = data.get("data", {}).get("game") if data else None

        # Если игра не найдена (например, из-за дефиса вместо двоеточия 'Arena Breakout - Infinite'),
        # ищем официальное название среди активных кампаний Твича через normalize_game_name
        if not game:
            try:
                all_camps = await self.get_all_campaigns()
                for c in all_camps:
                    t_name = (c.get("game") or {}).get("displayName", "")
                    if t_name and matches_game_name(t_name, game_name) and t_name.lower() != game_name.lower():
                        payload["variables"]["gameName"] = t_name
                        data = await self._gql(payload)
                        game = data.get("data", {}).get("game") if data else None
                        if game:
                            game_name = t_name
                            break
            except Exception:
                pass

        if not data or not game:
            log.warning(f"[{self.account.login}] Игра '{game_name}' не найдена на Twitch")
            return []

        streamers = []
        try:
            game_id = game.get("id", "")
            edges = game.get("streams", {}).get("edges", [])
            for edge in edges:
                node = edge.get("node", {})
                broadcaster = node.get("broadcaster", {})

                # Проверяем наличие тега DropsEnabled
                tags = node.get("freeformTags") or []
                has_drops = any(
                    t.get("name", "").lower() == "dropsenabled"
                    for t in tags
                )

                if has_drops:
                    streamers.append(StreamerInfo(
                        login=broadcaster.get("login", ""),
                        display_name=broadcaster.get("displayName", ""),
                        game_name=game_name,
                        viewer_count=node.get("viewersCount", 0),
                        channel_id=str(broadcaster.get("id", "")),
                        broadcast_id=str(node.get("id", "")),
                        game_id=str(game_id),
                    ))
        except (KeyError, TypeError, AttributeError):
            pass

        # Проверяем кампании для топ-стримеров, чтобы выявить эксклюзивные дропы
        if streamers:
            for s in streamers[:3]:
                try:
                    camps = await self.get_channel_campaigns(s.channel_id)
                    if camps is None:
                        # Сетевая ошибка или прокси сбоит — не долбим прокси дальше
                        break
                    for c in camps:
                        c_name = c.get("name", "")
                        drops = c.get("timeBasedDrops") or []
                        # Если кампания не общая — это эксклюзивный стримерский дроп!
                        if "general" not in c_name.lower() and drops:
                            s.is_exclusive = True
                            s.campaign_name = c_name
                            s.exclusive_drop_name = drops[0].get("name", c_name)
                            break
                        elif drops and not s.campaign_name:
                            s.campaign_name = c_name
                    # Если нашли эксклюзивного стримера — он в приоритете, останавливаемся
                    if s.is_exclusive:
                        break
                except Exception:
                    break

        return streamers

    async def get_channel_campaigns(self, channel_id: str) -> Optional[list[dict]]:
        """Получить активные дроп-кампании стримера."""
        payload = {
            "query": CHANNEL_DROPS_QUERY,
            "variables": {"channelID": str(channel_id)}
        }
        data = await self._gql(payload)
        if data is None:
            return None
        return data.get("data", {}).get("channel", {}).get("viewerDropCampaigns") or []

    async def get_all_campaigns(self) -> list[dict]:
        """Получить ВСЕ активные дроп-кампании Твича через Android Client-ID."""
        # 1. Проверяем локальный кэш кампаний на диске или в памяти, чтобы не мучить медленный прокси
        try:
            from boost_core.campaigns import _campaigns_cache, CACHE_FILE
            if _campaigns_cache and _campaigns_cache.get("campaigns"):
                return _campaigns_cache["campaigns"]
            if CACHE_FILE.exists():
                import json
                with open(CACHE_FILE, "r", encoding="utf-8") as f_c:
                    fc = json.load(f_c)
                    if fc and fc.get("campaigns"):
                        return fc["campaigns"]
        except Exception:
            pass

        await self._ensure_session()
        headers = {
            "Client-ID": "kd1unb4b3q4t58fwlpcbzcbnm76a8fp",
            "Authorization": f"OAuth {self.account.oauth_token}",
            "User-Agent": (
                "Dalvik/2.1.0 (Linux; U; Android 14; Pixel 8 Build/UQ1A.240205.004) "
                "tv.twitch.android.app/18.6.0/1806000"
            ),
            "Content-Type": "application/json",
            "Accept-Encoding": "gzip, deflate",
        }
        # Увеличиваем таймаут до 45 сек для тяжелого JSON со всеми 120+ кампаниями
        catalog_timeout = aiohttp.ClientTimeout(total=45, sock_read=35)
        camps = []
        try:
            async with self._session.post(
                TWITCH_GQL_URL,
                json={"query": ALL_DROP_CAMPAIGNS_QUERY},
                headers=headers,
                proxy=self._request_proxy,
                timeout=catalog_timeout,
            ) as resp:
                if resp.status == 200:
                    try:
                        data = await resp.json(content_type=None)
                        camps = data.get("data", {}).get("currentUser", {}).get("dropCampaigns") or []
                        if camps:
                            return camps
                    except Exception:
                        pass
        except Exception as e:
            log.warning(f"[{self.account.login}] Ошибка получения каталога кампаний через прокси ({e}). Загружаем напрямую...")

        # 2. Если через прокси не удалось (таймаут, сброс коннекта или пустой ответ) —
        # так как это 100% публичные данные кампаний Twitch, скачиваем напрямую
        try:
            connector = aiohttp.TCPConnector(ssl=False)
            async with aiohttp.ClientSession(headers=headers, timeout=aiohttp.ClientTimeout(total=20), connector=connector) as direct_sess:
                async with direct_sess.post(TWITCH_GQL_URL, json={"query": ALL_DROP_CAMPAIGNS_QUERY}) as d_resp:
                    if d_resp.status == 200:
                        data = await d_resp.json(content_type=None)
                        camps = data.get("data", {}).get("currentUser", {}).get("dropCampaigns") or []
                        if camps:
                            return camps
        except Exception as fb_err:
            log.warning(f"[{self.account.login}] Ошибка прямой загрузки кампаний: {fb_err}")

        return camps

    async def get_game_campaigns_catalog(self, game_name: str) -> dict:
        """
        Получить полный каталог наград и стримеров для указанной игры.
        Возвращает:
        - total_drops: общее количество дропов (например, 22)
        - all_drops: список имен всех наград
        - exclusive_drops: {drop_name: [streamer_logins]}
        - general_drops: [drop_name_1, ...]
        - streamer_to_drops: {streamer_login: [drop_name_1, ...]}
        """
        all_camps = await self.get_all_campaigns()

        matched_real_game = ""
        game_camps = []
        for c in all_camps:
            if c.get("status") != "ACTIVE":
                continue
            d_name = (c.get("game") or {}).get("displayName", "")
            if not d_name:
                continue
            if matches_game_name(d_name, game_name):
                game_camps.append(c)
                if not matched_real_game:
                    matched_real_game = d_name

        real_game_name = matched_real_game or game_name

        exclusive_drops = {}
        general_drops = []
        streamer_to_drops = {}
        all_drop_names = []
        drop_required_minutes = {}

        # Собираем все timeBasedDrops активных кампаний для этой игры
        raw_items = []
        name_counts = {}
        for c in game_camps:
            channels = [
                ch.get("name", "").lower()
                for ch in ((c.get("allow") or {}).get("channels") or [])
                if ch.get("name")
            ]
            for d in (c.get("timeBasedDrops") or []):
                req_m = d.get("requiredMinutesWatched", 0) or 0
                if req_m <= 0:
                    continue
                d_name = d.get("name")
                if not d_name:
                    continue

                parts = [p.strip() for p in d_name.split("+") if p.strip()]
                b_edges = d.get("benefitEdges") or []
                if len(b_edges) > 1:
                    for idx, b in enumerate(b_edges):
                        b_info = b.get("benefit") or {}
                        if len(parts) == len(b_edges):
                            item_name = parts[idx]
                        else:
                            item_name = b_info.get("name") or f"{d_name} #{idx+1}"
                        raw_items.append((c, d, channels, item_name, req_m))
                        name_counts[item_name] = name_counts.get(item_name, 0) + 1
                elif len(parts) > 1:
                    for part in parts:
                        raw_items.append((c, d, channels, part, req_m))
                        name_counts[part] = name_counts.get(part, 0) + 1
                else:
                    raw_items.append((c, d, channels, d_name, req_m))
                    name_counts[d_name] = name_counts.get(d_name, 0) + 1

        # Сортируем по требуемым минутам просмотра
        raw_items.sort(key=lambda x: x[4])

        seen_display_names = set()
        for c, d, channels, raw_name, req_m in raw_items:
            is_dup = name_counts.get(raw_name, 0) > 1
            display_name = format_drop_display_name(raw_name, req_m, is_duplicate=is_dup)
            base_name = display_name
            counter = 2
            while display_name in seen_display_names:
                display_name = format_drop_display_name(raw_name, req_m, is_duplicate=True, disambiguation_counter=counter)
                counter += 1
            seen_display_names.add(display_name)
            drop_required_minutes[display_name] = req_m

            if display_name not in all_drop_names:
                all_drop_names.append(display_name)

            if channels:
                exclusive_drops[display_name] = channels
                for ch in channels:
                    streamer_to_drops.setdefault(ch, []).append(display_name)
            else:
                if display_name not in general_drops:
                    general_drops.append(display_name)

        # Если сеть недоступна или кампании не найдены — встроенный надёжный fallback для AION 2
        if not all_drop_names:
            norm_g = normalize_game_name(game_name)
            if norm_g == "aion2":
                return {
                    "game_name": "AION 2",
                    "total_drops": 7,
                    "all_drops": [
                        "Odyle Energy x4", "Skin Chest x1", "Enhance Stone x5,000",
                        "Head Bow x1", "Soul Codex: Reset x2", "Resurrection Stone x10", "Adorable Young Elim x1"
                    ],
                    "exclusive_drops": {},
                    "general_drops": [
                        "Odyle Energy x4", "Skin Chest x1", "Enhance Stone x5,000",
                        "Head Bow x1", "Soul Codex: Reset x2", "Resurrection Stone x10", "Adorable Young Elim x1"
                    ],
                    "streamer_to_drops": {},
                    "drop_required_minutes": {
                        "Odyle Energy x4": 60, "Skin Chest x1": 120, "Enhance Stone x5,000": 180,
                        "Head Bow x1": 240, "Soul Codex: Reset x2": 360, "Resurrection Stone x10": 480, "Adorable Young Elim x1": 600
                    },
                }

        return {
            "game_name": real_game_name,
            "total_drops": len(all_drop_names),
            "all_drops": all_drop_names,
            "exclusive_drops": exclusive_drops,
            "general_drops": general_drops,
            "streamer_to_drops": streamer_to_drops,
            "drop_required_minutes": drop_required_minutes,
        }

    async def get_streamers_live_status(self, logins: list[str], game_name: str = "") -> list[StreamerInfo]:
        """Проверить онлайн списка стримеров за один быстрый GQL-запрос."""
        if not logins:
            return []
        payload = {
            "query": BATCH_USERS_STREAM_QUERY,
            "variables": {"logins": list(set(logins))}
        }
        data = await self._gql(payload)
        if not data:
            return []

        streamers = []
        try:
            users = data.get("data", {}).get("users") or []
            for u in users:
                stream = u.get("stream")
                if stream:
                    game = stream.get("game") or {}
                    cur_game = game.get("displayName", "")
                    # Если указана целевая игра — пропускаем стримеров, играющих в другую игру
                    if game_name:
                        if cur_game.lower() != game_name.lower() and normalize_game_name(cur_game) != normalize_game_name(game_name):
                            continue

                    streamers.append(StreamerInfo(
                        login=u.get("login", ""),
                        display_name=u.get("displayName", ""),
                        game_name=cur_game,
                        viewer_count=stream.get("viewersCount", 0),
                        channel_id=str(u.get("id", "")),
                        broadcast_id=str(stream.get("id", "")),
                        game_id=str(game.get("id", "")),
                    ))
        except Exception:
            pass
        return streamers

    async def _find_any_drop_streamers(self) -> list[StreamerInfo]:
        """Ищем стримеров с тегом DropsEnabled — любая игра."""
        data = await self._gql(TOP_DROPS_STREAMS_QUERY)
        if not data:
            return []

        streamers = []
        try:
            edges = data.get("data", {}).get("streams", {}).get("edges", [])
            for edge in edges:
                node = edge.get("node", {})
                broadcaster = node.get("broadcaster", {})
                game = node.get("game") or {}

                # Двойная проверка: фильтруем только с DropsEnabled
                tags = node.get("freeformTags") or []
                has_drops = any(
                    t.get("name", "").lower() == "dropsenabled"
                    for t in tags
                )

                if has_drops:
                    streamers.append(StreamerInfo(
                        login=broadcaster.get("login", ""),
                        display_name=broadcaster.get("displayName", ""),
                        game_name=game.get("displayName", "Unknown"),
                        viewer_count=node.get("viewersCount", 0),
                        channel_id=str(broadcaster.get("id", "")),
                        broadcast_id=str(node.get("id", "")),
                        game_id=str(game.get("id", "")),
                    ))
        except (KeyError, TypeError, AttributeError):
            pass

        # Сортируем по зрителям
        streamers.sort(key=lambda s: s.viewer_count, reverse=True)

        if streamers:
            # Группируем по играм для лога
            games = {}
            for s in streamers:
                games.setdefault(s.game_name, []).append(s.display_name)
            for game, names in list(games.items())[:5]:
                log.info(
                    f"[{self.account.login}] Drops: {game} "
                    f"({len(names)} стримеров)"
                )
        else:
            log.warning(f"[{self.account.login}] Стримеры с DropsEnabled не найдены")

        return streamers

    async def get_streamer_details(self, login: str) -> Optional[dict]:
        """Получить актуальные данные о стримере (ID, stream ID, game ID)."""
        payload = {
            "query": CHANNEL_QUERY,
            "variables": {"login": login}
        }
        data = await self._gql(payload)
        if not data:
            return None
        try:
            user = data.get("data", {}).get("user")
            if not user:
                return None
            stream = user.get("stream")
            if not stream:
                return {"is_live": False, "channel_id": str(user.get("id", ""))}
            game = stream.get("game") or {}
            return {
                "is_live": True,
                "channel_id": str(user.get("id", "")),
                "broadcast_id": str(stream.get("id", "")),
                "game_id": str(game.get("id", "")),
                "game_name": game.get("displayName", ""),
                "viewers_count": stream.get("viewersCount", 0),
            }
        except (KeyError, TypeError):
            return None

    async def is_streamer_live(self, login: str, target_game: str = "") -> bool:
        """Проверить онлайн ли стример (и играет ли в нужную игру)."""
        details = await self.get_streamer_details(login)
        if not details or not details.get("is_live", False):
            return False
        if target_game:
            current_game = details.get("game_name", "")
            if current_game.lower() != target_game.lower():
                return False
        return True

    # ─── Heartbeat / Watching ─────────────────────────────

    async def fetch_lowest_variant(self, channel_login: str) -> str:
        """Получить playback-токен аккаунта и младший вариант master-плейлиста."""
        data = await self._gql(
            {"query": PLAYBACK_TOKEN_QUERY, "variables": {"login": channel_login}},
            retries=1,
            rotate_on_dead=False,
        )
        if not isinstance(data, dict):
            raise PulseIssue("network", "GQL playback: нет ответа", transport_failure=True)

        errors = data.get("errors") or []
        if errors:
            message = "; ".join(
                str(e.get("message", ""))
                for e in errors
                if isinstance(e, dict)
            ).strip()
            if "integrity" in message.lower():
                raise PulseIssue("integrity", "Twitch требует Client-Integrity для playback-токена")
            raise PulseIssue("error", message or "GQL: playback token error")

        token = (data.get("data") or {}).get("streamPlaybackAccessToken")
        if not isinstance(token, dict) or not token:
            raise PulseIssue("refused", "Twitch не выдал playback-токен")

        value = str(token.get("value") or "").strip()
        signature = str(token.get("signature") or "").strip()
        if not value or not signature:
            raise PulseIssue("refused", "Twitch выдал пустой playback-токен")
        if '"user_id":' not in value:
            raise PulseIssue("refused", "Twitch выдал анонимный playback-токен")

        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            parsed = {}
        if isinstance(parsed, dict) and (parsed.get("authorization") or {}).get("forbidden"):
            raise PulseIssue("refused", "Twitch запретил воспроизведение для этого аккаунта")

        params = urlencode({
            "allow_source": "true",
            "allow_audio_only": "true",
            "sig": signature,
            "token": value,
        })
        master_url = f"{USHER_BASE}{quote(channel_login, safe='')}.m3u8?{params}"

        status, body = await self.media_request(master_url)
        if status in (401, 403):
            raise PulseIssue(
                "network",
                f"usher отклонил playback-токен (HTTP {status})",
                transport_failure=True,
            )
        if status == 404:
            raise PulseIssue("offline", "usher: канал офлайн")
        if status != 200:
            raise PulseIssue("error", f"usher HTTP {status}")

        variant = _parse_lowest_variant(body, master_url)
        if not variant:
            raise PulseIssue("error", "usher не вернул список вариантов")
        if not _is_playlist_url(variant):
            raise PulseIssue("error", "usher вернул неожиданный адрес плейлиста")
        return variant

    async def poll_variant_playlist(self, variant: str, seen: list[str]) -> int:
        """Перечитать variant-плейлист и HEAD-нуть новые сегменты. Возвращает их число."""
        status, body = await self.media_request(variant)
        if status in (401, 403):
            raise PulseIssue("refused", f"CDN отклонил playback-токен (HTTP {status})")
        if status == 404:
            raise PulseIssue("offline", "плейлист недоступен")
        if status != 200:
            raise PulseIssue("error", f"playlist HTTP {status}")

        fresh: list[str] = []
        expect_uri = False
        for raw in body.splitlines():
            line = raw.strip()
            if not line:
                continue
            if line.startswith("#EXTINF"):
                expect_uri = True
                continue
            if line.startswith("#") or not expect_uri:
                continue
            expect_uri = False
            if line in seen:
                continue
            seen.append(line)
            fresh.append(line)
        if len(seen) > 128:
            del seen[: len(seen) - 128]

        head_ok = 0
        for uri in fresh[-6:]:
            url = _join_url(variant, uri)
            if not url or not _is_twitch_cdn_url(url):
                continue
            try:
                head_status, _ = await self.media_request(url, head=True)
            except PulseIssue:
                # Один медленный сегмент не должен сбрасывать всю сессию.
                continue
            if head_status in (401, 403):
                raise PulseIssue("refused", f"CDN сегмент отклонил playback-токен (HTTP {head_status})")
            if head_status == 404:
                raise PulseIssue("offline", "CDN сегмент недоступен")
            if head_status in (200, 206):
                head_ok += 1
        return head_ok

    async def send_minute_watched(self, streamer: Union[StreamerInfo, str]) -> bool:
        """
        Отправка события minute-watched через официальную GQL мутацию sendSpadeEvents.
        Twitch принимает это событие и увеличивает счетчик минут для Drops кампаний.
        """
        if isinstance(streamer, str):
            streamer_login = streamer
            details = await self.get_streamer_details(streamer_login)
            if not details or not details.get("is_live"):
                log.warning(f"[{self.account.login}] Стример {streamer_login} не в эфире")
                return False
            channel_id = details["channel_id"]
            broadcast_id = details["broadcast_id"]
            game_id = details["game_id"]
            game_name = details["game_name"]
        else:
            streamer_login = streamer.login
            if not streamer.broadcast_id or not streamer.channel_id:
                details = await self.get_streamer_details(streamer_login)
                if not details or not details.get("is_live"):
                    log.warning(f"[{self.account.login}] Стример {streamer_login} не в эфире")
                    return False
                streamer.channel_id = details["channel_id"]
                streamer.broadcast_id = details["broadcast_id"]
                streamer.game_id = details["game_id"]
                if details["game_name"]:
                    streamer.game_name = details["game_name"]

            channel_id = streamer.channel_id
            broadcast_id = streamer.broadcast_id
            game_id = streamer.game_id
            game_name = streamer.game_name

        adjusted_now = datetime.now(timezone.utc) + self._time_offset
        now_iso = adjusted_now.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        user_id_val = int(self.account.user_id) if str(self.account.user_id).isdigit() else self.account.user_id
        events = [
            {
                "event": "minute-watched",
                "properties": {
                    "broadcast_id": str(broadcast_id),
                    "channel_id": str(channel_id),
                    "channel": str(streamer_login),
                    "client_time": now_iso,
                    "game": str(game_name),
                    "game_id": str(game_id),
                    "hidden": False,
                    "is_live": True,
                    "live": True,
                    "logged_in": True,
                    "minutes_logged": 1,
                    "muted": False,
                    "user_id": user_id_val,
                }
            }
        ]

        # 1. Прямой POST в Spade API (проверенный метод DevilXD)
        spade_ok, spade_status, spade_err = await self._post_spade(events)

        # 2. GQL мутация sendSpadeEvents
        minified = json.dumps(events, separators=(",", ":"))
        compressed = gzip.compress(minified.encode("utf-8"))
        b64_data = base64.b64encode(compressed).decode("utf-8")

        payload = {
            "query": SEND_SPADE_EVENTS_MUTATION,
            "variables": {
                "input": {
                    "data": b64_data
                }
            }
        }

        data = await self._gql(payload)
        gql_ok = False
        gql_status = 0
        if data:
            gql_status = data.get("data", {}).get("sendSpadeEvents", {}).get("statusCode", 0) or 0
            gql_ok = gql_status in (200, 204)

        success = spade_ok or gql_ok
        return WatchResult(
            success=success,
            spade_status=spade_status,
            gql_status=gql_status,
            error=spade_err,
        )

    async def _post_spade(self, events: list[dict]) -> tuple[bool, int, str]:
        """Прямая отправка телеметрии на spade.twitch.tv/track."""
        await self._ensure_session()
        minified = json.dumps(events, separators=(",", ":"))
        spade_b64 = base64.b64encode(minified.encode("utf-8")).decode("utf-8")
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
        }
        try:
            async with self._session.post(
                "https://spade.twitch.tv/track",
                data={"data": spade_b64},
                headers=headers,
                proxy=self._request_proxy,
                ssl=False,
            ) as resp:
                self.sync_time_from_header(resp.headers.get("Date"))
                status = resp.status
                return (status in (200, 204), status, "")
        except Exception as e:
            return (False, 0, f"{type(e).__name__}: {e}")

    async def send_watch_batch(self, streamer: Union[StreamerInfo, str]) -> WatchResult:
        """Отправка minute-watched."""
        return await self.send_minute_watched(streamer)
