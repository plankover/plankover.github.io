import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import collector
from collector import build_data_payload, build_active, cache_coords, fetch_updates, polling_timeout, resolve_event_coords, apply_admin_overrides, check_public_message, check_public_history_deletions, public_history_check_due
from parser import parse_message



class PublicMessageDeletionCheckTests(unittest.TestCase):
    def feed(self, *ids):
        posts = "".join(
            f'<div class="tgme_widget_message_wrap" data-post="PlanKoverTDay/{mid}"></div>'
            for mid in ids
        )
        return f'<html><body><div class="tgme_channel_history">{posts}</div></body></html>'

    def test_existing_post_is_present(self):
        seen = {}
        def fetch(url):
            seen["url"] = url
            return 200, self.feed(123, 122, 121)

        self.assertEqual(check_public_message("PlanKoverTDay", 123, fetch), "present")
        self.assertIn("before=124", seen["url"])

    def test_missing_post_is_confirmed_only_when_older_posts_are_visible(self):
        self.assertEqual(
            check_public_message(
                "@PlanKoverTDay", 123,
                lambda url: (200, self.feed(122, 121, 120)),
            ),
            "missing",
        )

    def test_empty_or_unavailable_preview_is_inconclusive(self):
        self.assertEqual(check_public_message("PlanKoverTDay", 123, lambda url: (200, "<html></html>")), "unknown")
        self.assertEqual(check_public_message("PlanKoverTDay", 123, lambda url: (503, self.feed(122))), "unknown")
        self.assertEqual(check_public_message("PlanKoverTDay", 123, lambda url: (_ for _ in ()).throw(TimeoutError())), "unknown")

    def test_ignored_before_cursor_is_inconclusive(self):
        self.assertEqual(
            check_public_message(
                "PlanKoverTDay", 123,
                lambda url: (200, self.feed(130, 129, 128)),
            ),
            "unknown",
        )

    def test_only_confirmed_missing_active_source_is_removed(self):
        history = [
            {"messageId": 123, "text": "deleted"},
            {"messageId": 124, "text": "still here"},
        ]
        active = [
            {"sourceUrl": "https://t.me/PlanKoverTDay/123"},
            {"sourceUrl": "https://t.me/PlanKoverTDay/124"},
        ]

        def check(channel, message_id):
            return "missing" if message_id == 123 else "unknown"

        kept, deleted, checked, unknown = check_public_history_deletions(
            history, active, "PlanKoverTDay", checker=check
        )
        self.assertEqual([item["messageId"] for item in kept], [124])
        self.assertEqual(deleted, [123])
        self.assertEqual(checked, 2)
        self.assertEqual(unknown, 1)


class PublicHistoryCheckScheduleTests(unittest.TestCase):
    def test_missing_previous_check_runs_immediately(self):
        self.assertTrue(public_history_check_due({}, "2026-12-27T12:00:00+00:00"))

    def test_check_is_skipped_inside_fifteen_minute_window(self):
        state = {"lastPublicHistoryCheckAt": "2026-12-27T11:50:00+00:00"}
        self.assertFalse(public_history_check_due(state, "2026-12-27T12:04:59+00:00"))

    def test_check_runs_after_fifteen_minutes(self):
        state = {"lastPublicHistoryCheckAt": "2026-12-27T11:50:00+00:00"}
        self.assertTrue(public_history_check_due(state, "2026-12-27T12:05:00+00:00"))

    def test_invalid_previous_timestamp_runs_safely(self):
        state = {"lastPublicHistoryCheckAt": "not-a-date"}
        self.assertTrue(public_history_check_due(state, "2026-12-27T12:00:00+00:00"))


