"""Vercel entry point for the read-only dashboard."""
import logging
from functools import lru_cache
from http import HTTPStatus

from dashboard import dashboard_response, error_response
from feeds import StockHistory, stock_shards


@lru_cache(maxsize=1)
def market_history():
    return StockHistory(stock_shards())


def app(environ, start_response):
    method = environ.get("REQUEST_METHOD", "GET")
    if method not in ("GET", "HEAD"):
        result = error_response(405)
    else:
        try:
            history = market_history()
        except ValueError:
            logging.error("Invalid STOCK_ML_PROJECTS_JSON configuration.")
            history = None
        target = environ.get("PATH_INFO", "/")
        query = environ.get("QUERY_STRING", "")
        if query:
            target += "?" + query
        result = dashboard_response(target, history=history)
    status, headers, body = result
    start_response(f"{status} {HTTPStatus(status).phrase}", headers)
    return [b"" if method == "HEAD" else body]
