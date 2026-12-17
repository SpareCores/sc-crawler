"""Enumerations, JSON nested data objects & other helper classes used in [sc_crawler.tables][]."""

from enum import Enum
from json import dumps
from typing import Any, Collection, List, Optional

from pydantic import BaseModel, field_serializer, field_validator
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.types import TypeDecorator
from sqlmodel import JSON


class HashableDict(dict):
    """A dict that can be hashed by its JSON representation.

    Useful for typehinting dict-type table columns that are primary
    keys (which need to be hashable for SQLAlchemy ORM). See
    [sc_crawler.table_fields.HashableJSON][] class for the related `sa_type`.
    """

    def __hash__(self):
        return hash(dumps(self, sort_keys=True))

    @classmethod
    def sorted(cls, value: dict) -> "HashableDict":
        """Create from a dict with its keys sorted recursively, so that it is always stored as the same JSON.

        Examples:
            >>> HashableDict.sorted({"b": 1, "a": {"d": 2, "c": 3}})
            {'a': {'c': 3, 'd': 2}, 'b': 1}
        """
        return cls(
            (k, cls.sorted(v) if isinstance(v, dict) else v)
            for k, v in sorted(value.items())
        )


class HashableJSON(TypeDecorator):
    """Alternative JSON SQLAlchemy column representation, which can be hashed."""

    impl = JSON
    cache_ok = True

    def load_dialect_impl(self, dialect: Any) -> Any:
        """Use JSONB in PostgreSQL, as JSON cannot be compared, so cannot be a primary key either."""
        if dialect.name in ("postgresql", "cockroachdb"):
            return dialect.type_descriptor(JSONB())
        return dialect.type_descriptor(JSON())

    def process_result_value(self, value: str, dialect: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, dict):
            return HashableDict(value)
        if isinstance(value, list):
            return tuple(value)
        return value


class Json(BaseModel):
    """Custom base SQLModel class that supports dumping as JSON."""

    def __json__(self):
        """Call `self.model_dump` to serialize into JSON."""
        return dict(sorted(self.model_dump().items()))


class Status(str, Enum):
    """Last known status of a record.

    The docstrings of the values are shown to end-users (e.g. in the API and
    on the website), so keep those to what a status means, and document here
    how the statuses are set:

    - `ACTIVE` and `INACTIVE` are valid for all tables. Records returned by
      the vendor or defined in code are `ACTIVE`. Records no longer returned
      or defined are set to `INACTIVE` by `pull`, as well as records missing
      from the source by `sync`. Regions listed by the vendor but not
      accessible to us (e.g. not subscribed OCI regions) are `INACTIVE` too.
    - `PLANNED_FOR_RETIREMENT` and `RETIRED` are only valid for Server,
      Database, Region and Zone, and are set only from explicit vendor
      signals. These are kept by `pull` when the record is no longer returned
      by the vendor, except for `PLANNED_FOR_RETIREMENT` regions and zones,
      which are set to `INACTIVE`, not to be considered orderable. `RETIRED`
      follows the vendor's own terms, which usually but not always mean end
      of sale: e.g. OCI still offers many shapes it retired years ago.
    - `ARCHIVED` is valid for all tables. It is set only from the
      [archive rules][sc_crawler.archive_rules] by `pull` and `sync`, also for
      child records (e.g. prices of a region), and archived records are not
      updated afterwards. It is our decision on the identity of a record,
      not a vendor lifecycle signal: retired records are `RETIRED`, and
      records no longer returned by a vendor are `INACTIVE`, unless a rule
      drops them for good (e.g. a region closed by the vendor or excluded
      from the inventory).
    """

    ACTIVE = "active"
    """Currently available."""
    INACTIVE = "inactive"
    """Currently not available, without a known retirement. May become available again."""
    PLANNED_FOR_RETIREMENT = "planned-for-retirement"
    """Retirement was announced by the vendor, but can still be ordered. Only used for servers, databases, regions and zones."""
    RETIRED = "retired"
    """Retired by the vendor and usually cannot be ordered anymore, but prices may still exist (e.g. for active multi-year contracts). Only used for servers, databases, regions and zones."""
    ARCHIVED = "archived"
    """Kept only for historical reference: replaced by another record (e.g. renamed, merged or split) or dropped from the dataset."""

    @classmethod
    def best(cls, statuses: Collection["Status"]) -> "Status":
        """Return the best of the given statuses: ACTIVE, PLANNED_FOR_RETIREMENT, INACTIVE, RETIRED, then ARCHIVED."""
        for status in (
            cls.ACTIVE,
            cls.PLANNED_FOR_RETIREMENT,
            cls.INACTIVE,
            cls.RETIRED,
            cls.ARCHIVED,
        ):
            if status in statuses:
                return status
        raise ValueError("statuses is empty")

    @property
    def is_orderable(self) -> bool:
        """Whether a Server, Database, Region or Zone with this status can still be ordered."""
        return self in (Status.ACTIVE, Status.PLANNED_FOR_RETIREMENT)

    @property
    def is_general(self) -> bool:
        """Whether this status is valid for all models (ACTIVE, INACTIVE or ARCHIVED), not only for servers, databases, regions and zones."""
        return self in (Status.ACTIVE, Status.INACTIVE, Status.ARCHIVED)


