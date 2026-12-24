---
name: vendor-audit
description: Audit sc-crawler's ingested vendor data (server and database SKUs, specs, GPUs, CPUs, prices, regions, DB features) against official vendor pages. Use when asked to check, audit or validate vendor data, look for missing or made-up SKUs, or verify prices against vendor docs.
---

# Vendor data audit

Cross-check our published data (the sc-data SQLite dump) against **official vendor
pages only**. Never use third-party sites (comparison sites, blogs, Pulumi/Terraform
docs, Wikipedia, etc.) as evidence.

Division of labor:

- `sc-audit ...` (Python, deterministic; the `audit/` project in this repo) fetches and caches the pages,
  parses machine-readable vendor feeds, compares, and writes the report.
- You (and your subagents) only **extract structured rows from cached pages**,
  then **triage** the findings.

Module design, comparison rules and vendor quirks are documented in
`audit/README.md`; read it before changing the tool or triaging.
The source list is `audit/sources.yaml`. Arguments to this skill
may name vendors (e.g. `hcloud gcp`); default to all vendors.

## 1. Prepare

```sh
# latest data dump
cd ~/projects/sc-data && source .venv/bin/activate && sc-data download ~/downloads/sc-data-all.db
cd ~/projects/sc-crawler && source .venv/bin/activate
pip install -q -e "audit[testing]"   # once: installs the sc-audit command
playwright install chromium          # once: browser for the pages marked `browser: true`

OUT=audit-out/$(date +%F)
sc-audit fetch --out $OUT [--vendor X ...]   # official pages -> $OUT/pages/
sc-audit parse --out $OUT [--vendor X ...]   # JSON feeds and SKU/series lists, no LLM
sc-audit pending --out $OUT --json [--vendor X ...]  # pages left for you
```

When reusing an `$OUT` with extractions written before the `series` field
existed (no `series` on any of their `servers` rows), delete those pages'
`$OUT/extracted/<vendor>/<page>.json` files (not the `.listing.json` files of
the parsers) so `pending` lists them again for extraction. Leave all other
extractions alone.

