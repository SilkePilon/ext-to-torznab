"""Offline tests for parsing, category mapping and transport helpers.

Run with:  python -m unittest discover -s tests
"""

import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.categories import EXT_TO_CAT_MAP, cat_id_matches, torznab_cat_to_site_cat  # noqa: E402
from app.scraper import (  # noqa: E402
    ExtToScraper,
    _TTLCache,
    _parse_int,
    _parse_size,
    _torrent_id_from_url,
)
from app.site_client import SitePool, SiteUnavailable, extract_js_tokens, _looks_like_challenge  # noqa: E402
from app.flaresolverr_client import FlareSolverrClient  # noqa: E402

# One result row in the markup ext.to serves today (August 2026).
ROW_HTML = """
<table class="table table-striped table-hover search-table"><tbody>
<tr>
  <td class="text-left">
    <div class="float-left">
      <a href="/silo-s03e06-1080p-web-h264-cakes-eztv-21152668/" class="torrent-title-link"
         data-tooltip="Silo S03E06 1080p WEB H264-&lt;span&gt;CAKES&lt;/span&gt; EZTV"><b>Silo S03E06</b></a>
      <div class="related-posted">
        Posted by <a class="verify-user-link" href="/user/someone/"><strong>Someone</strong></a>
        in <a href="/tv/"><strong>TV</strong></a>
        - <a href="/tv/episodes-hd/"><strong>Episodes HD</strong></a>
      </div>
    </div>
    <div class="btn-blocks float-right">
      <a class="dwn-btn search-magnet-btn" href="javascript:void(0);" data-id="21152668"></a>
    </div>
  </td>
  <td class="nowrap-td hide-on-mob"><div class="add-block-wrapper">
    <span class="add-block">Size</span><span>2.31 GB</span></div></td>
  <td class="hide-on-mob"><div class="add-block-wrapper">
    <span class="add-block">Files</span><span>3</span></div></td>
  <td class="nowrap-td hide-on-mob"><div class="add-block-wrapper">
    <span class="add-block">Age</span><span title="13 July 2026">4 weeks ago</span></div></td>
  <td class="hide-on-mob"><div class="add-block-wrapper">
    <span class="add-block">Seeds</span><span class="text-success">142</span></div></td>
  <td class="hide-on-mob"><div class="add-block-wrapper">
    <span class="add-block">Leechs</span><span class="text-danger">17</span></div></td>
</tr>
</tbody></table>
"""

NO_RESULTS_HTML = '<html><body><a class="btn show-torrent-btn" href="#">No results</a></body></html>'


def make_scraper() -> ExtToScraper:
    pool = SitePool(["https://extto.com"], flaresolverr=None)
    return ExtToScraper(pool)


class ParseRowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.scraper = make_scraper()

    def test_parses_every_field(self):
        (item,) = self.scraper._parse_html(ROW_HTML)
        self.assertEqual(item["title"], "Silo S03E06 1080p WEB H264-CAKES EZTV")
        self.assertEqual(item["torrent_id"], 21152668)
        self.assertEqual(item["size"], int(2.31 * 1024 ** 3))
        self.assertEqual(item["files"], 3)
        self.assertEqual(item["seeders"], 142)
        self.assertEqual(item["leechers"], 17)
        self.assertEqual(item["peers"], 159)
        self.assertEqual(item["pub_date"], "Mon, 13 Jul 2026 00:00:00 +0000")
        self.assertEqual(
            item["guid"], "https://extto.com/silo-s03e06-1080p-web-h264-cakes-eztv-21152668/"
        )

    def test_maps_new_tv_subcategory(self):
        (item,) = self.scraper._parse_html(ROW_HTML)
        self.assertEqual(item["categories"], [5040])

    def test_zero_hit_page_is_not_an_error(self):
        self.assertEqual(self.scraper._parse_html(NO_RESULTS_HTML), [])


class SearchParamsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.scraper = make_scraper()

    def test_single_top_level_category_is_pushed_to_the_site(self):
        params = self.scraper._build_params("silo", 1, None, [5030, 5040])
        self.assertEqual(params["cat"], "2")
        self.assertEqual(params["q"], "silo")

    def test_mixed_categories_are_filtered_locally(self):
        params = self.scraper._build_params("silo", 1, None, [2000, 5000])
        self.assertNotIn("cat", params)

    def test_searches_sort_by_seeders_feeds_by_age(self):
        self.assertEqual(self.scraper._build_params("silo", 1, None, None)["sort"], "seeds")
        self.assertEqual(self.scraper._build_params("", 1, "tt0111161", None)["sort"], "seeds")
        self.assertEqual(self.scraper._build_params("", 1, None, None)["sort"], "age")

    def test_keywordless_request_avoids_the_advanced_redirect(self):
        params = self.scraper._build_params("", 1, None, None)
        self.assertEqual(params["cat"], "2")
        self.assertNotIn("q", params)

    def test_imdb_id_is_normalised(self):
        params = self.scraper._build_params("", 1, "0111161", None)
        self.assertEqual(params["imdb_id"], "tt0111161")


