"""Tiny helper classes for the most commonly used fields to be inherited by [sc_crawler.tables][]."""

from datetime import UTC, date, datetime
from functools import cache
from hashlib import sha1
from json import dumps
from typing import TYPE_CHECKING, List, Optional, Set, Union

from pydantic import (
    ConfigDict,
    TypeAdapter,
    field_serializer,
    field_validator,
    model_validator,
)
from rich.progress import Progress
from sqlalchemy import ColumnElement, and_, case, or_
from sqlalchemy import Enum as SaEnum
from sqlalchemy.ext.hybrid import Comparator, hybrid_property
from sqlalchemy.inspection import inspect
from sqlalchemy.orm import declared_attr, reconstructor
from sqlmodel import JSON, Field, Session, SQLModel, func, select

from .str_utils import snake_case
from .table_fields import (
    Accelerator,
    AcceleratorType,
    Allocation,
    Category,
    Cpu,
    CpuAllocation,
    CpuArchitecture,
    DatabaseEngine,
    DatabaseHaLevel,
    DatabaseHaStrategy,
    DatabaseSecurityFeature,
    DatabaseStorageScope,
    DatabaseWireProtocol,
    DdrGeneration,
    Disk,
    HashableDict,
    HashableJSON,
    Hypervisor,
    PriceTier,
    PriceUnit,
    ResourceType,
    Status,
    StorageType,
    TrafficDirection,
    WorkloadScoreBreakdown,
)
from .workload_profiles import BenchmarkSource, MeasuredSource

if TYPE_CHECKING:
    from .tables import ArchiveRule


