"""Read-only ChannelAdvisor Orders API client -- replaces polling the
Orders Last 1 hour*.csv / Orders Last 4 hours*.csv exports.

Confirmed this session (real field-level diff, zero mismatches) that those
CSV exports ARE ChannelAdvisor scheduled exports for profile
CA_UK_PROFILE_ID -- every row in both had ShippingStatus=Unshipped, and
order dates ranged well past the nominal "1 hour"/"4 hours" (a file
generated at 11:00 held orders from 09:03), so this is really "currently-
Unshipped order backlog," not a strict rolling time slice. fetch_recent_
order_rows() reproduces that directly against the API: CreatedDateUtc in
the trailing window + ShippingStatus eq 'Unshipped'.

GET-only, per CLAUDE.md's hard rule -- the only POST here is the OAuth
token exchange itself (an auth handshake, not a ChannelAdvisor data
mutation), never a call against the Orders endpoint.

No incremental watermark: every call re-queries its own full window,
ending at the last completed hour boundary rather than the exact instant
the scheduler happened to fire (so a 13:40 run reports 12:00-13:00 for the
1h window, not "13:40 minus 60 minutes") -- this reads as a clean hourly
slot instead of a realtime-but-arbitrary cutoff. A late/skipped scheduled
run is self-healing as long as the next run happens before the window
rolls past it (run_sales_alerts.py runs every 40 min; the 1h/4h windows
give 20/200 minutes of margin against the boundary moving). What this does
NOT cover is a multi-hour ChannelAdvisor/scheduler outage -- that
pre-existing limitation (same under the old CSV export) is caught by
activity_log/daily_summary's "did the scheduler run at all" visibility,
not backfilled here.
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from dotenv import load_dotenv

MAX_TRANSIENT_RETRIES = 4  # network-level failures only (timeouts, connection resets)
MAX_RATE_LIMIT_RETRIES = 5
_RETRYABLE_EXCEPTIONS = (httpx.TimeoutException, httpx.ConnectError, httpx.ReadError)

PAGE_SIZE = 100


def _config() -> dict[str, str]:
    load_dotenv(override=True)
    values = {
        "application_id": os.getenv("CA_UK_APPLICATION_ID", "").strip(),
        "shared_secret": os.getenv("CA_UK_SHARED_SECRET", "").strip(),
        "refresh_token": os.getenv("CA_UK_REFRESH_TOKEN", "").strip(),
        "profile_id": os.getenv("CA_UK_PROFILE_ID", "").strip(),
        "token_url": os.getenv("CA_TOKEN_URL", "").strip(),
        "orders_url": os.getenv("CA_ORDERS_API_URL", "").strip(),
    }
    missing = [key for key, value in values.items() if not value]
    if missing:
        raise RuntimeError(f"Missing ChannelAdvisor config in .env: {', '.join(missing)}")
    return values


def _request_with_retry(client: httpx.Client, method: str, url: str, **kwargs: Any) -> httpx.Response:
    """Exponential-backoff retry for transient network failures only (never-
    got-a-response cases). HTTP status codes (429) are handled by the caller."""
    attempt = 0
    while True:
        try:
            return client.request(method, url, **kwargs)
        except _RETRYABLE_EXCEPTIONS:
            if attempt >= MAX_TRANSIENT_RETRIES:
                raise
            time.sleep(2**attempt)  # 1s, 2s, 4s, 8s
            attempt += 1


def _get_access_token(client: httpx.Client, config: dict[str, str]) -> str:
    response = _request_with_retry(
        client,
        "POST",
        config["token_url"],
        data={
            "grant_type": "refresh_token",
            "client_id": config["application_id"],
            "client_secret": config["shared_secret"],
            "refresh_token": config["refresh_token"],
        },
        timeout=30,
    )
    response.raise_for_status()
    token = response.json().get("access_token")
    if not token:
        raise RuntimeError("ChannelAdvisor OAuth response did not contain an access token.")
    return token


def _get_orders_page(
    client: httpx.Client,
    headers: dict[str, str],
    orders_url: str,
    params: dict[str, Any],
) -> httpx.Response:
    """GET one page of Orders, with exponential + Retry-After-aware backoff on 429.

    Exhausting retries raises (via raise_for_status) rather than returning a
    partial/empty page silently -- a failed page must abort the whole run,
    never be mistaken for "no orders found"."""
    response = _request_with_retry(client, "GET", orders_url, headers=headers, params=params, timeout=60)
    retries = 0
    while response.status_code == 429 and retries < MAX_RATE_LIMIT_RETRIES:
        wait = 2**retries  # 1s, 2s, 4s, 8s, 16s
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                wait = max(wait, float(retry_after))
            except ValueError:
                pass
        time.sleep(wait)
        response = _request_with_retry(client, "GET", orders_url, headers=headers, params=params, timeout=60)
        retries += 1
    response.raise_for_status()
    return response


# Window membership is by ARRIVAL time in ChannelAdvisor (ImportDateUtc), the
# same basis the old "Orders Last 1 Hour" export used. An order is counted in
# the hour it appeared, so a slot is complete the moment its hour ends (no
# lag wait; Amazon's ~55 min import delay no longer matters). Optional
# WINDOW_SETTLE_MINUTES (default 0) delays reading if ever needed.
WINDOW_DATE_FIELD = "ImportDateUtc"
DEFAULT_SETTLE_MINUTES = 0

# Multi-hour (4h) email blocks are offset: 01-05, 05-09, 09-13, 13-17, 17-21, 21-01 (UTC).
BLOCK_OFFSET_HOURS = 1


def settle_minutes() -> int:
    try:
        return max(0, int(os.getenv("WINDOW_SETTLE_MINUTES", DEFAULT_SETTLE_MINUTES)))
    except ValueError:
        return DEFAULT_SETTLE_MINUTES


def window_bounds(window_minutes: int, align_hours: int = 1) -> tuple[datetime, datetime]:
    """(start, end) UTC of the window fetch_recent_order_rows queries: ends at
    the last ``align_hours`` boundary (1 = whole hour; 4 = 4-hour block
    01/05/09/13/17/21, see BLOCK_OFFSET_HOURS) that is at least settle_minutes() old. E.g. with the
    default 0, a run at 13:10 reads 12:00-13:00 and the 4h block 08-12."""
    end = (datetime.now(timezone.utc) - timedelta(minutes=settle_minutes())).replace(
        minute=0, second=0, microsecond=0)
    if align_hours > 1:
        shifted = end - timedelta(hours=BLOCK_OFFSET_HOURS)
        shifted = shifted.replace(hour=shifted.hour // align_hours * align_hours)
        end = shifted + timedelta(hours=BLOCK_OFFSET_HOURS)
    return end - timedelta(minutes=window_minutes), end


def fetch_recent_order_rows(window_minutes: int, *, status: str = "Unshipped", align_hours: int = 1) -> list[dict]:
    """Orders imported (ImportDateUtc) in the window_minutes ending at the last settled
    completed hour boundary (UTC, which is also GB-local since GMT/BST are
    both whole-hour offsets), one row per line item: {order_id,
    supplier_sku, title, quantity, unit_price, channel}. E.g. run at 13:40,
    window_minutes=60 -> 12:00-13:00; window_minutes=240 -> 09:00-13:00 --
    hour-aligned so the report reads as "orders in the 12-1 slot", not
    "orders in the last 60 minutes as of whenever the scheduler happened to
    fire". `title`/`quantity`/`unit_price`/`channel` are display-only extras
    (product name, units sold, per-unit price, sales channel e.g. "Amazon
    UK"/"Temu UK"/"eBay Fixed Price UK") used by the alert emails' product
    breakdown -- threshold counting itself (count_by_sku/count_distinct_
    orders) only ever counts rows, never these, matching the CSV path's
    original behavior (which only read columns A/D).

    CA_UK only (not CA_IRE) -- the live diff this session showed IE-
    shipping orders already appear inside the UK profile's own export, so
    CA_IRE looks unrelated to this tool; revisit if that assumption turns
    out wrong.
    """
    config = _config()
    start, end = window_bounds(window_minutes, align_hours)
    filter_value = (
        f"ProfileID eq {config['profile_id']} and "
        f"{WINDOW_DATE_FIELD} ge {start.isoformat().replace('+00:00', 'Z')} and "
        f"{WINDOW_DATE_FIELD} lt {end.isoformat().replace('+00:00', 'Z')} and "
        f"ShippingStatus eq '{status}'"
    )

    rows: list[dict] = []
    with httpx.Client() as client:
        token = _get_access_token(client, config)
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        skip = 0
        while True:
            response = _get_orders_page(
                client,
                headers,
                config["orders_url"],
                {
                    "$filter": filter_value,
                    "$expand": "Items",
                    "$select": "SiteOrderID,SiteName",
                    "$top": PAGE_SIZE,
                    "$skip": skip,
                },
            )
            page = response.json().get("value", [])
            for order in page:
                order_id = order.get("SiteOrderID")
                channel = order.get("SiteName")
                for item in order.get("Items", []) or []:
                    rows.append({
                        "order_id": order_id,
                        "supplier_sku": item.get("Sku"),
                        "title": item.get("Title"),
                        "quantity": item.get("Quantity") or 1,
                        "unit_price": item.get("UnitPrice") or 0.0,
                        "channel": channel,
                    })
            if len(page) < PAGE_SIZE:
                break
            skip += len(page)
    return rows
