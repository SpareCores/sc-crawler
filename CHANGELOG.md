## v0.14.0 (DEVELOPMENT)

New feature(s):

- `Server.bootable_storage_ids`: the `compatible_storage_ids` that can also be
  the boot (OS) disk of the server, an empty list if none of them can (e.g. the
  servers boot from their local disk), empty (NULL) when not known. Filled for
  all vendors from the next inventory refresh, the migration does not backfill
  it. AWS: no `st1` / `sc1`; Azure: no Ultra Disk and Premium SSD v2; GCP: no
  Hyperdisk Extreme, ML and Throughput, and Persistent Disk only on the older
  `c2d`, `e2`, `n1`, `n2` and `n2d` series; Alibaba Cloud: the `SystemDisk`
  categories of a `DescribeAvailableResource` call per instance type and region
  (about 8,800 more API calls); UpCloud: the plan's storage tier for plans with
  included storage (e.g. Standard for Starter), any tier otherwise; Hetzner Cloud:
  none; Vultr: High Performance Block Storage on VX1 plans, none on the others;
  OVHcloud: all compatible volumes; OCI: all but Lower Cost.

Database migrations:

- Add the `bootable_storage_ids` column to the `server` and `server_scd` tables.

Fix(es):

- `aws`: instance types not returned by the API any more (e.g. `a1`, kept `ACTIVE`
  by spot prices) get their series, family (the category of the Pricing API,
  instead of the old family, which was the series name; none for series the
  Pricing API does not know) and compatible storage IDs
  (all EBS volume types) filled, if their series was not set yet, whatever their
  status (also `RETIRED` and `INACTIVE` rows).
- `gcp`, `upcloud`: storage `min_size` and `max_size` are converted from GiB to
  GB (the documented unit, as at the other vendors), e.g. 64 TiB is 70369 instead
  of 65536.
- `gcp`, `upcloud`, `alicloud`: storage prices are per GB-month, converted from
  the per GiB-month (or GiB-hour) vendor prices, as at Azure, so they match the
  sizes in GB (about 7% lower than before).
- `alicloud`: the descriptions of the `cloud_essd-pl0` to `cloud_essd-pl3` storages
  name the API values they stand for (`DiskCategory=cloud_essd` and the
  `PerformanceLevel`), also documented in `inventory_storages`.
- `alicloud`: compatible storage IDs come from a `DescribeAvailableResource`
  (`DataDisk`) call per instance type, in every region where it is in stock,
  instead of `DescribeZones`, which lists the same disk categories for every
  instance type of a zone (e.g. ESSD for `n4`, which only supports standard SSD
  and ultra disks). Instance types sold out everywhere get the list of their
  family from the docs where documented (`d1`, `gn5`, `gn8v`, `r6a`,
  `s2.small`), otherwise stay unknown. The list is the union over all regions
  (no per-region lists in the schema). Live run (2026-11-27): 992 of 1067 active
  lists changed (815 lost categories, e.g. 174 lost ESSD), active types without
  a list went from 67 to 43; about 8,800 extra API calls, the servers step took
  about 9 minutes.
- `alicloud`: new `cloud_auto` (ESSD AutoPL, baseline performance only, the
  price covers the capacity) and `cloud_essd_entry` (ESSD Entry) storages, with
  prices from `DescribePrice`, as `QuerySkuPriceList` does not list them.
## v0.13.x (DEVELOPMENT)

New feature(s):

- `AWS`: support the new adaptive EBS volume types (`gp3a`, `io2a`). Their
  storage prices are tiered, with a cheaper tier above 500 GiB per volume
  (`StoragePrice.price_tiered`), and both are added to the
  `compatible_storage_ids` of servers that can attach EBS volumes.
- `AliCloud`: database inventories for ApsaraDB RDS for PostgreSQL: the
  instance types of the Basic, High-availability and Cluster Editions with
  their pay-as-you-go prices, and the ESSD storage options priced per edition
  (e.g. `cloud_essd-ha`). Cluster Edition prices are stored for 2 nodes. To
  limit the throttled API calls, not all PostgreSQL versions are checked in
  all zones, so `engine_versions` may miss a version offered only in some
  zones.

Fix(es):

- `Azure`: the VM series are named as in the Microsoft docs, also for the sizes
  that did not follow the naming convention and had the SKU family of the API
  as series: the memory class of the M series (`Msv2 Medium Memory`,
  `Mdsv3 Very High Memory`), `Bv1` instead of `Bs` for the original B series,
  the confidential computing `_cc_` sizes
  (`DCas_cc_v5`), and the GPU, HPC and older series (`ND-H100-v5`, `NCv3`,
  `HBv2`, `FX`, ...). Names with spaces in the docs of the GPU series are
  written with hyphens.
  The PostgreSQL databases take the series of the server they run on.
- `AWS`: skip the Multi-AZ prices of `gp3` and `io2` volumes, which have the
  same volume type and could overwrite the single-AZ storage prices.
- `AliCloud`: add the new Amsterdam region (`eu-west-3`) to the known
  locations, as the region inventory failed on it.
- `AliCloud`: mark the regions with "Closed Down" in their name (e.g.
  `cn-nanjing`) inactive.
- `AliCloud`: retry throttling, network errors and HTTP 5xx responses (e.g. in
  the availability zone lookups, instead of marking the region inactive), and
  log failed price lookups as a warning once per error code.
- `AliCloud`: keep the spot prices sampled in earlier runs active until a new
  sample finds no spot price, the instance type is no longer sold on-demand in
  the zone, or the region is inactive. Before, only the spot prices of the
  latest run stayed active.

## v0.13.0 (December 1, 2026)

‼ Breaking changes:

- `Server.hypervisor` is an enum instead of free text. The migration converts
  the existing values, also the historical rows of the SCD table (`nitro` →
  `NITRO`, `xen` → `XEN`, `KVM` and `QEMU` → `KVM`, `Microsoft Hyper-V` →
  `HYPER_V`). Other values are set to empty, also in the SCD history.

New feature(s):