class TelegramUpdateMarkerTests(unittest.TestCase):
    def test_update_marker_parses_new_yellow_status_and_target(self):
        events = parse_message("🔄 🟡 Казань / 25 км азимуты 40-120", "2026-12-02T10:00:00+00:00")
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["action"], "UPDATE")
        self.assertEqual(event["name"], "Казань")
        self.assertEqual(event["type"], "partial")
        self.assertEqual(event["radiusKm"], 25)
        self.assertEqual(event["sector"]["startAzimuth"], 40)
        self.assertEqual(event["sector"]["endAzimuth"], 120)

    def test_update_marker_without_color_keeps_status_implicit(self):
        events = parse_message("🔄 Казань / 30 км", "2026-12-02T10:00:00+00:00")
        self.assertEqual(events[0]["action"], "UPDATE")
        self.assertIsNone(events[0].get("type"))
        self.assertEqual(events[0]["radiusKm"], 30)

    def test_update_replaces_radius_status_and_sector(self):
        history = [
            {"timestamp": "2026-12-02T09:00:00+00:00", "events": [{
                "id": "old", "action": "ADD", "name": "Казань", "icao": None,
                "kind": "city", "type": "partial", "radiusKm": 20,
                "sector": {"radiusKm": 20, "startAzimuth": 30, "endAzimuth": 90},
            }]},
            {"timestamp": "2026-12-02T10:00:00+00:00", "events": [{
                "id": "new", "action": "UPDATE", "name": "Казань", "icao": None,
                "kind": "city", "type": "full", "radiusKm": 35, "sector": None,
            }]},
        ]
        active, _ = build_active(history)
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["id"], "new")
        self.assertEqual(active[0]["type"], "full")
        self.assertEqual(active[0]["radiusKm"], 35)
        self.assertIsNone(active[0].get("sector"))

    def test_update_without_icao_matches_existing_airport_by_name(self):
        history = [
            {"timestamp": "2026-12-02T09:00:00+00:00", "events": [{
                "id": "old", "action": "ADD", "name": "Казань", "icao": "UWKD",
                "kind": "airport", "type": "full", "radiusKm": 20,
            }]},
            {"timestamp": "2026-12-02T10:00:00+00:00", "events": [{
                "id": "new", "action": "UPDATE", "name": "Казань", "icao": None,
                "kind": "city", "type": "partial", "radiusKm": 15,
            }]},
        ]
        active, _ = build_active(history)
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["id"], "new")
        self.assertEqual(active[0]["icao"], "UWKD")
        self.assertEqual(active[0]["kind"], "airport")
        self.assertEqual(active[0]["type"], "partial")

    def test_green_removal_clears_updated_restriction(self):
        history = [
            {"timestamp": "2026-12-02T09:00:00+00:00", "events": [{
                "id": "old", "action": "ADD", "name": "Казань", "icao": None,
                "kind": "city", "type": "full", "radiusKm": 20,
            }]},
            {"timestamp": "2026-12-02T10:00:00+00:00", "events": [{
                "id": "update", "action": "UPDATE", "name": "Казань", "icao": None,
                "kind": "city", "type": "partial", "radiusKm": 15,
            }]},
            {"timestamp": "2026-12-02T11:00:00+00:00", "events": [{
                "id": "remove", "action": "REMOVE", "name": "Казань", "icao": None,
                "kind": "city",
            }]},
        ]
        active, _ = build_active(history)
        self.assertEqual(active, [])

    def test_update_without_status_keeps_previous_status(self):
        history = [
            {"timestamp": "2026-12-02T09:00:00+00:00", "events": [{
                "id": "old", "action": "ADD", "name": "Казань", "icao": None,
                "kind": "city", "type": "partial", "radiusKm": 20,
                "sector": {"radiusKm": 20, "startAzimuth": 30, "endAzimuth": 90},
            }]},
            {"timestamp": "2026-12-02T10:00:00+00:00", "events": [{
                "id": "new", "action": "UPDATE", "name": "Казань", "icao": None,
                "kind": "city", "radiusKm": 35,
            }]},
        ]
        active, _ = build_active(history)
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["type"], "partial")
        self.assertEqual(active[0]["radiusKm"], 35)
        self.assertEqual(active[0]["sector"]["startAzimuth"], 30)


class DataPayloadTests(unittest.TestCase):
    def test_unchanged_map_preserves_timestamp(self):
        existing = {
            "updatedAt": "2026-10-24T12:00:00+00:00",
            "source": "@PlanKoverTDay",
            "restrictions": [
                {"name": "Сочи", "icao": "URSS", "lat": 43.4, "lon": 39.9}
            ],
        }
        current_restrictions = [
            {"lon": 39.9, "lat": 43.4, "icao": "URSS", "name": "Сочи"}
        ]
        result = build_data_payload(
            existing, current_restrictions, "@PlanKoverTDay",
            "2026-10-24T12:05:00+00:00",
        )
        self.assertEqual(result, existing)

    def test_changed_map_updates_timestamp(self):
        existing = {
            "updatedAt": "2026-10-24T12:00:00+00:00",
            "source": "@PlanKoverTDay",
            "restrictions": [{"name": "Сочи", "icao": "URSS"}],
        }
        current_restrictions = [
            {"name": "Казань", "icao": "UWKD"}
        ]
        result = build_data_payload(
            existing, current_restrictions, "@PlanKoverTDay",
            "2026-10-24T12:05:00+00:00",
        )
        self.assertEqual(result["updatedAt"], "2026-10-24T12:05:00+00:00")
        self.assertEqual(result["restrictions"], current_restrictions)




