## v0.14.0 (December 17, 2026)

Breaking changes:

- Run `sc-crawler rehash` after upgrading a database to this version: the
  `pull`, `sync`, `copy` and `hash` commands stop with an error on a database
  until its `content_hash` columns are filled. After every later schema
  upgrade, `sc-crawler rehash` recomputes the tables that the migration put
  out of date (#231)
- Every table has a new `content_hash` column, so code selecting the columns
  of a table by position, or checking an exact list of columns, needs an
  update (#231)
- `sc-crawler hash` returns a different value for the same data once, as it
  hashes the stored content hashes and statuses of the rows instead of the
  full rows (#231)
- Python API: the `ignored` argument of `ScModel.hash` and
  `sc_crawler.utils.hash_database` is removed, as the hashed columns are fixed:
  all columns except the primary key, `status` and `observed_at`. Row-level
  hashes are `<content_hash>:<status>` (#231)

Breaking changes:

- `alicloud`: the series of the databases is the edition, as in the "Series"
  column of the Alibaba Cloud docs: `Basic`, `High-availability` or `Cluster`
  (was the start of the instance type, e.g. `pg.x4` of `pg.x4.large.2c`: use
  the database name to group by it). Databases that the API no longer returns
  keep their earlier series (#230)
- `gcp`: the series of the TPU machine types is their TPU version, as the
  Google docs group them: e.g. `v5e` (was `ct5lp`), `v6e` (was `ct6e`) and
  `v7x` (was `tpu7x`); empty for `tpu7`, which no doc lists. The earlier value
  is the prefix of the server name (#230)

New features:

- `content_hash` column in every table: 16 hexadecimal characters of the SHA-1
  hash of the row's content (all columns except the primary key, `status` and
  `observed_at`), used to detect changes. It is left out of `model_dump()` and
  the API responses built from the table models (#231)
- `zzz_table_versions` table: the hash version and a fingerprint of the hashed
  columns of each table, describing the stored content hashes of the
  database (#231)
- `sc-crawler rehash` command: recomputes the content hashes of the tables
  that are out of date (`--all` for every table, `--tables` for some), keeping
  `observed_at`, also in the `_scd` tables. With `--check`, it reports the rows
  with a missing or different content hash without writing anything. In the
  `_scd` tables, only the latest version of each row is rehashed and checked,
  as returned by the views; the older versions keep their stored hash or
  `NULL` (#231)
- `Inspector`: LLM benchmark scores are also loaded from the per-model
  `llm__<subtask>` result folders (falling back to the single `llm` folder),
  and the task rules (`block_reasons`) treat `<task>__<subtask>` names as their
  parent task. The `environment.duration` of LLM scores is now the duration of
  the model's own run instead of the whole LLM task (#209)
- `inspector_tasks` and `images` fields in the `Benchmark.source` column of
  measured benchmarks: the Inspector task(s) producing the scores (e.g.
  `stressngfull` for `stress_ng:div16`, `llm` for `llm_speed:*`) and their
  container image(s) from the k8s-inspector task catalogue, without digests
  (e.g. `ghcr.io/sparecores/stress-ng:main`). The `pull` command reads the
  catalogue from GitHub, or from a local copy set in the
  `SC_CRAWLER_INSPECTOR_TASKS_PATH` environment variable, and fails if the
  catalogue is not available

Improvements:

- `sc-crawler sync` compares only the primary key, content hash and status of
  the rows, and reads full rows only for the new, updated and deleted rows, in
  batches (#231)
- `sc-crawler copy` and `sc-crawler sync` write the stored content hashes of
  the rows they copy, and `copy` also copies the `zzz_table_versions`
  rows (#231)
- `sc-crawler dump` leaves out the `content_hash` column by default, like
  `observed_at` (#231)
- `llm_speed:text_generation` and `llm_speed:prompt_processing` scores of
  the Llama 3.3 70B model measured on CPU between May 26 and December 10, 2026
  have a value in the `note` column of the `benchmark_score` table:
  resource-tracker versions 0.1.7 to 0.1.18 slowed down these runs, so their
  text generation speed is likely underestimated by about 30% and their prompt
  processing speed by 5-17%. CPU runs of the smaller models were slowed down by
  up to about 6% in the same period, and their scores have no note. The notes
  go away when the servers are benchmarked again (#227)
- `aws`: the `Server.retirement_date` column of the RETIRED server types without
  a date: `f1.*` and `p3.*` December 20, 2025, `g3.*` and `g3s.*` October 31,
  2025, `g4ad.*` September 1, 2026 (start of the launch restrictions), and `a1.*`
  December 6, 2026, the day of their last spot price, as AWS has not documented
  their end of sale (#228)
- `upcloud`: the `Server.retirement_date` column of the RETIRED Developer,
  General Purpose, High CPU and High Memory plans is April 16, 2026 (#228)
- `azure`, `gcp`: the task rules (`block_reasons`) allow benchmarking all
  managed databases that support single-node deployment, and the cheaper tasks
  and `pgbench_postgres_ro_durable` on their underlying servers, despite the
  exhausted cloud credits. Before, only the `azure` ones with less than 1 TiB of
  memory were allowed. Servers related only to inactive databases are no longer
  allowed (#229)

Fixes:

- The `cicd` workload profile (now version 2.1) uses multi-core Brotli
  compression, as its component label and rationale say. Before, it used the
  single-core results (#219)
- The descriptions of the workload profile benchmarks show fractional
  component weights, e.g. 2.5% for the SIMD and floating point components of
  the `llm` workload profile (was 2%) (#219)
- `azure`: on-demand and spot `server_price` rows are active only in the
  regions where the Resource SKUs API offers the VM size. The Retail Prices
  API also has meters in regions where the size cannot be deployed (e.g.
  `westindia`, `qatarcentral`), which listed about 10% of the active size and
  region pairs as available by mistake. Sizes missing from the Resource SKUs
  API keep their prices in all regions (#210)
- `azure`, `gcp`, `alicloud`, `aws`: server prices are active only in active
  zones. Before, the prices were also stored in inactive zones, e.g. the dummy
  `0` zone of the Azure regions that got availability zones since
  (`japanwest`, `austriaeast`, ...), two inactive GCP zones, and the AWS spot
  prices still reported for inactive zones. `ovh` and `oci` count only
  the active zones of a region to decide if it is multi-AZ (#215)
- `upcloud`: the new Piteå region (`se-pit1`) is added to the known
  locations (#213)
- `pull`: only runs with `SENTRY_ENVIRONMENT=production` check in to the
  `crawler-pull-<vendor_id>` Sentry Crons monitors, so development runs no
  longer create monitors that then alert on missed check-ins
- `gcp`: the shared-core `f1-micro` and `g1-small` servers are in the `n1`
  series, as in the Google docs (was `f1` and `g1`) (#216)
- `gcp`: the shared-core `db-f1-micro` and `db-g1-small` databases support up
  to 10 read replicas, like the other tiers (`Database.max_read_replicas`
  column, was 0) (#216)
- `gcp`: the bare metal `z4d-highmem-384-standardlssd-metal` server has
  prices (was skipped, as its billing SKUs were not found) (#216)
- `gcp`: the spot prices of the bare metal servers (e.g.
  `c4-highmem-288-metal`) are no longer active (existing rows are marked
  `INACTIVE`), as Spot VMs don't support bare metal instances; their on-demand
  prices stay (#216)
- `aws`: the bundled NVMe storage size of the RDS instance classes
  (`Database.storage_size` column and the `description`) is the instance store
  size of their EC2 instance type in GB when that server is known (in the same
  pull or the database), e.g. 118 GB on `db.r6gd.large` (was converted from
  GiB, 7.4% too large, e.g. 127), and 5700 GB on `db.m8gd.24xlarge`, where the
  RDS Price List says 118 GB; otherwise the Price List value is used, in GB
  (#216)
- `aws`: the memory of the RDS instance classes is the memory of their EC2
  instance type when that server is known (in the same pull or the database),
  as the RDS Price List has been wrong for some classes (e.g. 256 GiB instead
  of 192 GiB on `db.m8g.12xlarge`); otherwise the Price List value is kept
  (#216)
- `upcloud`: the plan disk size of the servers (`Server.storage_size` column
  and the `storages` entry) is converted from GiB to GB, like the database
  plans, e.g. 27 GB for the 25 GiB disk of `1xCPU-1GB` (was 25) (#216)
- `upcloud`: `bootable_storage_ids` of plans with included storage also lists
  the slower tiers (`standard` and `hdd` on `maxiops` plans, `hdd` on
  `standard` plans), which the API accepts for the OS disk (#222)
- `alicloud`: the disk categories behind `bootable_storage_ids` and
  `compatible_storage_ids` are asked for the instance types listed in a region
  in any stock status (was: in stock only), and for the types without an answer
  in all other regions too, so sold out types, and types listed only in
  other regions, get them.
  `ecs.s2.small` gets its system disk categories from the API, and its data disk
  ones depend on the DataDisk answer, instead of the docs-based `cloud` (#222)
- `gcp`: `compatible_storage_ids` of the `c2d`, `e2`, `n1`, `n2` and `n2d`
  series no longer lists Hyperdisk Balanced and Balanced HA, which the API
  rejects without Google's account team allow-listing the project. `m4` also
  lists Hyperdisk Throughput (#222)
- `aws`: the Trainium3 accelerators of the `trn3` servers (e.g.
  `trn3.48xlarge`), listed among the GPUs by the API, have the `NPU`
  accelerator type (was `GPU`) and `AWS` as their manufacturer (was
  `Annapurna`), like the other Trainium and Inferentia servers (#226)
- `gcp`: the `a4x-maxgpu-4g-metal` server is in the `a4x-max` series (A4X Max
  in the Google docs, was `a4x`) (#230)
- `aws`: the series of the high memory and Trn2 servers follow the AWS product
  pages: the U7i servers are in one `u7i` series (was e.g. `u7i-12tb` and
  `u7in-16tb`), the older High Memory (U-1) ones in `u-1` (was e.g. `u-6tb1`),
  and `trn2u.48xlarge` is in `trn2` (was `trn2u`). Servers that the API no
  longer returns keep their earlier series (#230)

Database migrations:

- Updated the comments of the `family` and `series` columns of the `server`,
  `server_scd`, `database` and `database_scd` tables (PostgreSQL only, SQLite
  has no column comments). No rows are changed (#230)

Maintenance:

- The package documentation is only published on
  [docs.sparecores.com/crawler](https://docs.sparecores.com/crawler): the
  MkDocs site (sparecores.github.io/sc-crawler) is no longer updated. The
  `mkdocs` extra is replaced by the `docs` extra with the dependencies of
  `scripts/gen_md_docs.py` only (#232)

Database migrations:

- New columns in the `country`, `compliance_framework`, `vendor`,
  `vendor_compliance_link`, `region`, `zone`, `storage`, `server`,
  `server_price`, `server_description`, `storage_price`, `database`,
  `database_price`, `database_storage`, `database_storage_price`,
  `traffic_price`, `ipv4_price`, `benchmark`, `benchmark_score` and
  `archive_rule` tables and their `_scd` tables: `content_hash`. The migration
  does not fill it: run `sc-crawler rehash` after the upgrade. On PostgreSQL
  SCD databases, recreate the views over the `_scd` tables to include the new
  column (#231)
- Created the `zzz_table_versions` table, empty after the migration (#231)

## v0.13.1 (December 4, 2026)

New features:

- `Server.bootable_storage_ids` column: the `compatible_storage_ids` that can
  also be the boot (OS) disk of the server, an empty list if none of them can
  (e.g. servers booting from their local disk), empty (NULL) when not known. Per
  vendor: `aws` all EBS volume types but `st1` and `sc1`; `azure` all but Ultra
  Disk and Premium SSD v2; `gcp` all but Hyperdisk Extreme, ML and Throughput,
  and only Persistent Disk on the older `c2d`, `e2`, `n1`, `n2` and `n2d`
  series; `alicloud` the system disk categories of the instance type; `upcloud`
  the storage tier included in the plan (e.g. Standard for Starter plans), any
  tier for plans without included storage; `hcloud` none; `vultr` High
  Performance Block Storage on VX1 plans, none on the others; `ovh` all
  compatible volumes; `oci` all but Lower Cost (#194)
- `alicloud`: `cloud_auto` (ESSD AutoPL; the price covers the capacity at
  baseline performance) and `cloud_essd_entry` (ESSD Entry) storages with their
  prices (#194)
- `aws`: support the new adaptive EBS volume types (`gp3a`, `io2a`). Their
  storage prices are tiered, with a cheaper tier above 500 GiB per volume
  (`StoragePrice.price_tiered`), and both are added to the
  `compatible_storage_ids` of servers that can attach EBS volumes (#206)
- `alicloud`: database inventories for ApsaraDB RDS for PostgreSQL: the
  instance types of the Basic, High-availability and Cluster Editions with
  their pay-as-you-go prices, and the ESSD storage options priced per edition
  (e.g. `cloud_essd-ha`). Cluster Edition prices are stored for 2 nodes. To
  limit the throttled API calls, not all PostgreSQL versions are checked in
  all zones, so `engine_versions` may miss a version offered only in some
  zones (#181)
- `pull`: when `SENTRY_DSN` is set, each vendor pulled successfully in a full
  run (all records) checks in to a `crawler-pull-<vendor_id>` Sentry Crons
  monitor, created on its first check-in with a 3-hour interval and a 6-hour
  margin. Sentry then reports vendors that had no successful full pull for 9
  hours, which the crawl job does not show unless all vendors fail. A vendor
  that never had a successful full pull has no monitor (#207)

Improvements:

- `alicloud`: the descriptions of the `cloud_essd-pl0` to `cloud_essd-pl3`
  storages name the API values they stand for (`DiskCategory=cloud_essd` and the
  `PerformanceLevel`) (#194)

Fixes:

- `pull`: a vendor failing on an empty database is counted as failed, so the
  pull exits with an error when all vendors fail. Before, the failed vendor
  could not be logged after the rollback, and the pull exited successfully (#207)
- `alicloud`: `compatible_storage_ids` lists the disk categories of the instance
  type itself, no longer those of every instance type in its zone (e.g. no ESSD
  for `n4`, which supports only standard SSDs and ultra disks). Instance types
  sold out in every region get the list documented for their family (`d1`,
  `gn5`, `gn8v`, `r6a` and `s2.small`), otherwise stay empty (NULL). The list is
  the union over all regions (#194)
- `aws`: instance types no longer returned by the API (e.g. `a1`, kept `ACTIVE`
  by spot prices) get their series, family (the category of the Pricing API) and
  `compatible_storage_ids` (all EBS volume types) when their series is empty,
  whatever their status (#194)
- `gcp`, `upcloud`: storage `min_size` and `max_size` are in GB, the documented
  unit, instead of GiB, e.g. 64 TiB is 70369 instead of 65536 (#194)
- `gcp`, `upcloud`, `alicloud`: storage prices are per GB-month, converted from
  the per GiB-month (or GiB-hour) vendor prices, so they match the sizes in GB
  (about 7% lower than before) (#194)
- `azure`: the VM series are named as in the Microsoft docs, also for the sizes
  that did not follow the naming convention and had the SKU family of the API
  as series: the memory class of the M series (`Msv2 Medium Memory`,
  `Mdsv3 Very High Memory`), `Bv1` instead of `Bs` for the original B series,
  the confidential computing `_cc_` sizes
  (`DCas_cc_v5`), and the GPU, HPC and older series (`ND-H100-v5`, `NCv3`,
  `HBv2`, `FX`, ...). Names with spaces in the docs of the GPU series are
  written with hyphens.
  The PostgreSQL databases take the series of the server they run on (#189)
- `aws`: skip the Multi-AZ prices of `gp3` and `io2` volumes, which have the
  same volume type and could overwrite the single-AZ storage prices (#206)
- `alicloud`: add the new Amsterdam region (`eu-west-3`) to the known
  locations, as the region inventory failed on it (#181)
- `alicloud`: mark the regions with "Closed Down" in their name (e.g.
  `cn-nanjing`) inactive (#181)
- `alicloud`: retry throttling, network errors and HTTP 5xx responses (e.g. in
  the availability zone lookups, instead of marking the region inactive), and
  log failed price lookups as a warning once per error code (#181)
- `alicloud`: keep the spot prices sampled in earlier runs active until a new
  sample finds no spot price, the instance type is no longer sold on-demand in
  the zone, or the region is inactive. Before, only the spot prices of the
  latest run stayed active (#181)

Maintenance:

- Replaced the per-region `DescribeZones` call of the `alicloud` server
  inventory with a `DescribeAvailableResource` call per instance type and
  region, for the data and for the system disks (about 8,900 calls each, about
  10 to 20 more minutes per full pull) (#194)

Database migrations:

- New columns in the `server` and `server_scd` tables: `bootable_storage_ids`.
  The migration does not backfill it; the next inventory refresh fills it for
  all vendors (#194)

## v0.13.0 (December 1, 2026)

Breaking changes:

- `Server.hypervisor` is an enum instead of free text.

New features:

- `Server.hypervisor` marks bare metal servers explicitly with `BARE_METAL`, so
  an empty value means unknown.

Fixes:

- Support hashing of date columns (e.g. `retirement_date`).
- `vultr`: the GPU model, count and memory of Dedicated Metal GPU (`vdm`)
  plans are taken from the plan ID, as the API only returns the GPU brand.
  This fixes the missing GPUs of e.g. `vcg-a16-6c-60g-16vram` and
  `vcg-a100-12c-120g-80vram`. The per-GPU memory of A100 GPUs is 80 GiB instead
  of 40 GiB. `vcg-mi325x-252c-2872g-1536vram` has 8 MI325X GPUs (2048 GiB)
  instead of 6 (1536 GiB), inferred from the bare metal plan with the same
  prices (`vbm-256c-3072gb-8-mi325x-gpu`) (#198)
- `vultr`: the memory in server and database descriptions is rounded to two
  decimals without trailing zeros, e.g. `16 GiB` instead of `16.0 GiB` (#198)

Maintenance:

- `sc-crawler copy` streams the rows of each table and bulk inserts them in a
  single transaction to reduce its run time and memory usage.

Database migrations:

- Convert the `hypervisor` column of the `server` and `server_scd` tables from
  text to the new `hypervisor` enum (a new enum type in PostgreSQL). The
  migration converts the existing values, also the historical rows of the SCD
  table (`nitro` → `NITRO`, `xen` → `XEN`, `KVM` and `QEMU` → `KVM`, `Microsoft
  Hyper-V` → `HYPER_V`). Other values are set to empty, also in the SCD history.
  `BARE_METAL` is set for all vendors from the next inventory refresh.

## v0.12.0 (November 21, 2026)

New features:

- `Server.retirement_date` and `Database.retirement_date`: the retirement date
  announced by the vendor for `PLANNED_FOR_RETIREMENT` and `RETIRED` records,
  i.e. the end of support (shutdown) if published, otherwise the end of sale.
  Empty when no date was announced or it is not known (#195)

Fixes:

- Keep the `PLANNED_FOR_RETIREMENT` and `RETIRED` status of servers and
  databases no longer returned by the vendor, instead of setting them to
  `INACTIVE` (#195)
- `gcp`: the deprecated `n1-megamem-96` and `n1-ultramem-40/80/160` machine
  types are archived with archive rules, as GCP renamed them to
  `m1-megamem-96` and `m1-ultramem-40/80/160` (the old names are aliases). The
  deprecated `z3-highmem-88` and `z3-highmem-176` are archived as well, as
  their API replacements (`z3-highmem-88-highlssd` and
  `z3-highmem-176-standardlssd`) have the same specs and prices (#195)
- `oci`: the previous generation `Standard2`, `Standard.E2` (except for the
  Always Free `VM.Standard.E2.1.Micro`) and `Standard.E3` shapes are
  `PLANNED_FOR_RETIREMENT` instead of `ACTIVE`, as these are past their end of
  orderability date, but can still be ordered (#195)
- `ovh`: PostgreSQL SKUs with an end of sale date of their plan or flavor are
  `PLANNED_FOR_RETIREMENT` (or `RETIRED` after that date) instead of `ACTIVE` (#195)

Database migrations:

- Add the `retirement_date` column to the `server`, `server_scd`, `database`
  and `database_scd` tables (#195)

## v0.11.1 (November 20, 2026)

New vendors:

- Oracle Cloud Infrastructure (`oci`): regions, availability domains, servers
  (shapes) with on-demand and preemptible prices, block volumes, traffic and
  IPv4 prices. Flexible shapes are listed as a grid of OCPU and memory
  configurations, each stored as a separate server (e.g.
  `VM.Standard.E5.Flex.4-32`). Managed PostgreSQL (OCI Database with
  PostgreSQL) shapes are listed as databases with single-node, single-zone and
  multi-zone readable cluster prices, and the performance tiers of the database
  optimized storage as database storages (#180)

New features:

- `Server.storage_read_iops_max`, `storage_write_iops_max`,
  `storage_read_throughput_max` and `storage_write_throughput_max`: the
  vendor-published maximum performance of the bundled (local) disk(s), summed
  over the disks with a known speed, also of different types (a theoretical
  total; partial if only some disks have a known speed). Empty when the vendor
  does not publish it. Populated for Alibaba Cloud, AWS, GCP and UpCloud from
  the vendor docs, for Azure from the API (with docs for the NVMe disks of
  L-series and HPC sizes), and for OVH from the catalog (read IOPS only). (#182)
- `Disk` items of `Server.storages`: `read_iops_max`, `write_iops_max`,
  `read_throughput_max` and `write_throughput_max`, the same speeds per
  entry. Where the vendor only publishes server totals over identical disks
  (AWS, most Alibaba Cloud types), the totals are split evenly; Alibaba Cloud
  i2/i2g use their documented per-disk figures. `storages` now lists one
  entry per drive also for the GCP Local SSD partitions and the Azure NVMe
  disks (e.g. 10 x 1,920 GB on `Standard_L80as_v3`, was one entry of the total
  size), and is now also filled for Alibaba Cloud (one entry per local disk)
  and UpCloud (the plan disk). Azure temp disk speed is the API's combined
  temp disk and host cache limit, left empty when above the NVMe speed of the
  same size (HBv3). Alibaba Cloud i2/i2g server totals stay the instance
  limits (or empty where not published), so they do not equal the sum of the
  per-disk figures (#182)

Improvements:

- PassMark Memory Mark also depends on the amount of RAM that was free when the
  test started, so the score can differ by up to 43% between runs, while the
  memory speed subtests stay within about 5%. The benchmark's description and
  note flag this. The `cache` and `data_analysis` workload profiles (now
  version 2.1) use memory latency and uncached memory read instead of Memory
  Mark.

Fixes:

- `upcloud`: plans on the `hdd` (Archive) storage tier have the `HDD` storage
  type (was `SSD`) (#182)
- `gcp`: C4D bare metal sizes (e.g. `c4d-standard-384-lssd-metal`) have
  3,000 GiB Local SSD disks (was 375 GiB), so their `storage_size` grows (#182)
- `aws`: Pricing API clients use adaptive retry mode with up to 10 attempts.
  botocore 1.44.0 made the standard retry mode (3 attempts) the default, so
  throttled `GetProducts` calls failed and the vendor was skipped (#185)
- Progress bars of a failed vendor are cleaned up: the progress bars of its
  interrupted steps are removed from the display and its elapsed timer is
  stopped, instead of counting up while later vendors are being processed. No
  work was left running, only the display was stale. Task ids are no longer
  shared between vendors (#185)
- `azure`: the low memory `l` sizes of the D and F families and the memory
  intensive `m` sizes of the F family are their own series, e.g. `Dldsv5`
  instead of `Ddsv5` and `Famsv6` instead of `Fasv6`, as in the Microsoft docs.
  The M sizes with an extra number before the version (`M48ds_1_v3`) are in
  `Mdsv3` and not in the SKU family of the API, the original `M` series has no
  letters (`M` instead of `Ms`), and `Standard_DC8_v2` is in `DCsv2` (#186)

Database migrations:

- Add the above 4 columns to the `server` and `server_scd` tables. Existing rows
  are not backfilled by the migration, only by the next inventory refresh (#182)

## v0.11.0 (November 16, 2026)

Breaking changes:

- New `ARCHIVED` status for records replaced by another record or deliberately
  dropped, set only by the archive rules in `sc_crawler.archive_rules` (#157)
- `hcloud`: former datacenter regions (`2`–`7`) with their zones and prices,
  and the `app:static_web` benchmark with its scores are `ARCHIVED`. The
  former datacenter ids are dropped from `Region.aliases` (#157)

New features:

- `pull` and `sync` apply the archive rules, also to child records (e.g.
  prices of a region, scores of a benchmark) (#157)
- `copy --exclude-status` to leave out rows by status, e.g. `archived` (#157)
- `archived-by` command to list the rules archiving a record (#157)

Fixes:

- `azure`: add manual data for the `southeastasia3` and `taiwannorth` regions (#157)
- Compare dict-type primary keys (e.g. `BenchmarkScore.config`) as `JSONB` in
  PostgreSQL (#157)
- `sync --log-changes-path` failed on rows with a dict-type primary key (#157)

Database migrations:

- Add the `archive_rule` table (#157)
- Add `ARCHIVED` to the `status` enum (PostgreSQL) (#157)

## v0.10.4 (November 9, 2026)

Breaking changes:

- `GCP` TPUs are stored with the `NPU` instead of the `TPU` accelerator type.
  `TPU` is kept in the `AcceleratorType` enum for existing records (#174)

New features:

- Add `NPU`, `FPGA` and `VPU` to the `AcceleratorType` enum (with a migration
  extending the PostgreSQL enum) (#174)

Improvements:

- `aws`: store Inferentia, Trainium, Qualcomm AI100 and Habana Gaudi (previously
  `GPU`) as `NPU`, FPGA (`f1`, `f2`) and video transcoding (`vt1`) accelerators
  as `FPGA` and `VPU`. Trainium2 memory is taken from the AWS docs (96 GiB per
  device), as the API reports 512 GiB (#174)
- `azure`: store the NP-series FPGAs as `FPGA` (#174)
- `alicloud`: store FPGA, video transcoding and AI accelerators as `FPGA`,
  `VPU` and `NPU` instead of `GPU` (#174)
- Skip the `nvidia_smi` and `nvbandwidth` inspector tasks on all non-GPU
  accelerators (#174)

Database migrations:

- Add `NPU`, `FPGA` and `VPU` to the `acceleratortype` enum (PostgreSQL).

## v0.10.3 (November 6, 2026)

Breaking changes:

- `nvbandwidth`: rename environment field `cuda_runtime_version` to
  `cuda_version` (#166)

New benchmarks:

- `nvbandwidth:slot:local_copy`: per-GPU VRAM copy bandwidth (nvbandwidth v0.7+) (#166)

Improvements:

- Populate `Server.family`, `Server.series`, `Database.family` and
  `Database.series` for `GCP`, `Hetzner`, `AliCloud`, `UpCloud`, `OVH`,
  `Vultr`, `AWS` and `Azure`. `family` is the broad workload class in the
  vendor's own naming, `series` the hardware line and generation (#159)
- Populate `Server.compatible_storage_ids` and `Database.compatible_storage_ids`
  for the same vendors (`None` if unknown, `[]` if no extra storage can be
  attached) (#159)
- Alembic migration updating the `family` and `series` column comments of the
  server and database tables (#159)
- `aws`: take the instance family from the Pricing API
  `instanceFamilyCategory`, with a docs based fallback (#159)
- `azure`: derive disk and PostgreSQL storage compatibility from the VM
  capabilities and the PostgreSQL capabilities API (#159)
- Database `series` matches the server `series` where a database runs on a known
  server type (`GCP` lowercase machine series, `Azure` server series built like
  the database series) (#159)
- Unify the `family` spelling across vendors: `General Purpose` (`AliCloud`) and
  `High Performance Computing` (`AWS`, `Azure`, `AliCloud`) (#159)
- `alicloud`: family of the retired `sn1`, `sn2`, `c4`, `ce4`, `cm4`, `n1`, `n2` and
  `e3` types from the docs (the API has no category for them), `Azure`:
  `FPGA Accelerated` family for the `PB` sizes (#159)
- `upcloud`: keep the `High CPU` / `High Memory` family of the retired `HICPU` /
  `HIMEM` plans (#159)
- `vultr`: no `series` for bare metal plans (#159)
- `AliCloud` (disk categories), `AWS` (instance categories): handle API errors with
  the Sentry wrapper instead of logging them (#159)
- `ovh`: list flex flavors as separate servers (#165)

Fixes:

- Inspector: load a server's benchmark results from other hardware variants
  when variant `0` has no successful run of that benchmark (e.g. pgbench runs
  that landed on newer Azure hardware) (#176)
- `ovh`: October 2026 pricing update (separately billed IPv4 for all instance
  ranges, and local storage for Gen3) (#165)
- `azure`: stop inventing Flexible Server sizes from the VM catalog when Retail
  only has a per-vCore series meter (e.g. `DCasv5` / `Dsv6`), series meters
  remain for pricing (#172)
- `azure`: keep ConfidentialVM Flexible Server SKUs only from ACC regions
  (West Europe / UAE North), drop billing-only Retail series not in
  capabilities (e.g. `Mdsv2`) (#172)
- `azure`: price PostgreSQL compute from the `1 vCore` meter (as the pricing
  page does), as some sized meters are stale (#169)
- `azure`: re-enable the `newzealandnorth` region (#169)
- `nvbandwidth`: fix `p2p:duplex` score and `gpu_count` for v0.6+ stacked
  bidirectional matrices (#166)
- `nvbandwidth`: skip aborted runs (with `error` in the output) (#166)
- `aws`: mark `t1` and `*-flex` (e.g. `r8i-flex`) instance types as burstable
  instead of dedicated CPU allocation (#168)
- `hcloud`: keep sold out server types (e.g. `cx23`–`cx53`) `ACTIVE`, only
  their per-location prices are `INACTIVE` (#170)
- `hcloud`: mark server types removed from the API (e.g. `cx11`–`cx52`) as
  `RETIRED` instead of `INACTIVE` (#170)
- `aws`: use the instance-level network bandwidth for instance types with
  multiple network cards instead of the first card only (e.g. `p5.48xlarge`
  3200 instead of 100 Gbps). `Server.network_speed_baseline` and
  `network_speed_max` are documented as aggregated over all network cards
  (column comments updated by a migration) (#170)
- `aws`: store the SATA SSD instance store of e.g. `c3`, `i2`, `m3`, `r3`, `x1`
  and `x1e` as `SSD` instead of `NVMe SSD` (#170)
- `aws`: mark instance types not offered (and without spot prices in the past 7
  days) as `RETIRED` if they have no Reserved terms in the price list (e.g.
  `f1`, `g3`, `p2`, `p3`), and keep their on-demand and last known spot prices
  as `INACTIVE` (#170)
- `gcp`: price E2 shared-core machines (`e2-micro`, `e2-small`, `e2-medium`)
  for their billed fractional vCPU (0.25, 0.5, 1) instead of 2 vCPUs (#170)
- `gcp`: use the 14,000 GiB Titanium SSD disks of `z4m` (and 7,000 GiB of
  `z4d-highmem-384-standardlssd-metal`) for storage size and the bundled Local
  SSD price, instead of 375 GiB (#170)
- `gcp`: parse the renamed C2 SKUs ("Compute optimized Core running in ...")
  to price `c2-standard` in all regions again (#170)
- `gcp`: skip the boot Persistent Disk by its model name instead of position in
  the inspected local NVMe disks (e.g. `a3-highgpu-8g`, `c4-*-lssd`) (#170)
- `alicloud`: use the GPU memory of other instance types with the same GPU when
  `GPUMemorySize` is missing (e.g. 24 GiB for the A30 of `ecs.gn7s`), and
  leave it unknown instead of 0 otherwise (#170)
- `alicloud`: show the GPU memory in GiB instead of MiB in server descriptions (#170)
- `alicloud`: keep out of stock (`WithoutStock`) instance types `ACTIVE`, only
  their per-zone prices are `INACTIVE` (#170)
- Keep unknown `accelerator_memory_total` unknown instead of 0 when the
  inspector has no GPU data (e.g. GCP `tpu7-standard-*`, UpCloud B300 plans) (#170)
- `upcloud`: store the storage of multi-node legacy managed database plans per
  node instead of divided by the node count (e.g. `2x16xCPU-64GB-1000GB`: 1074
  instead of 537 GB) (#170)
- `upcloud`: use the longest available backup tier (e.g. 31 days with the
  extended tier) as `continuous_backups` of flexible managed database plans (#170)
- `OVHcloud`: count all disks of a flavor (e.g. `bm-s1`: 2x 960 GB, `h100-1520`:
  4x 3840 GB passthrough NVMe besides the system disk) (#170)
- `OVHcloud`: mark flavors available in the project as `ACTIVE` even without
  the `active` catalog tag (e.g. `t1`, `t2`), and server prices `INACTIVE` in
  regions where the flavor is not available (#170)
- `OVHcloud`: list only managed database engine versions still on sale (e.g.
  no PostgreSQL 14 after its end of sale) (#170)
- `azure`: read the temp disk size (`MaxResourceVolumeMB`) as MiB instead of MB
  (e.g. `D2ds_v5`: 81 instead of 77 GB) (#170)
- `azure`: take GPU count, model and memory from a per-series table based on the
  docs instead of name heuristics, falling back to the API's GPU count (e.g.
  `ND128isr_NDR_GB200_v6`: 4 instead of 1 GPU, `NCC40ads_H100_v5`: 1 instead
  of 0, `NC24lds_xl_RTXPRO6000BSE_v6`: 1/4 instead of 4). `NP` FPGAs are no
  longer counted as GPUs (#170)
- `azure`: read GPU memory as GiB instead of GB (e.g. H100: 80 instead of 74.5
  GiB) (#170)
- `azure`: mark the `Dv3`, `Dsv3`, `Ev3` and `Esv3` series as
  `PLANNED_FOR_RETIREMENT` (retiring on November 15, 2029) (#170)
- `azure`: list only PostgreSQL Flexible Server series that the capabilities API
  supports in at least one region, so the retail meters of unsupported series
  (e.g. `DCasv5`, `Dsv6`, `Ebdsv5`, `Mdsv2`) no longer add database SKUs (#170)
- `azure`: stop inheriting the VM size retirements in PostgreSQL SKU status
  (e.g. `B1ms` is `ACTIVE`, not `PLANNED_FOR_RETIREMENT`) (#170)

## v0.10.2 (October 22, 2026)

New features:

- Record the duration (seconds) of the benchmarking framework run in
  `BenchmarkScore.environment.duration` (#160)
- `upcloud`: store flexible DBaaS plan create args on
  `Database.api_reference_object` (`plan_node_counts`, `plan_backups`,
  `plan_storage.step_gib` / `options` bands from `GET /1.3/database/plans`)
  so consumers can snap `plan_storage_gib` without a schema change (#164)

Fixes:

- `aws`: skip the new RDS `UnusedBox` products (no instance family, vCPU, or memory) (#162)

## v0.10.1 (October 20, 2026)

New benchmarks:

- stress-ng stressor results (`stress_ng:<method>`) from the
  `stressng_benchmarks` inspector task (#152)

Improvements:

- `hcloud`: use the server type `category` as server family (#145)

Fixes:

- `hcloud`: use `/v1/locations` instead of deprecated `/v1/datacenters`, with
  the location name as region id (former datacenter region ids kept in
  `aliases`) (#145)
- `hcloud`: mark deprecated CCX Gen1 plans (`CCX11`–`CCX51`) as Intel (#145)
- Populate `Server.api_reference_object` with Pulumi/Terraform provisioning
  args for `AWS`, `Azure`, `GCP`, `AliCloud`, `UpCloud`, `Vultr`, and `Hetzner`
  (`OVH` left `NULL` — `flavor_id` is region-specific).
- Standardize `RTX PRO 6000` naming and family (`Blackwell`), and set 
  `RTX 6000` family by memory (`Ada Lovelace` or `Turing`).
- Set missing `accelerator_type` of spot-only `ACTIVE` `AWS` GPU servers (#149)

## v0.10.0 (October 8, 2026)

Breaking changes:

- Rename the `gpu_*` columns of `Server` to `accelerator_*`, as they also cover
  other accelerator types such as TPUs: `accelerator_count`,
  `accelerator_memory_min`, `accelerator_memory_total`,
  `accelerator_manufacturer`, `accelerator_family`, `accelerator_model`, and
  `accelerators`. The `Gpu` JSON model is renamed to `Accelerator` (#146)
- `BenchmarkScore.observed_at` is now the crawl timestamp (like in other
  tables). The end of the benchmark run is recorded in `environment.measured_at` (#146)

New features:

- Add `accelerator_type` column (`AcceleratorType` enum: `GPU` or `TPU`) to
  `Server` for the type of the primary accelerator. `GCP` TPU machine types are
  marked as `TPU`, all other vendors' accelerators (and the ones found by
  `nvidia-smi`) as `GPU`.
- Add optional `compatible_storage_ids` JSON column to `Server` and `Database`
  listing the `storage_id`s (or `database_storage_id`s) that can be attached as
  extra storage (not populated yet) (#146)
- Add `environment_fields` JSON column to `Benchmark` documenting the keys
  recorded in `BenchmarkScore.environment`, similar to `config_fields` (#146)
- Add optional `subcategory` column to `Benchmark` for grouping benchmarks
  within a category, e.g. the nvbandwidth scopes or Passmark CPU / Memory tests (#146)
- Add optional `series` column to `Server` and `Database` for a sub-type within
  the `family` (not populated yet) (#146)
- Add optional `api_reference_object` JSON column to `Server` (not populated
  yet), as already available for `Database` (#146)

Fixes:

- Benchmark category changes: `redis:*` moved to `Database`, and `openssl` to
  `Cryptography` (#146)
- Store missing values of optional JSON columns as `NULL` instead of the JSON
  `null` literal (existing records are kept as is) (#146)
- Skip the `nvidia_smi` and `nvbandwidth` inspector tasks on TPU machines (#146)

Maintenance:

- Inventory storages before servers and database storages before databases (#146)

Database migrations:

- Rename the `gpu_count`, `gpu_memory_min`, `gpu_memory_total`,
  `gpu_manufacturer`, `gpu_family`, `gpu_model` and `gpus` columns of the
  `server` table to `accelerator_*` and `accelerators`.
- Add the `accelerator_type` (with the new `acceleratortype` enum),
  `api_reference_object`, `series` and `compatible_storage_ids` columns to the
  `server` table.
- Add the `series` and `compatible_storage_ids` columns to the `database` table.
- Add the `environment_fields` and `subcategory` columns to the `benchmark` table.
- Convert the `cpu_flags`, `cpus`, `accelerators` and `storages` columns of the
  `server` table from `JSON` to `JSONB` (PostgreSQL).

## v0.9.5 (October 8, 2026)

New features:

- Add inspector task block reasons for databases (#148)

## v0.9.4 (October 7, 2026)

Breaking changes:

- `upcloud`: inventory flexible `rdb.*` Developer / Standard / High Memory
  PostgreSQL plans from `/database/plans`. Replace managed DB storage id
  `additional-disk` with `standard` (Developer plans and legacy additional disk)
  and `maxiops` (Standard / High Memory plans), matching block-storage storage ids (#144)

Fixes:

- `ovh`: skip server offers without a public catalog price and deduplicate
  repeated flavor/region offers. Skip regions without instances or managed
  databases (e.g. `RBX-ARCHIVE`), list IPv4 prices only in compute regions and
  block storage prices only where the volume type is offered (#144)

## v0.9.3 (October 2, 2026)

Breaking changes:

- Remove `StorageType.NETWORK`. Map former network-attached block storage to
  media/performance classes (`HDD` / `SSD` / `NVME_SSD`) instead.

New benchmarks:

- nvbandwidth

New features:

- Port inspector task ruleset from `sc-inspector` (#143)
- Implement database inventories for `OVH`, `UpCloud` and `Vultr` (#122)

Improvements:

- `gcp`: warehouse Hyperdisk types into `storage` (capacity prices) and set
  max IOPS/throughput for Persistent Disk and Hyperdisk from docs (#141)

Fixes:

- `gcp`: fix Compute Engine prices and GPU/TPU naming against Billing Catalog SKUs.
  On-demand and spot prices now cover `z4d`, `ct5l`, `ct5lp`, `ct5p`, `ct6e`, and `tpu7x`,
  plus specialized Core/Ram families, GPU slice SKUs, GBy.h memory units, and bundled
  Local SSD GiB-month rates. TPU models use `v3` / `v5e` / `v5p` / `v6e` / `v7x` (#140)
- Keep vendor API storage when the inspector has no disk sample (e.g. GCP `z4d`) (#140)
- `aws`: fix parsed EBS max IOPS, throughput, and size.
- `azure`: take PostgreSQL Flexible Server SKUs from retail prices (#138)

Maintenance:

- Comment example API responses next to vendor requests, and move those
  calls into helper functions (#135)
- Merge benchmark unit tests into `tests/test_benchmarks.py` (#137)

## v0.9.2 (August 17, 2026)

New features:

- Extend `Status` with `PLANNED_FOR_RETIREMENT` and `RETIRED` for Server and
  Database (model validators reject these on other tables) (#121)
- Map vendor inventory onto those statuses from confirmed APIs and docs (#121)

Database migrations:

- Add `PLANNED_FOR_RETIREMENT` and `RETIRED` to the `status` enum (PostgreSQL).

## v0.9.1 (August 14, 2026)

Breaking changes:

- `benchmark_score` responses expose `environment` as an object;
  `kernel_version` / `database_engine_version` are no longer top-level fields (#120)
- Reshape `pgbench:heavy_read_only` ingest: `concurrency` is now an integer
  (one raw score per profile point). Old string configs `"single"` / `"peak"`
  move to config-less `pgbench:heavy_read_only:single` and
  `pgbench:heavy_read_only:peak` (#120)

New features:

- pgbench scores record `latency_avg_ms` (plus `peak_concurrency` on the peak
  row) in `environment` (#120)

## v0.9.0 (August 10, 2026)

Breaking changes:

- Reshape `benchmark_score`: add `resource_type` discriminator and `resource_id`
  (replaces `server_id`); replace `kernel_version` with an extensible
  `environment` JSON column (e.g. `kernel_version`, `database_engine_version`) (#119)
- Drop empty `database_benchmark_score`; database scores use `benchmark_score`
  with `resource_type=DATABASE` (#119)

New features:

- Ingest `pgbench` scores for database instances too (#119)

Fixes:

- Fix OVH charges for stopped servers (#117)
- Note that billing of stopped OVH servers depends on the location (#117)
- Explicitly exclude Azure outdated server prices before most recent record takes precedence (#117)
- Remove bogus CPU cache amount for ARM servers with the hypervisor reporting zero amount (#117)

Maintenance:

- Keep `server_id` / `database_id` query and insert keys via hybrid properties 
  and input-dict translation (#119)

Database migrations:

- Add the `resource_type` column to the `benchmark_score` table, rename its
  `server_id` column to `resource_id`, and replace `kernel_version` with the
  `environment` JSON column. Existing rows are server scores.
- Drop the `database_benchmark_score` table.

## v0.8.5 (July 31, 2026)

Breaking changes:

- Refactor the `Database` table: replace `ha_supported` with ordered JSON lists
  `ha` (`DatabaseHaLevel`) and `ha_strategy` (`DatabaseHaStrategy`), rename
  `storage_autoscaling` to `storage_extra_autosize`, drop `support_level`, and add
  capability fields (`wire_protocol`, storage bounds, monitoring,
  `autotuning_advice` / `autotuning_apply`, and `security_features`) (#111)
- Include `ha` and `ha_strategy` (scalar enums) in `database_price` primary keys so
  HA deployments can carry distinct prices (e.g. AWS Multi-AZ, Azure 2x HA compute,
  GCP Regional meters). Catalog `database.ha` / `ha_strategy` remain ordered JSON lists.

New benchmarks:

- pgbench

New features:

- Add optional `api_reference_object` (JSON) to `Database`: named API args identifying the
  database instance when known.

Fixes:

- Correct and fill `AWS`, `Azure`, and `GCP` PostgreSQL DBaaS inventory fields (HA levels
  and strategies, storage bounds, monitoring, backups, SLA, and related capabilities).
- Keep non-orderable `AWS` RDS instance classes in the catalog as `INACTIVE` (prices still
  crawled) (#111)
- `alicloud`: add API timeout and region mapping updates (#111)
- `gcp`: removed the hardcoded `SERVER_FAMILIES` allowlist that gated newer
  (missed) server pricing lookups. Families with genuinely no pricing SKUs yet
  in the Billing Catalog (e.g. `A4X`, `M4N`, `X4`, TPU VM series as of 2026-08)
  are now skipped gracefully (logged at DEBUG) instead of throwing exception (#113)
- `gcp`: `cpu_architecture` was hardcoded to only recognize `t2a` as `ARM64`, defaulting
  every other series (including the Arm-based Axion `c4a`/`n4a`) to `X86_64`. Now reads
  the real `MachineType.architecture` API field instead (#112)

Database migrations:

- Refactor the `database` table as described above: replace `ha_supported`
  with `ha` and `ha_strategy`, rename `storage_autoscaling` to
  `storage_extra_autosize`, drop `support_level`, and add the new capability
  columns and `api_reference_object`.
- Add `ha` and `ha_strategy` to the primary key of the `database_price` table.

## v0.8.4 (July 28, 2026)

New features:

- Add PostgreSQL DBaaS support for `AWS` (#108)
- Add `database_benchmark_score` table for database benchmark results, mirroring `benchmark_score` (#106)

Database migrations:

- Add the `database_benchmark_score` table.

## v0.8.3 (July 15, 2026)

Breaking changes:

- Change the `static_web` benchmark measurement unit from kB to KiB (#102)

New features:

- Add PostgreSQL DBaaS catalog tables: `database`, `database_price`, `database_storage`, and
  `database_storage_price`, with SCD mirrors and Alembic migration (#104)
- Add initial support for `inventory_databases`, `inventory_database_prices`, `inventory_database_storages`, and `inventory_database_storage_prices` methods to selected vendors (now just `Azure` and `GCP` implemented). Note that records collected through this beta release are not yet intended for production use and meant only for initial exploration (#104)

Fixes:

- Check region availability for `UpCloud` GPU and GPU spot instance prices before adding them (#101)

Database migrations:

- Add the `database`, `database_price`, `database_storage` and
  `database_storage_price` tables.

## v0.8.2 (June 30, 2026)

Breaking changes:

- Drop redundant `benchmark_id` and `config_filter` fields from the `ScoreComponent` of the `BenchmarkScore.score_breakdown` model, as can be derived from the `Benchmark.source` model (#98)

Improvements:

- Round raw, normalized, and impact scores (#98)

Maintenance:

- Add `impact_formula` field to the `CompoundSource` of the `Benchmark.source` model: a human-friendly explanation of the formula used to calculate the impact of the benchmark components on the overall workload score (#98)
- Add `impact` field to the `ScoreComponent` of the `BenchmarkScore.score_breakdown` model: how much a benchmark component raised or lowered the overall workload score (#98)

## v0.8.1 (June 29, 2026)

Fixes:

- Make the `description` field in the `Server` table non-nullable (#96)

Database migrations:

- Make the `description` column of the `server` table non-nullable.

## v0.8.0 (June 29, 2026)

New features:

- Add `source` JSON column to `Benchmark` table: discriminated provenance
  descriptor (`measured`, `extrapolated`, or `compound`) describing how each
  benchmark score is produced, including component recipes and
  aggregation/normalization methods for workload profiles.
- Add `note` column to `Benchmark` table for optional interpretation caveats
  (warning/info badges), e.g. scaling limits on high-vCPU instances (#92)
- Add `score_breakdown` JSON column to `BenchmarkScore` table: per-server
  structured derivation of composite workload profile scores (component raw
  values, fleet medians, normalized ratios, weights, and coverage) (#92)
- Add declarative per-component missing-data policies (`ignore`, `penalize`,
  `require`) on workload profile definitions, with `penalty` floor for penalized
  components; apply `require`/`penalize` rules to LLM inference workload
  entries (#92)

Fixes:

- Update normalization of benchmark scores for the workload profiles (v2) to use
  median ratios instead of min-max scaling (#92)
- Update the weighted average computation of workload profile (v2) scores to use
  geometric mean instead of arithmetic mean (#92)
- Remove benchmark components that don't scale well on 32+ vCPUs from workload
  profile (v2) scores: `geekbench`, `passmark:database_operations`,
  `passmark:memory_latency` (#92)
- Remove computer vision and memory latency benchmarks from the mixed inference
  workload to provide an LLM-focused, much more useful and fairer score (#92)
- Move static web scaling caveat from benchmark descriptions into the `note` field (#92)
- Populate and correct `description` fields in the `Server` table for `Vultr`
  and `OVH` servers.

Database migrations:

- Add the `source` and `note` columns to the `benchmark` table, and the
  `score_breakdown` column to the `benchmark_score` table.

## v0.7.0 (June 22, 2026)

New vendors:

- Vultr (#85)

New features:

- Add `ServerDescription` table and ingest generated descriptions from `sc-navigator-descriptions` during server inventory (#91)

Fixes:

- Implement `average_time_to_start` data harvesting for the `Server` table (#88)
- Fix NULL/0 handling for `gpu_memory_min` and `gpu_memory_total` in vendor scripts (#88)

Database migrations:

- Add the `server_description` table.

## v0.6.0 (June 3, 2026)

Breaking changes:

- Rename `network_speed` column to `network_speed_baseline` in `Server` table.

New features:

- Add `metadata` command to read and write database metadata (#79)
- Add `membench` benchmark scores with `scope: RAM` config for the first working set size per operation that exceeds total CPU cache (L3, else L2, else L1d) (#80)
- Add `stopped_server_charged`, `billing_increment_seconds`,  `minimum_billing_seconds` and `billing_comment` columns to `Vendor` table, and
fill up these columns with proper info (#81)
- Add `ecpus`, `scalability`, `hw_virt`, `memory_amount_actual`, `network_speed_max`, `network_storage_speed_baseline`, `network_storage_speed_max`, `average_time_to_start` columns to `Server` table, and fill up these columns with proper info (best effort for network speed related fields).

Fixes:

- Add missing GPU-related data to UpCloud GPU family server instances (#82)

Database migrations:

- Add the `stopped_server_charged`, `billing_increment_seconds`,
  `minimum_billing_seconds` and `billing_comment` columns to the `vendor` table.
- Add the `ecpus`, `scalability`, `hw_virt`, `memory_amount_actual`,
  `network_speed_max`, `network_storage_speed_max`,
  `network_storage_speed_baseline` and `average_time_to_start` columns to the
  `server` table, and rename its `network_speed` column to
  `network_speed_baseline`.

## v0.5.1 (April 22, 2026)

New features:

- Add workload profile scores: precomputed composite `BenchmarkScore` rows that combine multiple raw benchmark results
  into a single normalised score per server for five predefined workload profiles (`web`, `compute`, `cache`, `ml`,
  `cicd`), each using a weighted mix of benchmark components (#71)
- Add `category` field to `Benchmark` table and fill it for existing benchmarks with appropriate categories.

Fixes:

- Add Python 3.14 support by unpinning the `pydantic` dependency and replacing `pydantic.ImportString` with a standard
  Python alternative in table definitions (#68)
- Add Sentry error tracking support to region and zone inventories (#70)
- Fix `Alibaba Cloud` storage price ingestion by converting hourly-rated prices to monthly (#72)
- Fix `Azure` storage price unit conversions to correctly produce $/GB/month values for all supported unit types, and
  extend the storage meter mapping to cover all P1-P80, E1-E80, and S4-S80 disk sizes across LRS and ZRS redundancy
  tiers.
- Update `min_size`, `max_size`, and `max_throughput` calculations in vendor modules and column descriptions in the 
  `Storage` table to reflect units in GB and MB/s (#73)

Database migrations:

- Add the `category` column to the `benchmark` table.

## v0.5.0 (March 23, 2026)

Breaking changes:

- Refactor the `benchmark_score` table by adding `framework_version` and `kernel_version` columns, and updating the
  `config_fields`, `config` columns, and benchmark data digest accordingly. Data migration from
  `config.framework_version` to the `framework_version` column is implemented for both PostgreSQL and SQLite, but in
  SQLite the `framework_version` field is not removed from the config JSON (#65)
- Refactor `threads` config field to `cores` (`single/multi`) in `compression_text` benchmark scores.

Fixes:

- Phase out old Benchmark records by marking as INACTIVE (#61)
- Use `lsblk` storage data for `GCP` servers, with `lshw` as a fallback (#63)
- Extend `OVH` storage info parsing with NVMe devices from API data (#63)
- Refactor `cores` config field to `single/multi` in `geekbench` benchmark scores (#64)

Database migrations:

- Add the `framework_version` and `kernel_version` columns to the
  `benchmark_score` table, and move `framework_version` from `config` to the new
  column.

## v0.4.0 (March 14, 2026)

Breaking changes:

- `cpu_l1_cache` removed; replaced by `cpu_l1d_cache` and `cpu_l1i_cache` (per-core KiB) (#60)
- `cpu_l2_cache` and `cpu_l3_cache` unit changed from total bytes to per-core KiB (#60)

New benchmarks:

- membench (#59)

Fixes:

- Refactor CPU cache columns: split the old `cpu_l1_cache` (total bytes) into separate per-core KiB columns
  `cpu_l1d_cache` and `cpu_l1i_cache`; convert `cpu_l2_cache` and `cpu_l3_cache` from total bytes to per-core KiB;
  add `cpu_l1d_cache_total`, `cpu_l1i_cache_total`, `cpu_l2_cache_total`, and `cpu_l3_cache_total` columns storing
  the total cache size in KiB across all cores (#60)
- Use `lstopo` output as the primary source for L1/L2/L3 CPU cache sizes, falling back to `lscpu` only when no
  `lstopo` data is available (#60)

Database migrations:

- Replace the `cpu_l1_cache` column of the `server` table with
  `cpu_l1d_cache` and `cpu_l1i_cache`, add the `cpu_l1d_cache_total`,
  `cpu_l1i_cache_total`, `cpu_l2_cache_total` and `cpu_l3_cache_total` columns,
  and convert the existing values to KiB.

## v0.3.6 (February 26, 2026)

New features:

- Add `__version__` and `__version_info__` variables to the package (#58)

## v0.3.5 (February 26, 2026)

Breaking changes:

- Minimum required Python version upgraded from 3.9 to 3.11 (#53)

New features:

- Record the monthly cap for ondemand prices (#49)

Fixes:

- Add support for Azure Denmark East region (Copenhagen).
- Fix SCD table schema generation in CLI `create` command (#51)
- Replace deprecated `datetime.utcnow()` calls with `datetime.now(UTC)` (#52)
- Add field deserializers and reconstructors to `cpus`, `gpus`, `storages`, and `price_tiered` columns to prevent
  Pydantic serialization
  warnings and to preserve the original data types when loading from the database (#56)
- Fix and extend test cases for field serializers and OVH vendor module (#52)
- Add Provisioned IOPS (io1, io2) storage types and update gp3 volume limits (IOPS, throughput, size) for AWS (#53)
- Fix `DynamicDocstrings` griffe extension to accept the new `agent` keyword argument introduced in griffe 0.49.0 (#56)
- Pin `mkdocs<2.0` as MkDocs 2.0 is incompatible with Material for MkDocs (#56)
- Fix `mkdocs` build warnings and version incompatibilities (#56)

## v0.3.4 (February 5, 2026)

Breaking changes:

- Convert all prices to float and round to 4 digits (#47)
- Change gpu_count field type from integer to float for fractional GPU support (#48)

New features:

- CLI tool to dump database tables to JSON files (#43)
- Implement Alibaba Cloud's spot instance price sampling (#46)
- Support for fractional GPU counts in server instances with partial GPU allocation.

Fixes:

- Add storage infos from lshw outputs to GCP servers (#39)
- Check region availability for Alibaba Cloud servers before adding their prices (#41)
- Determine CPU allocation type for Alibaba Cloud servers.
- Preserve vendor API data by default, only overriding when necessary for known API data issues (#45)
- Verify Alibaba Cloud instance type retirement status (#47)
- Prevent duplicate records from being inserted into the database (#48)

Maintenance:

- Delay method validation to avoid CLI startup slowdown (#44)
- Avoid name conflict in vendor modules via private modules.
- Remove foreign key constraints from SCD table definitions (#48)
- Reset Alembic revision history and rewrite initial migration script (#48)

Database migrations:

- Reset the migration history: the new initial migration (`dad8a1f0f455`)
  creates all tables.
- Change the `gpu_count` column of the `server` table from integer to float.

## v0.3.3 (January 2, 2026)

New vendors:

- Alibaba Cloud (#37)

Fixes:

- Don't include instruction cache in L1 cache size (#38)
- Manufacturer of Ampere Altra (#37)

## v0.3.2 (December 4, 2025)

New vendors:

- UpCloud (#33)
- OVHcloud (#36)

New benchmarks:

- PassMark
- LLM inference speed

Fixes:

- Minor region and server detail overrides.

## v0.3.1 (October 25, 2024)

New benchmarks:

- Static HTTP server
- Redis
- stress-ng's div16 run on all vCPUs

New features:

- Optional list of tables to be synced in the CLI tool.
- Standardized CPU and GPU manufacturer, family, and model name.
- Optional description for Disks.

Fixes:

- Better support for long-running DB syncs.
- Exlude dummy "2 Ghz" CPU speed reported by GCP.
- Improved physical CPU cores lookup.
- Improved performance for interactive bulk inserts.
- Review how vendors reports on storage size using base 2 or 10.
- Update from Azure's deprecated API endpoint, fix ingesting NVMe drives.
- Better support for Azure API rate limits.

## v0.3.0 (August 20, 2024)

Breaking changes:

- Complex queries with joins relying on the foreign keys of the table
  definitions are now using the right references. This might result in
  different (but correct) results than before (#25)

New vendors:

- Microsoft Azure (#25)

New features:

- Support for new `hcloud` CX server types.
- Support for new `hcloud` region (Singapore).
- Improved caching.

Fixes:

- Join references pointing to the right tables (#25)
- Count CPU cores in all physical CPUs.
- Improve the standardization and cleanup of the CPU manufacturer, family, and model (#24)
- Extract speed from CPU description when available instead of unreliable `dmidecode` data (#24)
- Update included outbound network extractor at `hcloud` due to API change (#24)
- Check if a server is available in a `gcp` zone even though a related price is known.
- Silence `SAWarning` on multiple relationships using overlapping compound foreign keys (#25)
- Fix manually collected geolocation of 3 `gcp` regions.
- Fix spelling issues in benchmark and table column descriptions.

## v0.2.1 (June 4, 2024)

Fixes:

- Sort `dict` by its keys before passing as JSON to the database engine (#23)

## v0.2.0 (June 4, 2024)

Breaking changes:

- Renamed Datacenter to Region in all tables and across the codebase (#22)

Database migrations:

- Name all constraints for easier management in the future (#22)
- Rename the `datacenter` table to `region`, and the `datacenter_id`
  column to `region_id` in the `zone`, `server_price`,
  `storage_price`, `traffic_price` and `ipv4_price` tables (#22)

## v0.1.4 (June 2, 2024)

Breaking changes:

- Renamed the `memory` column to `memory_amount` in the `server` table (#21)

New features:

- Documented `benchmark` workloads and actual `benchmark_score` records loaded from `sparecores-inspector-data` (#21)
- Enriched `server` details loaded from `sparecores-inspector-data` (#21)

Database migrations:

- Add `benchmark` and `benchmark_score` tables (#21)
- Add 8 new columns to the `server` table (#21)

## v0.1.3 (May 7, 2024)

New features:

- Add `api_reference` and `display_name` to `Datacenter`, `Zone`, and `Server` (#20)
- Add latitude and longitude coordinates to `Datacenter` (#20)
- Add `family` to `Server`.

Database migrations:

- Add the `api_reference` and `display_name` columns to the `datacenter`,
  `zone` and `server` tables, filled from `name` for the existing rows (from
  `datacenter_id` for the `aws` datacenters).
- Add the `lon` and `lat` columns to the `datacenter` table.
- Add the `family` column to the `server` table.

## v0.1.2 (April 24, 2024)

New vendors:

- Google Cloud Platform (GCP) (#19)

New features:

- SVG logo for all supported vendors (#19)

Fixes:

- Amazon Web Services' missed outbound traffic prices (#19)
- Hetzner Cloud's outbound traffic price per GB instead of TB (#19)
- Hetzner Cloud's `datacenter_id` reference in the server prices table (#19)

## v0.1.1 (April 12, 2024)

New vendors:

- Hetzner Cloud (#18)

Infrastructure:

- Use Alembic for database migrations (#18)

CLI tools:

- Database migration helpers (#18)
- Moved CREATE TABLE generator subcommand under `schemas create` (#18)

Database migrations:

- Add `description` field to `Server`.
- Update `Server.cpu_cores` to be optional (#18)

Breaking changes:

As the database migration tool was just introduced, if you have
been already using SC Crawler to initialize a database and
collect data (e.g. in SCD tables), you will need to let Alembic
know that you are already on v0.1.0 via the below command:

```sh
sc-crawler schemas stamp --revision 98894dffd37c
```

## v0.1.0 (April 5, 2024)

Initial PyPI release of `sparecores-crawler`.

CLI tools:

- Generate database schema for standard and SCD tables of the
  supported records in various SQL dialects.
- Pull records from vendor APIs and update a database with the fetched
  records.
- Copy all supported tables from a database into another one.
- Sync records of a database into another database's standard or SCD
  tables, with optional logging of the changes.
- Hash database content.

Supported vendors:

- Amazon Web Services (AWS)

Supported records:

- country
- compliance_framework
- vendor
- vendor_compliance_link
- datacenter
- zone
- server
- server_price
- storage
- storage_price
- traffic_price
- ipv4_price

Infrastructure:

- Package documentation via MkDocs, Material for MkDocs,
  `mkdocstrings`, and bunch of other MkDocs plugins.
- Database documentation on table schemas, relations and column
  comments via DBML and dbdocs.
- Unit tests via `pytest`.
- Linting via `ruff`.