class ScMetaModel(SQLModel.__class__):
    """Custom class factory to auto-update table models.

    - Reuse description of the table and its fields as SQL comment.

        Checking if the table and its fields have explicit comment set
        to be shown in the `CREATE TABLE` statements, and if not,
        reuse the optional table and field descriptions. Table
        docstrings are truncated to first line.

    - Reuse description of the fields to dynamically append to the
        docstring in the Attributes section.

    - Set `__validator__` to the parent Pydantic model without
        `table=True`, which is useful for running validations.
        The Pydantic model is found by the parent class' name ending in "Base".

    - Auto-generate SCD table docs from the non-SCD table docs.
    """

    def __init__(subclass, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # early return for non-tables
        if subclass.model_config.get("table") is None:
            return
        satable = subclass.metadata.tables[subclass.__tablename__]

        # enforce auto-naming constrains as per
        # https://alembic.sqlalchemy.org/en/latest/naming.html
        subclass.metadata.naming_convention = {
            "ix": "ix_%(column_0_label)s",
            "uq": "uq_%(table_name)s_%(column_0_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
            "pk": "pk_%(table_name)s",
        }

        # table comment
        if subclass.__doc__ and satable.comment is None:
            satable.comment = subclass.__doc__.splitlines()[0]

        # column comments
        for k, v in subclass.model_fields.items():
            comment = satable.columns[k].comment
            if v.description and comment is None:
                satable.columns[k].comment = v.description

        # generate docstring for SCD tables
        if subclass.__name__.endswith("Scd"):
            from .tables import tables

            nonscd = [t for t in tables if t.__name__ == subclass.__name__[:-3]][0]
            doclines = nonscd.__doc__.splitlines()
            # drop trailing dot and append SCD
            doclines[0] = doclines[0][:-1] + " (SCD Type 2)."
            subclass.__doc__ = "\n".join(doclines)
        else:
            # describe table columns as attributes in docstring
            subclass.__doc__ = subclass.__doc__ + "\n\nAttributes:\n"
            for k, v in subclass.model_fields.items():
                if not hasattr(v.annotation, "__args__"):
                    typehint = v.annotation.__name__
                else:
                    typehint = str(v.annotation)
                description = satable.columns[k].comment
                subclass.__doc__ = (
                    subclass.__doc__ + f"    {k} ({typehint}): {description}\n"
                )

        # find Pydantic model parent to be used for validating
        subclass.__validator__ = [
            m for m in subclass.__bases__ if m.__name__.endswith("Base")
        ][0]


class ScModel(SQLModel, metaclass=ScMetaModel):
    """Custom extensions to SQLModel objects and tables.

    Extra features:

    - auto-generated table names using [snake_case][sc_crawler.str_utils.snake_case],
    - support for hashing table rows,
    - reuse description field of tables/columns as SQL comment,
    - reuse description field of columns to extend the `Attributes` section of the docstring.
    """

    @declared_attr  # type: ignore
    def __tablename__(cls) -> str:
        """Override tables names using all-lowercase [snake_case][sc_crawler.str_utils.snake_case]."""
        return snake_case(cls.__name__)

    @classmethod
    def get_columns(cls) -> List[str]:
        """Return the table's column names in a dict for all, primary keys, and attributes."""
        columns = cls.__table__.columns.keys()
        pks = [pk.name for pk in inspect(cls).primary_key]
        attributes = [a for a in columns if a not in set(pks)]
        return {"all": columns, "primary_keys": pks, "attributes": attributes}

    @classmethod
    def get_table_name(cls) -> str:
        """Return the SQLModel object's table name."""
        return str(cls.__tablename__)

    @classmethod
    def get_validator(cls) -> Union["ScModel", None]:
        """Return the parent Base Pydantic model (without a table definition)."""
        if cls.model_config.get("table") is None:
            return None
        return cls.__validator__

    @classmethod
    def get_scd(cls) -> Union["ScModel", None]:
        """Return the SCD version of the SQLModel table."""
        if cls.model_config.get("table") is None:
            return None
        from .tables_scd import tables_scd

        validator = cls.get_validator()
        scds = [t for t in tables_scd if t.get_validator() == validator]
        if len(scds) != 1:
            raise ValueError("Not found SCD definition.")
        return scds[0]

    @classmethod
    @cache
    def get_parent_tables(cls) -> Set[str]:
        """Names of the tables that the records of this table belong to.

        These are the tables referenced by a foreign key made up of primary
        key columns of this table, and (recursively) the parents of those
        tables. So a record cannot exist without its parent records, e.g. a
        server price without its vendor, region, zone and server.

        Examples:
            >>> from sc_crawler.tables import Zone
            >>> sorted(Zone.get_parent_tables())
            ['region', 'vendor']
        """
        from .utils import table_name_to_model

        parents = {
            constraint.referred_table.name
            for constraint in cls.__table__.foreign_key_constraints
            if all(column.primary_key for column in constraint.columns)
        }
        for parent in list(parents):
            parents |= table_name_to_model(parent).get_parent_tables()
        return parents

    @classmethod
    def get_key_filters(cls, rule_table_name: str, keys: dict) -> Optional[dict]:
        """Translate the `match` or `successor` of an archive rule into column filters on the table.

        This defines which records an [ArchiveRule][sc_crawler.tables.ArchiveRule]
        refers to, for both the SQL conditions and matching primary keys in
        Python. Tables referencing a parent without a foreign key override it.

        Args:
            rule_table_name: The `table_name` of the rule.
            keys: The `match` or `successor` of the rule.

        Returns:
            Dict of column names and values of the table, or `None` if the
                rule does not apply to the table.
        """
        if (
            cls.get_table_name() != rule_table_name
            and rule_table_name not in cls.get_parent_tables()
        ):
            return None
        return dict(keys)

    @classmethod
    def get_filters_condition(cls, filters: dict) -> ColumnElement:
        """SQL condition selecting the rows of the table with the given column values."""
        return and_(
            *[getattr(cls, column) == value for column, value in filters.items()]
        )

    @classmethod
    def matches_rule(cls, rule: "ArchiveRule", primary_key: dict) -> bool:
        """Check if an archive rule archives the record with the given primary key.

        Args:
            rule: An [ArchiveRule][sc_crawler.tables.ArchiveRule].
            primary_key: Primary key columns of the record with their values.
        """
        filters = cls.get_key_filters(rule.table_name, rule.match)
        if filters is None:
            return False
        return all(
            column in primary_key and primary_key[column] == value
            for column, value in filters.items()
        )

    @classmethod
    def is_archived(cls, primary_key: dict, rules: Optional[list] = None) -> bool:
        """Check if any of the archive rules archives the record with the given primary key.

        Args:
            primary_key: Primary key columns of the record with their values.
            rules: [ArchiveRule][sc_crawler.tables.ArchiveRule]s to check. Defaults to all current rules.
        """
        if rules is None:
            from .archive_rules import archive_rules as rules
        return any(cls.matches_rule(rule, primary_key) for rule in rules)

    @classmethod
    def archive_condition(cls, rules: Optional[list] = None) -> Optional[ColumnElement]:
        """SQL condition selecting the rows of the table archived by the rules.

        Child records are selected by the key columns of the rules instead of
        looking up their parents, so it also finds the child records of parents
        that are not in the database.

        Args:
            rules: [ArchiveRule][sc_crawler.tables.ArchiveRule]s to apply. Defaults to all current rules.

        Returns:
            SQLAlchemy condition, or `None` if no rule applies to the table.
        """
        if rules is None:
            from .archive_rules import archive_rules as rules
        conditions = []
        for rule in rules:
            filters = cls.get_key_filters(rule.table_name, rule.match)
            if filters is not None:
                conditions.append(cls.get_filters_condition(filters))
        return or_(*conditions) if conditions else None

    @classmethod
    def archived_by(cls, session: Session, primary_key: dict) -> list:
        """List the archive rules archiving a record, including the rules on its parent tables.

        Reads the rules from the `archive_rule` table of the database, so it also
        returns the rules that were removed from the code since (stored with
        `INACTIVE` status), and uses the same matching as `pull` and `sync`.
        It does not look up the record itself.

        Args:
            session: Database connection.
            primary_key: All primary key columns of the record with their values.
                Other keys (e.g. `observed_at` of an SCD record) are ignored.

        Returns:
            The matching [ArchiveRule][sc_crawler.tables.ArchiveRule]s, ordered
                by table name, `match` and `successor`.
        """
        from .tables import ArchiveRule

        columns = cls.get_columns()["primary_keys"]
        missing = [column for column in columns if column not in primary_key]
        if missing:
            raise ValueError(
                f"Missing primary key column(s) of {cls.get_table_name()}: "
                f"{', '.join(missing)}"
            )
        key = {}
        for column in columns:
            value = primary_key[column]
            # accept the name or value of enum members, which are stored by name
            column_type = cls.__table__.columns[column].type
            if isinstance(column_type, SaEnum) and column_type.enum_class is not None:
                enum_class = column_type.enum_class
                if isinstance(value, str) and value in enum_class.__members__:
                    value = enum_class[value]
                else:
                    value = enum_class(value)
            key[column] = value
        rules = [
            rule
            for rule in session.exec(select(ArchiveRule)).all()
            if cls.matches_rule(rule, key)
        ]
        return sorted(
            rules,
            key=lambda rule: (rule.table_name, str(rule.match), str(rule.successor)),
        )

    @classmethod
    def pk_key(cls, values: dict) -> str:
        """JSON dump of the primary key columns of a row, as used in [hash][sc_crawler.table_bases.ScModel.hash]."""
        pks = sorted(cls.get_columns()["primary_keys"])
        return dumps({pk: values.get(pk) for pk in pks}, sort_keys=True)

    @classmethod
    def hash(
        cls,
        session: Session,
        ignored: List[str] = ["observed_at"],
        progress: Optional[Progress] = None,
        vendors: Optional[List[str]] = None,
    ) -> dict:
        """Hash the content of the rows.

        Args:
            session: Database connection to use for object lookups.
            ignored: List of column names to exclude from hashing.
            progress: Optional progress bar to track the status of the hashing.
            vendors: Optional list of vendor ids to hash only their rows.
                The table must have a `vendor_id` column.

        Returns:
            Dictionary of the row hashes keyed by the JSON dump of primary keys.
        """
        pks = sorted(cls.get_columns()["primary_keys"])
        query = select(cls)
        count_query = select(func.count()).select_from(cls)
        if vendors:
            query = query.where(cls.vendor_id.in_(vendors))
            count_query = count_query.where(cls.vendor_id.in_(vendors))
        rows = session.exec(statement=query)
        row_count = session.exec(count_query).one()
        if progress:
            table_task_id = progress.add_task(
                cls.get_table_name(),
                total=row_count,
            )

        def json_default(value):
            # plain dates only, so datetime (a date subclass) is rejected too
            if type(value) is date:
                return value.isoformat()
            raise TypeError(f"Cannot hash {type(value).__name__} value: {value!r}")

        # no use of a generator as will need to serialize to JSON anyway
        hashes = {}
        for i, row in enumerate(rows):
            # NOTE Pydantic is warning when read Accelerator/Storage as dict
            # https://github.com/tiangolo/sqlmodel/issues/63#issuecomment-1081555082
            rowdict = row.model_dump(warnings=False)
            keys_id = cls.pk_key(rowdict)
            for dropkey in [*ignored, *pks]:
                rowdict.pop(dropkey, None)
            rowhash = sha1(
                dumps(rowdict, sort_keys=True, default=json_default).encode()
            ).hexdigest()
            hashes[keys_id] = rowhash
            if progress:
                # updating the progress bar is expensive, so limit with manu iterations
                if row_count > 1e3:
                    if (i + 1) % 1000 == 0:
                        progress.update(table_task_id, advance=1000)
                    if i == row_count - 1:
                        progress.update(table_task_id, advance=row_count % 1000)
                else:
                    progress.update(table_task_id, advance=1)

        return hashes


class MetaColumns(ScModel):
    """Helper class to add the `status` and `observed_at` columns."""

    status: Status = Field(
        default=Status.ACTIVE,
        description="Status of the resource (active or inactive).",
    )
    observed_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column_kwargs={"onupdate": lambda: datetime.now(UTC)},
        description="Timestamp of the last observation.",
    )

    @field_validator("status")
    @classmethod
    def _validate_status(cls, value: Status) -> Status:
        if not value.is_general:
            raise ValueError(
                f"{value!r} is only valid for Server and Database. "
                f"Use ACTIVE, INACTIVE or ARCHIVED for {cls.__name__}."
            )
        return value


class HasComplianceFrameworkIdPK(ScModel):
    compliance_framework_id: str = Field(
        primary_key=True, description="Unique identifier."
    )


class HasVendorIdPK(ScModel):
    vendor_id: str = Field(primary_key=True, description="Unique identifier.")


class HasRegionIdPK(ScModel):
    region_id: str = Field(
        primary_key=True, description="Unique identifier, as called at the Vendor."
    )


