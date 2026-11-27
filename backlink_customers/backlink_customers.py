#!/usr/bin/env python3
"""Mine the DataForSEO Backlinks API for likely CUSTOMERS of vertical SaaS vendors.

Premise: if a business's website links to a SaaS vendor's site (a "Staff Login"
link in the footer, an "Athlete Portal" button in the nav, a booking page), that
business is probably a customer of that vendor.

A backlink is EVIDENCE, not proof. Every row is labelled (customer / possible /
noise) and written out so a human can audit the call.

Usage:
    python3 backlink_customers.py --dry-run
    python3 backlink_customers.py --sandbox
    python3 backlink_customers.py --limit 100 --max-rows 100 --vendor ezfacility.com
    python3 backlink_customers.py

Requires DATAFORSEO_LOGIN / DATAFORSEO_PASSWORD in a local .env (gitignored).
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import urlparse

import requests
import yaml
from dotenv import load_dotenv

# --------------------------------------------------------------------------- #
# API configuration
# --------------------------------------------------------------------------- #

PROD_BASE_URL = "https://api.dataforseo.com"
SANDBOX_BASE_URL = "https://sandbox.dataforseo.com"
BACKLINKS_PATH = "/v3/backlinks/backlinks/live"

MAX_ROWS_PER_REQUEST = 1000  # hard API cap
REQUEST_TIMEOUT_SECONDS = 120
MAX_ATTEMPTS = 3  # total tries per request (1 + 2 retries)
RETRY_BACKOFF_SECONDS = 3.0  # multiplied by attempt number
POLITE_DELAY_SECONDS = 1.0  # between pages, to be a good citizen
SUCCESS_STATUS_CODE = 20000

# --------------------------------------------------------------------------- #
# Classification constants -- TUNE THESE
#
# All matching is case-insensitive. Add/remove entries freely; nothing below
# is load-bearing for the code's structure.
# --------------------------------------------------------------------------- #

# Anchor / alt text that strongly suggests the linking site is a USER of the
# vendor's product: they are sending their own staff or customers into it.
CUSTOMER_ANCHOR_KEYWORDS: tuple[str, ...] = (
    "login",
    "log in",
    "staff login",
    "member login",
    "client login",
    "sign in",
    "signin",
    "sign-in",
    "portal",
    "athlete portal",
    "member portal",
    "client portal",
    "parent portal",
    "book",
    "booking",
    "book now",
    "schedule",
    "scheduling",
    "register",
    "registration",
    "sign up",
    "signup",
    "membership",
    "member",
    "my account",
    "account",
    "reserve",
    "reservations",
)

# Substrings in the destination URL (path or subdomain) that suggest a
# customer-specific entry point rather than marketing content.
CUSTOMER_URL_HINTS: tuple[str, ...] = (
    "login",
    "log-in",
    "portal",
    "signin",
    "sign-in",
    "book",
    "schedule",
    "register",
    "account",
    "member",
    "reserve",
)

# semantic_location values that mean "site-wide link on the business's own
# template" -- i.e. the business wired the vendor into its own chrome.
NAV_SEMANTIC_LOCATIONS: frozenset[str] = frozenset(
    {"nav", "navigation", "header", "footer", "menu", "sidebar"}
)

# Words that, when they appear in a page title ALONGSIDE the vendor's brand
# keyword, mark the page as a login-aggregator / SEO-farm page.
LOGIN_TITLE_WORDS: tuple[str, ...] = (
    "login",
    "log in",
    "logins",
    "sign in",
    "signin",
    "sign-in",
    "portal",
    "log-in",
)

# Login-aggregator / scraped-SEO-spam domains. These exist only to rank for
# "<brand> login" and never represent a real customer.
AGGREGATOR_BLOCKLIST: frozenset[str] = frozenset(
    {
        "loginslink.com",
        "loginsgit.com",
        "login-db.com",
        "loginid.co",
        "logindrive.com",
        "loginnote.com",
        "logines.net",
        "loginask.com",
        "logins-db.com",
        "signin-link.com",
        "portal-db.com",
        "waterwaysmagazine.com",
    }
)

# Directories, review sites, social networks, press-release wires and generic
# blogging platforms. They link to everyone; they buy from no one.
DIRECTORY_BLOCKLIST: frozenset[str] = frozenset(
    {
        # software directories / review sites
        "capterra.com",
        "g2.com",
        "g2crowd.com",
        "getapp.com",
        "softwareadvice.com",
        "softwaresuggest.com",
        "trustradius.com",
        "trustpilot.com",
        "sourceforge.net",
        "slashdot.org",
        "saasworthy.com",
        "goodfirms.co",
        "financesonline.com",
        "crozdesk.com",
        "alternativeto.net",
        # company data / business directories
        "crunchbase.com",
        "owler.com",
        "zoominfo.com",
        "bbb.org",
        "yelp.com",
        "yellowpages.com",
        "manta.com",
        "indeed.com",
        "glassdoor.com",
        # social
        "linkedin.com",
        "facebook.com",
        "twitter.com",
        "x.com",
        "youtube.com",
        "instagram.com",
        "pinterest.com",
        "reddit.com",
        "tiktok.com",
        "vimeo.com",
        # reference / press / generic publishing
        "wikipedia.org",
        "wikidata.org",
        "prnewswire.com",
        "businesswire.com",
        "globenewswire.com",
        "einpresswire.com",
        "medium.com",
        "wordpress.com",
        "blogspot.com",
        "tumblr.com",
        "substack.com",
        "weebly.com",
        "wixsite.com",
        "github.com",
        "archive.org",
    }
)

# DataForSEO's own 0-100 spam score. Anything above this is dropped as noise.
SPAM_SCORE_THRESHOLD = 60

LABEL_CUSTOMER = "customer"
LABEL_POSSIBLE = "possible"
LABEL_NOISE = "noise"

# Strength ordering used when deduping a domain that produced several rows.
LABEL_RANK: dict[str, int] = {LABEL_NOISE: 0, LABEL_POSSIBLE: 1, LABEL_CUSTOMER: 2}

CSV_COLUMNS: tuple[str, ...] = (
    "vendor_name",
    "vendor_domain",
    "customer_domain",
    "label",
    "url_from",
    "url_to",
    "anchor",
    "page_from_title",
    "dofollow",
    "first_seen",
    "last_seen",
    "domain_from_rank",
)


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #


def lower(value: Any) -> str:
    """Coerce any field (possibly None / non-str) to a lowercase string."""
    if value is None:
        return ""
    return str(value).strip().lower()


def strip_www(domain: str) -> str:
    """ "www.example.com" -> "example.com" (leaves other subdomains alone)."""
    return domain[4:] if domain.startswith("www.") else domain


def registrable_domain(domain: str) -> str:
    """Best-effort registrable domain.

    No PSL dependency (stdlib + requests only), so this is a heuristic: for
    multi-part public suffixes (co.uk, com.au, co.nz, ...) keep three labels,
    otherwise keep two.
    """
    host = strip_www(lower(domain))
    parts = [p for p in host.split(".") if p]
    if len(parts) <= 2:
        return ".".join(parts)
    second_level = {"co", "com", "org", "net", "gov", "edu", "ac", "me"}
    if parts[-2] in second_level and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def url_host(url: str) -> str:
    try:
        return lower(urlparse(url).netloc).split(":")[0]
    except (ValueError, AttributeError):
        return ""


def contains_any(haystack: str, needles: Iterable[str]) -> Optional[str]:
    """Return the first needle found in haystack, else None.

    Plain substring match. Correct for URLs, where there are no word
    boundaries to speak of ("/customerlogin.aspx" should match "login").
    For human-readable text use contains_any_word() instead.
    """
    for needle in needles:
        if needle and needle in haystack:
            return needle
    return None


@lru_cache(maxsize=None)
def _word_pattern(needle: str) -> "re.Pattern[str]":
    """Compile a word-boundary matcher for one keyword (cached)."""
    return re.compile(r"(?<!\w)" + re.escape(needle) + r"(?!\w)")


def contains_any_word(haystack: str, needles: Iterable[str]) -> Optional[str]:
    """Return the first needle present in haystack as a whole word, else None.

    Used for anchor and alt text, which is free prose. A plain substring test
    mislabels common words: "book" fires on "Facebook", "Handbook" and
    "bookkeeping"; "member" fires on "remember"; "account" fires on
    "accountant". Each of those would be a false 'customer' row, so anchors
    must match on word boundaries. Trailing plurals/inflections are tolerated
    via the keyword list itself (e.g. both "member" and "membership" are
    listed), not by loosening the boundary.
    """
    for needle in needles:
        if needle and _word_pattern(needle).search(haystack):
            return needle
    return None


def as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes"}
    return bool(value)


# --------------------------------------------------------------------------- #
# Classification
# --------------------------------------------------------------------------- #


def classify(
    item: dict[str, Any], vendor_domain: str, brand_keyword: str
) -> tuple[str, str]:
    """Label a single backlink item.

    Returns (label, reason) where label is one of customer / possible / noise.
    Rules are evaluated NOISE-FIRST: a row that trips any noise rule never
    reaches the customer rules.
    """
    vendor_domain = registrable_domain(vendor_domain)
    brand = lower(brand_keyword)

    domain_from = strip_www(lower(item.get("domain_from")))
    reg_from = registrable_domain(domain_from)
    url_from = lower(item.get("url_from"))
    url_to = lower(item.get("url_to"))
    anchor = lower(item.get("anchor"))
    alt = lower(item.get("alt"))
    title = lower(item.get("page_from_title"))
    item_type = lower(item.get("item_type"))
    location = lower(item.get("semantic_location"))
    attributes = item.get("attributes") or []
    attribute_values = {lower(a) for a in attributes if a is not None}
    dofollow = as_bool(item.get("dofollow"))
    spam_score = item.get("backlink_spam_score")

    # ---------------- NOISE ---------------- #

    # 1. The vendor's own property, or a brand variant (ezfacility.co.uk).
    if reg_from == vendor_domain or domain_from == vendor_domain:
        return LABEL_NOISE, "self-link: linking domain is the vendor's own domain"
    if brand and brand in reg_from:
        return LABEL_NOISE, f"brand variant domain: '{brand}' appears in {reg_from}"

    # 2. Not an endorsing link.
    if not dofollow:
        return LABEL_NOISE, "nofollow: dofollow is false"
    if "nofollow" in attribute_values:
        return LABEL_NOISE, "nofollow: rel=nofollow in attributes"

    # 3. Known junk domains.
    if reg_from in AGGREGATOR_BLOCKLIST:
        return LABEL_NOISE, f"login-aggregator domain: {reg_from}"
    if reg_from in DIRECTORY_BLOCKLIST:
        return LABEL_NOISE, f"directory/review/press/social domain: {reg_from}"

    # 4. SEO login-farm page: brand keyword AND a login word in the TITLE.
    if brand and brand in title:
        login_word = contains_any_word(title, LOGIN_TITLE_WORDS)
        if login_word:
            return (
                LABEL_NOISE,
                f"login-aggregator page title: contains '{brand}' and '{login_word}'",
            )

    # 5. Spammy source.
    if isinstance(spam_score, (int, float)) and spam_score > SPAM_SCORE_THRESHOLD:
        return (
            LABEL_NOISE,
            f"backlink_spam_score {spam_score} > {SPAM_SCORE_THRESHOLD}",
        )

    # ---------------- CUSTOMER ---------------- #

    # 1. Anchor or image alt text reads like a product entry point.
    anchor_hit = contains_any_word(anchor, CUSTOMER_ANCHOR_KEYWORDS)
    if anchor_hit:
        return LABEL_CUSTOMER, f"anchor text matches '{anchor_hit}'"
    alt_hit = contains_any_word(alt, CUSTOMER_ANCHOR_KEYWORDS)
    if alt_hit:
        return LABEL_CUSTOMER, f"image alt text matches '{alt_hit}'"

    # 2. Destination URL is a customer-specific entry point.
    to_host = url_host(url_to)
    to_path = url_to[len(to_host) :] if to_host and to_host in url_to else url_to
    url_hit = contains_any(to_path, CUSTOMER_URL_HINTS) or contains_any(
        to_host, CUSTOMER_URL_HINTS
    )
    if url_hit:
        return LABEL_CUSTOMER, f"destination URL contains '{url_hit}'"

    # 3. Tenant-style subdomain of the vendor (tms.ezfacility.com), not www.
    if to_host.endswith("." + vendor_domain):
        subdomain = to_host[: -(len(vendor_domain) + 1)]
        if subdomain and subdomain != "www":
            return (
                LABEL_CUSTOMER,
                f"links to vendor subdomain '{subdomain}.{vendor_domain}'",
            )

    # 4. Site-wide placement in the business's own nav/footer.
    if location in NAV_SEMANTIC_LOCATIONS:
        return LABEL_CUSTOMER, f"site-wide link in {location}"

    # ---------------- POSSIBLE ---------------- #

    if item_type == "image":
        if contains_any(title, ("login", "logins", "portal", "resource")) or contains_any(
            url_from, ("login", "logins", "portal", "resource")
        ):
            return (
                LABEL_POSSIBLE,
                "vendor logo image link on a logins/resources page",
            )
        return LABEL_POSSIBLE, "image link (likely vendor logo), no other signal"

    if not anchor:
        return LABEL_POSSIBLE, "empty anchor, no customer signal"

    return LABEL_POSSIBLE, "no customer signal matched; left for manual review"


# --------------------------------------------------------------------------- #
# Vendor list
# --------------------------------------------------------------------------- #


def _as_positive_int(value: Any, where: str, field: str) -> Optional[int]:
    """Coerce a YAML scalar to a positive int, or None. Reject nonsense loudly."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise SystemExit(f"ERROR: {where}: '{field}' must be a whole number, got {value!r}")
    if value <= 0:
        raise SystemExit(f"ERROR: {where}: '{field}' must be greater than 0, got {value}")
    return value


