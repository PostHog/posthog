from products.warehouse_sources.sources.plausible.settings import EVENT_SCOPED_METRICS, SESSION_SCOPED_METRICS
from products.warehouse_sources.sources.sdk import CanonicalDescriptions

_DOCS_URL = "https://plausible.io/docs/stats-api"

# Metrics returned by the standard breakdown reports (everything except `goals`).
_STANDARD_METRIC_COLUMNS = {
    "date": "The day the metrics are aggregated over (YYYY-MM-DD), in the site's timezone.",
    "visitors": "Number of unique visitors.",
    "visits": "Number of visits/sessions.",
    "pageviews": "Number of pageview events.",
    "bounce_rate": "Percentage of visits with a single page interaction (0-100).",
    "visit_duration": "Average visit duration in seconds.",
    "events": "Number of events (pageviews plus custom events).",
}

# Entry/exit page breakdowns are session-scoped, so they carry no event-scoped metric columns.
_SESSION_METRIC_COLUMNS = {
    name: description for name, description in _STANDARD_METRIC_COLUMNS.items() if name not in EVENT_SCOPED_METRICS
}

# The page breakdown is event-scoped (it carries `event:hostname`), so it drops the session metrics.
_EVENT_METRIC_COLUMNS = {
    name: description for name, description in _STANDARD_METRIC_COLUMNS.items() if name not in SESSION_SCOPED_METRICS
}

_HOSTNAME_DESCRIPTION = "The hostname the page was served on, so paths on different subdomains stay distinct."

CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    "timeseries": {
        "description": "Site-wide traffic metrics aggregated per day.",
        "docs_url": _DOCS_URL,
        "columns": dict(_STANDARD_METRIC_COLUMNS),
    },
    "sources": {
        "description": "Daily traffic metrics broken down by acquisition source (channel).",
        "docs_url": _DOCS_URL,
        "columns": {**_STANDARD_METRIC_COLUMNS, "source": "The traffic source / channel a visit came from."},
    },
    "referrers": {
        "description": "Daily traffic metrics broken down by full referrer URL.",
        "docs_url": _DOCS_URL,
        "columns": {**_STANDARD_METRIC_COLUMNS, "referrer": "The full referrer URL a visit came from."},
    },
    "utm_sources": {
        "description": "Daily traffic metrics broken down by the utm_source query parameter.",
        "docs_url": _DOCS_URL,
        "columns": {**_STANDARD_METRIC_COLUMNS, "utm_source": "Value of the utm_source query parameter."},
    },
    "utm_mediums": {
        "description": "Daily traffic metrics broken down by the utm_medium query parameter.",
        "docs_url": _DOCS_URL,
        "columns": {**_STANDARD_METRIC_COLUMNS, "utm_medium": "Value of the utm_medium query parameter."},
    },
    "utm_campaigns": {
        "description": "Daily traffic metrics broken down by the utm_campaign query parameter.",
        "docs_url": _DOCS_URL,
        "columns": {**_STANDARD_METRIC_COLUMNS, "utm_campaign": "Value of the utm_campaign query parameter."},
    },
    "utm_terms": {
        "description": "Daily traffic metrics broken down by the utm_term query parameter.",
        "docs_url": _DOCS_URL,
        "columns": {**_STANDARD_METRIC_COLUMNS, "utm_term": "Value of the utm_term query parameter."},
    },
    "utm_contents": {
        "description": "Daily traffic metrics broken down by the utm_content query parameter.",
        "docs_url": _DOCS_URL,
        "columns": {**_STANDARD_METRIC_COLUMNS, "utm_content": "Value of the utm_content query parameter."},
    },
    "channels": {
        "description": "Daily traffic metrics broken down by acquisition channel.",
        "docs_url": _DOCS_URL,
        "columns": {
            **_STANDARD_METRIC_COLUMNS,
            "channel": "The acquisition channel Plausible assigned to the visit, for example Organic Search or Paid Social.",
        },
    },
    "hostnames": {
        "description": "Daily traffic metrics broken down by the hostname events were sent from.",
        "docs_url": _DOCS_URL,
        "columns": {**_EVENT_METRIC_COLUMNS, "hostname": "The hostname the event was sent from."},
    },
    "pages": {
        "description": "Daily traffic metrics broken down by page path and hostname.",
        "docs_url": _DOCS_URL,
        "columns": {
            **_EVENT_METRIC_COLUMNS,
            "page": "The page path of the pageview.",
            "hostname": _HOSTNAME_DESCRIPTION,
        },
    },
    "entry_pages": {
        "description": "Daily traffic metrics broken down by the first page of each visit and its hostname.",
        "docs_url": _DOCS_URL,
        "columns": {
            **_SESSION_METRIC_COLUMNS,
            "entry_page": "The first page path visited in a session.",
            "entry_page_hostname": _HOSTNAME_DESCRIPTION,
        },
    },
    "exit_pages": {
        "description": "Daily traffic metrics broken down by the last page of each visit and its hostname.",
        "docs_url": _DOCS_URL,
        "columns": {
            **_SESSION_METRIC_COLUMNS,
            "exit_page": "The last page path visited in a session.",
            "exit_page_hostname": _HOSTNAME_DESCRIPTION,
        },
    },
    "countries": {
        "description": "Daily traffic metrics broken down by visitor country.",
        "docs_url": _DOCS_URL,
        "columns": {**_STANDARD_METRIC_COLUMNS, "country": "ISO 3166-1 alpha-2 country code of the visitor."},
    },
    "regions": {
        "description": "Daily traffic metrics broken down by visitor region.",
        "docs_url": _DOCS_URL,
        "columns": {**_STANDARD_METRIC_COLUMNS, "region": "ISO 3166-2 region code of the visitor."},
    },
    "cities": {
        "description": "Daily traffic metrics broken down by visitor city.",
        "docs_url": _DOCS_URL,
        "columns": {**_STANDARD_METRIC_COLUMNS, "city": "GeoNames ID of the visitor's city."},
    },
    "browsers": {
        "description": "Daily traffic metrics broken down by browser.",
        "docs_url": _DOCS_URL,
        "columns": {**_STANDARD_METRIC_COLUMNS, "browser": "The visitor's browser."},
    },
    "browser_versions": {
        "description": "Daily traffic metrics broken down by browser and browser version.",
        "docs_url": _DOCS_URL,
        "columns": {
            **_STANDARD_METRIC_COLUMNS,
            "browser": "The visitor's browser.",
            "browser_version": "The version number of the visitor's browser.",
        },
    },
    "operating_systems": {
        "description": "Daily traffic metrics broken down by operating system.",
        "docs_url": _DOCS_URL,
        "columns": {**_STANDARD_METRIC_COLUMNS, "os": "The visitor's operating system."},
    },
    "operating_system_versions": {
        "description": "Daily traffic metrics broken down by operating system and version.",
        "docs_url": _DOCS_URL,
        "columns": {
            **_STANDARD_METRIC_COLUMNS,
            "os": "The visitor's operating system.",
            "os_version": "The version of the visitor's operating system.",
        },
    },
    "devices": {
        "description": "Daily traffic metrics broken down by device type (screen size class).",
        "docs_url": _DOCS_URL,
        "columns": {**_STANDARD_METRIC_COLUMNS, "device": "Device type: Desktop, Mobile, Tablet, or Laptop."},
    },
    "goals": {
        "description": "Daily goal conversions broken down by goal.",
        "docs_url": _DOCS_URL,
        "columns": {
            "date": "The day the metrics are aggregated over (YYYY-MM-DD), in the site's timezone.",
            "goal": "The configured goal name (custom event or pageview goal).",
            "visitors": "Number of unique visitors who converted the goal.",
            "events": "Number of times the goal was converted.",
        },
    },
}