class HasZoneIdPK(ScModel):
    zone_id: str = Field(
        primary_key=True, description="Unique identifier, as called at the Vendor."
    )


class HasStorageIdPK(ScModel):
    storage_id: str = Field(
        primary_key=True, description="Unique identifier, as called at the Vendor."
    )


class HasDatabaseIdPK(ScModel):
    database_id: str = Field(
        primary_key=True, description="Unique identifier, as called at the Vendor."
    )


class HasDatabaseStorageIdPK(ScModel):
    database_storage_id: str = Field(
        primary_key=True, description="Unique identifier, as called at the Vendor."
    )


class HasServerIdPK(ScModel):
    server_id: str = Field(
        primary_key=True, description="Unique identifier, as called at the Vendor."
    )


class HasBenchmarkIdPK(ScModel):
    benchmark_id: str = Field(
        primary_key=True, description="Unique identifier of a specific Benchmark."
    )


class HasName(ScModel):
    name: str = Field(description="Human-friendly name.")


class HasRetirementDate(ScModel):
    retirement_date: Optional[date] = Field(
        default=None,
        description=(
            "Retirement date announced by the vendor for PLANNED_FOR_RETIREMENT "
            "and RETIRED records: the end of support (shutdown) if published, "
            "otherwise the end of sale. Empty when not announced or not known."
        ),
    )


class HasCategory(ScModel):
    category: Optional[str] = Field(description="Category of the resource.")


class HasDescription(ScModel):
    description: Optional[str] = Field(description="Short description.")


class HasApiReference(ScModel):
    api_reference: str = Field(
        description=(
            "How this resource is referenced in the vendor API calls. "
            "This is usually either the id or name of the resource, "
            "depending on the vendor and actual API endpoint."
        )
    )


class HasApiReferenceObject(ScModel):
    api_reference_object: Optional[dict] = Field(
        default=None,
        sa_type=JSON(none_as_null=True),
        description="How this resource is referenced in the vendor API calls, including the parameter name(s).",
    )


class HasDisplayName(ScModel):
    display_name: str = Field(
        description="Human-friendly reference (usually the id or name) of the resource."
    )


class HasVendorPKFK(ScModel):
    vendor_id: str = Field(
        foreign_key="vendor.vendor_id",
        primary_key=True,
        description="Reference to the Vendor.",
    )


class HasRegionPK(ScModel):
    region_id: str = Field(
        primary_key=True,
        description="Reference to the Region.",
    )


class HasZonePK(ScModel):
    zone_id: str = Field(primary_key=True, description="Reference to the Zone.")


class HasServerPK(ScModel):
    server_id: str = Field(
        primary_key=True,
        description="Reference to the Server.",
    )


class HasStoragePK(ScModel):
    storage_id: str = Field(
        primary_key=True,
        description="Reference to the Storage.",
    )


class HasDatabasePK(ScModel):
    database_id: str = Field(
        primary_key=True,
        description="Reference to the Database.",
    )


class HasDatabaseStoragePK(ScModel):
    database_storage_id: str = Field(
        primary_key=True,
        description="Reference to the DatabaseStorage.",
    )


class HasBenchmarkPKFK(ScModel):
    benchmark_id: str = Field(
        foreign_key="benchmark.benchmark_id",
        primary_key=True,
        description="Reference to the Benchmark.",
    )


class HasPriceFieldsBase(ScModel):
    unit: PriceUnit = Field(description="Billing unit of the pricing model.")
    # set to max price if tiered
    price: float = Field(description="Actual price of a billing unit.")
    # e.g. setup fee for dedicated servers,
    # or upfront costs of a reserved instance type
    price_upfront: float = Field(
        default=0, description="Price to be paid when setting up the resource."
    )
    price_tiered: List[PriceTier] = Field(
        default=[],
        sa_type=JSON,
        description="List of pricing tiers with min/max thresholds and actual prices.",
    )
    currency: str = Field(default="USD", description="Currency of the prices.")

    @field_validator("price_tiered", mode="before")
    @classmethod
    def _deserialize_price_tiers(cls, value):
        """Deserialize price_tiered field, converting dicts to PriceTier instances."""
        if value is None:
            return []
        return [PriceTier(**item) if isinstance(item, dict) else item for item in value]

    @reconstructor
    def _reconstruct_price_tiers(self):
        """Ensure price_tiered is always a list of PriceTier instances after loading from the database."""
        if self.price_tiered is None:
            self.price_tiered = []
        else:
            self.price_tiered = [
                PriceTier(**item) if isinstance(item, dict) else item
                for item in self.price_tiered
            ]


class HasPriceFields(MetaColumns, HasPriceFieldsBase):
    pass


class CountryFields(ScModel):
    country_id: str = Field(
        primary_key=True,
        description="Country code by ISO 3166 alpha-2.",
    )
    continent: str = Field(description="Continent name.")


class CountryBase(MetaColumns, CountryFields):
    pass


class ComplianceFrameworkFields(ScModel):
    abbreviation: Optional[str] = Field(
        description="Short abbreviation of the Framework name."
    )
    description: Optional[str] = Field(
        description=(
            "Description of the framework in a few paragraphs, "
            "outlining key features and characteristics for reference."
        )
    )
    logo: Optional[str] = Field(
        default=None,
        description="Publicly accessible URL to the image of the Framework's logo.",
    )
    homepage: Optional[str] = Field(
        default=None,
        description="Public homepage with more information on the Framework.",
    )


class ComplianceFrameworkBase(
    MetaColumns, ComplianceFrameworkFields, HasName, HasComplianceFrameworkIdPK
):
    pass


class VendorFields(HasName, HasVendorIdPK):
    logo: Optional[str] = Field(
        default=None,
        description="Publicly accessible URL to the image of the Vendor's logo.",
    )
    homepage: Optional[str] = Field(
        default=None,
        description="Public homepage of the Vendor.",
    )

    country_id: str = Field(
        foreign_key="country.country_id",
        description="Reference to the Country, where the Vendor's main headquarter is located.",
    )
    state: Optional[str] = Field(
        default=None,
        description="Optional state/administrative area of the Vendor's location within the Country.",
    )
    city: Optional[str] = Field(
        default=None, description="Optional city name of the Vendor's main location."
    )
    address_line: Optional[str] = Field(
        default=None, description="Optional address line of the Vendor's main location."
    )
    zip_code: Optional[str] = Field(
        default=None, description="Optional ZIP code of the Vendor's main location."
    )

    # https://dbpedia.org/ontology/Organisation
    founding_year: int = Field(
        description=(
            "4-digit year when the public cloud service of the Vendor was launched."
        )
    )

    status_page: Optional[str] = Field(
        default=None,
        description="Public status page of the Vendor.",
    )

    stopped_server_charged: Optional[bool] = Field(
        default=None,
        description="If the Vendor charges for stopped servers. In case it depends on the instance type or different versions of stopped states, this field reports the worst case.",
    )

    billing_increment_seconds: Optional[int] = Field(
        default=None,
        description="The smallest increment of time for which the Vendor bills for.",
    )

    minimum_billing_seconds: Optional[int] = Field(
        default=None,
        description="The minimum amount of time for which the Vendor bills for. In case it depends on the instance type or other context, this field reports the worst case.",
    )

    billing_comment: Optional[str] = Field(
        default=None,
        description="Comment on the Vendor's billing.",
    )