def load_vendors(path: Path, only_domain: Optional[str] = None) -> list[dict[str, Any]]:
    """Read vendors.yaml -> [{vendor_name, vendor_domain, brand_keyword, ...}].

    Expected shape (a bare list of vendors is also accepted):

        defaults:
          limit: 1000          # rows per request
          max_rows: null       # null / omitted = page until exhausted
        vendors:
          - name: EZFacility
            domain: ezfacility.com
            brand_keyword: ezfacility
          - name: EZFacility TMS
            domain: tms.ezfacility.com
            brand_keyword: ezfacility
            limit: 100         # per-vendor override of defaults
            max_rows: 100
            enabled: false     # skipped without deleting the entry

    Per-vendor 'limit' and 'max_rows' are resolved here against 'defaults';
    an explicit --limit / --max-rows on the command line overrides both and is
    applied by the caller.
    """
    if not path.is_file():
        raise SystemExit(f"ERROR: vendors file not found: {path}")

    try:
        with path.open(encoding="utf-8") as handle:
            doc = yaml.safe_load(handle)
    except yaml.YAMLError as exc:
        raise SystemExit(f"ERROR: {path} is not valid YAML: {exc}") from exc

    if doc is None:
        raise SystemExit(f"ERROR: {path} is empty")
    if isinstance(doc, list):
        doc = {"vendors": doc}
    if not isinstance(doc, dict):
        raise SystemExit(f"ERROR: {path} must be a mapping with a 'vendors:' key")

    defaults = doc.get("defaults") or {}
    if not isinstance(defaults, dict):
        raise SystemExit(f"ERROR: {path}: 'defaults' must be a mapping")
    default_limit = _as_positive_int(defaults.get("limit"), f"{path}: defaults", "limit")
    default_max_rows = _as_positive_int(
        defaults.get("max_rows"), f"{path}: defaults", "max_rows"
    )

    raw_vendors = doc.get("vendors")
    if not isinstance(raw_vendors, list) or not raw_vendors:
        raise SystemExit(f"ERROR: {path} must contain a non-empty 'vendors:' list")

    vendors: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, entry in enumerate(raw_vendors, start=1):
        where = f"{path}: vendors[{index}]"
        if not isinstance(entry, dict):
            raise SystemExit(f"ERROR: {where} must be a mapping, got {type(entry).__name__}")

        domain = strip_www(lower(entry.get("domain")))
        if not domain:
            raise SystemExit(f"ERROR: {where} is missing required key 'domain'")
        if entry.get("enabled") is False:
            print(f"  note: skipping {domain} (enabled: false)")
            continue
        if domain in seen:
            raise SystemExit(f"ERROR: {where}: duplicate domain '{domain}'")
        seen.add(domain)

        vendors.append(
            {
                "vendor_name": str(entry.get("name") or domain).strip(),
                "vendor_domain": domain,
                "brand_keyword": lower(entry.get("brand_keyword"))
                or registrable_domain(domain).split(".")[0],
                "limit": _as_positive_int(entry.get("limit"), where, "limit")
                or default_limit,
                "max_rows": _as_positive_int(entry.get("max_rows"), where, "max_rows")
                or default_max_rows,
            }
        )

    if only_domain:
        wanted = strip_www(lower(only_domain))
        vendors = [v for v in vendors if v["vendor_domain"] == wanted]
        if not vendors:
            raise SystemExit(f"ERROR: --vendor {only_domain} not found in {path}")
    if not vendors:
        raise SystemExit(f"ERROR: no enabled vendors loaded from {path}")
    return vendors


