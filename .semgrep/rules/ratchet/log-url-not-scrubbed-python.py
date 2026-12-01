# Test cases for log-url-not-scrubbed-python.
# ruff: noqa

import logging
from urllib.parse import urlparse

import structlog

from posthog.helpers.url_scrubbing import scrub_url_for_logs

logger = structlog.get_logger(__name__)
std_logger = logging.getLogger(__name__)


def stdlib(url, webhook_url, request, properties):
    # ruleid: log-url-not-scrubbed-python
    std_logger.info("calling %s", url)
    # ruleid: log-url-not-scrubbed-python
    logging.warning("calling %s", webhook_url)
    # ruleid: log-url-not-scrubbed-python
    std_logger.exception(f"failed to call {url}")
    # ruleid: log-url-not-scrubbed-python
    std_logger.info("path %s", request.get_full_path())
    # ruleid: log-url-not-scrubbed-python
    std_logger.info("uri %s", request.build_absolute_uri())
    # ok: log-url-not-scrubbed-python
    std_logger.info("calling %s", scrub_url_for_logs(url))
    # ok: log-url-not-scrubbed-python
    std_logger.info("calling %s", scrub_url_for_logs(request.get_full_path()))
    # ok: log-url-not-scrubbed-python
    std_logger.info(f"failed to call {scrub_url_for_logs(url)}")


def structlog_keywords(self, url, event, properties):
    # ruleid: log-url-not-scrubbed-python
    logger.info("webhook_failed", url=url)
    # ruleid: log-url-not-scrubbed-python
    logger.warning("webhook_failed", target=self.webhook_url)
    # ruleid: log-url-not-scrubbed-python
    self.logger.error("fetch_failed", url=event.url)
    # ruleid: log-url-not-scrubbed-python
    logger.info("pageview", current_url=properties["$current_url"])
    # ruleid: log-url-not-scrubbed-python
    logger.info("pageview", current_url=properties.get("$current_url"))
    # ruleid: log-url-not-scrubbed-python
    logger.bind(url=url)
    # ruleid: log-url-not-scrubbed-python
    structlog.get_logger().info("webhook_failed", url=url)
    # ruleid: log-url-not-scrubbed-python
    logger.info("webhook_failed", detail=f"posting to {url}")
    # ruleid: log-url-not-scrubbed-python
    logger.info("webhook_failed", target=str(url))
    # ok: log-url-not-scrubbed-python
    logger.info("webhook_failed", url=scrub_url_for_logs(url))
    # ok: log-url-not-scrubbed-python
    logger.info("pageview", current_url=scrub_url_for_logs(properties.get("$current_url")))


def not_urls(url, urls, url_count, curl, response, requests, seen, url_scrubbing, scrub_url, safe_url):
    # ok: log-url-not-scrubbed-python
    logger.info("fetched", urls=len(urls), count=url_count)
    # ok: log-url-not-scrubbed-python
    logger.info("fetched", host=urlparse(url).hostname, scheme=urlparse(url).scheme)
    # ruleid: log-url-not-scrubbed-python
    logger.info("fetched", host=urlparse(url).netloc)
    # ok: log-url-not-scrubbed-python
    logger.info("fetched", size=len(url))
    # ok: log-url-not-scrubbed-python
    logger.info("fetched", is_root=url != "/", known=url in seen)
    # ok: log-url-not-scrubbed-python
    logger.info("fetched", url=url_scrubbing.scrub_url_for_logs(url))
    # ruleid: log-url-not-scrubbed-python
    logger.info("fetched", url=scrub_url(url))
    # ruleid: log-url-not-scrubbed-python
    logger.info("fetched", safe=safe_url(url))
    # ruleid: log-url-not-scrubbed-python
    logging.getLogger(__name__).info("calling %s", url)
    # ok: log-url-not-scrubbed-python
    logger.info("fetched", command=curl)
    # ok: log-url-not-scrubbed-python
    logger.info("fetched", status=response.status_code)
    # ok: log-url-not-scrubbed-python
    requests.get(url)
