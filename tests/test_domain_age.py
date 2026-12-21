import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from src.domain_age import (
    DomainLookup,
    age_days,
    domain_from_url,
    extract_domain,
    get_cached_lookup,
    is_shared_hosting,
    load_cache,
    lookup_with_cache,
    parse_creation_date,
    parse_whois_refer,
    rdap_lookup_domain,
    registrable_domain,
    save_cache,
    whois_lookup_domain,
)


class DomainExtractionTests(unittest.TestCase):
    def test_extract_and_registrable_domain(self):
        self.assertEqual(extract_domain("https://www.Example.com:443/a"), "www.example.com")
        self.assertEqual(registrable_domain("www.example.com"), "example.com")
        self.assertEqual(domain_from_url("https://blog.example.co.uk/post"), "example.co.uk")
        self.assertEqual(domain_from_url("https://a.b.example.com.cn/x"), "example.com.cn")
        self.assertEqual(domain_from_url("http://127.0.0.1/x"), "")
        self.assertEqual(domain_from_url("not a url"), "")
        self.assertEqual(domain_from_url("https://localhost/x"), "")

    def test_shared_hosting(self):
        self.assertTrue(is_shared_hosting("foo.github.io"))
        self.assertTrue(is_shared_hosting("my-blog.pages.dev"))
        self.assertFalse(is_shared_hosting("github.com"))
        self.assertFalse(is_shared_hosting("example.com"))


class WhoisParsingTests(unittest.TestCase):
    def test_parse_creation_date_variants(self):
        self.assertEqual(
            parse_creation_date("   Creation Date: 1995-08-14T04:00:00Z\r\n"),
            datetime(1995, 8, 14).date(),
        )
        self.assertEqual(
            parse_creation_date("Created On: 2007-10-09 13:15:00\n"),
            datetime(2007, 10, 9).date(),
        )
        self.assertEqual(
            parse_creation_date("Registration Time: 2012-03-04 12:00:00\n"),
            datetime(2012, 3, 4).date(),
        )
        self.assertEqual(
            parse_creation_date("[Registered Date] 2010/01/02\n"),
            datetime(2010, 1, 2).date(),
        )
        self.assertEqual(
            parse_creation_date("Registered: 05-Mar-2001\n"),
            datetime(2001, 3, 5).date(),
        )

    def test_does_not_use_update_or_expiry_dates(self):
        text = (
            "Updated Date: 2026-12-01T00:00:00Z\n"
            "Registry Expiry Date: 2028-01-01T00:00:00Z\n"
            "Transfer Date: 2020-01-01T00:00:00Z\n"
        )
        self.assertIsNone(parse_creation_date(text))

    def test_parse_refer(self):
        self.assertEqual(parse_whois_refer("% IANA\nrefer: whois.nic.uk\n"), "whois.nic.uk")
        self.assertEqual(
            parse_whois_refer("Registrar WHOIS Server: whois.example-registrar.com\n"),
            "whois.example-registrar.com",
        )
        self.assertEqual(parse_whois_refer("whois: whois.verisign-grs.com/\n"), "whois.verisign-grs.com")

    def test_whois_lookup_uses_registry_then_registrar_and_fallback_tld_server(self):
        calls = []

        def fake_query(server, query, **kwargs):
            calls.append((server, query))
            if server == "whois.iana.org":
                return "refer: registry.test\n"
            if server == "registry.test":
                return "Registrar WHOIS Server: registrar.test\n"
            if server == "registrar.test":
                return "Creation Date: 2001-02-03T00:00:00Z\n"
            raise OSError("unexpected")

        with patch("src.domain_age.whois_query", side_effect=fake_query):
            created = whois_lookup_domain("www.example.com")
        self.assertEqual(created, datetime(2001, 2, 3).date())
        self.assertEqual(
            calls,
            [
                ("whois.iana.org", "com"),
                ("registry.test", "example.com"),
                ("registrar.test", "example.com"),
            ],
        )

    def test_whois_lookup_falls_back_to_whois_nic_tld_when_iana_fails(self):
        calls = []

        def fake_query(server, query, **kwargs):
            calls.append((server, query))
            if server == "whois.iana.org":
                raise OSError("blocked")
            if server == "whois.nic.uk":
                return "Registered on: 1997-01-02\n"
            raise OSError("unexpected")

        with patch("src.domain_age.whois_query", side_effect=fake_query):
            created = whois_lookup_domain("example.co.uk")
        self.assertEqual(created, datetime(1997, 1, 2).date())
        self.assertIn(("whois.nic.uk", "example.co.uk"), calls)

    def test_rdap_lookup_parses_registration_event(self):
        class FakeResponse:
            def raise_for_status(self):
                pass

            def json(self):
                return {
                    "events": [
                        {"eventAction": "last changed", "eventDate": "2020-01-01T00:00:00Z"},
                        {"eventAction": "registration", "eventDate": "1999-05-06T00:00:00Z"},
                    ]
                }

        with patch("requests.get", return_value=FakeResponse()) as get:
            created = rdap_lookup_domain("example.com")
        self.assertEqual(created, datetime(1999, 5, 6).date())
        get.assert_called_once()