# --------------------------------------------------------------------------- #
# Request building / HTTP
# --------------------------------------------------------------------------- #


def build_task(
    vendor_domain: str,
    brand_keyword: str,
    limit: int,
    offset: int = 0,
    search_after_token: Optional[str] = None,
) -> dict[str, Any]:
    """Build the single task dict that goes inside the request LIST."""
    task: dict[str, Any] = {
        "target": vendor_domain,
        "include_subdomains": True,
        "mode": "one_per_domain",
        "backlinks_status_type": "live",
        "exclude_internal_backlinks": True,
        "filters": [
            ["dofollow", "=", True],
            "and",
            ["domain_from", "not_like", f"%{brand_keyword}%"],
        ],
        "limit": limit,
    }
    # Prefer the opaque cursor when the API gives us one; fall back to offset.
    if search_after_token:
        task["search_after_token"] = search_after_token
    elif offset:
        task["offset"] = offset
    return task


def make_session(login: str, password: str) -> requests.Session:
    session = requests.Session()
    session.auth = (login, password)
    session.headers.update(
        {"Content-Type": "application/json", "Accept": "application/json"}
    )
    return session


def post_with_retry(
    session: requests.Session, url: str, payload: list[dict[str, Any]]
) -> dict[str, Any]:
    """POST with backoff on 429 / 5xx / connection errors. Never logs auth."""
    last_error = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = session.post(
                url, json=payload, timeout=REQUEST_TIMEOUT_SECONDS
            )
            if response.status_code in (429, 500, 502, 503, 504):
                last_error = f"HTTP {response.status_code}"
                if attempt < MAX_ATTEMPTS:
                    delay = RETRY_BACKOFF_SECONDS * attempt
                    print(
                        f"    {last_error}; retrying in {delay:.0f}s "
                        f"(attempt {attempt}/{MAX_ATTEMPTS})"
                    )
                    time.sleep(delay)
                    continue
                raise RuntimeError(f"request failed after {MAX_ATTEMPTS} tries: {last_error}")
            if response.status_code == 401:
                raise RuntimeError(
                    "HTTP 401 Unauthorized -- check DATAFORSEO_LOGIN / "
                    "DATAFORSEO_PASSWORD in your .env (credentials not shown)."
                )
            response.raise_for_status()
            return response.json()
        except (requests.ConnectionError, requests.Timeout) as exc:
            last_error = type(exc).__name__
            if attempt < MAX_ATTEMPTS:
                delay = RETRY_BACKOFF_SECONDS * attempt
                print(
                    f"    {last_error}; retrying in {delay:.0f}s "
                    f"(attempt {attempt}/{MAX_ATTEMPTS})"
                )
                time.sleep(delay)
                continue
            raise RuntimeError(
                f"connection failed after {MAX_ATTEMPTS} tries: {last_error}"
            ) from exc
        except ValueError as exc:  # JSON decode
            raise RuntimeError(f"response was not valid JSON: {exc}") from exc
    raise RuntimeError(f"request failed: {last_error}")


