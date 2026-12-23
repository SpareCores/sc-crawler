"""Table definitions for vendors, regions, zones, and other cloud resources."""

import logging
from datetime import UTC, datetime
from importlib import import_module
from types import ModuleType
from typing import Callable, Dict, List, Optional

from pydantic import PrivateAttr
from sqlalchemy import Enum as SaEnum
from sqlalchemy import ForeignKeyConstraint, literal, update
from sqlmodel import Relationship, Session, SQLModel, select

from .description_ingestor import (
    descriptions_data_path,
    ingest_server_description,
)
from .insert import insert_items
from .inspector import (
    inspect_database_benchmarks,
    inspect_server_benchmarks,
    inspect_update_server_dict,
    inspector_data_path,
)
from .inspector_rules import block_reasons
from .logger import VendorProgressTracker, VoidProgressTracker, log_start_end, logger
from .table_bases import (
    ArchiveRuleBase,
    BenchmarkBase,
    BenchmarkScoreBase,
    ComplianceFrameworkBase,
    CountryBase,
    DatabaseBase,
    DatabasePriceBase,
    DatabaseStorageBase,
    DatabaseStoragePriceBase,
    Ipv4PriceBase,
    RegionBase,
    ScModel,
    ServerBase,
    ServerDescriptionBase,
    ServerPriceBase,
    StorageBase,
    StoragePriceBase,
    TrafficPriceBase,
    VendorBase,
    VendorComplianceLinkBase,
    ZoneBase,
)
from .table_fields import (
    Allocation,
    CpuAllocation,  # noqa: F401 imported for mkdocstrings
    CpuArchitecture,  # noqa: F401 imported for mkdocstrings
    HashableDict,
    PriceUnit,  # noqa: F401 imported for mkdocstrings
    ResourceType,
    Status,
    StorageType,  # noqa: F401 imported for mkdocstrings
    TrafficDirection,  # noqa: F401 imported for mkdocstrings
)
from .utils import table_name_to_model


class Country(CountryBase, table=True):
    """Country and continent mapping."""

    vendors: List["Vendor"] = Relationship(back_populates="country")
    regions: List["Region"] = Relationship(back_populates="country")


class ComplianceFramework(ComplianceFrameworkBase, table=True):
    """List of Compliance Frameworks, such as HIPAA or SOC 2 Type 1."""

    vendor_links: List["VendorComplianceLink"] = Relationship(
        back_populates="compliance_framework"
    )