class CacheTests(unittest.TestCase):
    def test_cache_roundtrip_and_ttl(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cache.json"
            resolver_calls = []

            def resolver(domain):
                resolver_calls.append(domain)
                return DomainLookup(domain, "ok", "2005-06-07", "whois", "", "2020-01-01T00:00:00Z")

            cache = load_cache(path)
            now = datetime(2020, 1, 2, tzinfo=timezone.utc)
            result, refreshed = lookup_with_cache(
                "example.com", cache, now=now, resolver=resolver
            )
            self.assertTrue(refreshed)
            self.assertEqual(result.created, "2005-06-07")
            save_cache(path, cache)
            reloaded = load_cache(path)
            self.assertEqual(reloaded["domains"]["example.com"]["created"], "2005-06-07")

            again, refreshed = lookup_with_cache(
                "example.com", reloaded, now=now, resolver=resolver
            )
            self.assertFalse(refreshed)
            self.assertEqual(again.created, "2005-06-07")
            self.assertEqual(resolver_calls, ["example.com"])

            # Successful lookups are immutable and never refreshed, even years later.
            later = datetime(2030, 3, 1, tzinfo=timezone.utc)
            _result, refreshed = lookup_with_cache(
                "example.com", reloaded, now=later, resolver=resolver
            )
            self.assertFalse(refreshed)
            self.assertEqual(len(resolver_calls), 1)

    def test_error_entries_retry_after_one_day(self):
        cache = {
            "domains": {
                "broken.example": {
                    "domain": "broken.example",
                    "status": "error",
                    "created": None,
                    "checked_at": "2026-01-01T00:00:00Z",
                }
            }
        }
        calls = []

        def resolver(domain):
            calls.append(domain)
            return DomainLookup(domain, "ok", "2020-01-01", "whois", "", "2026-01-03T00:00:00Z")

        same_day = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
        cached = get_cached_lookup("broken.example", cache, now=same_day)
        self.assertEqual(cached.status, "error")
        later = datetime(2026, 1, 3, tzinfo=timezone.utc)
        result, refreshed = lookup_with_cache(
            "broken.example", cache, now=later, resolver=resolver
        )
        self.assertTrue(refreshed)
        self.assertEqual(result.created, "2020-01-01")
        self.assertEqual(calls, ["broken.example"])

    def test_offline_uses_cache_or_reports_missing(self):
        cache = {
            "domains": {
                "example.com": {
                    "domain": "example.com",
                    "status": "ok",
                    "created": "2000-01-01",
                    "checked_at": "2000-01-02T00:00:00Z",
                }
            }
        }
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        fresh = get_cached_lookup("example.com", cache, now=now)
        self.assertEqual(fresh.created, "2000-01-01")
        result, refreshed = lookup_with_cache(
            "other.com", cache, now=now, offline=True
        )
        self.assertFalse(refreshed)
        self.assertEqual(result.status, "error")
        self.assertIn("offline", result.error)

    def test_age_days(self):
        now = datetime(2026, 12, 22, tzinfo=timezone.utc)
        self.assertEqual(age_days("2000-01-01", now=now), (now.date() - datetime(2000, 1, 1).date()).days)
        self.assertIsNone(age_days(None, now=now))
        self.assertIsNone(age_days("bad", now=now))


if __name__ == "__main__":
    unittest.main()