def unwrap_response(body: dict[str, Any]) -> tuple[dict[str, Any], float]:
    """Validate status codes and return (result_dict, task_cost).

    Raises RuntimeError with a clear message on any non-20000 status.
    """
    top_status = body.get("status_code")
    if top_status != SUCCESS_STATUS_CODE:
        raise RuntimeError(
            f"API error {top_status}: {body.get('status_message', 'no message')}"
        )

    tasks = body.get("tasks") or []
    if not tasks:
        raise RuntimeError("API returned no tasks")
    task = tasks[0]

    task_status = task.get("status_code")
    if task_status != SUCCESS_STATUS_CODE:
        raise RuntimeError(
            f"task error {task_status}: {task.get('status_message', 'no message')}"
        )

    cost = float(task.get("cost") or body.get("cost") or 0.0)
    results = task.get("result") or []
    if not results or results[0] is None:
        return {}, cost
    return results[0], cost


# --------------------------------------------------------------------------- #
# Per-vendor run
# --------------------------------------------------------------------------- #


def save_raw(raw_dir: Path, vendor_domain: str, page: int, body: dict[str, Any]) -> None:
    target = raw_dir / vendor_domain
    target.mkdir(parents=True, exist_ok=True)
    out = target / f"page_{page:03d}.json"
    out.write_text(json.dumps(body, indent=2, ensure_ascii=False), encoding="utf-8")