class Vendor(VendorBase, table=True):
    """Compute resource vendors, such as cloud and server providers.

    Examples:
        >>> from sc_crawler.tables import Vendor
        >>> from sc_crawler.lookup import countries
        >>> aws = Vendor(vendor_id='aws', name='Amazon Web Services', homepage='https://aws.amazon.com', country=countries["US"], founding_year=2002)
        >>> aws
        Vendor(vendor_id='aws'...
        >>> from sc_crawler import vendors
        >>> vendors.aws
        Vendor(vendor_id='aws'...
    """  # noqa: E501

    compliance_framework_links: List["VendorComplianceLink"] = Relationship(
        back_populates="vendor"
    )
    country: Country = Relationship(back_populates="vendors")
    regions: List["Region"] = Relationship(
        back_populates="vendor", sa_relationship_kwargs={"viewonly": True}
    )
    zones: List["Zone"] = Relationship(
        back_populates="vendor", sa_relationship_kwargs={"viewonly": True}
    )
    storages: List["Storage"] = Relationship(
        back_populates="vendor", sa_relationship_kwargs={"viewonly": True}
    )
    servers: List["Server"] = Relationship(
        back_populates="vendor", sa_relationship_kwargs={"viewonly": True}
    )
    server_prices: List["ServerPrice"] = Relationship(
        back_populates="vendor", sa_relationship_kwargs={"viewonly": True}
    )
    traffic_prices: List["TrafficPrice"] = Relationship(
        back_populates="vendor", sa_relationship_kwargs={"viewonly": True}
    )
    ipv4_prices: List["Ipv4Price"] = Relationship(
        back_populates="vendor", sa_relationship_kwargs={"viewonly": True}
    )
    storage_prices: List["StoragePrice"] = Relationship(
        back_populates="vendor", sa_relationship_kwargs={"viewonly": True}
    )
    databases: List["Database"] = Relationship(
        back_populates="vendor", sa_relationship_kwargs={"viewonly": True}
    )
    database_prices: List["DatabasePrice"] = Relationship(
        back_populates="vendor", sa_relationship_kwargs={"viewonly": True}
    )
    database_storages: List["DatabaseStorage"] = Relationship(
        back_populates="vendor", sa_relationship_kwargs={"viewonly": True}
    )
    database_storage_prices: List["DatabaseStoragePrice"] = Relationship(
        back_populates="vendor", sa_relationship_kwargs={"viewonly": True}
    )
    benchmark_scores: List["BenchmarkScore"] = Relationship(
        back_populates="vendor", sa_relationship_kwargs={"viewonly": True}
    )

    # private attributes
    _methods: Optional[ModuleType] = PrivateAttr(default=None)
    _session: Optional[Session] = PrivateAttr()
    _progress_tracker: Optional[VendorProgressTracker] = PrivateAttr(
        default=VoidProgressTracker()
    )

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        # SQLModel does not validates pydantic typing,
        # only when writing to DB (much later in the process)
        if not self.vendor_id:
            raise ValueError("No vendor id provided")
        if not self.name:
            raise ValueError("No vendor name provided")
        if not self.homepage:
            raise ValueError("No vendor homepage provided")
        if not self.country:
            raise ValueError("No vendor country provided")

    def _get_methods(self):
        if not getattr(self, "_methods", None):
            vendor_module = ".".join(
                [
                    __name__.split(".", maxsplit=1)[0],
                    "vendors",
                    f"_{self.vendor_id}",
                ]
            )
            try:
                self._methods = import_module(vendor_module)
            except Exception as exc:
                raise NotImplementedError(
                    f"Unsupported '{self.vendor_id}' vendor: cannot import its module."
                ) from exc
            # make sure all required methods exist
            for method in [
                "inventory_compliance_frameworks",
                "inventory_regions",
                "inventory_zones",
                "inventory_servers",
                "inventory_server_prices",
                "inventory_server_prices_spot",
                "inventory_storages",
                "inventory_storage_prices",
                "inventory_databases",
                "inventory_database_prices",
                "inventory_database_storages",
                "inventory_database_storage_prices",
                "inventory_traffic_prices",
                "inventory_ipv4_prices",
            ]:
                if not hasattr(self._methods, method):
                    raise NotImplementedError(
                        f"Unsupported '{self.vendor_id}' vendor: missing '{method}' method."
                    )
        return self._methods

    @property
    def session(self):
        """The Session to use for merging dependent objects into the database."""
        try:
            return self._session
        except Exception:
            return None

    @session.setter
    def session(self, session: Session):
        self._session = session

    @session.deleter
    def session(self):
        self._session = None

    @property
    def progress_tracker(self):
        """The [sc_crawler.logger.VendorProgressTracker][] to use for updating progress bars."""
        return self._progress_tracker

    @progress_tracker.setter
    def progress_tracker(self, progress_tracker: VendorProgressTracker):
        self._progress_tracker = progress_tracker

    @progress_tracker.deleter
    def progress_tracker(self):
        self._progress_tracker = None

    @property
    def tasks(self):
        """Reexport progress_tracker.tasks for easier access."""
        return self._progress_tracker.tasks

    def log(self, message: str, level: int = logging.INFO):
        logger.log(level, self.name + ": " + message, stacklevel=2)

    def set_table_rows_inactive(self, model: str, *args) -> None:
        """Set this vendor's records to [INACTIVE][sc_crawler.table_fields.Status] in a table.

        Positional arguments can be used to pass further filters
        (besides the default model.vendor_id filter) referencing the
        model object with SQLModel syntax.

        Records marked as [ARCHIVED][sc_crawler.table_fields.Status] are kept as-is,
        just like the `PLANNED_FOR_RETIREMENT` and `RETIRED` servers and databases,
        so that these keep their status and retirement date when no longer returned
        by the vendor. The only exception is that `PLANNED_FOR_RETIREMENT` records
        are set to `RETIRED` from their retirement date (inclusive), see
        `_retire_planned_rows`. Records still returned by the vendor get their
        status from the vendor module afterwards.

        Examples:
            >>> aws.set_table_rows_inactive(ServerPrice, ServerPrice.price < 10)  # doctest: +SKIP
        """
        if self.session:
            if hasattr(model, "retirement_date"):
                self._retire_planned_rows(model, *args)
            query = (
                update(model)
                .where(model.vendor_id == self.vendor_id)
                .where(
                    model.status.not_in(
                        [
                            Status.ARCHIVED,
                            Status.PLANNED_FOR_RETIREMENT,
                            Status.RETIRED,
                        ]
                    )
                )
            )
            for arg in args:
                query = query.where(arg)
            self.session.exec(query.values(status=Status.INACTIVE))

    def _retire_planned_rows(self, model, *args) -> None:
        """Set the `PLANNED_FOR_RETIREMENT` records to `RETIRED` from their retirement date.

        Records with a `name` matching a rule with `retired_after_retirement_date=False`
        in the `_<VENDOR>_RETIREMENT_RULES` of the vendor module are kept as-is.
        """
        # circular import, as vendor_helpers needs the tables
        from .vendor_helpers import orderable_after_retirement_date

        filters = [
            model.vendor_id == self.vendor_id,
            model.status == Status.PLANNED_FOR_RETIREMENT,
            model.retirement_date <= datetime.now(UTC).date(),
            *args,
        ]
        names = self.session.exec(select(model.name).where(*filters)).all()
        if not names:
            return
        rules = []
        for variable, value in vars(self._get_methods()).items():
            if variable.endswith("_RETIREMENT_RULES"):
                rules.extend(value)
        retired = [
            name for name in names if not orderable_after_retirement_date(name, rules)
        ]
        self.session.exec(
            update(model)
            .where(*filters, model.name.in_(retired))
            .values(status=Status.RETIRED)
        )

    def set_table_rows_active(self, model: str, *args) -> None:
        """Set this vendor's records to [ACTIVE][sc_crawler.table_fields.Status] in a table.

        Positional arguments can be used to pass further filters
        (besides the default model.vendor_id filter) referencing the
        model object with SQLModel syntax.

        Records marked as [ARCHIVED][sc_crawler.table_fields.Status] are kept as-is.

        Examples:
            >>> aws.set_table_rows_active(ServerPrice, ServerPrice.price < 10)  # doctest: +SKIP
        """
        if self.session:
            query = (
                update(model)
                .where(model.vendor_id == self.vendor_id)
                .where(model.status != Status.ARCHIVED)
            )
            for arg in args:
                query = query.where(arg)
            self.session.exec(query.values(status=Status.ACTIVE))

    def _inventory(self, table: ScModel, inventory: Callable):
        """Mark all rows in a table inactive, then insert new/updated items."""
        new_records = inventory(self)
        if new_records:
            self.set_table_rows_inactive(table)
            insert_items(table, new_records, self)

    def _inventory_price_rounding(
        self,
        table: ScModel,
        inventory: Callable,
        *filters,
        prefix: str = "",
    ):
        """Mark rows in a table inactive, then insert new/updated items with 4-digit price rounding.

        Args:
            table: The SQLModel table class to update.
            inventory: Callable that returns list of items to insert.
            *filters: Optional filter expressions to apply when marking rows inactive.
            prefix: Optional prefix for progress tracking.
        """
        new_records = inventory(self)
        if new_records:
            self.set_table_rows_inactive(table, *filters)
            for item in new_records:
                item["price"] = round(float(item["price"]), 4)
            insert_items(table, new_records, self, prefix=prefix)

    @log_start_end
    def inventory_compliance_frameworks(self):
        """Get the vendor's all compliance frameworks."""
        self._inventory(
            VendorComplianceLink, self._get_methods().inventory_compliance_frameworks
        )

    @log_start_end
    def inventory_regions(self):
        """Get the vendor's all regions."""
        self._inventory(Region, self._get_methods().inventory_regions)

    @log_start_end
    def inventory_zones(self):
        """Get all the zones in the vendor's regions."""
        self._inventory(Zone, self._get_methods().inventory_zones)

    @log_start_end
    def inventory_servers(self):
        """Get the vendor's all server types."""
        self.set_table_rows_inactive(Server)
        servers = self._get_methods().inventory_servers(self)
        # show progress bar while downloading
        self.progress_tracker.start_task(
            name="Downloading sc-inspector-data", total=None
        )
        inspector_data_path()
        self.progress_tracker.hide_task()
        # actual HW inspection
        for server in servers:
            server = inspect_update_server_dict(server)
        insert_items(Server, servers, self)
        benchmarks = []
        self.progress_tracker.start_task(
            name="Searching for server benchmark(s)", total=len(self.servers)
        )
        for server in self.servers:
            benchmarks += inspect_server_benchmarks(server)
            self.progress_tracker.advance_task()
        self.progress_tracker.hide_task()
        self.set_table_rows_inactive(
            BenchmarkScore,
            BenchmarkScore.vendor_id == self.vendor_id,
            BenchmarkScore.resource_type == ResourceType.SERVER,
        )
        insert_items(BenchmarkScore, benchmarks, self, prefix="server")
        self.progress_tracker.start_task(
            name="Downloading sc-navigator-descriptions", total=None
        )
        descriptions_data_path()
        self.progress_tracker.hide_task()
        descriptions = []
        self.progress_tracker.start_task(
            name="Loading server description(s)", total=len(self.servers)
        )
        for server in self.servers:
            description = ingest_server_description(server)
            if description is not None:
                descriptions.append(description)
            self.progress_tracker.advance_task()
        self.progress_tracker.hide_task()
        self.set_table_rows_inactive(
            ServerDescription, ServerDescription.vendor_id == self.vendor_id
        )
        insert_items(ServerDescription, descriptions, self)

    @log_start_end
    def inventory_server_prices(self):
        """Get the current standard/ondemand/reserved prices of all server types."""
        self._inventory_price_rounding(
            ServerPrice,
            self._get_methods().inventory_server_prices,
            ServerPrice.allocation == Allocation.ONDEMAND,
            prefix="ondemand",
        )

    @log_start_end
    def inventory_server_prices_spot(self):
        """Get the current spot prices of all server types."""
        self._inventory_price_rounding(
            ServerPrice,
            self._get_methods().inventory_server_prices_spot,
            ServerPrice.allocation == Allocation.SPOT,
            prefix="spot",
        )

    @log_start_end
    def inventory_storages(self):
        """Get the vendor's all storage types."""
        self._inventory(Storage, self._get_methods().inventory_storages)

    @log_start_end
    def inventory_storage_prices(self):
        """Get the current prices of all storage types."""
        self._inventory_price_rounding(
            StoragePrice, self._get_methods().inventory_storage_prices
        )

    @log_start_end
    def inventory_traffic_prices(self):
        """Get the current prices of all traffic types."""
        self._inventory_price_rounding(
            TrafficPrice, self._get_methods().inventory_traffic_prices
        )

    @log_start_end
    def inventory_ipv4_prices(self):
        """Get the current prices of all IPv4 types."""
        self._inventory_price_rounding(
            Ipv4Price, self._get_methods().inventory_ipv4_prices
        )

    @log_start_end
    def inventory_databases(self):
        """Get the vendor's all managed database types."""
        self.set_table_rows_inactive(Database)
        databases = self._get_methods().inventory_databases(self)
        # show progress bar while downloading
        self.progress_tracker.start_task(
            name="Downloading sc-inspector-data", total=None
        )
        inspector_data_path()
        self.progress_tracker.hide_task()
        insert_items(Database, databases, self)
        benchmarks = []
        self.progress_tracker.start_task(
            name="Searching for database benchmark(s)", total=len(self.databases)
        )
        for database in self.databases:
            benchmarks += inspect_database_benchmarks(database)
            self.progress_tracker.advance_task()
        self.progress_tracker.hide_task()
        self.set_table_rows_inactive(
            BenchmarkScore,
            BenchmarkScore.vendor_id == self.vendor_id,
            BenchmarkScore.resource_type == ResourceType.DATABASE,
        )
        insert_items(BenchmarkScore, benchmarks, self, prefix="database")

    @log_start_end
    def inventory_database_prices(self):
        """Get the current prices of all managed database types."""
        self._inventory_price_rounding(
            DatabasePrice,
            self._get_methods().inventory_database_prices,
            DatabasePrice.allocation == Allocation.ONDEMAND,
            prefix="ondemand",
        )

    @log_start_end
    def inventory_database_storages(self):
        """Get the vendor's all managed database storage products."""
        self._inventory(
            DatabaseStorage, self._get_methods().inventory_database_storages
        )

    @log_start_end
    def inventory_database_storage_prices(self):
        """Get the current prices of all managed database storage products."""
        self._inventory_price_rounding(
            DatabaseStoragePrice,
            self._get_methods().inventory_database_storage_prices,
        )