- `Server.hypervisor` marks bare metal servers explicitly with `BARE_METAL`,
  so an empty value means unknown. It is set for all vendors from the next
  inventory refresh.

Database migrations:

- Convert the `hypervisor` column of the `server` and `server_scd` tables
  from text to the new `hypervisor` enum (a new enum type in PostgreSQL).

Maintenance update:

- `sc-crawler copy` streams the rows of each table and bulk inserts them in a
  single transaction to reduce its run time and memory usage.

Fix(es):

- Support hashing of date columns (e.g. `retirement_date`).
- `Vultr`: the GPU model, count and memory of Dedicated Metal GPU (`vdm`)
  plans are taken from the plan ID, as the API only returns the GPU brand.
  This fixes the missing GPUs of e.g. `vcg-a16-6c-60g-16vram` and
  `vcg-a100-12c-120g-80vram`. The per-GPU memory of A100 GPUs is 80 GiB instead
  of 40 GiB. `vcg-mi325x-252c-2872g-1536vram` has 8 MI325X GPUs (2048 GiB)
  instead of 6 (1536 GiB), inferred from the bare metal plan with the same
  prices (`vbm-256c-3072gb-8-mi325x-gpu`).
- `Vultr`: the memory in server and database descriptions is rounded to two
  decimals without trailing zeros, e.g. `16 GiB` instead of `16.0 GiB`.

## v0.12.0 (November 21, 2026)

New feature(s):

- `Server.retirement_date` and `Database.retirement_date`: the retirement date
  announced by the vendor for `PLANNED_FOR_RETIREMENT` and `RETIRED` records,
  i.e. the end of support (shutdown) if published, otherwise the end of sale.
  Empty when no date was announced or it is not known.

Database migrations:

- Add the `retirement_date` column to the `server`, `server_scd`, `database`
  and `database_scd` tables.

Fix(es):

- Keep the `PLANNED_FOR_RETIREMENT` and `RETIRED` status of servers and
  databases no longer returned by the vendor, instead of setting them to
  `INACTIVE`.
- `gcp`: the deprecated `n1-megamem-96` and `n1-ultramem-40/80/160` machine
  types are archived with archive rules, as GCP renamed them to
  `m1-megamem-96` and `m1-ultramem-40/80/160` (the old names are aliases). The
  deprecated `z3-highmem-88` and `z3-highmem-176` are archived as well, as
  their API replacements (`z3-highmem-88-highlssd` and
  `z3-highmem-176-standardlssd`) have the same specs and prices.
- `oci`: the previous generation `Standard2`, `Standard.E2` (except for the
  Always Free `VM.Standard.E2.1.Micro`) and `Standard.E3` shapes are
  `PLANNED_FOR_RETIREMENT` instead of `ACTIVE`, as these are past their end of
  orderability date, but can still be ordered.
- `ovh`: PostgreSQL SKUs with an end of sale date of their plan or flavor are
  `PLANNED_FOR_RETIREMENT` (or `RETIRED` after that date) instead of `ACTIVE`.

## v0.11.1 (November 20, 2026)

New vendor(s):

- Oracle Cloud Infrastructure (`oci`): regions, availability domains, servers
  (shapes) with on-demand and preemptible prices, block volumes, traffic and
  IPv4 prices. Flexible shapes are listed as a grid of OCPU and memory
  configurations, each stored as a separate server (e.g.
  `VM.Standard.E5.Flex.4-32`). Managed PostgreSQL (OCI Database with
  PostgreSQL) shapes are listed as databases with single-node, single-zone and
  multi-zone readable cluster prices, and the performance tiers of the database
  optimized storage as database storages.

New feature(s):

- `Server.storage_read_iops_max`, `storage_write_iops_max`,
  `storage_read_throughput_max` and `storage_write_throughput_max`: the
  vendor-published maximum performance of the bundled (local) disk(s),
  summed over the disks with a known speed, also of different types (a
  theoretical total; partial if only some disks have a known speed). Empty
  when the vendor does not publish it. Populated for Alibaba Cloud, AWS, GCP
  and UpCloud from the vendor docs, for Azure from the API (with docs for the
  NVMe disks of L-series and HPC sizes), and for OVH from the catalog (read
  IOPS only). Existing rows are not backfilled by the migration, only by the
  next inventory refresh.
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
  per-disk figures.

Database migrations:

- Add the above 4 columns to the `server` and `server_scd` tables.

Fix(es):

- `upcloud`: plans on the `hdd` (Archive) storage tier have the `HDD` storage
  type (was `SSD`).
- `gcp`: C4D bare metal sizes (e.g. `c4d-standard-384-lssd-metal`) have
  3,000 GiB Local SSD disks (was 375 GiB), so their `storage_size` grows.
- `aws`: Pricing API clients use adaptive retry mode with up to 10 attempts.
  botocore 1.44.0 made the standard retry mode (3 attempts) the default, so
  throttled `GetProducts` calls failed and the vendor was skipped.
- Progress bars of a failed vendor are cleaned up: the progress bars of its
  interrupted steps are removed from the display and its elapsed timer is
  stopped, instead of counting up while later vendors are being processed. No
  work was left running, only the display was stale. Task ids are no longer
  shared between vendors.
- `Azure`: the low memory `l` sizes of the D and F families and the memory
  intensive `m` sizes of the F family are their own series, e.g. `Dldsv5`
  instead of `Ddsv5` and `Famsv6` instead of `Fasv6`, as in the Microsoft docs.
  The M sizes with an extra number before the version (`M48ds_1_v3`) are in
  `Mdsv3` and not in the SKU family of the API, the original `M` series has no
  letters (`M` instead of `Ms`), and `Standard_DC8_v2` is in `DCsv2`.
- PassMark Memory Mark also depends on the amount of RAM that was free when the
  test started, so the score can differ by up to 43% between runs, while the
  memory speed subtests stay within about 5%. The benchmark's description and
  note flag this. The `cache` and `data_analysis` workload profiles (now
  version 2.1) use memory latency and uncached memory read instead of Memory
  Mark.

## v0.11.0 (November 16, 2026)

‼ Breaking changes:

- New `ARCHIVED` status for records replaced by another record or deliberately
  dropped, set only by the archive rules in `sc_crawler.archive_rules`.
- `Hetzner`: former datacenter regions (`2`–`7`) with their zones and prices,
  and the `app:static_web` benchmark with its scores are `ARCHIVED`. The
  former datacenter ids are dropped from `Region.aliases`.

New feature(s):

- `pull` and `sync` apply the archive rules, also to child records (e.g.
  prices of a region, scores of a benchmark).
- `copy --exclude-status` to leave out rows by status, e.g. `archived`.
- `archived-by` command to list the rules archiving a record.

Database migrations:

- Add the `archive_rule` table.
- Add `ARCHIVED` to the `status` enum (PostgreSQL).

Fix(es):

- `Azure`: add manual data for the `southeastasia3` and `taiwannorth` regions.
- Compare dict-type primary keys (e.g. `BenchmarkScore.config`) as `JSONB` in
  PostgreSQL.
- `sync --log-changes-path` failed on rows with a dict-type primary key.

## v0.10.4 (November 09, 2026)

‼ Breaking changes:

- `GCP` TPUs are stored with the `NPU` instead of the `TPU` accelerator type.
  `TPU` is kept in the `AcceleratorType` enum for existing records.

New feature(s):

- Add `NPU`, `FPGA` and `VPU` to the `AcceleratorType` enum (with a migration
  extending the PostgreSQL enum).
- `AWS`: store Inferentia, Trainium, Qualcomm AI100 and Habana Gaudi (previously
  `GPU`) as `NPU`, FPGA (`f1`, `f2`) and video transcoding (`vt1`) accelerators
  as `FPGA` and `VPU`. Trainium2 memory is taken from the AWS docs (96 GiB per
  device), as the API reports 512 GiB.
- `Azure`: store the NP-series FPGAs as `FPGA`.
- `AliCloud`: store FPGA, video transcoding and AI accelerators as `FPGA`,
  `VPU` and `NPU` instead of `GPU`.
- Skip the `nvidia_smi` and `nvbandwidth` inspector tasks on all non-GPU
  accelerators.

Database migrations:

- Add `NPU`, `FPGA` and `VPU` to the `acceleratortype` enum (PostgreSQL).

## v0.10.3 (November 06, 2026)

New feature(s):

- Populate `Server.family`, `Server.series`, `Database.family` and
  `Database.series` for `GCP`, `Hetzner`, `AliCloud`, `UpCloud`, `OVH`,
  `Vultr`, `AWS` and `Azure`. `family` is the broad workload class in the
  vendor's own naming, `series` the hardware line and generation.
- Populate `Server.compatible_storage_ids` and `Database.compatible_storage_ids`
  for the same vendors (`None` if unknown, `[]` if no extra storage can be
  attached).
- Alembic migration updating the `family` and `series` column comments of the
  server and database tables.
- `AWS`: take the instance family from the Pricing API
  `instanceFamilyCategory`, with a docs based fallback.
- `Azure`: derive disk and PostgreSQL storage compatibility from the VM
  capabilities and the PostgreSQL capabilities API.
- Database `series` matches the server `series` where a database runs on a known
  server type (`GCP` lowercase machine series, `Azure` server series built like
  the database series).
- Unify the `family` spelling across vendors: `General Purpose` (`AliCloud`) and
  `High Performance Computing` (`AWS`, `Azure`, `AliCloud`).
- `AliCloud`: family of the retired `sn1`, `sn2`, `c4`, `ce4`, `cm4`, `n1`, `n2` and
  `e3` types from the docs (the API has no category for them), `Azure`:
  `FPGA Accelerated` family for the `PB` sizes.
- `UpCloud`: keep the `High CPU` / `High Memory` family of the retired `HICPU` /
  `HIMEM` plans.
- `Vultr`: no `series` for bare metal plans.
- `AliCloud` (disk categories), `AWS` (instance categories): handle API errors with
  the Sentry wrapper instead of logging them.
- `OVH`: list flex flavors as separate servers.

New benchmark(s):

- `nvbandwidth:slot:local_copy`: per-GPU VRAM copy bandwidth (nvbandwidth v0.7+).

Fix(es):

- Inspector: load a server's benchmark results from other hardware variants
  when variant `0` has no successful run of that benchmark (e.g. pgbench runs
  that landed on newer Azure hardware).
- `OVH`: October 2026 pricing update (separately billed IPv4 for all instance
  ranges, and local storage for Gen3).
- `Azure`: stop inventing Flexible Server sizes from the VM catalog when Retail
  only has a per-vCore series meter (e.g. `DCasv5` / `Dsv6`), series meters
  remain for pricing.
- `Azure`: keep ConfidentialVM Flexible Server SKUs only from ACC regions
  (West Europe / UAE North), drop billing-only Retail series not in
  capabilities (e.g. `Mdsv2`).
- `Azure`: price PostgreSQL compute from the `1 vCore` meter (as the pricing
  page does), as some sized meters are stale.
- `Azure`: re-enable the `newzealandnorth` region.
- `nvbandwidth`: fix `p2p:duplex` score and `gpu_count` for v0.6+ stacked
  bidirectional matrices.
- `nvbandwidth`: skip aborted runs (with `error` in the output).
- `nvbandwidth`: rename environment field `cuda_runtime_version` to
  `cuda_version`.
- `AWS`: mark `t1` and `*-flex` (e.g. `r8i-flex`) instance types as burstable
  instead of dedicated CPU allocation.
- `Hetzner`: keep sold out server types (e.g. `cx23`–`cx53`) `ACTIVE`, only
  their per-location prices are `INACTIVE`.
- `Hetzner`: mark server types removed from the API (e.g. `cx11`–`cx52`) as
  `RETIRED` instead of `INACTIVE`.
- `AWS`: use the instance-level network bandwidth for instance types with
  multiple network cards instead of the first card only (e.g. `p5.48xlarge`
  3200 instead of 100 Gbps). `Server.network_speed_baseline` and
  `network_speed_max` are documented as aggregated over all network cards
  (column comments updated by a migration).
