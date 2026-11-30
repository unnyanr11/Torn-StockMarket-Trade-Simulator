import json
import unittest
from unittest.mock import patch
from wsgiref.util import setup_testing_defaults
from wsgiref.validate import validator

from app import app


class VercelAppTest(unittest.TestCase):
    def request(self, path, query="", method="GET"):
        environ = {}
        setup_testing_defaults(environ)
        environ.update(PATH_INFO=path, QUERY_STRING=query, REQUEST_METHOD=method)
        response = {}

        def start_response(status, headers, exc_info=None):
            response.update(status=status, headers=dict(headers))
            return lambda data: None

        result = validator(app)(environ, start_response)
        try:
            return response, b"".join(result)
        finally:
            result.close()

    def test_entrypoint_serves_page_assets_and_chart(self):
        with patch("app.market_history") as market_history:
            history = market_history.return_value
            history.configured.return_value = True
            history.days.return_value = ["2026-11-30"]
            history.prices.return_value = [{"quote_at": 1795996800, "price": "102.50"}]

            response, body = self.request("/")
            self.assertEqual(response["status"], "200 OK")
            self.assertIn(b"Torn Trade Simulator", body)

            for asset, mime in (("/dashboard.css", "text/css"), ("/dashboard.js", "text/javascript")):
                response, body = self.request(asset)
                self.assertTrue(response["headers"]["Content-Type"].startswith(mime))
                self.assertTrue(body)

            response, body = self.request("/api/dashboard", "stock=18")
            self.assertEqual(response["status"], "200 OK")
            self.assertEqual(json.loads(body)["history"], history.prices.return_value)

            response, body = self.request("/download/chart", "stock=18&date=2026-11-30")
            self.assertEqual(response["status"], "200 OK")
            self.assertIn("torn-chart-PRN", response["headers"]["Content-Disposition"])
            self.assertIn(b"102.50", body)