class VendorComplianceLink(VendorComplianceLinkBase, table=True):
    """List of known Compliance Frameworks paired with vendors."""

    vendor: Vendor = Relationship(back_populates="compliance_framework_links")
    compliance_framework: ComplianceFramework = Relationship(
        back_populates="vendor_links"
    )


class Region(RegionBase, table=True):
    """Regions of Vendors."""

    vendor: Vendor = Relationship(back_populates="regions")
    country: Country = Relationship(back_populates="regions")

    zones: List["Zone"] = Relationship(
        back_populates="region", sa_relationship_kwargs={"viewonly": True}
    )
    server_prices: List["ServerPrice"] = Relationship(
        back_populates="region", sa_relationship_kwargs={"viewonly": True}
    )
    traffic_prices: List["TrafficPrice"] = Relationship(
        back_populates="region", sa_relationship_kwargs={"viewonly": True}
    )
    ipv4_prices: List["Ipv4Price"] = Relationship(
        back_populates="region", sa_relationship_kwargs={"viewonly": True}
    )
    storage_prices: List["StoragePrice"] = Relationship(
        back_populates="region", sa_relationship_kwargs={"viewonly": True}
    )
    database_prices: List["DatabasePrice"] = Relationship(
        back_populates="region", sa_relationship_kwargs={"viewonly": True}
    )
    database_storage_prices: List["DatabaseStoragePrice"] = Relationship(
        back_populates="region", sa_relationship_kwargs={"viewonly": True}
    )