- `AWS`: store the SATA SSD instance store of e.g. `c3`, `i2`, `m3`, `r3`, `x1`
  and `x1e` as `SSD` instead of `NVMe SSD`.
- `AWS`: mark instance types not offered (and without spot prices in the past 7
  days) as `RETIRED` if they have no Reserved terms in the price list (e.g.
  `f1`, `g3`, `p2`, `p3`), and keep their on-demand and last known spot prices
  as `INACTIVE`.
- `GCP`: price E2 shared-core machines (`e2-micro`, `e2-small`, `e2-medium`)
  for their billed fractional vCPU (0.25, 0.5, 1) instead of 2 vCPUs.
- `GCP`: use the 14,000 GiB Titanium SSD disks of `z4m` (and 7,000 GiB of
  `z4d-highmem-384-standardlssd-metal`) for storage size and the bundled Local
  SSD price, instead of 375 GiB.
- `GCP`: parse the renamed C2 SKUs ("Compute optimized Core running in ...")
  to price `c2-standard` in all regions again.
- `GCP`: skip the boot Persistent Disk by its model name instead of position in
  the inspected local NVMe disks (e.g. `a3-highgpu-8g`, `c4-*-lssd`).
- `AliCloud`: use the GPU memory of other instance types with the same GPU when
  `GPUMemorySize` is missing (e.g. 24 GiB for the A30 of `ecs.gn7s`), and
  leave it unknown instead of 0 otherwise.
- `AliCloud`: show the GPU memory in GiB instead of MiB in server descriptions.
- `AliCloud`: keep out of stock (`WithoutStock`) instance types `ACTIVE`, only
  their per-zone prices are `INACTIVE`.
- Keep unknown `accelerator_memory_total` unknown instead of 0 when the
  inspector has no GPU data (e.g. GCP `tpu7-standard-*`, UpCloud B300 plans).
- `UpCloud`: store the storage of multi-node legacy managed database plans per
  node instead of divided by the node count (e.g. `2x16xCPU-64GB-1000GB`: 1074
  instead of 537 GB).
- `UpCloud`: use the longest available backup tier (e.g. 31 days with the
  extended tier) as `continuous_backups` of flexible managed database plans.
- `OVHcloud`: count all disks of a flavor (e.g. `bm-s1`: 2x 960 GB, `h100-1520`:
  4x 3840 GB passthrough NVMe besides the system disk).
- `OVHcloud`: mark flavors available in the project as `ACTIVE` even without
  the `active` catalog tag (e.g. `t1`, `t2`), and server prices `INACTIVE` in
  regions where the flavor is not available.
- `OVHcloud`: list only managed database engine versions still on sale (e.g.
  no PostgreSQL 14 after its end of sale).
- `Azure`: read the temp disk size (`MaxResourceVolumeMB`) as MiB instead of MB
  (e.g. `D2ds_v5`: 81 instead of 77 GB).
- `Azure`: take GPU count, model and memory from a per-series table based on the
  docs instead of name heuristics, falling back to the API's GPU count (e.g.
  `ND128isr_NDR_GB200_v6`: 4 instead of 1 GPU, `NCC40ads_H100_v5`: 1 instead
  of 0, `NC24lds_xl_RTXPRO6000BSE_v6`: 1/4 instead of 4). `NP` FPGAs are no
  longer counted as GPUs.
- `Azure`: read GPU memory as GiB instead of GB (e.g. H100: 80 instead of 74.5
  GiB).
- `Azure`: mark the `Dv3`, `Dsv3`, `Ev3` and `Esv3` series as
  `PLANNED_FOR_RETIREMENT` (retiring on November 15, 2029).
- `Azure`: list only PostgreSQL Flexible Server series that the capabilities API
  supports in at least one region, so the retail meters of unsupported series
  (e.g. `DCasv5`, `Dsv6`, `Ebdsv5`, `Mdsv2`) no longer add database SKUs.
- `Azure`: stop inheriting the VM size retirements in PostgreSQL SKU status
  (e.g. `B1ms` is `ACTIVE`, not `PLANNED_FOR_RETIREMENT`).

## v0.10.2 (October 22, 2026)

New feature(s):

- Record the duration (seconds) of the benchmarking framework run in
  `BenchmarkScore.environment.duration`.
- `UpCloud`: store flexible DBaaS plan create args on
  `Database.api_reference_object` (`plan_node_counts`, `plan_backups`,
  `plan_storage.step_gib` / `options` bands from `GET /1.3/database/plans`)
  so consumers can snap `plan_storage_gib` without a schema change.

Fix(es):

- `AWS`: skip the new RDS `UnusedBox` products (no instance family, vCPU, or memory).

## v0.10.1 (October 20, 2026)

New feature(s):

- `Hetzner`: use the server type `category` as server family.

New benchmark(s):

- stress-ng stressor results (`stress_ng:<method>`) from the
  `stressng_benchmarks` inspector task. 

Fix(es):

- `Hetzner`: use `/v1/locations` instead of deprecated `/v1/datacenters`, with
  the location name as region id (former datacenter region ids kept in
  `aliases`).
- `Hetzner`: mark deprecated CCX Gen1 plans (`CCX11`–`CCX51`) as Intel.
- Populate `Server.api_reference_object` with Pulumi/Terraform provisioning
  args for `AWS`, `Azure`, `GCP`, `AliCloud`, `UpCloud`, `Vultr`, and `Hetzner`
  (`OVH` left `NULL` — `flavor_id` is region-specific).
- Standardize `RTX PRO 6000` naming and family (`Blackwell`), and set 
  `RTX 6000` family by memory (`Ada Lovelace` or `Turing`).
- Set missing `accelerator_type` of spot-only `ACTIVE` `AWS` GPU servers.

## v0.10.0 (October 08, 2026)

‼ Breaking changes:

- Rename the `gpu_*` columns of `Server` to `accelerator_*`, as they also cover
  other accelerator types such as TPUs: `accelerator_count`,
  `accelerator_memory_min`, `accelerator_memory_total`,
  `accelerator_manufacturer`, `accelerator_family`, `accelerator_model`, and
  `accelerators`. The `Gpu` JSON model is renamed to `Accelerator`.

