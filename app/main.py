"""
FastAPI application – EXT Torrents Torznab Proxy.

Exposes a single /api endpoint that implements the Torznab specification
so that *arr apps (Sonarr, Lidarr, Radarr, …) can use ext.to as a source.

Supported functions (t= parameter):
  caps        – Capabilities document
  search      – Free-text search
  tvsearch    – TV search (q, season, ep, imdbid; q=<n> with imdbid is an
                anime absolute episode number)
  movie       – Movie search (q, imdbid; with or without the "tt")
  music       – Music search (q)
  book        – Book search (q)
"""

import hmac
import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, Query, Request
from fastapi.responses import RedirectResponse, Response

from .config import config
from .flaresolverr_client import FlareSolverrClient
from .release_match import split_query
from .scraper import ExtToScraper
from .site_client import SitePool, SiteUnavailable
from .torznab import (
    build_caps_response,
    build_error_response,
    build_search_response,
)

# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Global singletons (created in lifespan)
# ---------------------------------------------------------------------------
_fs_client: Optional[FlareSolverrClient] = None
_pool: Optional[SitePool] = None
_scraper: Optional[ExtToScraper] = None
# Live searches run here so a request can stop waiting at SEARCH_DEADLINE
# while the fetch carries on and fills the cache.
_search_pool: Optional[ThreadPoolExecutor] = None
_stop = threading.Event()

_XML_CT = "application/rss+xml; charset=UTF-8"
_SEARCH_FUNCTIONS = {"search", "tvsearch", "movie", "music", "book"}


# ---------------------------------------------------------------------------
# Application lifespan
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):  # noqa: ARG001
    global _fs_client, _pool, _scraper, _search_pool

    logger.info("═══════════════════════════════════════")
    logger.info("  EXT Torrents Torznab Proxy starting  ")
    logger.info("  Solver       : %s (%s)", config.FLARESOLVERR_URL or "(disabled)", config.FLARESOLVERR_BACKEND)
    logger.info("  Mirrors      : %s", ", ".join(config.EXT_TO_URLS))
    logger.info("  Direct first : %s", config.PREFER_DIRECT)
    logger.info("  Magnets      : %s (%d workers, %.1fs budget)",
                config.RESOLVE_MAGNETS, config.MAGNET_WORKERS, config.MAGNET_TIME_BUDGET)
    logger.info("  Deadline     : %.0fs (stale cache up to %ds)", config.SEARCH_DEADLINE, config.PAGE_CACHE_STALE)
    logger.info("  Keep-alive   : %s", f"every {config.KEEPALIVE_INTERVAL}s" if config.KEEPALIVE_INTERVAL > 0 else "off")
    logger.info("  Include adult: %s", config.INCLUDE_ADULT)
    logger.info("  API key set  : %s", bool(config.API_KEY))
    logger.info("═══════════════════════════════════════")

    _fs_client = (
        FlareSolverrClient(
            config.FLARESOLVERR_URL,
            config.FLARESOLVERR_TIMEOUT,
            tabs_till_verify=config.FLARESOLVERR_TABS_TILL_VERIFY,
            session_idle=config.FLARESOLVERR_SESSION_IDLE,
            session_ttl_minutes=config.FLARESOLVERR_SESSION_TTL,
            backend=config.FLARESOLVERR_BACKEND,
        )
        if config.FLARESOLVERR_URL
        else None
    )
    _pool = SitePool(
        config.EXT_TO_URLS,
        _fs_client,
        timeout=config.HTTP_TIMEOUT,
        prefer_direct=config.PREFER_DIRECT,
        cooldown=config.MIRROR_COOLDOWN,
    )
    _scraper = ExtToScraper(
        _pool,
        include_adult=config.INCLUDE_ADULT,
        resolve_magnets=config.RESOLVE_MAGNETS,
        magnet_workers=config.MAGNET_WORKERS,
        magnet_workers_flaresolverr=config.MAGNET_WORKERS_FLARESOLVERR,
        magnet_cache_ttl=config.MAGNET_CACHE_TTL,
        page_cache_ttl=config.PAGE_CACHE_TTL,
        page_cache_stale=config.PAGE_CACHE_STALE,
        magnet_max_resolve=config.MAGNET_MAX_RESOLVE,
        magnet_time_budget=config.MAGNET_TIME_BUDGET,
    )

    # Pick a working mirror and warm its cookie jar + page tokens in the
    # background, so the first real search doesn't pay for it; then keep
    # the polled feeds and the clearance warm.
    _search_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="search")
    _stop.clear()
    threading.Thread(target=_background, name="keeper", daemon=True).start()

    yield

    _stop.set()
    _search_pool.shutdown(wait=False, cancel_futures=True)
    if _fs_client:
        _fs_client.close()
    logger.info("EXT Torrents Torznab Proxy stopped")