class Zone(ZoneBase, table=True):
    """Availability zones of Regions."""

    __table_args__ = (
        ForeignKeyConstraint(
            ["vendor_id", "region_id"],
            ["region.vendor_id", "region.region_id"],
        ),
    )

    region: Region = Relationship(
        back_populates="zones",
        sa_relationship_kwargs={
            "primaryjoin": (
                "and_(Region.region_id == foreign(Zone.region_id), "
                "Region.vendor_id == foreign(Zone.vendor_id))"
            ),
            "overlaps": "vendor",
        },
    )
    vendor: Vendor = Relationship(back_populates="zones")

    server_prices: List["ServerPrice"] = Relationship(
        back_populates="zone", sa_relationship_kwargs={"viewonly": True}
    )


class Storage(StorageBase, table=True):
    """Flexible storage options that can be attached to a Server."""

    vendor: Vendor = Relationship(back_populates="storages")

    prices: List["StoragePrice"] = Relationship(
        back_populates="storage", sa_relationship_kwargs={"viewonly": True}
    )


class Server(ServerBase, table=True):
    """Server types."""

    def check_inspector_task_block_reasons(self, tasks: List[str]):
        """Check if the Server should run inspector task(s) and return block reasons."""
        return block_reasons(self, tasks)

    vendor: Vendor = Relationship(back_populates="servers")
    prices: List["ServerPrice"] = Relationship(
        back_populates="server", sa_relationship_kwargs={"viewonly": True}
    )
    benchmark_scores: List["BenchmarkScore"] = Relationship(
        back_populates="server",
        sa_relationship_kwargs={
            "viewonly": True,
            "primaryjoin": (
                "and_(Server.server_id == foreign(BenchmarkScore.resource_id), "
                "Server.vendor_id == foreign(BenchmarkScore.vendor_id), "
                "BenchmarkScore.resource_type == 'SERVER')"
            ),
        },
    )