def fetch_vendor(
    session: requests.Session,
    base_url: str,
    vendor: dict[str, str],
    limit: int,
    max_rows: Optional[int],
    raw_dir: Path,
) -> tuple[list[dict[str, Any]], int, Optional[int], float]:
    """Page through one vendor's backlinks.

    Returns (items, pages_fetched, total_count, cost).
    """
    url = base_url.rstrip("/") + BACKLINKS_PATH
    vendor_domain = vendor["vendor_domain"]
    brand_keyword = vendor["brand_keyword"]

    items: list[dict[str, Any]] = []
    pages = 0
    offset = 0
    token: Optional[str] = None
    total_count: Optional[int] = None
    cost = 0.0

    while True:
        page_limit = limit
        if max_rows is not None:
            remaining = max_rows - len(items)
            if remaining <= 0:
                break
            page_limit = min(page_limit, remaining)

        task = build_task(
            vendor_domain, brand_keyword, page_limit, offset=offset, search_after_token=token
        )
        body = post_with_retry(session, url, [task])
        pages += 1
        save_raw(raw_dir, vendor_domain, pages, body)

        result, page_cost = unwrap_response(body)
        cost += page_cost

        if total_count is None and result.get("total_count") is not None:
            total_count = int(result["total_count"])

        page_items = result.get("items") or []
        items.extend(page_items)
        print(
            f"    page {pages}: {len(page_items)} rows "
            f"(running total {len(items)}, cost so far ${cost:.4f})"
        )

        next_token = result.get("search_after_token")
        if len(page_items) < page_limit:
            break  # short page == last page
        if max_rows is not None and len(items) >= max_rows:
            break
        if next_token:
            token = next_token
        elif token:
            # We were paging by token and the API stopped giving one.
            break
        else:
            offset += len(page_items)

        time.sleep(POLITE_DELAY_SECONDS)

    if max_rows is not None:
        items = items[:max_rows]
    return items, pages, total_count, cost


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #


def row_from_item(
    item: dict[str, Any], vendor: dict[str, str], label: str
) -> dict[str, Any]:
    return {
        "vendor_name": vendor["vendor_name"],
        "vendor_domain": vendor["vendor_domain"],
        "customer_domain": strip_www(lower(item.get("domain_from"))),
        "label": label,
        "url_from": item.get("url_from") or "",
        "url_to": item.get("url_to") or "",
        "anchor": item.get("anchor") or item.get("alt") or "",
        "page_from_title": item.get("page_from_title") or "",
        "dofollow": as_bool(item.get("dofollow")),
        "first_seen": item.get("first_seen") or "",
        "last_seen": item.get("last_seen") or "",
        "domain_from_rank": item.get("domain_from_rank") if item.get("domain_from_rank") is not None else "",
    }


def rank_value(row: dict[str, Any]) -> int:
    value = row.get("domain_from_rank")
    try:
        return int(value)
    except (TypeError, ValueError):
        return -1


def is_stronger(candidate: dict[str, Any], incumbent: dict[str, Any]) -> bool:
    """customer > possible > noise; tie-break on higher domain_from_rank."""
    c_rank = LABEL_RANK.get(candidate["label"], 0)
    i_rank = LABEL_RANK.get(incumbent["label"], 0)
    if c_rank != i_rank:
        return c_rank > i_rank
    return rank_value(candidate) > rank_value(incumbent)