class HelperTest(unittest.TestCase):
    def test_parse_size_units(self):
        self.assertEqual(_parse_size("10.62 MB"), int(10.62 * 1024 ** 2))
        self.assertEqual(_parse_size("1 TB"), 1024 ** 4)
        self.assertEqual(_parse_size("n/a"), 0)

    def test_parse_int_strips_separators(self):
        self.assertEqual(_parse_int("1,234"), 1234)
        self.assertEqual(_parse_int(""), 0)

    def test_torrent_id_from_url(self):
        self.assertEqual(_torrent_id_from_url("https://ext.to/some-title-12345678/"), 12345678)
        self.assertIsNone(_torrent_id_from_url("https://ext.to/browse/"))

    def test_ttl_cache_expires(self):
        cache = _TTLCache(ttl=0)
        cache.set("k", "v")
        self.assertIsNone(cache.get("k"))
        cache = _TTLCache(ttl=60)
        cache.set("k", "v")
        self.assertEqual(cache.get("k"), "v")


class TokenTest(unittest.TestCase):
    def test_search_page_tokens(self):
        html = (
            '<meta name="csrf-token" content="abc123">'
            "<script>window.searchPageToken = 'deadbeef';</script>"
        )
        self.assertEqual(extract_js_tokens(html), ("deadbeef", "abc123"))

    def test_detail_page_tokens(self):
        html = "<script>window.pageToken = 'f00d';window.csrfToken = 'beef';</script>"
        self.assertEqual(extract_js_tokens(html), ("f00d", "beef"))

    def test_missing_tokens(self):
        self.assertEqual(extract_js_tokens("<html></html>"), ("", ""))


class ChallengeDetectionTest(unittest.TestCase):
    def test_cloudflare_statuses(self):
        self.assertTrue(_looks_like_challenge(403, ""))
        self.assertTrue(_looks_like_challenge(522, ""))

    def test_cf_mitigated_header(self):
        self.assertTrue(_looks_like_challenge(200, "<html></html>", {"cf-mitigated": "challenge"}))
        self.assertFalse(_looks_like_challenge(200, "<html></html>", {}))

    def test_challenge_body(self):
        self.assertTrue(_looks_like_challenge(200, "<title>Just a moment...</title>"))

    def test_normal_page(self):
        self.assertFalse(_looks_like_challenge(200, "<table class='table-striped'>"))


class BrowserErrorPageTest(unittest.TestCase):
    """FlareSolverr returns Chromium's network-error page as a 'solution'."""

    CHROME_ERROR = (
        '<html dir="ltr" lang="en"><head><meta charset="utf-8"><title>ext.to</title></head>'
        '<body><div id="main-frame-error" class="interstitial-wrapper">'
        '<div class="error-code">ERR_CONNECTION_TIMED_OUT</div></div></body></html>'
    )

    def test_flaresolverr_browser_error_is_a_failure(self):
        from app.site_client import SiteClient, SiteUnavailable

        class FakeFS:
            def get_page_with_cookies(self, url):
                return BrowserErrorPageTest.CHROME_ERROR, {}, "UA"

        client = SiteClient("https://ext.to", flaresolverr=FakeFS(), prefer_direct=False)
        with self.assertRaises(SiteUnavailable):
            client.get("/browse/")

    def test_real_page_is_not_flagged(self):
        from app.site_client import _looks_like_browser_error

        self.assertFalse(_looks_like_browser_error(ROW_HTML))
        self.assertTrue(_looks_like_browser_error(self.CHROME_ERROR))