class VendorBase(MetaColumns, VendorFields):
    pass


class VendorComplianceLinkFields(HasVendorPKFK):
    compliance_framework_id: str = Field(
        foreign_key="compliance_framework.compliance_framework_id",
        primary_key=True,
        description="Reference to the Compliance Framework.",
    )
    comment: Optional[str] = Field(
        default=None,
        description="Optional references, such as dates, URLs, and additional information/evidence.",
    )


class VendorComplianceLinkBase(MetaColumns, VendorComplianceLinkFields):
    pass


class RegionFields(
    HasDisplayName, HasApiReference, HasName, HasRegionIdPK, HasVendorPKFK
):
    aliases: List[str] = Field(
        default=[],
        sa_type=JSON,
        description="List of other commonly used names for the same Region.",
    )
    country_id: str = Field(
        foreign_key="country.country_id",
        description="Reference to the Country, where the Region is located.",
    )
    state: Optional[str] = Field(
        default=None,
        description="Optional state/administrative area of the Region's location within the Country.",
    )
    city: Optional[str] = Field(
        default=None, description="Optional city name of the Region's location."
    )
    address_line: Optional[str] = Field(
        default=None, description="Optional address line of the Region's location."
    )
    zip_code: Optional[str] = Field(
        default=None, description="Optional ZIP code of the Region's location."
    )
    lon: Optional[float] = Field(
        default=None,
        description="Longitude coordinate of the Region's known or approximate location.",
    )
    lat: Optional[float] = Field(
        default=None,
        description="Latitude coordinate of the Region's known or approximate location.",
    )

    founding_year: Optional[int] = Field(
        default=None, description="4-digit year when the Region was founded."
    )
    green_energy: Optional[bool] = Field(
        default=None,
        description="If the Region is 100% powered by renewable energy.",
    )


class RegionBase(MetaColumns, RegionFields):
    pass


class ZoneBase(
    MetaColumns,
    HasDisplayName,
    HasApiReference,
    HasName,
    HasZoneIdPK,
    HasRegionPK,
    HasVendorPKFK,
):
    pass


class StorageFields(HasDescription, HasName, HasStorageIdPK, HasVendorPKFK):
    storage_type: StorageType = Field(
        description="High-level category of the storage, e.g. HDD or SDD."
    )
    max_iops: Optional[int] = Field(
        default=None, description="Maximum Input/Output Operations Per Second."
    )
    max_throughput: Optional[int] = Field(
        default=None, description="Maximum Throughput (MB/s)."
    )
    min_size: Optional[int] = Field(
        default=None, description="Minimum required size (GB)."
    )
    max_size: Optional[int] = Field(
        default=None, description="Maximum possible size (GB)."
    )


class StorageBase(MetaColumns, StorageFields):
    pass