class AdminOverrideTests(unittest.TestCase):
    def test_remove_by_icao_and_update_by_id(self):
        public = [
            {"id": "a1", "name": "Шереметьево", "icao": "UUEE", "type": "full"},
            {"id": "b2", "name": "Сочи", "icao": "URSS", "type": "full"},
        ]
        overrides = {"items": [
            {"id": "r1", "action": "remove", "target": {"icao": "UUEE"}},
            {"id": "u1", "action": "update", "target": {"id": "b2"}, "patch": {"type": "partial", "radiusKm": 15}},
        ]}
        with patch("collector.read", return_value=overrides):
            result = apply_admin_overrides(public, {})
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["id"], "b2")
        self.assertEqual(result[0]["type"], "partial")
        self.assertEqual(result[0]["radiusKm"], 15)

    def test_manual_add_is_persistent_and_tagged(self):
        overrides = {"items": [{
            "id": "manual-1", "action": "add",
            "event": {"name": "Тестовый объект", "type": "partial", "kind": "city", "lat": 54.5, "lon": 38.1}
        }]}
        with patch("collector.read", return_value=overrides):
            result = apply_admin_overrides([], {})
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["id"], "manual-1")
        self.assertEqual(result[0]["source"], "admin")
        self.assertEqual((result[0]["lat"], result[0]["lon"]), (54.5, 38.1))

class AffectedAirportCoordinateTests(unittest.TestCase):
    def test_resolves_coordinates_for_restriction_and_each_affected_airport(self):
        event = {
            "name": "Москва",
            "icao": None,
            "affectedAirports": [
                {"name": "Внуково", "icao": "UUWW", "kind": "airport"},
                {"name": "Домодедово", "icao": "UUDD", "kind": "airport"},
            ],
        }
        city = {"lat": 55.75, "lon": 37.62}
        vnukovo = {"lat": 55.59, "lon": 37.26}
        domodedovo = {"lat": 55.41, "lon": 37.91}

        with patch("collector.cache_coords", side_effect=[city, vnukovo, domodedovo]):
            result = resolve_event_coords(event, {})

        self.assertEqual((result["lat"], result["lon"]), (55.75, 37.62))
        self.assertEqual(
            [(a["lat"], a["lon"]) for a in result["affectedAirports"]],
            [(55.59, 37.26), (55.41, 37.91)],
        )


class CuratedCoordinateTests(unittest.TestCase):
    def test_curated_novoselovka_overrides_wrong_cached_match(self):
        cache = {"place:новоселовка": {"lat": 52.084183, "lon": 36.882427}}
        with patch("collector.write") as write_mock:
            coords = cache_coords("Новоселовка", None, cache)

        self.assertEqual(coords, {"lat": 51.9489, "lon": 44.2678})
        self.assertEqual(cache["place:новоселовка"], coords)
        write_mock.assert_called_once()

    def test_curated_gelendzhik_airport_overrides_wrong_icao_cache(self):
        cache = {"icao:URKG": {"lat": 44.5286101, "lon": 38.4217926}}
        with patch("collector.write") as write_mock:
            coords = cache_coords("Геленджик", "URKG", cache, airport=True)

        self.assertEqual(coords, {"lat": 44.58209, "lon": 38.01248})
        self.assertEqual(cache["icao:URKG"], coords)
        write_mock.assert_called_once()


class TelegramLongPollingTests(unittest.TestCase):
    def test_fetch_updates_uses_configured_timeout(self):
        with patch.dict(os.environ, {"TELEGRAM_LONG_POLL_TIMEOUT_SECONDS": "20"}):
            with patch("collector.api", return_value=[]) as api_mock:
                messages, new_offset = fetch_updates(12)

        self.assertEqual(messages, [])
        self.assertEqual(new_offset, 12)
        method, params = api_mock.call_args.args
        self.assertEqual(method, "getUpdates")
        self.assertEqual(params["offset"], 13)
        self.assertEqual(params["timeout"], 20)

    def test_timeout_is_capped_below_http_timeout(self):
        with patch.dict(os.environ, {"TELEGRAM_LONG_POLL_TIMEOUT_SECONDS": "99"}):
            self.assertEqual(polling_timeout(), 25)

    def test_invalid_timeout_falls_back_to_short_poll(self):
        with patch.dict(os.environ, {"TELEGRAM_LONG_POLL_TIMEOUT_SECONDS": "invalid"}):
            self.assertEqual(polling_timeout(), 0)


if __name__ == "__main__":
    unittest.main()