Check the `fetch` summary table: report pages with HTTP errors or flagged as
likely JS-rendered to the user. Pages marked `browser: true` in `sources.yaml`
(OCI pricing pages) are fetched with Playwright's headless Chromium, as it is:
default user agent, no stealth patches. **Do not try to work around bot
protection**: no spoofed or tuned user agents, no stealth or anti-detection
tools, no attempts to pass bot challenges (e.g. Cloudflare's "Performing
security verification"), and do not switch a blocked page to `browser: true`
when the browser gets the same challenge. Those pages are saved from the
user's own browser instead (see below).

### Pages saved manually

These official pages answer every automated client with a Cloudflare bot
challenge (HTTP 403 in the `fetch` table), so they are saved from the user's own
browser. At the start of the run, ask the user to save all of them in one go, or
to let you do it with the Claude in Chrome extension (see below):

| vendor | page id | URL | what to check before saving |
| --- | --- | --- | --- |
| upcloud | pricing | <https://upcloud.com/pricing/> | prices in EUR (€); not the `/global/` (USD) page |
| upcloud | managed-postgresql | <https://upcloud.com/global/postgresql-managed-databases/> | plan tables loaded (only specs and features are used) |
| upcloud | data-centres | <https://upcloud.com/data-centres> | the location list (no prices) |
| vultr | pricing-compute | <https://www.vultr.com/pricing/compute/> | the plan tables of all compute types |
| vultr | pricing-gpu | <https://www.vultr.com/pricing/gpu/> | the GPU plans with prices |
| vultr | pricing-bare-metal | <https://www.vultr.com/pricing/bare-metal/> | the plan table with prices |
| vultr | pricing-databases | <https://www.vultr.com/pricing/databases/> | the PostgreSQL plans with prices |
| vultr | bare-metal | <https://www.vultr.com/products/bare-metal/> | the plan cards with prices |
| vultr | locations | <https://www.vultr.com/features/datacenter-locations/> | the location list (no prices) |

Steps for each page:

1. Open the URL in Chrome and wait until the page has fully loaded (pass the
   security check if shown).
2. Scroll to the bottom, so that lazily rendered sections are in the page. No
   tabs or selectors need changing: the hidden category tabs are in the saved
   HTML too.
3. File → Save Page As… → "Webpage, Complete" (it saves the rendered page;
   "HTML Only" saves the page as first downloaded). Only the `.html` file is
   imported, not the `_files` folder.
4. Import it:
   `sc-audit import-page <vendor> <page id> ~/Downloads/<file>.html --out $OUT`.
   A "little content" warning means the page was saved before it loaded.

`fetch` keeps imported pages (marked `manual` in their metadata). If the user
cannot save some of them, go on: `compare` reports the missing priced pages as
`NO_PRICES_EXTRACTED`.

After the last import, run `sc-audit pending` again and extract from that list: the
earlier one does not have the imported pages.

#### With the Claude in Chrome extension

In the run of 2026-12-22, all of these pages opened normally in the user's own
Chrome while Claude controlled it with the
[Claude in Chrome](https://claude.ai/chrome) extension, although `sc-audit fetch`
got a 403. Do this only when the user agrees to it:

- Use only the Chrome profile that the user names, best a separate one for this.
  The extension has to be logged in with the same claude.ai account as Claude Code.
- Tell the user before you start that Chrome shows a "started debugging this
  browser" bar, also in the windows of their other profiles.
- Do steps 1 and 2 above for each page and reject the optional cookies. Then
  download `document.documentElement.outerHTML` as
  `audit-<vendor>-<page id>.html` with the JavaScript tool, and import it.
- Chrome blocks the second download from a site until the user allows
  "automatic downloads" for it, so ask them to watch for that prompt.
- If a page shows a security check, stop there: only the user may pass it.
- Open only the pages of the table, and close the tab at the end.

## 2. Extract (subagents)

Get the schema with `sc-audit schema`. Split the `pending` pages into
batches (one vendor per batch; at most ~10 pages or ~400k characters per batch,
e.g. split Azure's per-series pages), and start one `general-purpose` subagent
per batch in parallel, with the extraction brief below plus its list of pages
(each with `markdown`, `output`, `kinds`, `region`, `currency`, `notes`).

Run the subagents on a cheaper model: always pass `model: "sonnet"`. Extraction
needs no reasoning about our data, but it does need accurate transcription of long,
dense tables (hundreds of rows, footnotes, merged headers, unit conversions) and
strict schema compliance, where Haiku drops or misreads rows more often. A wrong
extraction costs a triage round, which is more than the model price saved. Do not
use the parent model (e.g. Opus) for extraction.

Do not give subagents any of our own data or findings: they must extract what
the page says, without being anchored on our values.

### Extraction brief (pass to every subagent verbatim, plus the schema)

> You extract structured data from official cloud vendor pages that were saved as
> Markdown files. For each assigned page, read the whole file with the Read tool
> (use offset/limit for large files; read every part), then write one JSON file to
> the given `output` path, matching the `Extraction` JSON schema. Set `vendor`,
> `page_id`, `extracted_at` (current UTC time, ISO 8601), and
> `extracted_by: "claude-code"`. Fill only the lists matching the page `kinds`:
> `server_specs`/`gpu`/`lifecycle` → `servers`, `server_prices` → `server_prices`,
> `component_rates` → `component_rates`, `db_specs` → `db_specs`, `db_prices` →
> `db_prices`, `db_features` → `db_features`, `regions` → `regions`.
>
> Rules:
> - Use only information on the page. Never fill values from memory or other
>   sources. If a value is not stated, leave it null. Never compute a value the
>   page does not state, except for the unit conversions below.
> - One row per SKU (and per region/allocation for prices) in every table on
>   the page; do not skip rows and do not summarize ranges.
> - `sku`: the exact API/instance type name if shown (e.g. `cx23`,
>   `Standard_D4s_v5`, `n2-standard-4`, `ecs.g7.xlarge`, `db.m6i.large`, `b3-8`),
>   otherwise the name as displayed.
> - `series` (servers only): the series or family the page lists the SKU under,
>   exactly as written in the page or section heading (e.g. `Dldsv5`, `M5`, `N2`,
>   `Msv2 Medium Memory`, `CX`); null if the page does not group SKUs by series.
> - `evidence_quote`: a short verbatim snippet (the table row or sentence, at most
>   300 characters) that supports the row.
> - Units: memory in GiB (treat RAM "GB" as GiB unless the page explicitly says
>   decimal GB); disks in GB as displayed (1 TB = 1000 GB); network in Gbps (the
>   maximum or "up to" value); `gpu_memory_total_gib` summed over all GPUs;
>   `cpu_speed_ghz` is the max/turbo clock.
> - Prices: net prices excluding VAT; Linux/no-license prices only (skip Windows,
>   SQL Server, reserved and savings plans); `allocation` is `spot` for
>   spot/preemptible prices; keep the `unit` as shown (`hour` or `month`; prefer
>   hourly if both are shown, never convert yourself); ISO currency code;
>   `region` as the vendor's region code if stated, else null (the page default
>   region applies).
> - Component rates (per vCPU, per GiB of memory, per GPU, per GiB of local SSD):
>   `sku_prefix` is the machine series prefix the rate applies to (e.g. `n2-`,
>   `c3d-`), or the database tier prefix (`target: database`, with `ha_level`
>   when the page distinguishes zonal and regional/HA rates).
> - Database prices: set `ha_level`, `ha_strategy`, `nodes` and `deployment` only
>   as stated on the page.
> - Database features: only explicit values (`sla` as a percentage number,
>   `max_read_replicas`, `continuous_backups_days` = maximum point-in-time
>   recovery window, `storage_extra_max_gb`, `engine_versions` = supported major
>   versions). Use `applies_to` (regex on SKU names) when a value only applies to
>   some tiers.
> - `status`: only when the page states it for the SKU or its family:
>   `unavailable` (currently not orderable, sold out, end of sale),
>   `previous_generation`, `retiring` (retirement announced) or `retired`;
>   otherwise null. Ignore availability notes shown identically for every SKU
>   (static placeholders of client-side availability checks).
> - Lifecycle pages: `servers` rows with `sku` and `status` (`previous_generation`,
>   `retiring`, `retired`) and nothing else, one row per size when sizes are listed,
>   otherwise one row per series with the series name as `sku`.
> - Regions: one row per region with the vendor's region code, name and zone count
>   if stated.
> - Put anything that limits the extraction (truncated tables, JS placeholders,
>   prices shown only for a different region or currency) in `notes`.
>
> After writing the files, run
> `sc-audit validate --out <OUT> --vendor <vendor>` and fix any errors.
> Reply with one line per page: page id, row counts, and notes.

## 3. Compare

```sh
sc-audit validate --out $OUT
sc-audit compare --out $OUT --db ~/downloads/sc-data-all.db
```

This writes `$OUT/report.md`, `findings.csv` and `findings.jsonl`. Re-run
`compare` for all vendors at the end, as each run overwrites the report.

### Bundled disk speed

`storage_read_iops_max`, `storage_write_iops_max`, `storage_read_throughput_max`
and `storage_write_throughput_max` (MB/s) hold the vendor-published max speed of
the disks bundled with a server; NULL means not collected: either the vendor
does not publish it, or our lookup misses it. AWS, GCP, Alibaba, UpCloud and part
of Azure (NVMe sizes) fill them from hardcoded docs tables, so a new server type
can stay NULL until someone updates the table. The same speeds are stored per
disk entry in `storages` (AWS and Alibaba split the docs totals evenly), so the
entries add up to the server totals (within rounding), except Alibaba i2/i2g:
their documented per-disk figures exceed the instance limit or the instance IOPS
is not published. The totals only add up the disks with a known speed, so a
server can have totals while one of its disks (e.g. the Azure NVMe disks next to
a temp disk) has none. The crawler logs a warning for unknown Alibaba Cloud,
AWS, GCP and UpCloud types, but not for Azure NVMe sizes missing from its table,
so do not rely on the logs. List the bundled disk entries without any speed:

```sh
sqlite3 ~/downloads/sc-data-all.db "SELECT DISTINCT s.vendor_id, s.server_id,
  json_extract(d.value, '$.storage_type') AS disk_type,
  json_extract(d.value, '$.description') AS disk_description
  FROM server s, json_each(s.storages) d
  WHERE s.status = 'ACTIVE'
  AND s.vendor_id IN ('alicloud', 'aws', 'azure', 'gcp', 'upcloud')
  AND json_extract(d.value, '$.read_iops_max') IS NULL
  AND json_extract(d.value, '$.write_iops_max') IS NULL
  AND json_extract(d.value, '$.read_throughput_max') IS NULL
  AND json_extract(d.value, '$.write_throughput_max') IS NULL
  ORDER BY 1, 2"
```

For each one, check the docs page cited next to the table in
`src/sc_crawler/vendors/_<vendor>.py`. Tables match by server type, by family
(e.g. Alibaba HDD and i1 per-disk figures) or by disk count (GCP Local SSD), so
first check how the lookup matches: a missing family or disk count may cover
several server types. If the page now has the figures, tell the user which
entry to add. Expected gaps: types the docs leave blank (AWS
`_INSTANCE_STORE_IOPS_NOT_PUBLISHED`, Azure HBv2 and the ND/NV GPU sizes, e.g.
`Standard_ND96isr_H100_v5`, whose pages list disk sizes only), and GCP types below
`_LOCAL_SSD_MIN_VCPUS` (e.g. `a2-ultragpu-1g`), and the HBv3 temp disks (API
figure above the NVMe speed, left empty). Put the result in `$OUT/notes.md`.

## 4. Triage

Verdicts are persistent: they live in `audit/triage.yaml`
(version-controlled, applied on every `compare` run, format documented at the top
of the file and in the module README). Humans edit the same file. Never change or
remove entries written by a person (`by:` not starting with `claude`) without
asking; propose the change instead.

Only triage findings without a verdict (the `triage` column of `report.md` is
empty; untriaged rows are listed first). For every untriaged `high` finding (and a
sample of `medium` ones), open the cached Markdown page
(`$OUT/pages/<vendor>/<page>.md`) and decide:

- `confirmed`: the page clearly states a different value than ours;
- `false_positive`: the extraction or the comparison is wrong (also fix the
  extraction JSON if it misread the page, and re-run `compare`);
- `expected`: a known, accepted difference (by design or a modelling choice);
- `to_verify`: needs a check against the vendor API/console, e.g. two official
  sources disagree; say which.

`NO_PRICES_EXTRACTED` findings mark priced pages without any price row (not
fetched or imported, not extracted, or the page has no readable prices). Report
them to the user. Triage one as `expected` (pinned with `page:`) only when the
page has no per-SKU or per-unit prices at all (e.g. OCI `preemptible`, which only
states a discount), never when the fetch or the extraction failed.

Series findings compare how SKUs are grouped: `SERIES_SPLIT` (one vendor series
in several of ours) and `SERIES_MERGED` (several vendor series in one of ours) are
usually real bugs in the series rules of the vendor module; `SERIES_NAME` is a
spelling difference only, triaged as `expected` (one entry per pattern) once the
naming is accepted.
Our `series` is what the vendor calls a line of servers, also when the API has
no such field (e.g. a "plan" at Hetzner, a "range" at OVH, the GPU family at
Vultr, the edition at Alibaba RDS, the TPU version at GCP), and NULL when there
is none (e.g. the UpCloud plans without GPU, the Vultr bare metal plans). The
series check skips NULL rows (`series_missing_in_db` in the stats); do not
report them as missing.

Storage findings (`STORAGE_IDS_MISSING`, `STORAGE_IDS_EMPTY`) check our data
only, so there is no page to open: `STORAGE_IDS_MISSING` (NULL) is usually a gap
in `inventory_servers` / `inventory_databases` (e.g. rows the vendor API no
longer returns); for `STORAGE_IDS_EMPTY`, check the comment next to
`compatible_storage_ids` in the vendor module: some SKUs cannot attach storage by
design (bare metal), others are gaps. Alibaba only answers the disk categories
of instance types that the availability lists (in any stock status): types with
no answer in any region stay NULL unless the docs list their disks
(`_DOCS_DISK_CATEGORIES` in `_alicloud.py`); when a vendor page states the
supported disks of such a family, propose adding it there.

`BOOTABLE_NOT_COMPATIBLE` (a boot storage in `bootable_storage_ids` that cannot
be attached to the server) is always a bug in the vendor module.
`bootable_storage_ids` itself is not compared against vendor pages: its rules are
documented next to the field in each vendor module (e.g. AWS st1/sc1, Azure Ultra
and Premium SSD v2, UpCloud plan tier, Vultr VX1); check those
docs links when a vendor changes its boot disk options.

For confirmed findings, look at the `code_hint` function in
`src/sc_crawler/vendors/_<vendor>.py` and name the likely cause (hardcoded table,
regex, unit conversion, price formula) in the `note`. Do not change ingest code as
part of the audit unless the user asks.

Add one entry per pattern (not per SKU when a regex covers them), with
`by: claude (...)` and today's `date`. Pin `ours`/`theirs` for false positives
tied to specific values, so they expire when the data changes. Put specific
entries before general ones (first match wins). Re-run `compare`, then review the
"Stale triage entries" section of `report.md`: stale entries mean a fix landed,
or a page, an extraction or the scope of the run changed. Propose deleting an
entry only when the issue it records is fixed (e.g. a fix in our code has reached
the audited data); keep all other stale entries.

Free-form notes for a single run can go to `$OUT/notes.md` (included in
`report.md`). Finally, summarize the new confirmed issues for the user, most severe
first, with the counts of false positives per type.

## 5. Archive

```sh
sc-audit archive --out $OUT
```

This packs the run (pages, extractions, findings, config) into `$OUT.tar.xz` with a
manifest and verifies it. Tell the user to upload both the archive and
`$OUT.manifest.json` to the private `audit-runs/` folder (S3 or Google Drive, see
the README). Do not upload yourself. Set `evidence: audit-runs/<run>.tar.xz` on the
triage entries added in this run.

## Maintaining the sources

- `sc-audit seed-urls` lists vendor URLs cited in our code and docs that
  are not yet in `sources.yaml`.
- When a page is JS-rendered, first look for the feed it loads its data from
  (the JSON requests of the page, e.g. with Playwright's `page.on("response")`):
  if our ingest does not read it, propose it as a page with a parser (as the
  Azure VM pricing feeds). Otherwise, or when a page moved, look for an
  official replacement with WebSearch restricted to the vendor's
  `allowed_domains`, and propose the `sources.yaml` change to the user.
- Mark pages `complete: true` only if they list every SKU matching `covers`;
  this drives the "not at vendor" (possibly made-up SKU) findings.