def write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    if path.parent and str(path.parent) not in ("", "."):
        path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(CSV_COLUMNS))
        writer.writeheader()
        for row in rows:
            writer.writerow({column: row.get(column, "") for column in CSV_COLUMNS})


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="backlink_customers.py",
        description=(
            "Find likely CUSTOMERS of vertical SaaS vendors by mining the "
            "DataForSEO Backlinks API. A site that links to a vendor's login / "
            "portal / booking page is probably using that vendor's product. "
            "Every row is labelled customer / possible / noise for auditing."
        ),
        epilog=(
            "Credentials are read from DATAFORSEO_LOGIN and DATAFORSEO_PASSWORD "
            "in a local .env file (see .env.example). They are never printed or "
            "logged. Start with --dry-run, then --sandbox, then a small real run "
            "such as: --limit 100 --max-rows 100 --vendor ezfacility.com"
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--vendors",
        type=Path,
        default=Path("vendors.yaml"),
        help="YAML config listing the vendors to mine.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help=(
            f"Rows per API request (capped at {MAX_ROWS_PER_REQUEST}). "
            "Overrides 'limit' in the YAML for every vendor. "
            f"Default: the YAML value, else {MAX_ROWS_PER_REQUEST}."
        ),
    )
    parser.add_argument(
        "--max-rows",
        type=int,
        default=None,
        help=(
            "Stop paging after this many total rows per vendor. "
            "Overrides 'max_rows' in the YAML. Default: the YAML value, "
            "else unlimited."
        ),
    )
    parser.add_argument(
        "--sandbox",
        action="store_true",
        help="Hit sandbox.dataforseo.com instead of production (no row charges).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the request payloads (credentials redacted) and exit. No network call.",
    )
    parser.add_argument(
        "--raw-dir",
        type=Path,
        default=Path("raw"),
        help="Directory for raw JSON responses (raw/<vendor>/page_001.json).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("customers.csv"),
        help="Output CSV path.",
    )
    parser.add_argument(
        "--vendor",
        type=str,
        default=None,
        help="Restrict the run to one vendor domain from the vendors CSV.",
    )
    return parser


def read_credentials() -> tuple[str, str]:
    """Load credentials from .env / environment. Never echo their values."""
    load_dotenv()
    login = os.getenv("DATAFORSEO_LOGIN", "").strip()
    password = os.getenv("DATAFORSEO_PASSWORD", "").strip()
    missing = [
        name
        for name, value in (
            ("DATAFORSEO_LOGIN", login),
            ("DATAFORSEO_PASSWORD", password),
        )
        if not value
    ]
    if missing:
        raise SystemExit(
            "ERROR: missing credential(s): "
            + ", ".join(missing)
            + "\nCopy .env.example to .env and fill in your DataForSEO API "
            "credentials (.env is gitignored)."
        )
    return login, password


