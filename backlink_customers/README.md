# Backlink Customer Miner

Find likely **customers** of vertical SaaS vendors by mining the
[DataForSEO Backlinks API](https://docs.dataforseo.com/v3/backlinks/backlinks/live/).

## The premise

When a gym, sports academy, school or property manager buys a vertical SaaS
product, they usually wire it into their own website: a "Staff Login" link in
the footer, an "Athlete Portal" button in the nav, a "Book a Court" link that
points at the vendor's booking page.

So: **if a business's website links to a SaaS vendor's login / portal / booking
page, that business is probably a customer of that vendor.**

> **A backlink is evidence, not proof.** Plenty of links to a vendor are from
> directories, review sites, press releases, SEO login-farms and the vendor's
> own marketing network. A link can also be stale — a former customer whose
> footer was never cleaned up. This tool scores and labels every link
> (`customer` / `possible` / `noise`) and writes them all out so a human can
> audit the call before anyone picks up a phone. Treat the output as a ranked
> prospecting list, not a verified customer roster.

## Setup

```bash
pip install -r requirements.txt
cp .env.example .env
# then edit .env and fill in:
#   DATAFORSEO_LOGIN=your_api_login
#   DATAFORSEO_PASSWORD=your_api_password
```

`.env` is listed in `.gitignore` and is never committed. The script reads the
credentials through `python-dotenv`, sends them only as HTTP Basic auth, and
never prints or logs them — including in `--dry-run`, where they show as
`<redacted>`.

Credentials are required even for `--dry-run`, so that a dry run proves the
whole setup, not just the payload shape.

## How to run

Work up the ladder — each step costs more than the last.

**1. Dry run — no network call at all.** Prints the exact JSON payloads.

```bash
python3 backlink_customers.py --dry-run
```

**2. Sandbox — exercises the real request/response path for free.**

```bash
python3 backlink_customers.py --sandbox
```

Sandbox returns synthetic data, so the labels will be meaningless. You are
testing plumbing: auth, paging, raw-JSON writing, CSV output.

**3. A small real test — a few cents.**

```bash
python3 backlink_customers.py --limit 100 --max-rows 100 --vendor ezfacility.com
```

Open `customers.csv` and `raw/ezfacility.com/page_001.json` and read them.
Confirm the `customer` rows look like real businesses before spending more.

**4. The full run.**

```bash
python3 backlink_customers.py
```

### All options

| Flag | Default | What it does |
| --- | --- | --- |
| `--vendors PATH` | `vendors.yaml` | Vendor config to run |
| `--limit N` | `1000` | Rows per API request (capped at the API max of 1000) |
| `--max-rows N` | unlimited | Stop paging after N total rows per vendor |
| `--sandbox` | off | Hit `sandbox.dataforseo.com` instead of production |
| `--dry-run` | off | Print payloads (credentials redacted) and exit; no network call |
| `--raw-dir PATH` | `raw/` | Where raw JSON responses are saved |
| `--out PATH` | `customers.csv` | Output CSV |
| `--vendor DOMAIN` | all | Restrict the run to one vendor domain from the CSV |

`python3 backlink_customers.py --help` prints the same thing.

## Cost warning

**DataForSEO bills per request AND per row returned.** A careless full crawl of
a popular vendor can return hundreds of thousands of rows.

Three things keep this cheap, and you should not remove them:

1. **`mode: "one_per_domain"`** — collapses every link from a single site into
   one row. A business that links to the vendor from 400 pages is one row, not
   400. This is the single biggest saving, and it matches what we actually want
   (one row per candidate company).
2. **Server-side `filters`** — `dofollow = true` and
   `domain_from not_like %<brand>%` are applied by DataForSEO *before* billing,
   so nofollow junk and the vendor's own brand-variant domains never become
   billable rows.
3. **`exclude_internal_backlinks: true`** — drops the vendor's self-links.

On top of that, `--limit` caps rows per request and `--max-rows` caps total rows
per vendor. Use both for any exploratory run. The script prints the API's
reported `cost` per vendor and a `TOTAL API COST` line in USD at the end —
check it.

The script is deliberately **sequential** (one request at a time, with a short
polite delay between pages). Do not add concurrency: it multiplies spend and
rate-limit risk for no real gain.

## Adding vendors

Vendors live in `vendors.yaml`. Each entry becomes one API query:

| Key | Required | Example | Purpose |
| --- | --- | --- | --- |
| `domain` | yes | `ezfacility.com` | The backlink `target` — no `www.`, no scheme |
| `name` | no | `EZFacility` | Display name, copied into the output CSV. Defaults to `domain` |
| `brand_keyword` | no | `ezfacility` | Brand token used for noise filtering. Defaults to the first label of the registrable domain |
| `limit` | no | `100` | Rows per request (max 1000). Overrides `defaults.limit` |
| `max_rows` | no | `100` | Stop paging after this many rows. Overrides `defaults.max_rows` |
| `enabled` | no | `false` | Skip the entry without deleting it |

A top-level `defaults:` block sets `limit` / `max_rows` for every vendor.
Precedence is **command line > per-vendor > `defaults:` > built-in**, so
`--limit 100` caps a whole run regardless of what the file says.

`brand_keyword` does three jobs:

- it becomes the server-side `domain_from not_like %keyword%` filter, so the
  vendor's own brand-variant domains (`ezfacility.co.uk`, `ezfacilityblog.com`)
  are never billed;
- it is re-checked client-side against each linking domain as a backstop;
- it is combined with login-ish words in a page title to spot SEO login-farm
  pages ("EZFacility Login Portal — Official Sign In").

Pick a distinctive lowercase token — the brand name without its TLD. Avoid
generic words; a `brand_keyword` of `book` would filter out half the internet.

Add one entry per vendor:

```yaml
defaults:
  limit: 1000

vendors:
  - name: EZFacility
    domain: ezfacility.com
    brand_keyword: ezfacility

  - name: Mindbody
    domain: mindbodyonline.com
    brand_keyword: mindbody
    limit: 100
    max_rows: 100
```

### Root domain vs. application host

Both are valid targets, and they are **not** interchangeable:

- `ezfacility.com` — `include_subdomains` is always on, so this covers links
  to `tms.ezfacility.com` too.
- `tms.ezfacility.com` — the tenant/login host. The highest-precision customer
  signal there is.

It is tempting to run only the root and filter the output for the login host.
That loses customers. `one_per_domain` keeps **one row per linking domain**, so
a site that links to both the blog and the login page may surface as the blog
link, and filtering afterward drops it entirely. Query the app host as its own
entry when you want it.

The classifier handles either form — `classify()` normalizes the target to its
registrable domain, so the tenant-subdomain rule fires the same way whether you
targeted the root or the subdomain.

## Classification rules

`classify(item, vendor_domain, brand_keyword)` returns `(label, reason)`. Rules
are evaluated **noise-first** — a row that trips any noise rule never reaches
the customer rules. All matching is case-insensitive and tolerant of missing
fields.

### `noise` — drop it

| Rule | Why |
| --- | --- |
| `domain_from` is the vendor's own domain, or contains `brand_keyword` (e.g. `ezfacility.co.uk`) | The vendor linking to itself |
| `dofollow` is false, or `nofollow` is in `attributes` | Not an endorsing link |
| `domain_from` is in `AGGREGATOR_BLOCKLIST` (`loginslink.com`, `loginsgit.com`, `login-db.com`, `waterwaysmagazine.com`, …) | Login-aggregator / scraped SEO spam |
| `page_from_title` contains the brand keyword **and** a login-ish word (`login`, `sign in`, `portal`) | A "<brand> login" SEO farm page |
| `domain_from` is in `DIRECTORY_BLOCKLIST` (Capterra, G2, GetApp, SoftwareAdvice, Trustpilot, Crunchbase, LinkedIn, Facebook, X, YouTube, Instagram, Wikipedia, PRNewswire, BusinessWire, Medium, WordPress, Blogspot, Yelp, BBB, Indeed, Glassdoor, …) | Directories and social link to everyone |
| `backlink_spam_score` > `SPAM_SCORE_THRESHOLD` (60) | DataForSEO's own spam signal |

### `customer` — strong signal

| Rule | Why |
| --- | --- |
| Anchor **or** image `alt` contains a product-entry keyword: `login`, `staff login`, `log in`, `sign in`, `signin`, `portal`, `athlete portal`, `member portal`, `book`, `booking`, `schedule`, `scheduling`, `register`, `registration`, `membership`, `member`, `my account`, `client portal`, `reserve` | The site is sending its own staff/members into the product |
| `url_to` path or subdomain contains `login`, `portal`, `signin`, `sign-in`, `book`, `schedule`, `register`, `account`, `member` | Customer-specific entry point, not marketing content |
| `url_to` is on a non-`www` subdomain of the vendor domain (e.g. `tms.ezfacility.com`) | A tenant instance |
| `semantic_location` is `nav` / `navigation` / `header` / `footer` / `menu` | Site-wide link in the business's own template — they built the vendor into their chrome |

Confirmed true positives this ruleset catches: `hvacsports.com` (footer "Staff
Login"), `b45academy.com` (nav "Staff Login"), `dtsportsacademy.com` ("Athlete
portal"), `trinity-school.org` ("Booking form").

### `possible` — worth a human look

| Rule | Why |
| --- | --- |
| `item_type == "image"`, especially on a page whose title/URL mentions logins or resources | A vendor logo link — e.g. `royalpropertymanagement.com`, EZFacility logo on a "Team Logins" page |
| Ambiguous or empty anchor that matched no customer signal | Could be either |
| Anything left over that is not noise | Default bucket; never silently discarded |

### Tuning

Every list is a module-level constant near the top of
`backlink_customers.py`, each with a comment:

- `CUSTOMER_ANCHOR_KEYWORDS` — anchor/alt text that means "customer"
- `CUSTOMER_URL_HINTS` — path/subdomain substrings that mean "customer"

Two different matchers, on purpose:

- **Anchor and alt text, and page titles, match on word boundaries**
  (`contains_any_word`). Anchors are prose, and a plain substring test
  mislabels ordinary words — `book` would fire on "Facebook", "Handbook" and
  "bookkeeping", `member` on "remember", `account` on "accountant". Each of
  those is a false `customer` row. If you add a keyword, add its inflections
  explicitly (`member` *and* `membership`) rather than relying on prefixes.
- **URLs match on plain substrings** (`contains_any`), because URLs have no
  useful word boundaries — `/customerlogin.aspx` must still match `login`.

- `NAV_SEMANTIC_LOCATIONS` — which `semantic_location` values count as site-wide
- `LOGIN_TITLE_WORDS` — login-ish words checked against the page title
- `AGGREGATOR_BLOCKLIST` — login-farm domains
- `DIRECTORY_BLOCKLIST` — directories / review / press / social
- `SPAM_SCORE_THRESHOLD` — currently 60

Add a domain to a blocklist by adding one string. Tighten precision by removing
loose anchor keywords (`member` and `account` are the broadest); widen recall by
adding vertical-specific ones (`court`, `tee time`, `class schedule`).

Audit before tuning: sort `customers.csv` by `label` and skim. If a `customer`
row is wrong, the fix is almost always a new blocklist entry or a narrower
anchor keyword.

## Output

### `customers.csv`

One row per **unique linking domain per vendor**. When a domain produced several
links, the strongest-labelled row wins (`customer` > `possible` > `noise`), with
a higher `domain_from_rank` breaking ties. Noise rows are kept — the `label`
column carries the verdict — so nothing is silently thrown away and the filter
itself can be audited.

Columns, in order:

`vendor_name`, `vendor_domain`, `customer_domain`, `label`, `url_from`,
`url_to`, `anchor`, `page_from_title`, `dofollow`, `first_seen`, `last_seen`,
`domain_from_rank`

The evidence that drove the call (`anchor` + `url_to` + `url_from`) is kept on
every row, so you can check any verdict without going back to the API.

### `raw/<vendor_domain>/page_NNN.json`

The complete, unmodified API response for each page, e.g.
`raw/ezfacility.com/page_001.json`. Keep these: they are your audit trail and
let you re-run classification offline, with no extra API spend, after tuning the
keyword lists. Both `raw/` and `customers.csv` are gitignored.

### Console summary

Per vendor: rows fetched, pages, the `total_count` the API reports, label
counts, and that vendor's API cost. Then a grand-total cost line in USD.

## Later phases — NOT BUILT

Ideas for where this goes next. None of this exists in the code today.

1. **Technology-detection signals.** Backlinks only catch businesses that link
   out. A bigger population embeds the vendor via `<script>` tags or booking
   iframes with no visible link. DataForSEO's Domain Technologies API or
   BuiltWith would catch those, and agreeing with a backlink hit would raise
   confidence.
2. **Firmographic enrichment + Salesforce matching.** Resolve each
   `customer_domain` to a company (size, location, industry, revenue band), then
   match against Salesforce accounts to split the list into existing customers,
   known opportunities and genuinely new prospects.
3. **Redshift load.** Move off CSVs into tables — `domains`, `companies`,
   `observations`, `relationships` (vendor, customer, confidence, `first_seen`,
   `last_seen`) — refreshed on a schedule so churn shows up as a relationship
   going stale rather than a row quietly vanishing from a re-run.