class ResourceType(str, Enum):
    """Kind of resource a benchmark score refers to."""

    SERVER = "server"
    """Compute server instance."""
    DATABASE = "database"
    """Managed database instance."""


class Cpu(Json):
    """CPU details."""

    manufacturer: Optional[str] = None
    """The manufacturer of the processor, e.g. Intel or AMD."""
    family: Optional[str] = None
    """The product line/family of the processor, e.g. Xeon, Core i7, Ryzen 9."""
    model: Optional[str] = None
    """The model number of the processor, e.g. 9750H."""
    cores: Optional[int] = None
    """Number of CPU cores."""
    threads: Optional[int] = None
    """Number of CPU threads."""
    l1_cache_size: Optional[int] = None
    """L1 cache size in bytes."""
    l2_cache_size: Optional[int] = None
    """L2 cache size in bytes."""
    l3_cache_size: Optional[int] = None
    """L3 cache size in bytes."""
    microcode: Optional[str] = None
    """Microcode version."""
    capabilities: List[str] = []
    """List of CPU flag/features/capabilities, e.g. MMX, Intel SGX etc."""
    bugs: List[str] = []
    """List of known bugs, e.g. cpu_meltdown spectre_v1."""
    bogomips: Optional[float] = None
    """BogoMips value."""


class AcceleratorType(str, Enum):
    """Type of a hardware accelerator, e.g. GPU or NPU."""

    GPU = "GPU"
    """Graphics Processing Unit."""
    TPU = "TPU"
    """Tensor Processing Unit. Deprecated: Google TPUs are stored as NPU."""
    NPU = "NPU"
    """Neural Processing Unit, e.g. Google TPU, AWS Inferentia and Trainium, Habana
    Gaudi or Qualcomm AI100."""
    FPGA = "FPGA"
    """Field-Programmable Gate Array, e.g. Xilinx Virtex UltraScale+."""
    VPU = "VPU"
    """Video Processing Unit: video transcoding card, e.g. Xilinx U30."""


class Accelerator(Json):
    """Hardware accelerator (e.g. GPU or TPU) details."""

    manufacturer: Optional[str] = None
    """The manufacturer/brand of the accelerator, e.g. Nvidia or AMD."""
    family: Optional[str] = None
    """The model family/architecture of the accelerator."""
    model: Optional[str] = None
    """The model number of the accelerator."""
    memory: Optional[int] = None
    """Memory (MiB) allocated to the accelerator."""
    firmware_version: Optional[str] = None
    """Firmware version."""
    bios_version: Optional[str] = None
    """Video BIOS version."""
    graphics_clock: Optional[int] = None
    """Core clock speed (Mhz)."""
    sm_clock: Optional[int] = None
    """Streaming Multiprocessor clock speed (Mhz)."""
    mem_clock: Optional[int] = None
    """Memory clock speed (Mhz)."""
    video_clock: Optional[int] = None
    """Video clock speed (Mhz)."""


class StorageType(str, Enum):
    """Type of a storage, e.g. HDD or SSD."""

    HDD = "hdd"
    """Magnetic hard disk drive."""
    SSD = "ssd"
    """Solid-state drive."""
    NVME_SSD = "nvme ssd"
    """NVMe based solid-state drive."""