class ServerPrice(ServerPriceBase, table=True):
    """Server type prices per Region and Allocation method."""

    __table_args__ = (
        ForeignKeyConstraint(
            ["vendor_id", "region_id"],
            ["region.vendor_id", "region.region_id"],
        ),
        ForeignKeyConstraint(
            ["vendor_id", "region_id", "zone_id"],
            ["zone.vendor_id", "zone.region_id", "zone.zone_id"],
        ),
        ForeignKeyConstraint(
            ["vendor_id", "server_id"],
            ["server.vendor_id", "server.server_id"],
        ),
    )
    vendor: Vendor = Relationship(back_populates="server_prices")
    region: Region = Relationship(
        back_populates="server_prices",
        sa_relationship_kwargs={
            "primaryjoin": (
                "and_(Region.region_id == foreign(ServerPrice.region_id), "
                "Region.vendor_id == foreign(ServerPrice.vendor_id))"
            ),
            "overlaps": "vendor,zone,server",
        },
    )
    zone: Zone = Relationship(
        back_populates="server_prices",
        sa_relationship_kwargs={
            "primaryjoin": (
                "and_(Zone.zone_id == foreign(ServerPrice.zone_id), "
                "Zone.region_id == foreign(ServerPrice.region_id),"
                "Zone.vendor_id == foreign(ServerPrice.vendor_id))"
            ),
            "overlaps": "vendor,region,server",
        },
    )
    server: Server = Relationship(
        back_populates="prices",
        sa_relationship_kwargs={
            "primaryjoin": (
                "and_(Server.server_id == foreign(ServerPrice.server_id), "
                "Server.vendor_id == foreign(ServerPrice.vendor_id))"
            ),
            "overlaps": "vendor,region,zone",
        },
    )


class ServerDescription(ServerDescriptionBase, table=True):
    """Variable length, plain English descriptions of Server hardware specs, performance, cost-efficiency, and workflow fit."""

    __table_args__ = (
        ForeignKeyConstraint(
            ["vendor_id", "server_id"],
            ["server.vendor_id", "server.server_id"],
        ),
    )


class StoragePrice(StoragePriceBase, table=True):
    """Flexible Storage prices in each Region."""

    __table_args__ = (
        ForeignKeyConstraint(
            ["vendor_id", "region_id"],
            ["region.vendor_id", "region.region_id"],
        ),
        ForeignKeyConstraint(
            ["vendor_id", "storage_id"],
            ["storage.vendor_id", "storage.storage_id"],
        ),
    )
    vendor: Vendor = Relationship(back_populates="storage_prices")
    region: Region = Relationship(
        back_populates="storage_prices",
        sa_relationship_kwargs={
            "primaryjoin": (
                "and_(Region.region_id == foreign(StoragePrice.region_id),"
                "Region.vendor_id == foreign(StoragePrice.vendor_id))"
            ),
            "overlaps": "vendor,storage",
        },
    )
    storage: Storage = Relationship(
        back_populates="prices",
        sa_relationship_kwargs={
            "primaryjoin": (
                "and_(Storage.storage_id == foreign(StoragePrice.storage_id), "
                "Storage.vendor_id == foreign(StoragePrice.vendor_id))"
            ),
            "overlaps": "vendor,region",
        },
    )


