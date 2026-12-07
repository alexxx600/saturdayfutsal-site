"""Read-only PocketBase client using Python's standard library."""
from __future__ import annotations
import json, os, ssl
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

BASE_URL = os.environ.get("SATURDAY_FUTSAL_PB_URL", "https://api.saturdayfutsal.com").rstrip("/")
TIMEOUT_SECONDS = 20

def _safe_url(url: str) -> str:
    return url.split("?", 1)[0]

def get_json(path: str, params: dict[str, object] | None = None) -> dict:
    query = urlencode(params or {}); url = f"{BASE_URL}{path}{'?' + query if query else ''}"
    try:
        context = ssl.create_default_context()
        with urlopen(Request(url, headers={"Accept": "application/json"}, method="GET"), timeout=TIMEOUT_SECONDS, context=context) as response:
            return json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        raise RuntimeError(f"PocketBase returned HTTP {exc.code} for {_safe_url(url)}") from exc
    except URLError as exc:
        reason = getattr(exc, "reason", exc)
        raise RuntimeError(f"HTTPS connection failed for {_safe_url(url)}: {reason}") from exc
    except TimeoutError as exc:
        raise RuntimeError(f"HTTPS request timed out after {TIMEOUT_SECONDS}s for {_safe_url(url)}") from exc

def health() -> dict: return get_json("/api/health")

def records(collection: str, *, per_page: int = 500, expand: str | None = None) -> list[dict]:
    params = {"page": 1, "perPage": per_page};
    if expand: params["expand"] = expand
    first = get_json(f"/api/collections/{collection}/records", params); items = list(first.get("items", []))
    for page in range(2, int(first.get("totalPages", 1)) + 1):
        params["page"] = page; items.extend(get_json(f"/api/collections/{collection}/records", params).get("items", []))
    return items