New feature(s):

- Add `accelerator_type` column (`AcceleratorType` enum: `GPU` or `TPU`) to
  `Server` for the type of the primary accelerator. `GCP` TPU machine types are
  marked as `TPU`, all other vendors' accelerators (and the ones found by
  `nvidia-smi`) as `GPU`.
- Add optional `compatible_storage_ids` JSON column to `Server` and `Database`
  listing the `storage_id`s (or `database_storage_id`s) that can be attached as
  extra storage (not populated yet).
- Add `environment_fields` JSON column to `Benchmark` documenting the keys
  recorded in `BenchmarkScore.environment`, similar to `config_fields`.
- Add optional `subcategory` column to `Benchmark` for grouping benchmarks
  within a category, e.g. the nvbandwidth scopes or Passmark CPU / Memory tests.
- Add optional `series` column to `Server` and `Database` for a sub-type within
  the `family` (not populated yet).
- Add optional `api_reference_object` JSON column to `Server` (not populated
  yet), as already available for `Database`.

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

Fix(es):

- `BenchmarkScore.observed_at` is now the crawl timestamp (like in other
  tables). The end of the benchmark run is recorded in `environment.measured_at`.
- Benchmark category changes: `redis:*` moved to `Database`, and `openssl` to
  `Cryptography`.
- Store missing values of optional JSON columns as `NULL` instead of the JSON
  `null` literal (existing records are kept as is).
- Skip the `nvidia_smi` and `nvbandwidth` inspector tasks on TPU machines.

Maintenance update:

- Inventory storages before servers and database storages before databases.

## v0.9.5 (October 08, 2026)

New feature(s):

- Add inspector task block reasons for databases.

## v0.9.4 (October 07, 2026)

Fix(es):

- `UpCloud`: inventory flexible `rdb.*` Developer / Standard / High Memory
  PostgreSQL plans from `/database/plans`. Replace managed DB storage id
  `additional-disk` with `standard` (Developer plans and legacy additional disk)
  and `maxiops` (Standard / High Memory plans), matching block-storage storage ids.
- `OVH`: skip server offers without a public catalog price and deduplicate
  repeated flavor/region offers. Skip regions without instances or managed
  databases (e.g. `RBX-ARCHIVE`), list IPv4 prices only in compute regions and
  block storage prices only where the volume type is offered.

## v0.9.3 (October 02, 2026)

New benchmark(s):

- nvbandwidth

New feature(s):

- Port inspector task ruleset from `sc-inspector`.

Maintenance update:

- Implement database inventories for `OVH`, `UpCloud` and `Vultr`.
- Remove `StorageType.NETWORK`. Map former network-attached block storage to
  media/performance classes (`HDD` / `SSD` / `NVME_SSD`) instead.
- `GCP`: warehouse Hyperdisk types into `storage` (capacity prices) and set
  max IOPS/throughput for Persistent Disk and Hyperdisk from docs.

Fix(es):

- `GCP`: fix Compute Engine prices and GPU/TPU naming against Billing Catalog SKUs.
  On-demand and spot prices now cover `z4d`, `ct5l`, `ct5lp`, `ct5p`, `ct6e`, and `tpu7x`,
  plus specialized Core/Ram families, GPU slice SKUs, GBy.h memory units, and bundled
  Local SSD GiB-month rates. TPU models use `v3` / `v5e` / `v5p` / `v6e` / `v7x`.
- Keep vendor API storage when the inspector has no disk sample (e.g. GCP `z4d`).
- `AWS`: fix parsed EBS max IOPS, throughput, and size.
- `Azure`: take PostgreSQL Flexible Server SKUs from retail prices.

Maintenance update:

- Comment example API responses next to vendor requests, and move those
  calls into helper functions.
- Merge benchmark unit tests into `tests/test_benchmarks.py`.

## v0.9.2 (August 17, 2026)

New feature(s):

- Extend `Status` with `PLANNED_FOR_RETIREMENT` and `RETIRED` for Server and
  Database (model validators reject these on other tables).
- Map vendor inventory onto those statuses from confirmed APIs and docs.
 
Database migrations:

- Add `PLANNED_FOR_RETIREMENT` and `RETIRED` to the `status` enum (PostgreSQL).

## v0.9.1 (August 14, 2026)

‼ Breaking changes:

- `benchmark_score` responses expose `environment` as an object;
  `kernel_version` / `database_engine_version` are no longer top-level fields.
- Reshape `pgbench:heavy_read_only` ingest: `concurrency` is now an integer
  (one raw score per profile point). Old string configs `"single"` / `"peak"`
  move to config-less `pgbench:heavy_read_only:single` and
  `pgbench:heavy_read_only:peak`.

New:

- pgbench scores record `latency_avg_ms` (plus `peak_concurrency` on the peak
  row) in `environment`.

## v0.9.0 (August 10, 2026)

‼ Breaking changes:

- Reshape `benchmark_score`: add `resource_type` discriminator and `resource_id`
  (replaces `server_id`); replace `kernel_version` with an extensible
  `environment` JSON column (e.g. `kernel_version`, `database_engine_version`).

Maintenance update:

- Drop empty `database_benchmark_score`; database scores use `benchmark_score`
  with `resource_type=DATABASE`.
- Keep `server_id` / `database_id` query and insert keys via hybrid properties 
  and input-dict translation.
- Ingest `pgbench` scores for database instances too.

Database migrations:

- Add the `resource_type` column to the `benchmark_score` table, rename its
  `server_id` column to `resource_id`, and replace `kernel_version` with the
  `environment` JSON column. Existing rows are server scores.
- Drop the `database_benchmark_score` table.

Fix(es):

- Fix OVH charges for stopped servers.
- Note that billing of stopped OVH servers depends on the location.
- Explicitly exclude Azure outdated server prices before most recent record takes precedence.
- Remove bogus CPU cache amount for ARM servers with the hypervisor reporting zero amount.