class Database(DatabaseBase, table=True):
    """Managed database SKUs."""

    def check_inspector_task_block_reasons(self, tasks: List[str]):
        """Check if the Database should run inspector task(s) and return block reasons."""
        return block_reasons(self, tasks)

    vendor: Vendor = Relationship(back_populates="databases")
    prices: List["DatabasePrice"] = Relationship(
        back_populates="database", sa_relationship_kwargs={"viewonly": True}
    )
    benchmark_scores: List["BenchmarkScore"] = Relationship(
        back_populates="database",
        sa_relationship_kwargs={
            "viewonly": True,
            "primaryjoin": (
                "and_(Database.database_id == foreign(BenchmarkScore.resource_id), "
                "Database.vendor_id == foreign(BenchmarkScore.vendor_id), "
                "BenchmarkScore.resource_type == 'DATABASE')"
            ),
        },
    )


class DatabasePrice(DatabasePriceBase, table=True):
    """Managed database SKU prices per Region."""

    __table_args__ = (
        ForeignKeyConstraint(
            ["vendor_id", "region_id"],
            ["region.vendor_id", "region.region_id"],
        ),
        ForeignKeyConstraint(
            ["vendor_id", "database_id"],
            ["database.vendor_id", "database.database_id"],
        ),
    )
    vendor: Vendor = Relationship(back_populates="database_prices")
    region: Region = Relationship(
        back_populates="database_prices",
        sa_relationship_kwargs={
            "primaryjoin": (
                "and_(Region.region_id == foreign(DatabasePrice.region_id), "
                "Region.vendor_id == foreign(DatabasePrice.vendor_id))"
            ),
            "overlaps": "vendor,database",
        },
    )
    database: Database = Relationship(
        back_populates="prices",
        sa_relationship_kwargs={
            "primaryjoin": (
                "and_(Database.database_id == foreign(DatabasePrice.database_id), "
                "Database.vendor_id == foreign(DatabasePrice.vendor_id))"
            ),
            "overlaps": "vendor,region",
        },
    )


class DatabaseStorage(DatabaseStorageBase, table=True):
    """Managed database storage products."""

    vendor: Vendor = Relationship(back_populates="database_storages")
    prices: List["DatabaseStoragePrice"] = Relationship(
        back_populates="database_storage",
        sa_relationship_kwargs={"viewonly": True},
    )


class DatabaseStoragePrice(DatabaseStoragePriceBase, table=True):
    """Managed database storage prices in each Region."""

    __table_args__ = (
        ForeignKeyConstraint(
            ["vendor_id", "region_id"],
            ["region.vendor_id", "region.region_id"],
        ),
        ForeignKeyConstraint(
            ["vendor_id", "database_storage_id"],
            ["database_storage.vendor_id", "database_storage.database_storage_id"],
        ),
    )
    vendor: Vendor = Relationship(back_populates="database_storage_prices")
    region: Region = Relationship(
        back_populates="database_storage_prices",
        sa_relationship_kwargs={
            "primaryjoin": (
                "and_(Region.region_id == foreign(DatabaseStoragePrice.region_id),"
                "Region.vendor_id == foreign(DatabaseStoragePrice.vendor_id))"
            ),
            "overlaps": "vendor,database_storage",
        },
    )
    database_storage: DatabaseStorage = Relationship(
        back_populates="prices",
        sa_relationship_kwargs={
            "primaryjoin": (
                "and_(DatabaseStorage.database_storage_id == "
                "foreign(DatabaseStoragePrice.database_storage_id), "
                "DatabaseStorage.vendor_id == "
                "foreign(DatabaseStoragePrice.vendor_id))"
            ),
            "overlaps": "vendor,region",
        },
    )


class TrafficPrice(TrafficPriceBase, table=True):
    """Extra Traffic prices in each Region."""

    __table_args__ = (
        ForeignKeyConstraint(
            ["vendor_id", "region_id"],
            ["region.vendor_id", "region.region_id"],
        ),
    )
    vendor: Vendor = Relationship(back_populates="traffic_prices")
    region: Region = Relationship(
        back_populates="traffic_prices",
        sa_relationship_kwargs={
            "primaryjoin": (
                "and_(Region.region_id == foreign(TrafficPrice.region_id),"
                "Region.vendor_id == foreign(TrafficPrice.vendor_id))"
            ),
            "overlaps": "vendor",
        },
    )