class CategoryTest(unittest.TestCase):
    def test_new_subcategories_are_mapped(self):
        for key, expected in (
            ("/tv//tv/episodes-hd/", 5040),
            ("/tv//tv/episodes-4k-uhd/", 5045),
            ("/tv//tv/episodes-sd/", 5030),
            ("/anime//anime/manga-english/", 7030),
        ):
            self.assertEqual(EXT_TO_CAT_MAP[key], expected, key)

    def test_torznab_to_site_category(self):
        self.assertEqual(torznab_cat_to_site_cat(5040), 2)
        self.assertEqual(torznab_cat_to_site_cat(2000), 1)
        self.assertEqual(torznab_cat_to_site_cat(5070), 7)
        self.assertIsNone(torznab_cat_to_site_cat(6000))

    def test_parent_category_matches_subcategories(self):
        self.assertTrue(cat_id_matches(5040, 5000))
        self.assertFalse(cat_id_matches(5040, 2000))
        self.assertTrue(cat_id_matches(5040, 5040))


class MirrorPoolTest(unittest.TestCase):
    def test_clear_cooldowns(self):
        pool = SitePool(["https://a.test", "https://b.test"])
        pool._mark_down(pool.clients[0])
        pool.clear_cooldowns()
        self.assertEqual(pool.status()[0]["cooldown_s"], 0)

    def test_duplicates_and_trailing_slashes_are_collapsed(self):
        pool = SitePool(["https://extto.com/", "https://extto.com", "https://ext.to"])
        self.assertEqual([c.base for c in pool.clients], ["https://extto.com", "https://ext.to"])

    def test_cooling_hosts_are_tried_last(self):
        pool = SitePool(["https://a.test", "https://b.test"])
        pool._mark_down(pool.clients[0])
        self.assertEqual(pool.candidates()[0].base, "https://b.test")


class PageCacheTest(unittest.TestCase):
    """The page cache must hold parsed rows, not megabytes of raw HTML."""

    def test_cache_hit_skips_fetch_and_parse(self):
        scraper = make_scraper()
        client = scraper.pool.active
        calls = []

        def fake_get(path, params=None):
            calls.append((path, params))
            return ROW_HTML, client

        scraper._pool.get = fake_get  # type: ignore[method-assign]
        first, _ = scraper._fetch_results("/browse/", {"q": "silo"})
        second, _ = scraper._fetch_results("/browse/", {"q": "silo"})
        self.assertEqual(len(calls), 1)
        self.assertEqual(first, second)
        self.assertEqual(first[0]["torrent_id"], 21152668)
        # Cached value is the parsed list, not the HTML string.
        key = ("/browse/", (("q", "silo"),))
        _age, (cached_results, _client) = scraper._page_cache.get(key, max_age=60)
        self.assertIsInstance(cached_results, list)

    def test_cached_results_are_not_mutated_by_enrichment(self):
        scraper = make_scraper()
        client = scraper.pool.active
        scraper._pool.get = lambda path, params=None: (ROW_HTML, client)  # type: ignore[method-assign]
        results, _ = scraper._fetch_results("/browse/", {"q": "silo"})
        results[0]["magnet_url"] = "magnet:?xt=urn:btih:abc"
        again, _ = scraper._fetch_results("/browse/", {"q": "silo"})
        self.assertEqual(again[0]["magnet_url"], "")