class ServerFields(
    HasDisplayName,
    HasApiReferenceObject,
    HasApiReference,
    HasName,
    HasServerIdPK,
    HasVendorPKFK,
):
    description: str = Field(description="Short description.", nullable=False)
    family: Optional[str] = Field(
        default=None,
        description=(
            "Broad workload class of the server in the vendor's own naming, "
            "e.g. General Purpose, Compute Optimized or Memory Optimized."
        ),
    )
    series: Optional[str] = Field(
        default=None,
        description=(
            "Hardware line and generation of the server, "
            "e.g. m5 (AWS), n2 (GCP) or b3 (OVH)."
        ),
    )
    # inspector_status: str = Field(
    #     default=None,
    #     description="Server family, e.g. General-purpose machine (GCP), or M5g (AWS).",
    # )
    vcpus: int = Field(
        default=None,
        description="Default number of virtual CPUs (vCPU) of the server.",
    )
    hypervisor: Optional[Hypervisor] = Field(
        default=None,
        description=(
            "Hypervisor of the server, e.g. KVM, Xen, Nitro or Hyper-V, "
            "or Bare metal for servers without a hypervisor. "
            "Empty when not known."
        ),
    )
    cpu_allocation: CpuAllocation = Field(
        default=None,
        description="Allocation of CPU(s) to the server, e.g. shared, burstable or dedicated.",
    )
    cpu_cores: Optional[int] = Field(
        default=None,
        description=(
            "Default number of CPU cores of the server. "
            "Equals to vCPUs when HyperThreading is disabled."
        ),
    )
    cpu_speed: Optional[float] = Field(
        default=None, description="Vendor-reported maximum CPU clock speed (GHz)."
    )
    cpu_architecture: CpuArchitecture = Field(
        default=None,
        description="CPU architecture (arm64, arm64_mac, i386, or x86_64).",
    )
    cpu_manufacturer: Optional[str] = Field(
        default=None,
        description="The manufacturer of the primary processor, e.g. Intel or AMD.",
    )
    cpu_family: Optional[str] = Field(
        default=None,
        description="The product line/family of the primary processor, e.g. Xeon, Core i7, Ryzen 9.",
    )
    cpu_model: Optional[str] = Field(
        default=None,
        description="The model number of the primary processor, e.g. 9750H.",
    )
    cpu_l1d_cache: Optional[int] = Field(
        default=None, description="L1 data cache size (KiB)."
    )
    cpu_l1d_cache_total: Optional[int] = Field(
        default=None, description="Total L1 data cache size (KiB) across all cores."
    )
    cpu_l1i_cache: Optional[int] = Field(
        default=None, description="L1 instruction cache size (KiB)."
    )
    cpu_l1i_cache_total: Optional[int] = Field(
        default=None,
        description="Total L1 instruction cache size (KiB) across all cores.",
    )
    cpu_l2_cache: Optional[int] = Field(
        default=None, description="L2 cache size (KiB)."
    )
    cpu_l2_cache_total: Optional[int] = Field(
        default=None, description="Total L2 cache size (KiB) across all cores."
    )
    cpu_l3_cache: Optional[int] = Field(
        default=None, description="L3 cache size (KiB)."
    )
    cpu_l3_cache_total: Optional[int] = Field(
        default=None, description="Total L3 cache size (KiB) across all cores."
    )
    cpu_flags: List[str] = Field(
        sa_type=JSON, default=[], description="CPU features/flags."
    )
    cpus: List[Cpu] = Field(
        default=[],
        sa_type=JSON,
        description=(
            "JSON array of known CPU details, e.g. the manufacturer, family, model; "
            "L1/L2/L3 cache size; microcode version; feature flags; bugs etc."
        ),
    )
    ecpus: Optional[float] = Field(
        default=None,
        description='The effective "real-world" core count, calculated by dividing the maximum multi-core SCore by the single-core SCore.',
    )
    scalability: Optional[float] = Field(
        default=None,
        description=(
            "Measures how efficiently the server scales from a single core performance to using multiple cores. "
            "A score of 100% means perfect linear scaling with zero performance loss."
        ),
    )
    hw_virt: Optional[bool] = Field(
        default=None,
        description="If hardware virtualization (e.g. KVM) is supported.",
    )
    memory_amount: int = Field(
        default=None,
        description="RAM amount (MiB) reported by the vendor.",
    )
    memory_amount_actual: Optional[int] = Field(
        default=None,
        description=(
            "Actual RAM amount (MiB) measured on the instance via lstopo or other tool. "
            "This amount might not match the vendor-reported memory due to the BIOS or the hypervisor reserving a small percentage."
        ),
    )
    memory_generation: Optional[DdrGeneration] = Field(
        default=None, description="Generation of the DDR SDRAM, e.g. DDR4 or DDR5."
    )
    memory_speed: Optional[int] = Field(
        default=None, description="DDR SDRAM clock rate (Mhz)."
    )
    memory_ecc: Optional[bool] = Field(
        default=None,
        description="If the DDR SDRAM uses error correction code to detect and correct n-bit data corruption.",
    )
    accelerator_count: float = Field(
        default=0,
        description="Number of accelerator(s), e.g. GPUs or NPUs.",
    )
    accelerator_memory_min: Optional[int] = Field(
        default=None,
        description="Memory (MiB) allocated to the lowest-end accelerator.",
    )
    accelerator_memory_total: Optional[int] = Field(
        default=None,
        description="Overall memory (MiB) allocated to all the accelerator(s).",
    )
    accelerator_type: Optional[AcceleratorType] = Field(
        default=None,
        description="The type of the primary accelerator, e.g. GPU or NPU.",
    )
    accelerator_manufacturer: Optional[str] = Field(
        default=None,
        description="The manufacturer of the primary accelerator, e.g. Nvidia or AMD.",
    )
    accelerator_family: Optional[str] = Field(
        default=None,
        description="The product family of the primary accelerator, e.g. Turing.",
    )
    accelerator_model: Optional[str] = Field(
        default=None,
        description="The model number of the primary accelerator, e.g. Tesla T4.",
    )
    accelerators: List[Accelerator] = Field(
        default=[],
        sa_type=JSON,
        description=(
            "JSON array of accelerator details, including "
            "the manufacturer, name, and memory (MiB) of each accelerator."
        ),
    )
    storage_size: int = Field(
        default=0,
        description="Overall size (GB) of the disk(s).",
    )
    storage_type: Optional[StorageType] = Field(
        default=None,
        description="Primary disk type, e.g. HDD, SSD, or NVMe SSD.",
    )
    storages: List[Disk] = Field(
        default=[],
        sa_type=JSON,
        description=(
            "JSON array of disks attached to the server, including "
            "the size (GB) and type of each disk."
        ),
    )
    storage_read_iops_max: Optional[int] = Field(
        default=None,
        description=(
            "The vendor-published maximum read IOPS of the bundled disk(s), "
            "summed over all disks, also of different types (e.g. temp disk and NVMe), "
            "so a theoretical total. Per-disk values are in storages."
        ),
    )
    storage_write_iops_max: Optional[int] = Field(
        default=None,
        description=(
            "The vendor-published maximum write IOPS of the bundled disk(s), "
            "summed over all disks, also of different types (e.g. temp disk and NVMe), "
            "so a theoretical total. Per-disk values are in storages."
        ),
    )
    storage_read_throughput_max: Optional[int] = Field(
        default=None,
        description=(
            "The vendor-published maximum read throughput (MB/s) of the bundled disk(s), "
            "summed over all disks, also of different types (e.g. temp disk and NVMe), "
            "so a theoretical total. Per-disk values are in storages."
        ),
    )
    storage_write_throughput_max: Optional[int] = Field(
        default=None,
        description=(
            "The vendor-published maximum write throughput (MB/s) of the bundled disk(s), "
            "summed over all disks, also of different types (e.g. temp disk and NVMe), "
            "so a theoretical total. Per-disk values are in storages."
        ),
    )
    compatible_storage_ids: Optional[List[str]] = Field(
        default=None,
        sa_type=JSON(none_as_null=True),
        description=(
            "List of storage_ids that can be attached to the server as extra storage."
        ),
    )
    bootable_storage_ids: Optional[List[str]] = Field(
        default=None,
        sa_type=JSON(none_as_null=True),
        description=(
            "List of storage_ids that can be used as the boot (OS) disk of the server. "
            "Empty list if none of them can, null if not known."
        ),
    )
    network_speed_baseline: Optional[float] = Field(
        default=None,
        description="The baseline network performance (Gbps) of the server, aggregated over all network cards.",
    )
    network_speed_max: Optional[float] = Field(
        default=None,
        description="The maximum network performance (Gbps) of the server, aggregated over all network cards.",
    )
    network_storage_speed_baseline: Optional[float] = Field(
        default=None,
        description="The baseline bandwidth performance of network-attached storage (Gbps).",
    )
    network_storage_speed_max: Optional[float] = Field(
        default=None,
        description="The maximum bandwidth performance of network-attached storage (Gbps).",
    )
    inbound_traffic: float = Field(
        default=0,
        description="Amount of complimentary inbound traffic (GB) per month.",
    )
    outbound_traffic: float = Field(
        default=0,
        description="Amount of complimentary outbound traffic (GB) per month.",
    )
    ipv4: int = Field(
        default=0, description="Number of complimentary IPv4 address(es)."
    )
    average_time_to_start: Optional[float] = Field(
        default=None,
        description="Average time to start the server (seconds).",
    )

    @field_validator("cpus", mode="before")
    @classmethod
    def _deserialize_cpus(cls, value):
        """Deserialize cpus field, converting dicts to Cpu instances."""
        if value is None:
            return []
        return [Cpu(**item) if isinstance(item, dict) else item for item in value]

    @field_validator("accelerators", mode="before")
    @classmethod
    def _deserialize_accelerators(cls, value):
        """Deserialize accelerators field, converting dicts to Accelerator instances."""
        if value is None:
            return []
        return [
            Accelerator(**item) if isinstance(item, dict) else item for item in value
        ]

    @field_validator("storages", mode="before")
    @classmethod
    def _deserialize_storages(cls, value):
        """Deserialize storages field, converting dicts to Disk instances."""
        if value is None:
            return []
        return [Disk(**item) if isinstance(item, dict) else item for item in value]

    @reconstructor
    def _reconstruct_json_fields(self):
        """Ensure cpus, accelerators and storages are always a list of Cpu, Accelerator and Disk instances after loading from the database."""
        if self.cpus is None:
            self.cpus = []
        else:
            self.cpus = [
                Cpu(**item) if isinstance(item, dict) else item for item in self.cpus
            ]

        if self.accelerators is None:
            self.accelerators = []
        else:
            self.accelerators = [
                Accelerator(**item) if isinstance(item, dict) else item
                for item in self.accelerators
            ]

        if self.storages is None:
            self.storages = []
        else:
            self.storages = [
                Disk(**item) if isinstance(item, dict) else item
                for item in self.storages
            ]


class ServerBase(MetaColumns, HasRetirementDate, ServerFields):
    @field_validator("status")
    @classmethod
    def _validate_status(cls, value: Status) -> Status:
        return value


class ServerPriceFields(ScModel):
    operating_system: str = Field(description="Operating System.")
    allocation: Allocation = Field(
        default=Allocation.ONDEMAND,
        description="Allocation method, e.g. on-demand or spot.",
        primary_key=True,
    )


class ServerPriceBase(
    HasPriceFields,
    ServerPriceFields,
    HasServerPK,
    HasZonePK,
    HasRegionPK,
    HasVendorPKFK,
):
    pass


class StoragePriceBase(HasPriceFields, HasStoragePK, HasRegionPK, HasVendorPKFK):
    pass