class Ipv4Price(Ipv4PriceBase, table=True):
    """Price of an IPv4 address in each Region."""

    __table_args__ = (
        ForeignKeyConstraint(
            ["vendor_id", "region_id"],
            ["region.vendor_id", "region.region_id"],
        ),
    )
    vendor: Vendor = Relationship(back_populates="ipv4_prices")
    region: Region = Relationship(
        back_populates="ipv4_prices",
        sa_relationship_kwargs={
            "primaryjoin": (
                "and_(Region.region_id == foreign(Ipv4Price.region_id),"
                "Region.vendor_id == foreign(Ipv4Price.vendor_id))"
            ),
            "overlaps": "vendor",
        },
    )


class Benchmark(BenchmarkBase, table=True):
    """Benchmark scenario definitions."""

    benchmark_scores: List["BenchmarkScore"] = Relationship(
        back_populates="benchmark", sa_relationship_kwargs={"viewonly": True}
    )


class BenchmarkScore(BenchmarkScoreBase, table=True):
    """Results of running Benchmark scenarios on Servers or managed Databases."""

    vendor: Vendor = Relationship(back_populates="benchmark_scores")
    server: Optional[Server] = Relationship(
        back_populates="benchmark_scores",
        sa_relationship_kwargs={
            "primaryjoin": (
                "and_(Server.server_id == foreign(BenchmarkScore.resource_id), "
                "Server.vendor_id == foreign(BenchmarkScore.vendor_id), "
                "BenchmarkScore.resource_type == 'SERVER')"
            ),
            "overlaps": "vendor,database",
            "viewonly": True,
        },
    )
    database: Optional[Database] = Relationship(
        back_populates="benchmark_scores",
        sa_relationship_kwargs={
            "primaryjoin": (
                "and_(Database.database_id == foreign(BenchmarkScore.resource_id), "
                "Database.vendor_id == foreign(BenchmarkScore.vendor_id), "
                "BenchmarkScore.resource_type == 'DATABASE')"
            ),
            "overlaps": "vendor,server",
            "viewonly": True,
        },
    )
    benchmark: Benchmark = Relationship(back_populates="benchmark_scores")