def do_dry_run(vendors: list[dict[str, Any]], base_url: str) -> int:
    url = base_url.rstrip("/") + BACKLINKS_PATH
    print("DRY RUN -- no network calls will be made.\n")
    print(f"Endpoint:    POST {url}")
    print("Auth:        HTTP Basic, login=<redacted> password=<redacted>")
    print(f"Timeout:     {REQUEST_TIMEOUT_SECONDS}s, retries: {MAX_ATTEMPTS} tries on 429/5xx")
    print(f"Vendors:     {len(vendors)}\n")
    for vendor in vendors:
        limit = vendor["limit"]
        max_rows = vendor["max_rows"]
        payload = [
            build_task(
                vendor["vendor_domain"], vendor["brand_keyword"],
                min(limit, max_rows) if max_rows else limit,
            )
        ]
        print(f"--- {vendor['vendor_name']} ({vendor['vendor_domain']}) page 1 ---")
        print(f"    rows/req: {limit}   max rows: {max_rows if max_rows else 'unlimited'}")
        print(json.dumps(payload, indent=2))
        follow_up = [
            build_task(
                vendor["vendor_domain"], vendor["brand_keyword"], limit, offset=limit
            )
        ]
        print(f"--- {vendor['vendor_name']} page 2 (offset paging fallback) ---")
        print(json.dumps(follow_up, indent=2))
        print()
    print("Dry run complete. No requests sent, no credentials transmitted.")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)

    base_url = SANDBOX_BASE_URL if args.sandbox else PROD_BASE_URL

    vendors = load_vendors(args.vendors, args.vendor)

    # Resolve rows-per-request and the row cap for each vendor.
    # Precedence: command line > per-vendor YAML > defaults block > built-in.
    cli_limit = args.limit
    if cli_limit is not None and cli_limit > MAX_ROWS_PER_REQUEST:
        print(f"note: --limit capped at {MAX_ROWS_PER_REQUEST} (API maximum)")
    for vendor in vendors:
        chosen = cli_limit if cli_limit is not None else vendor.get("limit")
        vendor["limit"] = max(
            1, min(chosen or MAX_ROWS_PER_REQUEST, MAX_ROWS_PER_REQUEST)
        )
        chosen_max = args.max_rows if args.max_rows is not None else vendor.get("max_rows")
        vendor["max_rows"] = chosen_max if chosen_max and chosen_max > 0 else None

    # Credentials are validated even for --dry-run so that a dry run proves the
    # whole setup, but they are never printed.
    login, password = read_credentials()

    if args.dry_run:
        return do_dry_run(vendors, base_url)

    if args.sandbox:
        print("Using SANDBOX endpoint -- responses are synthetic.\n")

    session = make_session(login, password)
    best: dict[tuple[str, str], dict[str, Any]] = {}
    grand_total_cost = 0.0
    exit_code = 0

    for vendor in vendors:
        print(f"[{vendor['vendor_name']}] target={vendor['vendor_domain']} "
              f"brand='{vendor['brand_keyword']}'")
        try:
            items, pages, total_count, cost = fetch_vendor(
                session,
                base_url,
                vendor,
                vendor["limit"],
                vendor["max_rows"],
                args.raw_dir,
            )
        except RuntimeError as exc:
            print(f"  ERROR: {exc}", file=sys.stderr)
            exit_code = 1
            continue

        grand_total_cost += cost
        counts = {LABEL_CUSTOMER: 0, LABEL_POSSIBLE: 0, LABEL_NOISE: 0}
        for item in items:
            label, reason = classify(
                item, vendor["vendor_domain"], vendor["brand_keyword"]
            )
            counts[label] = counts.get(label, 0) + 1
            row = row_from_item(item, vendor, label)
            row["_reason"] = reason
            key = (vendor["vendor_domain"], row["customer_domain"])
            if not key[1]:
                continue
            incumbent = best.get(key)
            if incumbent is None or is_stronger(row, incumbent):
                best[key] = row

        print(f"  rows fetched : {len(items)}")
        print(f"  pages        : {pages}")
        print(f"  total_count  : {total_count if total_count is not None else 'n/a'}")
        print(f"  labels       : customer={counts[LABEL_CUSTOMER]} "
              f"possible={counts[LABEL_POSSIBLE]} noise={counts[LABEL_NOISE]}")
        print(f"  API cost     : ${cost:.4f}\n")

    rows = sorted(
        best.values(),
        key=lambda r: (r["vendor_domain"], -LABEL_RANK.get(r["label"], 0), r["customer_domain"]),
    )
    write_csv(args.out, rows)

    deduped_counts: dict[str, int] = {LABEL_CUSTOMER: 0, LABEL_POSSIBLE: 0, LABEL_NOISE: 0}
    for row in rows:
        deduped_counts[row["label"]] = deduped_counts.get(row["label"], 0) + 1

    print(f"Wrote {len(rows)} unique (vendor, domain) rows to {args.out}")
    print(f"  customer={deduped_counts[LABEL_CUSTOMER]} "
          f"possible={deduped_counts[LABEL_POSSIBLE]} "
          f"noise={deduped_counts[LABEL_NOISE]}")
    print(f"Raw JSON saved under {args.raw_dir}/")
    print(f"TOTAL API COST: ${grand_total_cost:.4f} USD")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
