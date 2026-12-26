from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import scrape_upcoming as u


class OfficialSources(unittest.TestCase):
    now = datetime(2026, 12, 26, 1, tzinfo=timezone.utc)

    def test_only_us_parses_local_slash_days(self):
        self.assertEqual(u.release("03/04/2027", None, "us"), ("2027-03-04", "day", "03/04/2027"))
        self.assertIsNone(u.release("03/04/2027", None, "jp")[0])
        self.assertEqual(u.release("02/29/2028", None, "us")[0], "2028-02-29")
        with self.assertRaises(u.SourceError):
            u.release("02/29/2027", None, "us")

    def test_merge_with_curated_preserves_display_precision_and_uid(self):
        raw = dict(nsuid="70010000135065", title="Kirby", urlKey="kirby", releaseDateDisplay="03/04/2027",
                   releaseDate="2027-03-04T00:00:00.000Z", eshopDetails=dict(currency="USD", regularPrice=45))
        other = dict(raw, nsuid="70010000135066", title="Next", releaseDateDisplay="2027")
        with patch.object(u, "us_search_rows", return_value=[raw, other, dict(raw, nsuid=None)]), \
                patch.object(u, "us_featured", return_value=[u.us_search_game(raw, self.now)]):
            games, _ = u.scrape_us(None, self.now)
        self.assertEqual(len(games), 2)
        self.assertEqual(games[0]["releaseDate"], "2027-03-04")
        self.assertEqual(games[1]["datePrecision"], "year")
        self.assertIsNone(games[1]["releaseDate"])
        self.assertFalse(u.still_upcoming(games[0], datetime(2027, 3, 4, 12, tzinfo=timezone.utc)))

    def test_exact_jp_edition_and_publisher_only(self):
        game = u.base_game("jp", "nintendo", "Game", "2027", u.JP_LIST, None, publisher="Maker")
        other = dict(game, title="Game Special Edition")
        row = dict(title="Game", maker="Maker", url="../../games/switch2/test/index.html",
                   image="./assets/img/comingsoon/game.webp")
        class Client:
            def json(self, url):
                return {"comingSoon": [row]}
        key = game["key"]
        u.enrich_jp(Client(), [game, other])
        self.assertEqual(game["key"], key)
        self.assertTrue(game["url"].endswith("/test/index.html"))
        self.assertTrue(game["image"].endswith("/game.webp"))
        self.assertIsNone(other["image"])
        self.assertEqual(other["url"], u.JP_LIST)


    def test_truncated_stream_is_retried_without_compression(self):
        from unittest.mock import MagicMock, patch
        from common import Client
        first, second = MagicMock(), MagicMock()
        for response in (first, second):
            response.__enter__.return_value = response
            response.status = 200
        first.headers = {"Content-Length": "80"}
        first.read.return_value = b'{"bad":'
        second.headers = {"Content-Length": "2"}
        second.read.return_value = b"{}"
        with patch("urllib.request.urlopen", side_effect=[first, second]) as calls, patch("time.sleep"):
            self.assertEqual(Client().json("https://www.nintendo.com/"), {})
        self.assertEqual(calls.call_args.args[0].get_header("Accept-encoding"), "identity")