class ArchiveRule(ArchiveRuleBase, table=True):
    """Rules archiving records that were replaced by another record or deliberately dropped.

    The rules are defined in [sc_crawler.archive_rules][], and are applied by
    the `pull` and `sync` commands (see [apply][sc_crawler.tables.ArchiveRule.apply]), which set the matched
    records and their child records to [ARCHIVED][sc_crawler.table_fields.Status].

    Examples:
        >>> from sc_crawler.tables import ArchiveRule
        >>> ArchiveRule(table_name="benchmark", match={"benchmark_id": "foo"}, reason="Dropped.")
        ArchiveRule(table_name='benchmark', match={'benchmark_id': 'foo'}, reason='Dropped.', successor={}...
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        # SQLModel does not run validators on table models
        self.match = HashableDict.sorted(self.match)
        self.successor = HashableDict.sorted(self.successor)

    @classmethod
    def apply(
        cls, session: Session, rules: Optional[List["ArchiveRule"]] = None
    ) -> Dict[str, int]:
        """Store the rules in the database, and archive the records they match.

        All rules are written to the `archive_rule` table (also the ones not
        matching any record), then the matched records and their child records
        are set to [ARCHIVED][sc_crawler.table_fields.Status].

        Args:
            session: Database connection. Changes are not committed.
            rules: Rules to apply. Defaults to all current rules.

        Returns:
            Number of newly archived records per table name.
        """
        if rules is None:
            from .archive_rules import archive_rules as rules
        items = [rule.model_dump(exclude={"observed_at"}) for rule in rules]
        insert_items(cls, items, session=session)
        archived = {}
        for model in tables:
            condition = model.archive_condition(rules)
            if condition is None:
                continue
            result = session.exec(
                update(model)
                .where(condition)
                .where(model.status != Status.ARCHIVED)
                .values(status=Status.ARCHIVED)
            )
            if result.rowcount:
                archived[model.get_table_name()] = result.rowcount
        return archived

    @classmethod
    def find_unmatched(
        cls,
        sessions: List[Session],
        table_names: Optional[List[str]] = None,
        rules: Optional[List["ArchiveRule"]] = None,
    ) -> List[str]:
        """Describe the rules referring to records that are in none of the databases.

        Checks both the `match` and the (non-empty) `successor` of the rules,
        e.g. to find typos in the ids, or successors not provided by the vendor.

        Args:
            sessions: Connections to the databases to look up the records in.
            table_names: Check only the rules of these tables. Defaults to all tables.
            rules: Rules to check. Defaults to all current rules.

        Returns:
            A message for each `match` or `successor` without any record.
        """
        if rules is None:
            from .archive_rules import archive_rules as rules
        messages = []
        for rule in rules:
            if table_names is not None and rule.table_name not in table_names:
                continue
            model = table_name_to_model(rule.table_name)
            for field in ("match", "successor"):
                keys = getattr(rule, field)
                if not keys:
                    continue
                query = (
                    select(literal(1))
                    .select_from(model)
                    .where(model.get_filters_condition(keys))
                    .limit(1)
                )
                if not any(session.exec(query).first() for session in sessions):
                    messages.append(
                        f"Archive rule {rule.table_name} {dict(rule.match)} -> "
                        f"{dict(rule.successor)}: no record found for its {field}."
                    )
        return messages

    @classmethod
    def check(cls, rules: Optional[List["ArchiveRule"]] = None) -> List[str]:
        """Check the definition of the rules, without a database.

        Args:
            rules: Rules to check. Defaults to all current rules.

        Returns:
            Description of the problems found: unknown tables, `match` keys that
                are not primary key columns of the table, `successor` with other
                keys than `match`, enum columns not given by the value of a
                member, missing `reason` of rules without a successor,
                and rules leading back to a record they archived (cycles).
        """
        if rules is None:
            from .archive_rules import archive_rules as rules
        problems = []
        valid = []
        for rule in rules:
            label = f"{rule.table_name} {dict(rule.match)} -> {dict(rule.successor)}"
            if rule.table_name.endswith("_scd"):
                problems.append(f"{label}: rules cannot refer to SCD tables")
                continue
            try:
                model = table_name_to_model(rule.table_name)
            except ValueError:
                problems.append(f"{label}: unknown table")
                continue
            primary_keys = model.get_columns()["primary_keys"]
            if not rule.match:
                problems.append(f"{label}: empty match")
                continue
            unknown = [key for key in rule.match if key not in primary_keys]
            if unknown:
                problems.append(f"{label}: match keys {unknown} are not primary keys")
                continue
            if rule.successor and set(rule.successor) != set(rule.match):
                problems.append(f"{label}: successor and match have different keys")
                continue
            # enum members are stored by name, but a rule given by the name
            # would match only in SQL and not when comparing in Python
            invalid = []
            for keys in (rule.match, rule.successor):
                for key, value in keys.items():
                    column_type = model.__table__.columns[key].type
                    if (
                        isinstance(column_type, SaEnum)
                        and column_type.enum_class is not None
                        and value not in [m.value for m in column_type.enum_class]
                    ):
                        invalid.append(f"{key}={value!r}")
            if invalid:
                problems.append(
                    f"{label}: {', '.join(invalid)} is not the value of an enum member"
                )
                continue
            if rule.successor == rule.match:
                problems.append(f"{label}: the successor is the archived record itself")
                continue
            if not rule.successor and not rule.reason:
                problems.append(
                    f"{label}: no reason given for a rule without successor"
                )
            valid.append(rule)

        def leads_back(start: ArchiveRule, known: dict, path: tuple) -> bool:
            """Follow the rules from the successor of `start`, with `known` key columns."""
            if all(known.get(k, start) == v for k, v in start.match.items()):
                return True
            return any(
                leads_back(
                    start, {**known, **rule.match, **rule.successor}, path + (i,)
                )
                for i, rule in enumerate(valid)
                if i not in path
                and rule.successor
                and rule.table_name == start.table_name
                # `known` holds the key columns set by the rules followed so far,
                # the other columns can have any value
                and all(known.get(k, v) == v for k, v in rule.match.items())
            )

        for i, rule in enumerate(valid):
            if rule.successor and leads_back(rule, dict(rule.successor), (i,)):
                problems.append(
                    f"{rule.table_name} {dict(rule.match)} -> {dict(rule.successor)}: "
                    "following the rules leads back to the archived record"
                )
        return problems


Country.model_rebuild()
ComplianceFramework.model_rebuild()
Vendor.model_rebuild()
VendorComplianceLink.model_rebuild()
Region.model_rebuild()
Zone.model_rebuild()
Storage.model_rebuild()
Server.model_rebuild()
Database.model_rebuild()
DatabaseStorage.model_rebuild()
Benchmark.model_rebuild()


def is_table(table):
    """Checks if an object is a SQLModel table definition."""
    try:
        return table.model_config["table"] is True
    except Exception:
        return False


tables: List[SQLModel] = [o for o in globals().values() if is_table(o)]
"""List of all SQLModel (table) models."""


from sqlmodel import Field  # noqa: E402


class Metadata(SQLModel, table=True):
    """Key/value metadata table for database release information."""

    __tablename__ = "_metadata"
    key: str = Field(primary_key=True)
    value: str