## v0.8.5 (July 31, 2026)

New benchmark(s):

- pgbench

Maintenance update:

- Refactor the `Database` table: replace `ha_supported` with ordered JSON lists
  `ha` (`DatabaseHaLevel`) and `ha_strategy` (`DatabaseHaStrategy`), rename
  `storage_autoscaling` to `storage_extra_autosize`, drop `support_level`, and add
  capability fields (`wire_protocol`, storage bounds, monitoring,
  `autotuning_advice` / `autotuning_apply`, and `security_features`).
- Add optional `api_reference_object` (JSON) to `Database`: named API args identifying the
  database instance when known.
- Include `ha` and `ha_strategy` (scalar enums) in `database_price` primary keys so
  HA deployments can carry distinct prices (e.g. AWS Multi-AZ, Azure 2x HA compute,
  GCP Regional meters). Catalog `database.ha` / `ha_strategy` remain ordered JSON lists.

Database migrations:

- Refactor the `database` table as described above: replace `ha_supported`
  with `ha` and `ha_strategy`, rename `storage_autoscaling` to
  `storage_extra_autosize`, drop `support_level`, and add the new capability
  columns and `api_reference_object`.
- Add `ha` and `ha_strategy` to the primary key of the `database_price` table.

Fix(es):

- Correct and fill `AWS`, `Azure`, and `GCP` PostgreSQL DBaaS inventory fields (HA levels
  and strategies, storage bounds, monitoring, backups, SLA, and related capabilities).
- Keep non-orderable `AWS` RDS instance classes in the catalog as `INACTIVE` (prices still
  crawled).
- `AliCloud`: add API timeout and region mapping updates.
- GCP: removed the hardcoded `SERVER_FAMILIES` allowlist that gated newer
  (missed) server pricing lookups. Families with genuinely no pricing SKUs yet
  in the Billing Catalog (e.g. `A4X`, `M4N`, `X4`, TPU VM series as of 2026-08)
  are now skipped gracefully (logged at DEBUG) instead of throwing exception.
- GCP: `cpu_architecture` was hardcoded to only recognize `t2a` as `ARM64`, defaulting
  every other series (including the Arm-based Axion `c4a`/`n4a`) to `X86_64`. Now reads
  the real `MachineType.architecture` API field instead.

## v0.8.4 (July 28, 2026)

New feature(s):

- Add PostgreSQL DBaaS support for `AWS`.
- Add `database_benchmark_score` table for database benchmark results, mirroring `benchmark_score`.

Database migrations:

- Add the `database_benchmark_score` table.

## v0.8.3 (July 15, 2026)

New feature(s):

- Add PostgreSQL DBaaS catalog tables: `database`, `database_price`, `database_storage`, and
  `database_storage_price`, with SCD mirrors and Alembic migration.
- Add initial support for `inventory_databases`, `inventory_database_prices`, `inventory_database_storages`, and `inventory_database_storage_prices` methods to selected vendors (now just `Azure` and `GCP` implemented). Note that records collected through this beta release are not yet intended for production use and meant only for initial exploration.

Database migrations:

- Add the `database`, `database_price`, `database_storage` and
  `database_storage_price` tables.

Fix(es):

- Check region availability for `UpCloud` GPU and GPU spot instance prices before adding them.
- Change the `static_web` benchmark measurement unit from kB to KiB.

## v0.8.2 (June 30, 2026)

Maintenance update:

- Add `impact_formula` field to the `CompoundSource` of the `Benchmark.source` model: a human-friendly explanation of the formula used to calculate the impact of the benchmark components on the overall workload score.
- Add `impact` field to the `ScoreComponent` of the `BenchmarkScore.score_breakdown` model: how much a benchmark component raised or lowered the overall workload score.
- Drop redundant `benchmark_id` and `config_filter` fields from the `ScoreComponent` of the `BenchmarkScore.score_breakdown` model, as can be derived from the `Benchmark.source` model.
- Round raw, normalized, and impact scores.

## v0.8.1 (June 29, 2026)

Database migrations:

- Make the `description` column of the `server` table non-nullable.

Fix(es):

- Make the `description` field in the `Server` table non-nullable.

## v0.8.0 (June 29, 2026)

New feature(s):

- Add `source` JSON column to `Benchmark` table: discriminated provenance
  descriptor (`measured`, `extrapolated`, or `compound`) describing how each
  benchmark score is produced, including component recipes and
  aggregation/normalization methods for workload profiles.
- Add `note` column to `Benchmark` table for optional interpretation caveats
  (warning/info badges), e.g. scaling limits on high-vCPU instances.
- Add `score_breakdown` JSON column to `BenchmarkScore` table: per-server
  structured derivation of composite workload profile scores (component raw
  values, fleet medians, normalized ratios, weights, and coverage).
- Add declarative per-component missing-data policies (`ignore`, `penalize`,
  `require`) on workload profile definitions, with `penalty` floor for penalized
  components; apply `require`/`penalize` rules to LLM inference workload
  entries.

Database migrations:

- Add the `source` and `note` columns to the `benchmark` table, and the
  `score_breakdown` column to the `benchmark_score` table.

Fix(es):

- Update normalization of benchmark scores for the workload profiles (v2) to use
  median ratios instead of min-max scaling.
- Update the weighted average computation of workload profile (v2) scores to use
  geometric mean instead of arithmetic mean.
- Remove benchmark components that don't scale well on 32+ vCPUs from workload
  profile (v2) scores: `geekbench`, `passmark:database_operations`,
  `passmark:memory_latency`.
- Remove computer vision and memory latency benchmarks from the mixed inference
  workload to provide an LLM-focused, much more useful and fairer score.
- Move static web scaling caveat from benchmark descriptions into the `note` field.
- Populate and correct `description` fields in the `Server` table for `Vultr`
  and `OVH` servers.

## v0.7.0 (June 22, 2026)

New vendor(s):

- Vultr

New feature(s):

- Add `ServerDescription` table and ingest generated descriptions from `sc-navigator-descriptions` during server inventory.

Database migrations:

- Add the `server_description` table.