class StaleCacheTest(unittest.TestCase):
    """Old results beat none: a failing site falls back to the stale page."""

    def _scraper(self, fresh=0, stale=3600):
        pool = SitePool(["https://extto.com"], flaresolverr=None)
        return ExtToScraper(pool, page_cache_ttl=fresh, page_cache_stale=stale, resolve_magnets="never")

    def test_stale_page_is_served_when_site_fails(self):
        scraper = self._scraper()
        client = scraper.pool.active
        scraper._pool.get = lambda path, params=None: (ROW_HTML, client)  # type: ignore[method-assign]
        scraper._fetch_results("/browse/", {"q": "silo"})

        def down(path, params=None):
            raise SiteUnavailable("all mirrors failed")

        scraper._pool.get = down  # type: ignore[method-assign]
        results, _ = scraper._fetch_results("/browse/", {"q": "silo"})
        self.assertEqual(results[0]["torrent_id"], 21152668)

    def test_failure_without_cache_still_raises(self):
        scraper = self._scraper()

        def down(path, params=None):
            raise SiteUnavailable("all mirrors failed")

        scraper._pool.get = down  # type: ignore[method-assign]
        with self.assertRaises(SiteUnavailable):
            scraper._fetch_results("/browse/", {"q": "silo"})

    def test_fresh_entry_skips_fetch_but_stale_one_refetches(self):
        scraper = self._scraper(fresh=60)
        client = scraper.pool.active
        calls = []

        def fake_get(path, params=None):
            calls.append(path)
            return ROW_HTML, client

        scraper._pool.get = fake_get  # type: ignore[method-assign]
        scraper._fetch_results("/browse/", {"q": "silo"})
        scraper._fetch_results("/browse/", {"q": "silo"})
        self.assertEqual(len(calls), 1)
        scraper._fetch_results("/browse/", {"q": "silo"}, force=True)
        self.assertEqual(len(calls), 2)

    def test_cached_only_search_never_fetches(self):
        scraper = self._scraper()
        client = scraper.pool.active
        scraper._pool.get = lambda path, params=None: (ROW_HTML, client)  # type: ignore[method-assign]
        live = scraper.search("silo")

        def boom(path, params=None):
            raise AssertionError("cached_only must not fetch")

        scraper._pool.get = boom  # type: ignore[method-assign]
        self.assertEqual(scraper.search("silo", cached_only=True), live)
        self.assertEqual(scraper.search("something else", cached_only=True), [])

    def test_concurrent_identical_fetches_share_one_request(self):
        scraper = self._scraper()
        client = scraper.pool.active
        calls = []
        gate = threading.Event()

        def slow_get(path, params=None):
            calls.append(path)
            gate.wait(2)
            return ROW_HTML, client

        scraper._pool.get = slow_get  # type: ignore[method-assign]
        out = []
        threads = [
            threading.Thread(target=lambda: out.append(scraper._fetch_results("/browse/", {"q": "silo"})[0]))
            for _ in range(4)
        ]
        for t in threads:
            t.start()
        time.sleep(0.2)
        gate.set()
        for t in threads:
            t.join(3)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(out), 4)
        # Each caller gets its own copies.
        out[0][0]["magnet_url"] = "x"
        self.assertEqual(out[1][0]["magnet_url"], "")


class RefreshFeedsTest(unittest.TestCase):
    def _scraper(self):
        pool = SitePool(["https://extto.com"], flaresolverr=None)
        scraper = ExtToScraper(pool, page_cache_ttl=300, page_cache_stale=3600, resolve_magnets="never")
        client = scraper.pool.active
        self.fetched = []

        def fake_get(path, params=None):
            self.fetched.append(dict(params or {}))
            return ROW_HTML, client

        scraper._pool.get = fake_get  # type: ignore[method-assign]
        return scraper

    def test_keywordless_searches_are_refreshed_keyword_searches_are_not(self):
        scraper = self._scraper()
        scraper.search("", categories=[2000])
        scraper.search("silo")
        self.fetched.clear()
        self.assertEqual(scraper.refresh_feeds(max_age=0), 1)
        self.assertEqual(len(self.fetched), 1)
        self.assertEqual(self.fetched[0].get("cat"), "1")
        self.assertNotIn("q", self.fetched[0])

    def test_young_copies_are_left_alone(self):
        scraper = self._scraper()
        scraper.search("", categories=[2000])
        self.fetched.clear()
        self.assertEqual(scraper.refresh_feeds(max_age=600), 0)
        self.assertEqual(self.fetched, [])

    def test_default_feed_without_history_keeps_clearance_warm(self):
        scraper = self._scraper()
        self.assertEqual(scraper.refresh_feeds(max_age=0), 1)
        self.assertEqual(self.fetched[0].get("cat"), "2")
        # The background refresh itself is not a request to keep alive.
        self.assertEqual(scraper._feeds, {})

    def test_feeds_nobody_asked_for_in_a_while_are_dropped(self):
        scraper = self._scraper()
        scraper.search("", categories=[2000])
        for key, (path, params, _last) in list(scraper._feeds.items()):
            scraper._feeds[key] = (path, params, time.time() - 10_000)
        self.fetched.clear()
        scraper.refresh_feeds(max_age=0, keep_for=3600)
        # Falls back to the default TV feed, not the forgotten movie feed.
        self.assertEqual([p.get("cat") for p in self.fetched], ["2"])