class DatabaseFields(
    HasDescription,
    HasDisplayName,
    HasApiReferenceObject,
    HasApiReference,
    HasName,
    HasDatabaseIdPK,
    HasVendorPKFK,
):
    family: Optional[str] = Field(
        default=None,
        description=(
            "Broad workload class of the database in the vendor's own naming, "
            "e.g. General Purpose or Memory Optimized."
        ),
    )
    series: Optional[str] = Field(
        default=None,
        description=(
            "Hardware line and generation of the database, "
            "matching the series of the server it runs on, where known."
        ),
    )
    server_id: Optional[str] = Field(
        default=None,
        description="Reference to the underlying cloud server's identifier.",
    )
    vcpus: Optional[int] = Field(
        default=None,
        description="Number of virtual CPU cores allocated to the database server instance.",
    )
    memory_amount: Optional[int] = Field(
        default=None,
        description="Amount of RAM (MiB) provisioned for the instance.",
    )
    engine: Optional[DatabaseEngine] = Field(
        default=None, description="Managed database engine running on the instance."
    )
    wire_protocol: Optional[DatabaseWireProtocol] = Field(
        default=None, description="Network protocol used for client connections."
    )
    engine_versions: List[str] = Field(
        default=[],
        sa_type=JSON,
        description="Major database engine versions supported.",
    )
    auto_upgrade_versions: Optional[bool] = Field(
        default=None,
        description="Auto-upgrade between minor database engine versions.",
    )
    ha: List[DatabaseHaLevel] = Field(
        default=[DatabaseHaLevel.NONE],
        sa_type=JSON,
        description="Ordered HA levels supported, highest tier first.",
    )
    ha_strategy: List[DatabaseHaStrategy] = Field(
        default=[DatabaseHaStrategy.NONE],
        sa_type=JSON,
        description="Ordered HA strategies supported, highest tier first.",
    )
    max_read_replicas: Optional[int] = Field(
        default=None,
        description="Maximum number of read-only replica nodes supported to scale read workloads.",
    )
    custom_config: Optional[bool] = Field(
        default=None,
        description="Whether database engine parameters/flags can be customized.",
    )
    custom_extensions: Optional[bool] = Field(
        default=None,
        description="Support for custom database engine extensions/plugins.",
    )
    storage_size: Optional[int] = Field(
        default=None,
        description="Bundled storage capacity included in the database (GB).",
    )
    storage_extra_min: Optional[int] = Field(
        default=None,
        description="Minimum custom storage size (in GB) that can be attached to the instance.",
    )
    storage_extra_max: Optional[int] = Field(
        default=None,
        description="Maximum storage limit (in GB) supported by the instance or storage tier.",
    )
    storage_extra_autosize: Optional[bool] = Field(
        default=None,
        description="Whether storage capacity can automatically expand as disk usage grows.",
    )
    compatible_storage_ids: Optional[List[str]] = Field(
        default=None,
        sa_type=JSON(none_as_null=True),
        description=(
            "List of database_storage_ids that can be attached to the database as extra storage."
        ),
    )
    disk_encryption: Optional[bool] = Field(
        default=None,
        description="Indicates whether underlying storage drives are encrypted at rest.",
    )
    scheduled_backups: Optional[bool] = Field(
        default=None,
        description="Support for automated snapshot schedules and backup retention management.",
    )
    continuous_backups: Optional[int] = Field(
        default=None,
        description="Maximum point-in-time recovery (PITR) log retention window expressed in days (0 if unsupported).",
    )
    connection_pool: Optional[bool] = Field(
        default=None,
        description="Managed connection proxy support.",
    )
    system_monitoring: Optional[bool] = Field(
        default=None,
        description="Availability of host-level CPU, RAM, and disk metrics dashboards.",
    )
    database_monitoring: Optional[bool] = Field(
        default=None,
        description="Database engine performance insights (slow queries, locks, execution plans).",
    )
    autotuning_advice: Optional[bool] = Field(
        default=None,
        description="Analyzes workload and generates actionable performance tuning advice.",
    )
    autotuning_apply: Optional[bool] = Field(
        default=None,
        description="System automatically executes performance fixes (e.g., index creation, parameter tuning) without operator intervention.",
    )
    sla: Optional[float] = Field(
        default=None,
        description="Service level agreement as a percentage, e.g. 99.95.",
    )
    security_features: List[DatabaseSecurityFeature] = Field(
        default=[],
        sa_type=JSON,
        description="Security capabilities supported by DBaaS providers.",
    )

    @field_validator("engine_versions", mode="before")
    @classmethod
    def _deserialize_engine_versions(cls, value):
        if value is None:
            return []
        if isinstance(value, str):
            return [value]
        return [str(item) for item in value]

    @field_validator("security_features", mode="before")
    @classmethod
    def _deserialize_security_features(cls, value):
        if not value:
            return []
        if isinstance(value, str):
            return [DatabaseSecurityFeature(value)]
        return [
            DatabaseSecurityFeature(item) if isinstance(item, str) else item
            for item in value
        ]

    @field_validator("ha", mode="before")
    @classmethod
    def _deserialize_ha(cls, value):
        if not value:
            return [DatabaseHaLevel.NONE]
        if isinstance(value, str):
            return [DatabaseHaLevel(value)]
        return [
            DatabaseHaLevel(item) if isinstance(item, str) else item for item in value
        ]

    @field_validator("ha_strategy", mode="before")
    @classmethod
    def _deserialize_ha_strategy(cls, value):
        if not value:
            return [DatabaseHaStrategy.NONE]
        if isinstance(value, str):
            return [DatabaseHaStrategy(value)]
        return [
            DatabaseHaStrategy(item) if isinstance(item, str) else item
            for item in value
        ]

    @reconstructor
    def _reconstruct_json_fields(self):
        if not self.engine_versions:
            self.engine_versions = []
        else:
            self.engine_versions = [str(item) for item in self.engine_versions]
        if not self.security_features:
            self.security_features = []
        else:
            self.security_features = [
                DatabaseSecurityFeature(item) if isinstance(item, str) else item
                for item in self.security_features
            ]
        if not self.ha:
            self.ha = [DatabaseHaLevel.NONE]
        else:
            self.ha = [
                DatabaseHaLevel(item) if isinstance(item, str) else item
                for item in self.ha
            ]
        if not self.ha_strategy:
            self.ha_strategy = [DatabaseHaStrategy.NONE]
        else:
            self.ha_strategy = [
                DatabaseHaStrategy(item) if isinstance(item, str) else item
                for item in self.ha_strategy
            ]


class DatabaseBase(MetaColumns, HasRetirementDate, DatabaseFields):
    @field_validator("status")
    @classmethod
    def _validate_status(cls, value: Status) -> Status:
        return value


class DatabasePriceFields(ScModel):
    allocation: Allocation = Field(
        default=Allocation.ONDEMAND,
        description="Allocation method, e.g. on-demand or spot.",
        primary_key=True,
    )
    ha: DatabaseHaLevel = Field(
        default=DatabaseHaLevel.NONE,
        description="HA level this price applies to.",
        primary_key=True,
    )
    ha_strategy: DatabaseHaStrategy = Field(
        default=DatabaseHaStrategy.NONE,
        description="HA strategy this price applies to.",
        primary_key=True,
    )


class DatabasePriceBase(
    HasPriceFields,
    DatabasePriceFields,
    HasDatabasePK,
    HasRegionPK,
    HasVendorPKFK,
):
    pass