Fix(es):

- Implement `average_time_to_start` data harvesting for the `Server` table.
- Fix NULL/0 handling for `gpu_memory_min` and `gpu_memory_total` in vendor scripts.

## v0.6.0 (June 3, 2026)

New feature(s):

- Add `metadata` command to read and write database metadata.
- Add `membench` benchmark scores with `scope: RAM` config for the first working set size per operation that exceeds total CPU cache (L3, else L2, else L1d).
- Add `stopped_server_charged`, `billing_increment_seconds`,  `minimum_billing_seconds` and `billing_comment` columns to `Vendor` table, and
fill up these columns with proper info.
- Add `ecpus`, `scalability`, `hw_virt`, `memory_amount_actual`, `network_speed_max`, `network_storage_speed_baseline`, `network_storage_speed_max`, `average_time_to_start` columns to `Server` table, and fill up these columns with proper info (best effort for network speed related fields).

Database migrations:

- Add the `stopped_server_charged`, `billing_increment_seconds`,
  `minimum_billing_seconds` and `billing_comment` columns to the `vendor` table.
- Add the `ecpus`, `scalability`, `hw_virt`, `memory_amount_actual`,
  `network_speed_max`, `network_storage_speed_max`,
  `network_storage_speed_baseline` and `average_time_to_start` columns to the
  `server` table, and rename its `network_speed` column to
  `network_speed_baseline`.

Fix(es):

- Add missing GPU-related data to UpCloud GPU family server instances.
- Rename `network_speed` column to `network_speed_baseline` in `Server` table.

## v0.5.1 (Apr 22, 2026)

New feature(s):

- Add workload profile scores: precomputed composite `BenchmarkScore` rows that combine multiple raw benchmark results
  into a single normalised score per server for five predefined workload profiles (`web`, `compute`, `cache`, `ml`,
  `cicd`), each using a weighted mix of benchmark components.
- Add `category` field to `Benchmark` table and fill it for existing benchmarks with appropriate categories.

Database migrations:

- Add the `category` column to the `benchmark` table.

Fix(es):

- Add Python 3.14 support by unpinning the `pydantic` dependency and replacing `pydantic.ImportString` with a standard
  Python alternative in table definitions.
- Add Sentry error tracking support to region and zone inventories.
- Fix `Alibaba Cloud` storage price ingestion by converting hourly-rated prices to monthly.
- Fix `Azure` storage price unit conversions to correctly produce $/GB/month values for all supported unit types, and
  extend the storage meter mapping to cover all P1-P80, E1-E80, and S4-S80 disk sizes across LRS and ZRS redundancy
  tiers.
- Update `min_size`, `max_size`, and `max_throughput` calculations in vendor modules and column descriptions in the 
  `Storage` table to reflect units in GB and MB/s.

## v0.5.0 (Mar 23, 2026)

Database migrations:

- Add the `framework_version` and `kernel_version` columns to the
  `benchmark_score` table, and move `framework_version` from `config` to the new
  column.

Fix(es):

- Phase out old Benchmark records by marking as INACTIVE.
- Use `lsblk` storage data for `GCP` servers, with `lshw` as a fallback.
- Extend `OVH` storage info parsing with NVMe devices from API data.
- Refactor `threads` config field to `cores` (`single/multi`) in `compression_text` benchmark scores.
- Refactor `cores` config field to `single/multi` in `geekbench` benchmark scores.

!!! Breaking changes:

- Refactor the `benchmark_score` table by adding `framework_version` and `kernel_version` columns, and updating the
  `config_fields`, `config` columns, and benchmark data digest accordingly. Data migration from
  `config.framework_version` to the `framework_version` column is implemented for both PostgreSQL and SQLite, but in
  SQLite the `framework_version` field is not removed from the config JSON.

## v0.4.0 (Mar 14, 2026)

New benchmark(s):

- membench

Database migrations:

- Replace the `cpu_l1_cache` column of the `server` table with
  `cpu_l1d_cache` and `cpu_l1i_cache`, add the `cpu_l1d_cache_total`,
  `cpu_l1i_cache_total`, `cpu_l2_cache_total` and `cpu_l3_cache_total` columns,
  and convert the existing values to KiB.

Fix(es):

- Refactor CPU cache columns: split the old `cpu_l1_cache` (total bytes) into separate per-core KiB columns
  `cpu_l1d_cache` and `cpu_l1i_cache`; convert `cpu_l2_cache` and `cpu_l3_cache` from total bytes to per-core KiB;
  add `cpu_l1d_cache_total`, `cpu_l1i_cache_total`, `cpu_l2_cache_total`, and `cpu_l3_cache_total` columns storing
  the total cache size in KiB across all cores.
- Use `lstopo` output as the primary source for L1/L2/L3 CPU cache sizes, falling back to `lscpu` only when no
  `lstopo` data is available.

‼ Breaking changes:

- `cpu_l1_cache` removed; replaced by `cpu_l1d_cache` and `cpu_l1i_cache` (per-core KiB).
- `cpu_l2_cache` and `cpu_l3_cache` unit changed from total bytes to per-core KiB.

## v0.3.6 (Feb 26, 2026)

New feature(s):

- Add `__version__` and `__version_info__` variables to the package.

## v0.3.5 (Feb 26, 2026)

Fix(es):

- Add support for Azure Denmark East region (Copenhagen).
- Fix SCD table schema generation in CLI `create` command.
- Replace deprecated `datetime.utcnow()` calls with `datetime.now(UTC)`.
- Add field deserializers and reconstructors to `cpus`, `gpus`, `storages`, and `price_tiered` columns to prevent
  Pydantic serialization
  warnings and to preserve the original data types when loading from the database.
- Fix and extend test cases for field serializers and OVH vendor module.
- Add Provisioned IOPS (io1, io2) storage types and update gp3 volume limits (IOPS, throughput, size) for AWS.
- Fix `DynamicDocstrings` griffe extension to accept the new `agent` keyword argument introduced in griffe 0.49.0.
- Pin `mkdocs<2.0` as MkDocs 2.0 is incompatible with Material for MkDocs.
- Fix `mkdocs` build warnings and version incompatibilities.