class MagnetTimeBudgetTest(unittest.TestCase):
    def test_slow_lookups_do_not_block_past_budget(self):
        import time as _time

        scraper = ExtToScraper(
            SitePool(["https://extto.com"]),
            magnet_workers=4,
            magnet_time_budget=0.3,
        )
        client = scraper.pool.active
        client.remember_tokens(
            '<meta name="csrf-token" content="abc123">'
            "<script>window.searchPageToken = 'deadbeef';</script>"
        )

        def slow_post(path, data):
            _time.sleep(1.0)
            return {"success": True, "hash": "a" * 40}

        client.post_json = slow_post  # type: ignore[method-assign]
        items = [
            {"torrent_id": i, "title": f"t{i}", "magnet_url": "", "download_url": "", "infohash": ""}
            for i in range(1, 5)
        ]
        started = _time.time()
        scraper._enrich_with_magnets(items, client)
        elapsed = _time.time() - started
        self.assertLess(elapsed, 0.9, f"enrichment blocked for {elapsed:.2f}s")
        self.assertTrue(all(not i["magnet_url"] for i in items))
        # The workers finish in the background and warm the cache for grabs.
        _time.sleep(1.2)
        self.assertTrue(scraper._magnet_cache.get(1))


class MagnetAutoModeTest(unittest.TestCase):
    def test_auto_mode_skips_lookups_once_transport_leaves_direct(self):
        scraper = ExtToScraper(SitePool(["https://extto.com"]), magnet_workers=4)
        client = scraper.pool.active
        client.remember_tokens(
            '<meta name="csrf-token" content="abc123">'
            "<script>window.searchPageToken = 'deadbeef';</script>"
        )
        # Simulate a challenge that pushed the host onto FlareSolverr.
        client._direct_blocked_until = float("inf")
        calls = []
        client.post_json = lambda path, data: calls.append(path) or {"success": True, "hash": "a" * 40}  # type: ignore[method-assign]
        items = [
            {"torrent_id": i, "title": f"t{i}", "magnet_url": "", "download_url": "", "infohash": ""}
            for i in range(1, 5)
        ]
        scraper._enrich_with_magnets(items, client)
        self.assertEqual(calls, [])
        self.assertTrue(all(not i["magnet_url"] for i in items))


class FlareSolverrIdleSessionTest(unittest.TestCase):
    def test_idle_session_is_destroyed(self):
        import time as _time

        client = FlareSolverrClient("http://fs.test:8191", session_idle=0.2, reaper_interval=0.05, backend="flaresolverr")
        posted = []

        def fake_post(payload):
            posted.append(payload["cmd"])
            if payload["cmd"] == "sessions.create":
                return {"status": "ok", "session": "s1"}
            return {"status": "ok"}

        client._post = fake_post  # type: ignore[method-assign]
        client.create_session()
        self.assertEqual(client.session_id, "s1")
        _time.sleep(0.6)
        self.assertIsNone(client.session_id)
        self.assertIn("sessions.destroy", posted)
        client.close()

    def test_session_in_use_is_kept(self):
        import time as _time

        client = FlareSolverrClient("http://fs.test:8191", session_idle=0.2, reaper_interval=0.05, backend="flaresolverr")
        client._post = lambda payload: {"status": "ok", "session": "s1"}  # type: ignore[method-assign]
        client.create_session()
        for _ in range(4):
            _time.sleep(0.1)
            client.touch()
        self.assertEqual(client.session_id, "s1")
        client.close()


class TorznabImdbAttrTest(unittest.TestCase):
    def test_imdb_search_results_carry_the_imdb_id(self):
        import xml.etree.ElementTree as ET
        from app.torznab import build_search_response

        item = {"title": "Dune Part Two 2024 1080p", "guid": "https://extto.com/x-1/", "size": 1}
        root = ET.fromstring(build_search_response([item], imdbid="tt15239678"))
        attrs = {
            a.get("name"): a.get("value")
            for a in root.iter("{http://torznab.com/schemas/2015/feed}attr")
        }
        self.assertEqual(attrs["imdb"], "15239678")
        self.assertEqual(attrs["imdbid"], "tt15239678")

    def test_keyword_results_carry_no_imdb_id(self):
        from app.torznab import build_search_response

        xml = build_search_response([{"title": "x", "guid": "g"}])
        self.assertNotIn('name="imdb', xml)


class ImdbIdNormalisationTest(unittest.TestCase):
    def test_radarr_and_sonarr_forms(self):
        from app.main import _normalise_imdbid

        self.assertEqual(_normalise_imdbid("tt0111161"), "tt0111161")
        self.assertEqual(_normalise_imdbid("0111161"), "tt0111161")  # Radarr: no "tt"
        self.assertEqual(_normalise_imdbid("111161"), "tt0111161")
        self.assertEqual(_normalise_imdbid("tt15239678"), "tt15239678")
        self.assertIsNone(_normalise_imdbid(""))
        self.assertIsNone(_normalise_imdbid(None))


if __name__ == "__main__":
    unittest.main()
