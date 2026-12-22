import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("DB_URL", "sqlite:///:memory:")

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import build_data
from app.database import Base
from app.models import Beer, Price
from app.scrapers.ol2go import scrape_ol2go
from generate_beer_pages import render_unavailable_page


class ShopOutageTests(unittest.TestCase):
    def test_partial_ol2go_scrape_raises_after_http_error(self):
        first = Mock(status_code=200, headers={"X-WP-TotalPages": "2"})
        first.json.return_value = [{"name": "Sample", "is_in_stock": False}] * 100
        refused = Mock(status_code=454)
        with patch("app.scrapers.ol2go.requests.get", side_effect=[first, refused]):
            with self.assertRaisesRegex(RuntimeError, r"Side 2: HTTP 454"):
                scrape_ol2go()

    def test_fresh_results_exclude_unavailable_shop_without_losing_its_db_prices(self):
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        try:
            with Session(engine) as db:
                db.add_all([
                    Beer(id=1, name="Sample IPA", normalized_name="sample ipa", slug="sample-ipa"),
                    Beer(id=2, name="Only Porter", normalized_name="only porter", slug="only-porter"),
                ])
                db.add_all([
                    Price(beer_id=1, shop_name="ØL2GO", price_dkk=15, discount_pct=50,
                          url="https://ol2go.dk/a"),
                    Price(beer_id=1, shop_name="Beer Me", price_dkk=25, discount_pct=0,
                          url="https://beerme.dk/a"),
                    Price(beer_id=2, shop_name="ØL2GO", price_dkk=18, discount_pct=0,
                          url="https://ol2go.dk/b"),
                ])
                db.commit()

                beers = build_data.build_beer_list_from_db(db, unavailable_shops={"ØL2GO"})
                self.assertEqual(len(beers), 1)
                self.assertEqual(beers[0]["cheapest_price"], 25)
                self.assertEqual(beers[0]["max_discount_pct"], 0)
                self.assertEqual(beers[0]["shop"], "Beer Me")
                self.assertEqual(db.query(Price).count(), 3)
                with tempfile.TemporaryDirectory() as temp:
                    snapshot = Path(temp, "data.json")
                    snapshot.write_text(json.dumps({"beers": [
                        {"slug": "sample-ipa", "name": "Sample IPA", "prices": [{"shop_name": "ØL2GO"}]},
                        {"slug": "only-porter", "name": "Only Porter", "prices": [{"shop_name": "ØL2GO"}]},
                    ]}), encoding="utf-8")
                    pages = build_data.unavailable_product_pages(beers, {"ØL2GO"}, snapshot)
                self.assertEqual(pages, [{"slug": "only-porter", "name": "Only Porter"}])
                page = render_unavailable_page(pages[0]["name"])
                self.assertIn("ingen aktuelle priser", page)
                self.assertNotIn("ol2go.dk", page)
                self.assertNotIn("AggregateOffer", page)
        finally:
            engine.dispose()

    def test_missing_required_shop_still_aborts_before_ingest(self):
        result = ([{"name": "Sample"}], {"Beer Me": 1, "Brygshoppen": 0}, {}, {})
        with patch.object(build_data, "get_shopify_names", return_value=[]), \
             patch.object(build_data, "run_all_scrapers", return_value=result), \
             patch.object(build_data, "build_session") as open_session:
            with self.assertRaises(SystemExit) as caught:
                build_data.main()
        self.assertEqual(caught.exception.code, 1)
        open_session.assert_not_called()


if __name__ == "__main__":
    unittest.main()
