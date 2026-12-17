# `sc-crawler-audit`: vendor data audit

Cross-checks the data published by sc-crawler (the sc-data SQLite dump) against
**official vendor sources only**, to find:

- SKUs we are missing, or SKUs we list that the vendor does not (made up by the ingest, or retired);
- wrong specs: vCPUs, memory, GPU count/model/memory, CPU model, local storage, network;
- wrong prices, including prices we calculate from per-vCPU/GiB/GPU components;
- wrong statuses (active vs retiring/retired), regions and database features (SLA, replicas, backups, versions).

The tool reports findings with evidence. It does not change ingest code or data.

This is a separate, **unpublished** Python project living next to the crawler (`audit/`, with its
own `pyproject.toml`, marked `Private :: Do Not Upload`). It is not part of the
`sparecores-crawler` package: it reads the published SQLite dump, not crawler objects, and stays in
this repo because its findings point at crawler code (`code_hint`, `seed-urls`, fixes and their
triage entries can land in one commit).

## Setup

From the repo root, in the crawler's virtualenv:

```sh
pip install -e "audit[testing]"   # or: uv pip install -e "audit[testing]"
playwright install chromium       # once: browser for the pages marked `browser: true`
sc-audit --help
cd audit && pytest                # tests
```

Run `sc-audit` from the repo root: run outputs go to `audit-out/` (git-ignored) and
`seed-urls` scans the crawler sources under `src/`.

## Workflow

```
sc-data download ──────────────────────► sc-data-all.db (read-only)
sources.yaml ──► audit fetch ──► <out>/pages/<vendor>/<page>.{html|json, md, meta.json}
                 audit parse ──► <out>/extracted/<vendor>/<page>.json   (machine-readable feeds)
                             └─► <out>/extracted/<vendor>/<page>.listing.json   (exact SKU/series lists)
     Claude Code subagents ────► <out>/extracted/<vendor>/<page>.json   (all other pages)
                 audit validate
     triage.yaml ─► audit compare ─► <out>/findings.{jsonl,csv}, <out>/report.md
```