class DatabaseEngine(str, Enum):
    """Managed database engine."""

    POSTGRESQL = "postgresql"
    """PostgreSQL."""


class DatabaseWireProtocol(str, Enum):
    """Wire protocol for a managed database type."""

    POSTGRESQL = "postgresql"
    """PostgreSQL."""


class DatabaseHaLevel(str, Enum):
    """High availability level for a managed database type."""

    NONE = "none"
    """No high availability."""
    SINGLE_ZONE = "single-zone"
    """Single-zone high availability, meaning multiple databases in the same zone with failover or multi-master."""
    MULTI_ZONE = "multi-zone"
    """Multi-zone high availability, meaning multiple databases in multiple zones of the same region with failover or multi-master."""
    MULTI_REGION = "multi-region"
    """Multi-region high availability, meaning multiple databases in multiple regions with failover or multi-master."""

    @classmethod
    def ordered(cls, levels: Collection["DatabaseHaLevel"]) -> list["DatabaseHaLevel"]:
        """Return supported HA levels in canonical order (most available first)."""
        return [
            level
            for level in (
                cls.MULTI_REGION,
                cls.MULTI_ZONE,
                cls.SINGLE_ZONE,
                cls.NONE,
            )
            if level in levels
        ]


class DatabaseHaStrategy(str, Enum):
    """High availability replication strategy for a managed database type."""

    NONE = "none"
    """No high availability strategy."""
    PASSIVE_STANDBY = "passive-standby"
    """Passive standby for failover, e.g. standard RDS Multi-AZ with block storage replication."""
    READABLE_CLUSTER = "readable-cluster"
    """Readable cluster for read scaling and failover, e.g. RDS Multi-AZ Cluster / Aurora with engine replication."""
    MULTI_MASTER = "multi-master"
    """True multi-master, e.g. CockroachDB / Spanner / DynamoDB Global Tables."""

    @classmethod
    def ordered(
        cls, strategies: Collection["DatabaseHaStrategy"]
    ) -> list["DatabaseHaStrategy"]:
        """Return supported HA strategies in canonical order (most capable first)."""
        return [
            strategy
            for strategy in (
                cls.MULTI_MASTER,
                cls.READABLE_CLUSTER,
                cls.PASSIVE_STANDBY,
                cls.NONE,
            )
            if strategy in strategies
        ]


class DatabaseSecurityFeature(str, Enum):
    """Security capabilities supported by DBaaS providers."""

    # --- Network Security ---
    IP_FILTERING = "ip-filtering"
    """Access via public endpoint restricted to explicit IP/CIDR ranges."""

    PRIVATE_NETWORK = "private-network"
    """Provisioned natively inside customer's own private network/subnets (e.g. VPC/VNet)."""

    NETWORK_PEERING = "network-peering"
    """Private access via cross-network peering or private service endpoints (e.g. PrivateLink)."""

    # --- Authentication & Access ---
    IDENTITY_BASED_AUTH = "identity-based-auth"
    """Auth offloaded to cloud or enterprise identity providers (e.g. IAM, Entra ID, OIDC, SSO)."""

    CLIENT_CERT_AUTH = "client-cert-auth"
    """Mutual TLS (mTLS) authentication requiring client-side SSL/TLS certificates."""

    # --- Encryption & Key Management ---
    ENFORCED_TLS = "enforced-tls"
    """Enforceable requirement that all database connections use SSL/TLS (no plaintext fallback)."""

    CUSTOMER_MANAGED_KEYS = "customer-managed-keys"
    """Bring Your Own Key (BYOK) support for storage encryption."""

    # --- Auditing & Governance ---
    AUDIT_LOGGING = "audit-logging"
    """Detailed database audit logs (e.g. pgaudit) exportable to external logging services or storage."""


class DatabaseStorageScope(str, Enum):
    """Scope of a managed database storage product."""

    DATA = "data"
    """Primary database data storage."""
    BACKUP = "backup"
    """Backup or archive storage."""