class DatabaseStorageFields(
    HasDescription, HasName, HasDatabaseStorageIdPK, HasVendorPKFK
):
    scope: DatabaseStorageScope = Field(
        description="Scope of the storage product, e.g. data or backup."
    )
    redundancy: Optional[str] = Field(
        default=None,
        description="Redundancy model, e.g. LRS or GRS.",
    )
    min_size: Optional[int] = Field(
        default=None, description="Minimum required size (GB)."
    )
    max_size: Optional[int] = Field(
        default=None, description="Maximum possible size (GB)."
    )
    max_iops: Optional[int] = Field(
        default=None, description="Maximum Input/Output Operations Per Second."
    )
    max_throughput: Optional[int] = Field(
        default=None, description="Maximum Throughput (MB/s)."
    )


class DatabaseStorageBase(MetaColumns, DatabaseStorageFields):
    pass


class DatabaseStoragePriceBase(
    HasPriceFields, HasDatabaseStoragePK, HasRegionPK, HasVendorPKFK
):
    pass


class TrafficPriceFields(HasRegionPK, HasVendorPKFK):
    direction: TrafficDirection = Field(
        description="Direction of the traffic: inbound or outbound.",
        primary_key=True,
    )


class TrafficPriceBase(HasPriceFields, TrafficPriceFields):
    pass


class Ipv4PriceBase(HasPriceFields, HasRegionPK, HasVendorPKFK):
    pass


_BENCHMARK_SOURCE_ADAPTER = TypeAdapter(BenchmarkSource)


class BenchmarkFields(HasBenchmarkIdPK):
    category: Optional[str] = Field(description="Category of the resource.")
    subcategory: Optional[str] = Field(
        default=None,
        description="Subcategory of the benchmark within its category, e.g. the scope of an nvbandwidth test.",
    )
    source: BenchmarkSource = Field(
        default_factory=MeasuredSource,
        sa_type=JSON,
        description=(
            "How the benchmark score is produced. A discriminated object keyed by "
            "'kind': 'measured' (directly observed; carries the 'inspector_tasks' "
            "producing the score and their container 'images'), 'extrapolated' (derived from this "
            "server's own measurements; carries 'derived_from' + 'note'), or 'compound' "
            "(aggregated across component benchmarks; carries 'aggregation', "
            "'normalization', and the 'components' recipe)."
        ),
    )
    name: str = Field(description="Human-friendly name.")
    description: Optional[str] = Field(description="Short description.")
    note: Optional[str] = Field(
        default=None,
        description=(
            "Optional caveat/comment on how to interpret the metric, surfaced as a "
            "warning/info badge (e.g. limited scaling on high vCPU counts, or "
            "independence from vCPU count). Null when there is nothing to flag."
        ),
    )
    framework: str = Field(
        description="The name of the benchmark framework/software/tool used.",
    )
    config_fields: dict = Field(
        default={},
        sa_type=JSON,
        description='A dictionary of descriptions on the framework-specific config options, e.g. {"bandwidth": "Memory amount to use for compression in MB."}.',
    )
    environment_fields: dict = Field(
        default={},
        sa_type=JSON,
        description='A dictionary of descriptions on the environment details recorded with the benchmark scores, e.g. {"kernel_version": "Linux kernel version of the server."}.',
    )
    measurement: Optional[str] = Field(
        default=None,
        description="The name of measurement recorded in the benchmark.",
    )
    unit: Optional[str] = Field(
        default=None,
        description="Optional unit of measurement for the benchmark score.",
    )
    higher_is_better: bool = Field(
        default=True,
        description="If higher benchmark score means better performance, or vica versa.",
    )

    @field_serializer("source")
    def _serialize_source(self, value: BenchmarkSource):
        if isinstance(value, dict):
            return value
        if hasattr(value, "__json__"):
            return value.__json__()
        return value

    @field_validator("source", mode="before")
    @classmethod
    def _deserialize_source(cls, value):
        """Coerce a dict to the right BenchmarkSource variant on construction."""
        if value is None:
            return MeasuredSource()
        if isinstance(value, dict):
            return _BENCHMARK_SOURCE_ADAPTER.validate_python(value)
        return value

    @reconstructor
    def _reconstruct_source(self):
        """Re-coerce source from the dict returned by a DB load."""
        if isinstance(self.source, dict):
            self.source = _BENCHMARK_SOURCE_ADAPTER.validate_python(self.source)


def _coerce_categories(value) -> list[Category]:
    if not value:
        return []
    return [Category(item) if isinstance(item, str) else item for item in value]


class ServerDescriptionFields(ScModel):
    page: List[str] = Field(
        sa_type=JSON,
        description=(
            "Detailed server description with up to 500 words total across multiple paragraphs on hardware specs, benchmark-relative performance, qualitative cost efficiency, tradeoffs, and workload fit."
        ),
    )
    description: str = Field(
        description=(
            "Dense and technical server description using around 150 words in a single paragraph."
        )
    )
    og_description: str = Field(
        description=(
            "200 character server description explicitly including vendor and server name."
        )
    )
    meta_description: str = Field(
        description=(
            "150 character server description explicitly including vendor and server name."
        )
    )
    tagline: str = Field(
        description=(
            "20-word tagline on server positioning and key differentiators without the vendor or server name."
        )
    )
    bullet_points: List[str] = Field(
        sa_type=JSON,
        description=(
            "4-6 concise bullet points highlighting key features and best-fit workloads."
        ),
    )
    categories: List[Category] = Field(
        sa_type=JSON,
        description="One or more workload categories best fitting the server.",
    )

    @field_validator("page")
    @classmethod
    def validate_page(cls, v: list[str]) -> list[str]:
        if len(v) < 1:
            raise ValueError("page must have at least one paragraph")
        if not all(p.strip() for p in v):
            raise ValueError("page paragraphs must not be empty")
        n = sum(len(p.strip().split()) for p in v)
        if n > 500:
            raise ValueError(f"page must be at most 500 words, got {n}")
        return v

    @field_validator("description")
    @classmethod
    def validate_description(cls, v: str) -> str:
        n = len(v.strip().split())
        if n > 175:
            raise ValueError(f"description must be at most 175 words, got {n}")
        return v

    @field_validator("og_description")
    @classmethod
    def validate_og_description(cls, v: str) -> str:
        n = len(v.strip())
        if n < 175 or n > 225:
            raise ValueError(f"og_description must be 175-225 characters, got {n}")
        return v

    @field_validator("meta_description")
    @classmethod
    def validate_meta_description(cls, v: str) -> str:
        n = len(v.strip())
        if n < 125 or n > 175:
            raise ValueError(f"meta_description must be 125-175 characters, got {n}")
        return v

    @field_validator("tagline")
    @classmethod
    def validate_tagline(cls, v: str) -> str:
        n = len(v.strip().split())
        if n < 15 or n > 25:
            raise ValueError(f"tagline must be 15-25 words, got {n}")
        return v

    @field_validator("bullet_points")
    @classmethod
    def validate_bullet_points(cls, v: list[str]) -> list[str]:
        if len(v) < 4 or len(v) > 6:
            raise ValueError(f"bullet_points must have 4-6 items, got {len(v)}")
        return v

    @field_validator("categories", mode="before")
    @classmethod
    def validate_categories(cls, v):
        categories = _coerce_categories(v)
        if len(categories) < 1 or len(categories) > 3:
            raise ValueError(f"categories must have 1-3 items, got {len(categories)}")
        if len(categories) != len(set(categories)):
            raise ValueError("categories must not contain duplicates")
        return categories

    @reconstructor
    def _reconstruct_categories(self):
        self.categories = _coerce_categories(self.categories)