1. **Fetch** (`fetch.py`): downloads each page in `sources.yaml` (pages marked `browser` with a
   headless browser, see [Design decisions](#design-decisions)), rejects hosts outside the
   vendor's `allowed_domains`, stores the raw response, a Markdown rendering and metadata
   (final URL, status, sha256, timestamp), and discovers child pages (`follow`).
2. **Extract**: deterministic parsers (`parsers.py`) for JSON feeds and machine-readable HTML
   (e.g. price attributes); for everything else,
   Claude Code subagents read the cached Markdown and write JSON matching `schema.Extraction`
   (see the skill at `.claude/skills/vendor-audit/SKILL.md`, which holds the extraction brief).
   Pages with a `listing_parser` also get an exact, deterministic list of their SKUs and series
   (`<page>.listing.json`), compared like any other extraction; when the LLM and the parser
   disagree on a series, the parser wins.
3. **Compare** (`compare.py`, `export.py`): all matching, unit conversions and tolerances are
   deterministic Python. Our data is read directly from the SQLite dump.
4. **Report and triage** (`report.py`, `triage.py`): Markdown summary plus every finding in
   JSONL/CSV. Verdicts from `triage.yaml` (written by humans or the skill) are applied on every
   run; see [Triage](#triage).

The usual entry point is the Claude Code skill (`/vendor-audit [vendors]`), which runs all of
the above, including the subagents and triage.

## CLI

All `sc-audit` commands take `--out` (default `audit-out/<today>`), `--vendor`/`--exclude-vendor`
(repeatable) and `--sources` (another YAML instead of the bundled `sources.yaml`).

| command | what it does |
|---|---|
| `sc-audit fetch [--page REGEX] [--cache-ttl H] [--dry-run]` | download pages and discovered child pages; prints HTTP errors, "JS-rendered?" (tiny Markdown) and "no tables" flags |
| `sc-audit import-page VENDOR PAGE FILE` | import a page (or a JSON feed with a `.json` URL) saved from a browser, for official pages that block automated clients (kept by later `fetch` runs, marked `manual` in its metadata) |
| `sc-audit parse` | run deterministic parsers on fetched feeds |
| `sc-audit pending [--json]` | pages fetched but not yet extracted, with paths for the subagents |
| `sc-audit schema` | JSON schema of extraction files |
| `sc-audit validate` | validate extraction files |
| `sc-audit export --db PATH` | dump our records as used by the comparison (for inspection) |
| `sc-audit compare --db PATH [--price-tolerance 0.01] [--triage PATH]` | compare, apply `triage.yaml`, write findings and `report.md` |
| `sc-audit seed-urls` | list vendor URLs cited in our code/docs that are not in `sources.yaml` yet |
| `sc-audit archive [--output PATH]` | pack a run into `<run>.tar.xz` plus `<run>.manifest.json`, then verify it (see [Archiving runs](#archiving-runs)) |
| `sc-audit verify-archive PATH` | check a (downloaded) archive against its manifest |

`--db` defaults to `~/downloads/sc-data-all.db`. Get the latest dump with
`sc-data download ~/downloads/sc-data-all.db` (from the sc-data repo).


## Files

| file | purpose |
|---|---|
| `sources.yaml` | the official pages per vendor, with what each page is authoritative for |
| `triage.yaml` | persistent verdicts on findings (human-editable) |
| `schema.py` | pydantic models: source list and extraction rows (fixed units) |
| `sources.py` | load/validate sources, domain allowlist, page ids, page traversal |
| `fetch.py` | download, HTML to Markdown, link discovery |
| `parsers.py` | parsers for the AWS EC2/RDS/spot pricing feeds, the Alibaba ECS price list, the OCI cost estimator, the Azure VM pricing feeds and Azure pricing pages, and the Azure series listing |
| `export.py` | read our records from SQLite, name/region indexes |
| `compare.py` | all checks, finding types, severities |
| `report.py` | JSONL/CSV/Markdown output |
| `triage.py` | load and apply `triage.yaml` |
| `seed.py` | collect vendor URLs cited in the repo |
| `archive.py` | pack/verify runs for long-term storage |
| `cli.py` | the `sc-audit` Typer app |

Code is in `src/sc_crawler_audit/`, tests in `tests/test_audit.py` (all paths relative to `audit/`).

## `sources.yaml`

Per vendor:

- `allowed_domains`: first-party domains only, subdomains included. URLs and redirects outside them are rejected.
- `reference_regions`: used by `export`.
- `hours_per_month`: for converting monthly prices (default 730).
- `monthly_price_is_cap`: monthly prices are a cap of hourly billing (e.g. Hetzner), compared with our `price_tiered` cap.

Per page:

| field | meaning |
|---|---|
| `id`, `url` | page id (used in file names) and URL |
| `kinds` | what the page is authoritative for: `server_specs`, `server_prices`, `component_rates`, `gpu`, `db_specs`, `db_prices`, `db_features`, `regions`, `lifecycle`, `index` (navigation only, never extracted) |
| `covers` | regex on our SKU ids/names the page is responsible for |
| `complete` | the page lists **all** SKUs matching `covers`; drives `NOT_AT_VENDOR`. With `region` set, this applies to the prices in that region; otherwise to specs |
| `region`, `currency` | defaults for prices shown without them |
| `price_region` | region to assume for prices without one when the vendor's prices are the same everywhere (e.g. OVHcloud); unlike `region`, it doesn't change what `complete` means |
| `independent` | `false` if our ingest reads the very same source |
| `spec_authority` | `false` for secondary spec sources (e.g. pricing feeds); their spec mismatches need confirmation by an authoritative page |
| `prices_include_ipv4` | listed prices include a public IPv4 (our IPv4 price is added before comparing) |
| `implies_availability` | `false` for generic price lists that cover SKU/region pairs which may not be sold |
| `parser` | name of a deterministic parser in `parsers.PARSERS`, run on the raw JSON or HTML |
| `listing_parser` | name of a deterministic parser in `parsers.LISTING_PARSERS` for the exact SKU and series list of the page, run on its Markdown in addition to the LLM extraction |
| `browser` | fetch with a headless browser (see [Design decisions](#design-decisions)) |
| `follow` | discover child pages: `pattern` (regex on absolute URLs), `kinds`, `covers`, `complete`, `parser`, `listing_parser`, `max_pages`, `recursive`; with `url_template`, `pattern` is a regex on the raw response whose named groups fill the template, and a `region` group sets the child page's region (e.g. one Azure VM price feed per region of a region list) |

Child pages get ids like `<parent id>/<url slug>`. Pages are visited breadth-first, in the same
order in `fetch` and `iter_pages`, so a page linked from several parents always gets the same id.

## Extraction schema (units)

All rows carry an `evidence_quote` (verbatim snippet from the page). Units are fixed regardless of
how the vendor shows them:

- memory in GiB;
- disks in GB (1 TB = 1000 GB; GiB values ×1.073741824);
- network in Gbps (max/"up to");
- GPU memory summed over all GPUs;
- prices with an explicit `unit` (`hour`/`month`, never converted by the extractor) and `currency`.

Values the page does not state are `null`; the extractor must not compute or infer them.

## Comparison

**SKU matching.** Names are compared case- and separator-insensitively against our `server_id`,
`name`, `api_reference` and `display_name`. Vendor prefixes are optional (`Standard_` for Azure,
`ecs.` for Alibaba). When a page shows no API names (e.g. "2 vCPU / 4 GB" plans), SKUs are
matched by specs (vCPUs, memory, storage, GPUs) if exactly one active SKU fits.

**Region matching.** Region ids, names, display names and aliases are matched, preferring active
regions (retired regions may carry current names as aliases). Prices in regions that are not orderable
(`ACTIVE` or `PLANNED_FOR_RETIREMENT`) in our data are skipped.

**Finding types:**

| type | meaning |
|---|---|
| `SPEC_MISMATCH` | a spec differs beyond tolerance (exact for vCPUs; 1% for memory, storage, network and GPU count; 5% for GPU memory). CPU models are compared only by model number, as vendors often name the generation instead |
| `SOURCE_CONFLICT` | a spec mismatch where another authoritative official page agrees with our value (e.g. pricing feed vs docs) |
| `VALUE_MISSING_IN_DB` | the vendor states a value we don't have (info) |
| `MISSING_IN_DB` | the vendor lists a SKU we don't have |
| `NOT_AT_VENDOR` | an active SKU, price (per region) or region of ours that is absent from pages marked `complete`; possibly made up or retired. Constrained vCPU variants of listed sizes (Azure `E16-4ads_v5`) and previous-generation types on price pages are excluded. For databases, only pages marked `complete` count as evidence (e.g. AWS documents instance classes of all engines on one page, and PostgreSQL support on another); a series row with a range (Azure "Dcadsv5", 2-96 vCores) covers all our sizes of that family, and a price row on a complete page counts as a listing |
| `STATUS_MISMATCH` | e.g. active in our data but retiring/retired at the vendor; retired expects `RETIRED`, retiring expects `PLANNED_FOR_RETIREMENT` or `RETIRED`. A retired series is mapped to our servers of that series or family. Also for regions marked as closing or closed on a region page: add a dated one to the vendor's `_<VENDOR>_REGION_RETIREMENT_RULES` |
| `SERIES_SPLIT` | one vendor series (the `series` of extracted rows) is split into several of our series, e.g. Azure M sizes in both `M` and `Ms` |
| `SERIES_MERGED` | one of our series covers several vendor series, e.g. Azure `Ddsv5` holding the `Dldsv5` low-memory sizes |
| `SERIES_NAME` | our series and the vendor series hold the same SKUs, but are spelled differently (low); only the grouping is compared with high/medium severity |
| `PRICE_MISMATCH` | outside `--price-tolerance` (default 1%; 25% for spot); monthly prices compared via our monthly cap or `hours_per_month` |
| `PRICE_MISSING_IN_DB` | the vendor prices a SKU in a region where we have no price |
| `COMPONENT_PRICE_MISMATCH` | our price vs the vendor's per-vCPU/GiB/GPU/SSD rates × our specs (servers, or databases with `target: database`) |
| `FEATURE_MISMATCH` | database SLA, max read replicas, PITR days, max storage, major versions |
| `STORAGE_IDS_MISSING` | an active server or database of ours has no `compatible_storage_ids` (NULL): unknown, the crawler could not fill it (a gap, or a SKU that neither the vendor API nor the docs describe). Checks our data only (page `our-data`), for every vendor, even without extractions |
| `STORAGE_IDS_EMPTY` | the same with an empty list: no storage can be attached, which is right for some SKUs (e.g. bare metal; triaged as `expected` per pattern) |
| `BOOTABLE_NOT_COMPATIBLE` | an active server of ours lists a boot storage (`bootable_storage_ids`) that is not in its `compatible_storage_ids`: a bug in the vendor module. Checks our data only (page `our-data`) |
| `ACTIVE_IN_RETIRED_REGION` | a `RETIRED` region of ours still has active zones or prices (counted by table): the vendor module should skip regions that are not orderable, or the old rows were not marked `INACTIVE`. Checks our data only (page `our-data`) |
| `NO_PRICES_EXTRACTED` | a page with `server_prices`, `db_prices` or `component_rates` has no price row: not fetched (e.g. blocked and not imported), not extracted yet, or nothing found (e.g. JS-rendered prices); also a `follow` page without the priced child pages it should have. So a page we could not read does not pass as a clean result |

Severity: `high` for vCPUs, memory, GPUs, made-up SKUs and price differences >5%; `medium` for
other price, status and storage issues (incl. missing storage IDs); `low` for network, storage type, CPU
model, spot prices, empty storage IDs and unconfirmed secondary-source findings; `info` for values we don't have.

Status, missing-price and not-at-vendor findings list **our active price regions**, because our
status is aggregated over all regions while a page may cover only some of them.

Identical findings from several pages are merged (`also_on_pages`).

## Triage

`triage.yaml` holds verdicts on findings and is version-controlled, so reviews survive runs and
are shared. Every `compare` run applies it (`--triage` to use another file). Each finding gets
the verdict of the first matching entry:

```yaml
entries:
  - vendor: gcp                  # required
    type: SPEC_MISMATCH          # optional criteria, all must match:
    field: memory_gib            #   type, field, region,
    match: "db-f1-micro"         #   match: regex (full match) on our id or the vendor SKU,
    ours: "0.599609375"          #   page: regex on the page id,
    theirs: "0.614"              #   ours/theirs: pin values as shown in the report
    verdict: false_positive      # confirmed | false_positive | expected | to_verify
    note: "Docs say 0.614 GB, which is 0.6 GiB."
    issue: https://github.com/SpareCores/sc-crawler/issues/...   # optional
    evidence: audit-runs/2026-10-31.tar.xz                       # optional: archived run
    by: daroczig                 # optional; the skill uses "claude (...)"
    date: 2026-10-31             # optional
```

- `false_positive` and `expected` findings are left out of the main report and counted in
  "Suppressed by triage" (they stay in `findings.csv`/`findings.jsonl` with their verdict).
- `confirmed` and `to_verify` findings stay in the report, with the verdict in the `triage`
  column; untriaged findings are listed first.
- Pin `ours`/`theirs` when a verdict only holds for specific values: when either value changes,
  the entry stops matching and the finding is reported again.
- Entries not matching any finding are listed as **stale** in the report: a fix landed, or a
  page, an extraction or the scope of the run changed. Delete an entry only when the issue it
  records is fixed (e.g. a fix in our code has reached the audited data); keep stale entries
  otherwise.
- Put specific entries before general ones; the first match wins.

## Design decisions

- **The LLM only extracts; Python compares.** Comparisons, conversions and tolerances are
  deterministic and testable. Extraction subagents never see our data, so they cannot anchor on it.
- **Claude Code, not the API.** Extraction and triage run as a Claude Code skill on the user's
  subscription; no `anthropic` dependency or API key. Swapping the extraction step for API calls
  later would not affect the rest of the pipeline.
- **Own fetcher instead of WebFetch.** Claude Code's WebFetch summarizes pages with a smaller model,
  which can silently drop or alter table rows. Raw snapshots (with hashes) also make every finding
  reproducible.
- **Official sources only, honest client.** The user agent identifies as `sc-crawler-audit`.
  Pages that render their data with JavaScript or refuse non-browser clients (OCI pricing pages)
  are marked `browser: true` and fetched with Playwright's headless Chromium, unmodified: its
  default user agent (`HeadlessChrome`), no stealth patches, only paths the site's `robots.txt`
  allows. **No bot-protection workarounds**: no spoofed or tuned user agents, no stealth or
  anti-detection tools, no solving of bot challenges (e.g. Cloudflare's "Performing security
  verification" on UpCloud and Vultr marketing pages). Such pages are reported as errors; a
  person can open them in a browser, save them once fully loaded ("Save page as", HTML), and
  import them with `sc-audit import-page` (see the skill for the list and the steps).
- **Independence.** JSON feeds behind vendor pricing pages (AWS `b0.p.awsstatic.com`, the Alibaba
  price list, the Azure VM pricing page feeds) are official and *not* what our ingest reads, so
  they are independent checks. Sources
  our ingest uses (e.g. `prices.azure.com`, vendor APIs) are kept out, or marked `independent: false`.
- **Feeds are secondary for specs.** The AWS pricing feed has outdated specs (e.g. `i3.metal`
  64 vs 72 vCPUs, `c5.9xlarge` 10 vs 12 Gbps); the docs pages are authoritative.
- **Completeness is explicit.** `NOT_AT_VENDOR` only fires for pages marked `complete`, and only
  for SKUs matching `covers`, since most pages show a subset.

## Vendor notes

- **AWS**: specs from the docs pages (`docs.aws.amazon.com/ec2/latest/instancetypes/*.html`);
  prices from the pricing page feeds. The feeds leave out previous-generation types.
- **GCP**: pricing pages list per-machine-type prices (us-central1 by default) but no per-vCPU/GiB
  rates for predefined types (only custom types, which have a premium). Cloud SQL pricing has
  per-vCPU/GiB rates per edition/series, used for component checks.
- **Azure**: per-series pages are discovered from the docs `toc.json`, as many (e.g. the "d"
  variants) are not linked from overview pages. Their sizes and series are also parsed exactly
  (`azure_size_series`): the first sizes table after each series heading (the "Basics" tab)
  lists every size of the series; names only in later tables are docs typos and go to the notes.
  The Linux VM pricing page is JS-rendered and shows one region at a time, so its own feeds are
  used instead: the region list (`api/v2/pricing/calculator/regions`) is expanded into one feed
  per region (`api/v3/pricing/virtual-machines/page/linux/<region>/`, about 340 KB each), parsed
  by `azure_vm_pricing` (`perhour` on-demand, `perhourspot` spot). Its keys drop the separators
  (`linux-e16-4as-v4-standard`), which our SKU matching ignores; GPU sizes keyed without their GPU
  model (`nv36adsv5` for `Standard_NV36ads_A10_v5`) stay unmatched (`server_prices_unmatched_sku`).
  The PostgreSQL pricing page shows `$-` in its Markdown, but every price cell holds the prices of
  all regions in a `data-amount` attribute, parsed by `azure_pricing_html` ("Pay as you go" only:
  a single server without HA; the region slugs are named by the page's region selector). Storage,
  backup and extended support prices are not collected yet.
- **Alibaba**: the price list (`g.alicdn.com/.../instancePrice.json`) is republished about weekly
  under an increasing version; the latest version is found by probing. `originalPrice` is the
  list price; `price` may include promotions. The list covers SKU/region pairs that may not be sold.
- **Hetzner**: product pages show prices including a primary IPv4 (billed separately, EUR 0.50/month)
  and for the cheapest locations; monthly prices are caps. "Currently unavailable" on the static
  pages is a placeholder of a client-side availability check.
- **OVHcloud**: database prices are per cluster (per-node price × nodes); `-eph` flavors are
  excluded by our ingest by design.
- **OCI**: the pricing pages refuse non-browser clients and render their prices with JavaScript
  (from `cloud-price-list.json`, prices by part number without names), so they are fetched with
  the browser (`browser: true`). The compute pricing page redirects to the price list. The
  PostgreSQL pricing page has two prices only: the fee per OCPU hour and the storage per GB month.
  The cost estimator feed (`cost-estimator-shapes`) is not independent (see `sources.yaml`).
- **UpCloud, Vultr**: marketing/pricing pages answer with a Cloudflare bot challenge, also to the
  browser, so they are saved manually from a browser (see the skill); only the docs are fetched.
  The UpCloud pricing page is the EUR version (`upcloud.com/pricing/`; `/global/` shows USD).
  `calc.upcloud.com` is not blocked, but embeds the UpCloud API responses (prices, zones, database
  plans) that our ingest reads, so it is not an independent source. The Vultr pricing page lists
  all plans (compute, GPU, bare metal, databases), without API names; the Cloud GPU and Managed
  Databases product pages only link to it. Vultr's plans API requires an API key for databases,
  and our ingest reads it anyway.

## Managed database coverage

| vendor | SKUs listed (complete source) | prices | features |
|---|---|---|---|
| AWS | engine support page (PostgreSQL column) | pricing page feed | limits, backups, SLA, versions docs |
| Azure | PostgreSQL compute page + confidential computing page | pricing page (`azure_pricing_html`): single server, all regions | HA, replicas, backups, versions docs |
| GCP | machine series docs (current tiers only) | per-vCPU/GiB rates by edition/series | SLA, quotas, PITR, versions docs |
| OCI | none | cost estimator feed (not independent); PostgreSQL fee on the pricing page | overview, HA, limits docs |
| OVHcloud | prices page | prices page (same in all regions) | capabilities docs |
| UpCloud | configurations docs | pricing page (saved manually, EUR) | backups, HA docs |
| Vultr | none | pricing page (saved manually; plans without API names) | FAQ docs only |

## Extending

- **New page:** add it to `sources.yaml` with the right `kinds`, and `covers`/`complete` only
  if the page really lists every SKU of that pattern. Run `sc-audit fetch --vendor X --page ID`,
  then extract it with the skill.
- **New machine-readable source:** add a parser to `parsers.PARSERS` (and to `URL_RESOLVERS` if
  the URL changes over time), set `parser:` on the page, and add parser tests with a trimmed
  fixture of the source in `tests/fixtures/`. Before adding a JS-rendered page, check its
  network requests (browser dev tools) for a JSON feed our ingest does not read.
- **New vendor:** add a block to `sources.yaml` and, if its SKU names have optional prefixes, an
  entry in `export.SKU_PREFIXES`.
- **New check:** add it to `Comparer` in `compare.py`, give it a finding type and severity, and add
  a test with a small in-memory `Ours` fixture (see `tests/test_audit.py`).
- After a change to the vendor ingest, `sc-audit seed-urls` lists newly cited vendor pages.

## Run outputs

`audit-out/` is git-ignored. A run directory holds:

- `pages/`: snapshots of the vendor pages (raw HTML/JSON, Markdown, `*.meta.json` with the final
  URL, HTTP status, sha256 and fetch time of the kept snapshot, `*.failed.json` with the last
  failed fetch since then);
- `extracted/`: extraction files;
- `ours/`: from `export`;
- `findings.jsonl`, `findings.csv` and `report.md`, plus optional free-form `notes.md` (included in
  `report.md`).

Persistent verdicts are not stored here but in `triage.yaml`, so they survive runs.

## Archiving runs

The raw pages are the evidence behind every finding, but they do not belong in git: about 190 MB
per run (mostly HTML, which also changes on every fetch, so diffs are noise), and verbatim copies
of third-party vendor content should not be published in this public repo. Instead, archive each
run and keep it in private storage (S3 or Google Drive):

```sh
sc-audit archive --out audit-out/2026-10-31
# -> audit-out/2026-10-31.tar.xz           (~9 MB for a full run of all vendors)
#    audit-out/2026-10-31.manifest.json    (same manifest, for a quick look without unpacking)
```

The archive contains the whole run directory, plus:

- `manifest.json`: sha256 and size of every file; the audited dump (`published_at`,
  `published_by`, `sc_crawler_version`); the tool version, git commit and whether the working tree
  was dirty; counts of pages, extractions and findings;
- `config/sources.yaml` and `config/triage.yaml` as used for the run.

`archive` re-reads the archive and verifies all checksums before returning.

**Upload:** keep the archive name, with one folder for all runs:

```sh
# S3
aws s3 cp audit-out/2026-10-31.tar.xz audit-out/2026-10-31.manifest.json \
    s3://<private-bucket>/audit-runs/
# Google Drive (via rclone, with a configured "gdrive" remote)
rclone copy audit-out/2026-10-31.tar.xz gdrive:audit-runs/
rclone copy audit-out/2026-10-31.manifest.json gdrive:audit-runs/
```

**Restore:** download, then `sc-audit verify-archive 2026-10-31.tar.xz` and
`tar -xJf 2026-10-31.tar.xz -C audit-out/`. `sc-audit compare --out audit-out/2026-10-31` works
again on the restored run, given the same data dump.

Reference archived evidence from triage entries with `evidence: audit-runs/2026-10-31.tar.xz`
(relative to the storage root), especially for `confirmed` findings and disputed values.