class Disk(Json):
    """Disk definition based on size and storage type."""

    size: int = 0
    """Storage size in GB."""
    storage_type: StorageType
    """[Type][sc_crawler.table_fields.StorageType] of the storage."""
    description: Optional[str] = None
    """Optional description of the storage, e.g. temp disk."""
    read_iops_max: Optional[int] = None
    """Vendor-published maximum read IOPS of the disk."""
    write_iops_max: Optional[int] = None
    """Vendor-published maximum write IOPS of the disk."""
    read_throughput_max: Optional[int] = None
    """Vendor-published maximum read throughput of the disk (MB/s)."""
    write_throughput_max: Optional[int] = None
    """Vendor-published maximum write throughput of the disk (MB/s)."""


DISK_SPEED_FIELDS = (
    "read_iops_max",
    "write_iops_max",
    "read_throughput_max",
    "write_throughput_max",
)
"""Speed fields of a `Disk`, matching the `storage_*` server columns."""


class TrafficDirection(str, Enum):
    """Direction of the network traffic."""

    IN = "inbound"
    """Inbound traffic."""
    OUT = "outbound"
    """Outbound traffic."""


class CpuAllocation(str, Enum):
    """CPU allocation methods at cloud vendors."""

    SHARED = "Shared"
    """Shared CPU with other virtual server tenants."""
    BURSTABLE = "Burstable"
    """CPU that can temporarily burst above its baseline performance."""
    DEDICATED = "Dedicated"
    """Dedicated CPU with known performance."""


class Hypervisor(str, Enum):
    """Hypervisor running the server, or none for bare metal servers.

    Set from the vendor API or the vendor's documentation, so a missing value
    means unknown, not bare metal.
    """

    KVM = "KVM"
    """Linux Kernel-based Virtual Machine, usually with QEMU or a vendor's own (e.g. hardened) virtual machine monitor. AWS Nitro is listed separately."""
    XEN = "Xen"
    """Xen hypervisor."""
    NITRO = "Nitro"
    """AWS Nitro hypervisor (KVM-based)."""
    HYPER_V = "Hyper-V"
    """Microsoft Hyper-V hypervisor."""
    BARE_METAL = "Bare metal"
    """No hypervisor: the operating system runs directly on the physical server."""


class CpuArchitecture(str, Enum):
    """CPU architectures."""

    ARM64 = "arm64"
    """64-bit ARM architecture."""
    ARM64_MAC = "arm64_mac"
    """Apple 64-bit ARM architecture."""
    I386 = "i386"
    """32-bit x86 architecture."""
    X86_64 = "x86_64"
    """64-bit x86 architecture."""
    X86_64_MAC = "x86_64_mac"
    """Apple 64-bit x86 architecture."""


class DdrGeneration(str, Enum):
    """Generation of the DDR SDRAM."""

    DDR3 = "DDR3"
    """DDR3 SDRAM."""
    DDR4 = "DDR4"
    """DDR4 SDRAM."""
    DDR5 = "DDR5"
    """DDR5 SDRAM."""


class Allocation(str, Enum):
    """Server allocation options."""

    ONDEMAND = "ondemand"
    """On-demand server."""
    RESERVED = "reserved"
    """Reserved server."""
    SPOT = "spot"
    """Spot/preemptible server."""


class PriceUnit(str, Enum):
    """Supported units for the price tables."""

    YEAR = "year"
    """Price per year."""
    MONTH = "month"
    """Price per month."""
    HOUR = "hour"
    """Price per hour."""
    GIB = "GiB"
    """Price per gibibyte (GiB)."""
    GB = "GB"
    """Price per gigabyte (GB)."""
    GB_MONTH = "GB/month"
    """Price per gigabyte (GB)/month."""


class PriceTier(Json):
    """Price tier definition.

    Infinite bounds (e.g. for an open-ended upper tier) are stored as
    `float("inf")` in Python and automatically serialized to the
    JSON-safe string `"Infinity"` on export. Both representations are
    accepted as input: the model validator converts `"Infinity"` back
    to `float("inf")` when loading from JSON."""

    lower: float
    """Lower bound of pricing tier, e.g. 100 GB. Unit is defined in the parent object."""
    upper: float
    """Upper bound of pricing tier, e.g. 1 TB. Unit is defined in the parent object."""
    price: float
    """Price in the pricing tier. Currency is defined in the parent object."""

    @field_validator("upper", "lower", mode="before")
    @classmethod
    def _deserialize_inf_bounds(cls, value):
        """Convert string values to float when deserializing from JSON."""
        if isinstance(value, str):
            return float(value)
        return value

    @field_serializer("upper", "lower")
    def _serialize_inf_bounds(self, value):
        """Convert float('inf') bounds to 'Infinity' strings when dumping to JSON."""
        if value == float("inf"):
            return "Infinity"
        return value


