"""Reports must use the browser identity that issued the shared session."""
import importlib
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

import clevertap_concierge_qbr as concierge
import clevertap_june_summary as june
import clevertap_prospects_summary as prospects


class SummaryIdentityTests(unittest.TestCase):
    def setUp(self):
        self.day = "20261209"
        self.counts = {"sent": 12, "delivered": 10, "viewed": 8, "clicked": 3}
        self.environment = patch.dict(os.environ, {"CT_USER_AGENT": "issuing-browser"})
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def request(self, url, **kwargs):
        response = MagicMock()
        accepted = kwargs["headers"]["user-agent"] == "issuing-browser"
        response.status_code = 200 if accepted else 403
        response.json.return_value = (
            {"All": {self.day: self.counts}}
            if accepted else {"success": False, "error": "Session identity mismatch"}
        )
        return response

    def test_journey_summary_counts_with_shared_browser_session(self):
        with patch.object(june.requests, "post", side_effect=self.request):
            result = june.fetch_range_totals(123, self.day, self.day)
        self.assertEqual((result.sent, result.delivered, result.viewed, result.clicked), (12, 10, 8, 3))

    def test_concierge_summary_counts_with_shared_browser_session(self):
        session = MagicMock()
        session.post.side_effect = self.request
        result = concierge.fetch_range_totals(session, 123, self.day, self.day)
        self.assertEqual((result.sent, result.delivered, result.viewed, result.clicked), (12, 10, 8, 3))

    def test_prospect_summary_counts_with_shared_browser_session(self):
        with patch.object(prospects.requests, "post", side_effect=self.request):
            result = prospects.fetch_campaign_stats(123, self.day)
        self.assertIsNotNone(result)
        self.assertEqual({key: result[key] for key in self.counts}, self.counts)

    def test_may_summary_response_with_shared_browser_session(self):
        # The optional standalone May utility imports dotenv; no file config is needed here.
        with patch.dict(sys.modules, {"dotenv": MagicMock()}):
            may = importlib.import_module("clevertap_may_summary")
        session = MagicMock()
        session.post.side_effect = self.request
        response = may.fetch_campaign_response(session, 123)
        self.assertEqual(response.json()["All"][self.day], self.counts)


if __name__ == "__main__":
    unittest.main()