class ServerDescriptionBase(
    HasServerIdPK, HasVendorPKFK, MetaColumns, ServerDescriptionFields
):
    pass


class BenchmarkBase(MetaColumns, BenchmarkFields):
    pass


class ResourceIdComparator(Comparator):
    """Compile server_id/database_id to CASE + typed filter."""

    def __init__(self, cls, resource_type, label):
        self.cls = cls
        self.resource_type = resource_type
        self.label = label

    def __clause_element__(self):
        return case(
            (self.cls.resource_type == self.resource_type, self.cls.resource_id),
            else_=None,
        ).label(self.label)

    def operate(self, op, *other, **kwargs):
        return and_(
            self.cls.resource_type == self.resource_type,
            op(self.cls.resource_id, *other, **kwargs),
        )


class BenchmarkScoreFields(HasBenchmarkPKFK, HasVendorPKFK):
    model_config = ConfigDict(
        arbitrary_types_allowed=True,
        ignored_types=(hybrid_property,),
    )

    resource_type: ResourceType = Field(
        primary_key=True,
        description="Kind of resource the score refers to.",
    )
    resource_id: str = Field(
        primary_key=True,
        description="Reference to the resource (see resource_type).",
    )

    @model_validator(mode="before")
    def update_config_to_hashable(cls, values):
        """Accept ``server_id`` / ``database_id`` keys; hashably sort config."""
        has_server = "server_id" in values
        has_database = "database_id" in values
        if has_server and has_database:
            raise ValueError("Provide only one of server_id or database_id.")
        if has_server:
            values["resource_type"] = ResourceType.SERVER
            values["resource_id"] = values.pop("server_id")
        elif has_database:
            values["resource_type"] = ResourceType.DATABASE
            values["resource_id"] = values.pop("database_id")
        values["config"] = HashableDict(sorted(values.get("config", {}).items()))
        return values

    # use HashableDict as it's a primary key that needs to be hashable, but
    # fall back to dict to avoid PydanticInvalidForJsonSchema
    config: HashableDict | dict = Field(
        default={},
        sa_type=HashableJSON,
        primary_key=True,
        description='Dictionary of config parameters of the specific benchmark, e.g. {"bandwidth": 4096}',
    )
    framework_version: Optional[str] = Field(
        default=None,
        description="The version of the benchmark tool used.",
    )
    environment: Optional[dict] = Field(
        default=None,
        sa_type=JSON(none_as_null=True),
        description=(
            "Extensible environment details "
            "(e.g. kernel_version, database_engine_version)."
        ),
    )
    score: float = Field(
        description="The resulting score of the benchmark.",
    )
    score_breakdown: Optional[WorkloadScoreBreakdown] = Field(
        default=None,
        sa_type=JSON(none_as_null=True),
        description=(
            "Structured derivation of composite scores (e.g. workload profiles): "
            "per-component raw values, references, normalized values, weights, and "
            "coverage. Null for simple benchmark scores."
        ),
    )
    note: Optional[str] = Field(
        default=None,
        description="Optional note, comment or context on the benchmark score.",
    )

    @hybrid_property
    def server_id(self) -> Optional[str]:
        return self.resource_id if self.resource_type == ResourceType.SERVER else None

    @server_id.inplace.comparator
    @classmethod
    def _server_id_comparator(cls):
        return ResourceIdComparator(cls, ResourceType.SERVER, "server_id")

    @hybrid_property
    def database_id(self) -> Optional[str]:
        return self.resource_id if self.resource_type == ResourceType.DATABASE else None

    @database_id.inplace.comparator
    @classmethod
    def _database_id_comparator(cls):
        return ResourceIdComparator(cls, ResourceType.DATABASE, "database_id")

    def to_response(self) -> dict:
        data = self.model_dump(exclude={"resource_type", "resource_id"})
        resource_type = ResourceType(self.resource_type)
        data[f"{resource_type.value}_id"] = self.resource_id
        return data

    @field_serializer("score_breakdown")
    def _serialize_score_breakdown(self, value: Optional[WorkloadScoreBreakdown]):
        if value is None or isinstance(value, dict):
            return value
        if hasattr(value, "__json__"):
            return value.__json__()
        return value

    @field_validator("score_breakdown", mode="before")
    @classmethod
    def _deserialize_score_breakdown(cls, value):
        """Coerce a dict to WorkloadScoreBreakdown on construction."""
        return WorkloadScoreBreakdown(**value) if isinstance(value, dict) else value

    @reconstructor
    def _reconstruct_score_breakdown(self):
        """Re-coerce score_breakdown from the dict returned by a DB load."""
        if isinstance(self.score_breakdown, dict):
            self.score_breakdown = WorkloadScoreBreakdown(**self.score_breakdown)


class BenchmarkScoreBase(MetaColumns, BenchmarkScoreFields):
    # Scores refer to the resource of each ResourceType without a foreign key:
    # the value of the type is the parent table, and `<value>_id` its id column.

    @classmethod
    @cache
    def get_parent_tables(cls) -> Set[str]:
        """Parent tables of the scores, including the resources they refer to."""
        return super().get_parent_tables() | {rt.value for rt in ResourceType}

    @classmethod
    def get_key_filters(cls, rule_table_name: str, keys: dict) -> Optional[dict]:
        """Map a rule on a resource onto `resource_type` and `resource_id`."""
        filters = super().get_key_filters(rule_table_name, keys)
        # membership via `in` raises TypeError for plain strings on Python 3.11
        resource_type = {member.value: member for member in ResourceType}.get(
            rule_table_name
        )
        if filters is None or resource_type is None:
            return filters
        filters["resource_type"] = resource_type
        id_column = f"{rule_table_name}_id"
        if id_column in filters:
            filters["resource_id"] = filters.pop(id_column)
        return filters


class ArchiveRuleFields(ScModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    table_name: str = Field(
        primary_key=True,
        description="Name of the table of the archived record(s), e.g. `region`.",
    )
    # use HashableDict as primary keys need to be hashable, but fall back
    # to dict to avoid PydanticInvalidForJsonSchema
    match: HashableDict | dict = Field(
        sa_type=HashableJSON,
        primary_key=True,
        description=(
            "Primary key of the record to archive, or a subset of its columns "
            "to archive all records with those values, "
            'e.g. {"region_id": "2", "vendor_id": "hcloud"}.'
        ),
    )
    successor: HashableDict | dict = Field(
        default={},
        sa_type=HashableJSON,
        primary_key=True,
        description=(
            "New values of the `match` columns identifying the successor of "
            "each archived record. Empty when there is no successor, or none "
            "that can be given as fixed values (see `reason`)."
        ),
    )
    reason: Optional[str] = Field(
        default=None,
        description="Why the record(s) got archived.",
    )

    @model_validator(mode="before")
    def _sort_keys(cls, values):
        """Store `match` and `successor` with sorted keys."""
        if not isinstance(values, dict):
            return values
        for field in ("match", "successor"):
            values[field] = HashableDict.sorted(values.get(field) or {})
        return values


class ArchiveRuleBase(MetaColumns, ArchiveRuleFields):
    pass