class Parallelism(str, Enum):
    """Parallelism mode of a benchmark run."""

    SINGLE = "single"
    """Benchmark run on a single core."""
    MULTI = "multi"
    """Benchmark run across multiple cores."""


class BenchmarkComponentAggregationMethod(str, Enum):
    """How component benchmark scores are combined into one composite score."""

    WEIGHTED_GEOMETRIC_MEAN = "weighted_geometric_mean"
    """Weighted geometric mean: 2 ** (Σ wᵢ·log2(normalizedᵢ) / Σ wᵢ). Preserves
    ratio/percentage linearity and is robust to outliers."""


class BenchmarkComponentNormalizationMethod(str, Enum):
    """How each raw benchmark value is scaled to be comparable across benchmarks."""

    MEDIAN_RATIO = "median_ratio"
    """Oriented ratio to the fleet median for that benchmark: raw/median when
    higher-is-better, median/raw otherwise. 1.0 == the fleet median."""


class BenchmarkComponentMissingPolicy(str, Enum):
    """What to do when a component has no usable measurement for a server."""

    IGNORE = "ignore"
    """Omit the component and renormalize weights over the rest (default).
    Use when the metric is genuinely optional"""

    PENALIZE = "penalize"
    """Substitute the component's `penalty` floor as the normalized value and keep
    its full weight, so the composite collapses toward zero. Use when missing means
    failure (e.g. a benchmark that timed out / could not complete)."""

    REQUIRE = "require"
    """Suppress the whole compound score for that server if the component is
    missing. Use when the component is load-bearing for the profile's meaning."""


class ScoreComponent(Json):
    """One component's contribution to a composite workload profile score."""

    label: str
    """Human-readable, concise description of what the component measures."""
    weight: float
    """Relative weight of this component. Weights within a workload sum to 1.0."""
    weight_share: float
    """The weight of this component as a share of the total weight (0.0 for ignored components)."""
    raw: int | float | None = None
    """The raw benchmark value."""
    reference: int | float | None = None
    """The reference benchmark value, e.g. the fleet median."""
    normalized: float | None = None
    """The normalized benchmark value, e.g. the ratio of the raw value to the reference value."""
    higher_is_better: bool = True
    """Whether a higher value is better."""
    note: str | None = None
    """Optional note about this component."""
    impact: float | None = None
    """How much this benchmark component raised or lowered the overall workload score. Values are approximate percentages (positive helps, negative hurts the final score), do not add up to the total score, and actual formula depends on the workload's aggregation and normalization methods."""


class WorkloadScoreBreakdown(Json):
    """Per-server realized calculation of a composite workload profile score."""

    aggregation: BenchmarkComponentAggregationMethod
    """How the component benchmark scores are combined into one composite score."""
    normalization: BenchmarkComponentNormalizationMethod
    """How each raw benchmark value is scaled to be comparable across benchmarks."""
    coverage: float
    """The total weight of the components."""
    components: list[ScoreComponent]
    """The components of the workload profile."""


class Category(str, Enum):
    """Workload category for a cloud server type."""

    GENERAL_PURPOSE = "General Purpose"
    """General-purpose server."""
    COMPUTE_OPTIMIZED = "Compute Optimized"
    """Compute-optimized server."""
    MEMORY_OPTIMIZED = "Memory Optimized"
    """Memory-optimized server."""
    STORAGE_AND_DATABASE = "Storage & Database"
    """Storage- and database-optimized server."""
    GPU_ACCELERATED = "GPU Accelerated"
    """GPU-accelerated server."""
    BURSTABLE_AND_BUDGET = "Burstable & Budget"
    """Burstable and budget-friendly server."""