New feature(s):

- Record the monthly cap for ondemand prices.

‼ Breaking changes:

- Minimum required Python version upgraded from 3.9 to 3.11.

## v0.3.4 (Feb 05, 2026)

Fix(es):

- Add storage infos from lshw outputs to GCP servers.
- Check region availability for Alibaba Cloud servers before adding their prices.
- Determine CPU allocation type for Alibaba Cloud servers.
- Preserve vendor API data by default, only overriding when necessary for known API data issues.
- Verify Alibaba Cloud instance type retirement status.
- Prevent duplicate records from being inserted into the database.

New feature(s):

- CLI tool to dump database tables to JSON files.
- Implement Alibaba Cloud's spot instance price sampling.
- Support for fractional GPU counts in server instances with partial GPU allocation.

Database migrations:

- Reset the migration history: the new initial migration (`dad8a1f0f455`)
  creates all tables.
- Change the `gpu_count` column of the `server` table from integer to float.

Housekeeping:

- Delay method validation to avoid CLI startup slowdown.
- Avoid name conflict in vendor modules via private modules.
- Convert all prices to float and round to 4 digits.
- Change gpu_count field type from integer to float for fractional GPU support.
- Remove foreign key constraints from SCD table definitions.
- Reset Alembic revision history and rewrite initial migration script.

## v0.3.3 (Jan 02, 2026)

New vendor(s):

- Alibaba Cloud

Fix(es):

- Don't include instruction cache in L1 cache size.
- Manufacturer of Ampere Altra.

## v0.3.2 (Dec 04, 2025)

New vendor(s):

- UpCloud
- OVHcloud

New benchmark(s):

- PassMark
- LLM inference speed

Fix(es):

- Minor region and server detail overrides.

## v0.3.1 (Oct 25, 2024)

New benchmark(s):

- Static HTTP server
- Redis
- stress-ng's div16 run on all vCPUs

New feature(s):

- Optional list of tables to be synced in the CLI tool.
- Standardized CPU and GPU manufacturer, family, and model name.
- Optional description for Disks.

Fix(es):

- Better support for long-running DB syncs.
- Exlude dummy "2 Ghz" CPU speed reported by GCP.
- Improved physical CPU cores lookup.
- Improved performance for interactive bulk inserts.
- Review how vendors reports on storage size using base 2 or 10.
- Update from Azure's deprecated API endpoint, fix ingesting NVMe drives.
- Better support for Azure API rate limits.

## v0.3.0 (Aug 20, 2024)

New vendor(s):

- Microsoft Azure

New feature(s):

- Support for new `hcloud` CX server types.
- Support for new `hcloud` region (Singapore).
- Improved caching.

Fix(es):

- Join references pointing to the right tables.
- Count CPU cores in all physical CPUs.
- Improve the standardization and cleanup of the CPU manufacturer, family, and model.
- Extract speed from CPU description when available instead of unreliable `dmidecode` data.
- Update included outbound network extractor at `hcloud` due to API change.
- Check if a server is available in a `gcp` zone even though a related price is known.
- Silence `SAWarning` on multiple relationships using overlapping compound foreign keys.
- Fix manually collected geolocation of 3 `gcp` regions.
- Fix spelling issues in benchmark and table column descriptions.

‼ Breaking changes:

- Complex queries with joins relying on the foreign keys of the table
  definitions are now using the right references. This might result in
  different (but correct) results than before.

## v0.2.1 (June 4, 2024)

Fix(es):

- Sort `dict` by its keys before passing as JSON to the database engine.

## v0.2.0 (June 4, 2024)

Database migrations:

- Name all constraints for easier management in the future.
- Rename the `datacenter` table to `region`, and the `datacenter_id`
  column to `region_id` in the `zone`, `server_price`,
  `storage_price`, `traffic_price` and `ipv4_price` tables.

‼ Breaking changes:

- Renamed Datacenter to Region in all tables and across the codebase.

## v0.1.4 (June 2, 2024)

New feature(s):

- Documented `benchmark` workloads and actual `benchmark_score` records loaded from `sparecores-inspector-data`.
- Enriched `server` details loaded from `sparecores-inspector-data`.

Database migrations:

- Add `benchmark` and `benchmark_score` tables.
- Add 8 new columns to the `server` table.

‼ Breaking changes:

- Renamed the `memory` column to `memory_amount` in the `server` table.

## v0.1.3 (May 7, 2024)

New feature(s):

- Add `api_reference` and `display_name` to `Datacenter`, `Zone`, and `Server`.
- Add latitude and longitude coordinates to `Datacenter`.
- Add `family` to `Server`.

Database migrations:

- Add the `api_reference` and `display_name` columns to the `datacenter`,
  `zone` and `server` tables, filled from `name` for the existing rows (from
  `datacenter_id` for the `aws` datacenters).
- Add the `lon` and `lat` columns to the `datacenter` table.
- Add the `family` column to the `server` table.

## v0.1.2 (Apr 24, 2024)

New vendor(s):

- Google Cloud Platform (GCP)

New feature(s):

- SVG logo for all supported vendors.

Fix(es):

- Amazon Web Services' missed outbound traffic prices
- Hetzner Cloud's outbound traffic price per GB instead of TB
- Hetzner Cloud's `datacenter_id` reference in the server prices table

## v0.1.1 (Apr 12, 2024)

New vendors:

- Hetzner Cloud

Infrastructure:

- Use Alembic for database migrations.

CLI tools:

- Database migration helpers.
- Moved CREATE TABLE generator subcommand under `schemas create`.

Database migrations:

- Add `description` field to `Server`.
- Update `Server.cpu_cores` to be optional.

‼ Breaking changes:

As the database migration tool was just introduced, if you have
been already using SC Crawler to initialize a database and
collect data (e.g. in SCD tables), you will need to let Alembic
know that you are already on v0.1.0 via the below command:

```sh
sc-crawler schemas stamp --revision 98894dffd37c
```

## v0.1.0 (Apr 05, 2024)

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