def _warm_up(attempts: int = 3, delay: float = 20.0) -> None:
    """Fetch one page so cookies and magnet tokens are ready up front.

    Best effort: right after a pod start the VPN tunnel or the solver's
    DNS may not be up yet, and a failed attempt must not leave every mirror
    in cooldown for the first real search.
    """
    for attempt in range(1, attempts + 1):
        try:
            client = _scraper.warm_up()
        except SiteUnavailable as exc:
            _pool.clear_cooldowns()
            if attempt < attempts:
                logger.warning("Warm-up attempt %d failed (%s); retrying in %.0fs", attempt, exc, delay)
                if _stop.wait(delay):
                    return
                continue
            logger.warning("Warm-up failed, will retry on first request: %s", exc)
            return
        token, _csrf = client.cached_tokens()
        logger.info(
            "Warm-up done: %s via %s transport, magnet tokens %s",
            client.base, client.transport, "ready" if token else "unavailable",
        )
        return


def _background() -> None:
    _warm_up()
    interval = config.KEEPALIVE_INTERVAL
    if interval <= 0:
        return
    while not _stop.wait(interval):
        try:
            # A little under the interval, so a feed fetched by a live
            # request just before the tick is left alone, not one missed.
            _scraper.refresh_feeds(max_age=interval * 0.8)
        except Exception as exc:  # noqa: BLE001 – the keeper must never die
            logger.warning("Background refresh crashed: %s", exc)


def _run_search(**kwargs):
    """Live search bounded by SEARCH_DEADLINE; falls back to the page cache."""
    future = _search_pool.submit(_scraper.search, **kwargs)
    deadline = config.SEARCH_DEADLINE if config.SEARCH_DEADLINE > 0 else None
    try:
        return future.result(timeout=deadline)
    except FutureTimeout:
        results = _scraper.search(cached_only=True, **kwargs)
        logger.warning(
            "Search still running after %.0fs; answered with %d cached results, "
            "the fetch finishes in the background", deadline, len(results),
        )
        return results


# ---------------------------------------------------------------------------
# Application
# ---------------------------------------------------------------------------
app = FastAPI(
    title="EXT Torrents Torznab Proxy",
    description="Torznab API proxy that scrapes ext.to via FlareSolverr or Byparr",
    version="1.6.0",
    lifespan=lifespan,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _check_key(apikey: Optional[str]) -> bool:
    """Return True if the API key check passes (or no key is configured)."""
    if not config.API_KEY:
        return True
    return hmac.compare_digest(apikey or "", config.API_KEY)


def _parse_cats(cat: Optional[str]) -> list[int]:
    if not cat:
        return []
    ids = []
    for part in cat.split(","):
        part = part.strip()
        if part.isdigit():
            ids.append(int(part))
    return ids


def _normalise_imdbid(value: Optional[str]) -> Optional[str]:
    """``tt0111161`` from ``tt0111161``, ``0111161`` or ``111161``.

    Radarr sends the ID without its ``tt``; IMDb IDs are at least 7 digits.
    """
    digits = re.sub(r"\D", "", value or "")
    return f"tt{digits.zfill(7)}" if digits else None


def _parse_optional_int(value: Optional[str]) -> Optional[int]:
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.get("/", include_in_schema=False)
async def root():
    return RedirectResponse(url="/api?t=caps")


@app.get("/healthz", include_in_schema=False)
async def health():
    return {
        "status": "ok",
        "service": "exttorss",
        "mirrors": _pool.status() if _pool else [],
    }


@app.get("/api")
def torznab_api(
    request: Request,
    # ---- mandatory ----
    t: str = Query(..., description="Torznab function type"),
    # ---- common optional ----
    q: Optional[str] = Query(None, description="Search query"),
    cat: Optional[str] = Query(None, description="Comma-separated Torznab category IDs"),
    extended: Optional[str] = Query(None),
    attrs: Optional[str] = Query(None),
    apikey: Optional[str] = Query(None, description="API key (if configured)"),
    offset: int = Query(0, ge=0, description="Result offset for pagination"),
    limit: int = Query(25, ge=1, le=100, description="Max results to return"),
    # ---- TV search ----
    season: Optional[str] = Query(None, description="Season number"),
    ep: Optional[str] = Query(None, description="Episode number"),
    # ---- movie / TV ----
    imdbid: Optional[str] = Query(None, description="IMDB ID (e.g. tt1234567)"),
    tvdbid: Optional[str] = Query(None, description="TheTVDB show ID"),
    tvmazeid: Optional[str] = Query(None, description="TVMaze show ID"),
    # ---- music ----
    artist: Optional[str] = Query(None),
    album: Optional[str] = Query(None),
    label: Optional[str] = Query(None),
    year: Optional[str] = Query(None),
    genre: Optional[str] = Query(None),
):
    """
    Main Torznab API endpoint.

    Implements: caps, search, tvsearch, movie, music, book
    """
    # ---- authentication ----
    if not _check_key(apikey):
        xml = build_error_response(100, "Incorrect user credentials")
        return Response(content=xml, media_type=_XML_CT, status_code=401)

    base_url = str(request.base_url).rstrip("/")

    # ---- caps ----
    if t == "caps":
        xml = build_caps_response(base_url)
        return Response(content=xml, media_type=_XML_CT)

    # ---- search functions ----
    if t in _SEARCH_FUNCTIONS:
        # Build effective query
        search_query = (q or "").strip()

        # For music searches: combine artist + album if q is not supplied
        if t == "music" and not search_query:
            parts = [p for p in [artist, album] if p]
            search_query = " ".join(parts)

        categories = _parse_cats(cat)
        season_num = _parse_optional_int(season)
        episode_num = _parse_optional_int(ep)

        # Structured TV / movie searches get their results checked against the
        # requested title (and season / episode).  A free-text query ending in
        # "S04" or "Season 4" is treated as the season search it really is.
        match_title = t in ("tvsearch", "movie")
        if season_num is None and t in ("search", "tvsearch"):
            show, q_season, q_episode = split_query(search_query)
            if q_season is not None:
                search_query, season_num, episode_num = show, q_season, q_episode
                match_title = True

        clean_imdbid = _normalise_imdbid(imdbid)

        # Sonarr's anime search by ID: t=tvsearch&imdbid=…&q=<absolute ep>.
        absolute: Optional[int] = None
        if t == "tvsearch" and clean_imdbid and season_num is None and search_query.isdigit():
            absolute = int(search_query)

        try:
            results = _run_search(
                query=search_query,
                categories=categories or None,
                imdbid=clean_imdbid,
                season=season_num,
                episode=episode_num,
                offset=offset,
                limit=limit,
                match_title=match_title,
                absolute=absolute,
            )
        except SiteUnavailable as exc:
            logger.error("All mirrors unavailable during search: %s", exc)
            xml = build_error_response(900, f"Site unavailable: {exc}")
            return Response(content=xml, media_type=_XML_CT, status_code=503)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Unexpected error during search: %s", exc)
            xml = build_error_response(900, f"Internal error: {exc}")
            return Response(content=xml, media_type=_XML_CT, status_code=500)

        xml = build_search_response(
            results, offset=offset, base_url=base_url, apikey=apikey or "",
            imdbid=clean_imdbid or "",
        )
        return Response(content=xml, media_type=_XML_CT)

    # ---- download (grab) ----
    if t == "download":
        guid = request.query_params.get("guid", "")
        if not guid:
            xml = build_error_response(300, "Missing guid parameter")
            return Response(content=xml, media_type=_XML_CT, status_code=400)

        # If the guid is already a magnet, redirect immediately
        if guid.startswith("magnet:"):
            return RedirectResponse(url=guid, status_code=302)

        # Resolve a magnet link from the guid (cache → magnet API → detail page)
        try:
            magnet = _scraper.fetch_magnet_for_guid(guid)
        except Exception as exc:  # noqa: BLE001
            logger.exception("t=download failed for %s: %s", guid, exc)
            magnet = None

        if magnet:
            return RedirectResponse(url=magnet, status_code=302)

        # Never redirect to the HTML detail page: *arr apps treat the returned
        # page as a corrupt .torrent file and fail the grab.  A 503 tells them
        # to retry instead, which is what actually recovers.
        logger.error("t=download: no magnet for %s", guid)
        xml = build_error_response(900, "Could not resolve magnet link, please retry")
        return Response(content=xml, media_type=_XML_CT, status_code=503)

    # ---- unknown function ----
    xml = build_error_response(202, f"No such function: {t}")
    return Response(content=xml, media_type=_XML_CT, status_code=400)
