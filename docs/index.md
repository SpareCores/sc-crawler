## Spare Cores Crawler

The Crawler of [Spare Cores Navigator](https://docs.sparecores.com/overview)
is a Python package (`sparecores-crawler`) to pull and standardize data on
cloud compute resources, with tooling to help organize and update the
collected data into databases.

## Database schemas

The database schemas and relationships are visualized and documented at
<https://dbdocs.io/spare-cores/sc-crawler>.

## Usage

The package provides a CLI tool:

```shell
sc-crawler --help
```

### Collect data

Note that you need specific IAM permissions to be able to run `sc-crawler` at the below vendors:

<details markdown="1">

<summary>Amazon Web Services (AWS)</summary>

AWS supports different options for [Authentication and access](https://docs.aws.amazon.com/sdkref/latest/guide/access.html) for interacting with their APIs. This is usually an AWS access key stored in `~/.aws/credentials` or in environment variables, or an attached IAM role.

The related user or role requires the below minimum IAM policy:

```json
{
    "Version": "2012-10-17",
    "Statement": [
        {
            "Sid": "AllowCrawler",
            "Effect": "Allow",
            "Action": [
                "pricing:ListPriceLists",
                "pricing:GetPriceListFileUrl",
                "pricing:GetProducts",
                "ec2:DescribeRegions",
                "ec2:DescribeAvailabilityZones",
                "ec2:DescribeInstanceTypes",
                "ec2:DescribeSpotPriceHistory",
                "ec2:DescribeInstanceTypeOfferings",
                "rds:DescribeOrderableDBInstanceOptions",
                "rds:DescribeDBMajorEngineVersions"
            ],
            "Resource": "*"
        }
    ]
}
```

</details>

<details markdown="1">

<summary>Google Cloud Platform (GCP)</summary>

Using the [Application Default Credentials](https://cloud.google.com/docs/authentication/application-default-credentials) for interacting with GCP APIs. This is usually the path to a credential configuration file (created at <https://developers.google.com/workspace/guides/create-credentials#service-account>) stored in the `GOOGLE_APPLICATION_CREDENTIALS` environment variable, but could be an attached service account, Workload Identity Federation etc.

The related user or service account requires the below minimum roles:

- Commerce Price Management Viewer
- Compute Viewer

List of APIs required to be enabled in the project:

- [Cloud Billing API](https://console.cloud.google.com/apis/library/cloudbilling.googleapis.com)
- [Compute Engine API](https://console.developers.google.com/apis/api/compute.googleapis.com/overview)
- [Cloud SQL Admin API](https://console.cloud.google.com/apis/library/sqladmin.googleapis.com)

</details>

<details markdown="1">

<summary>Hetzner Cloud</summary>

Generate token at your Hetzner Cloud project and store it in the `HCLOUD_TOKEN` environment variable.

</details>

<details markdown="1">

<summary>Microsoft Azure</summary>

Authentication is handled via the `DefaultAzureCredential`,
so you can use either secrets or certificates.

The following environment variables are required:

- `AZURE_CLIENT_ID` (application client ID)
- `AZURE_TENANT_ID`

To authenticate with secret:

- `AZURE_CLIENT_SECRET` (secret value)

To authenticate with certificate:

- `AZURE_CLIENT_CERTIFICATE_PATH`
- `AZURE_CLIENT_CERTIFICATE_PASSWORD` (optional)

For further options, consult the [`EnvironmentCredential` docs](https://learn.microsoft.com/en-us/python/api/azure-identity/azure.identity.environmentcredential?view=azure-python).

Optionally, you can also specify the Subscription
(otherwise the first one found in the account will be used):

- `AZURE_SUBSCRIPTION_ID`

The related Service Principal requires either the global "Reader"
role, or the following list of (more restrictive) permissions:

- `Microsoft.Resources/subscriptions/locations/read`

To create the Service Principal, go to [App
registrations](https://portal.azure.com/#view/Microsoft_AAD_RegisteredApps/ApplicationsListBlade),
and then assign the role at the Subscription's Access control page.

</details>

<details markdown="1">

<summary>UpCloud</summary>

Create a user (subaccount) in the UpCloud control panel with "API connections" permission enabled.
Then configure the following environment variables:

- `UPCLOUD_USERNAME`
- `UPCLOUD_PASSWORD`

</details>

<details markdown="1">

<summary>OVHcloud</summary>

You need to create a cloud project, optionally enable all regions, then create and configure a service account as described in the [Managing OVHcloud service accounts via the API](https://help.ovhcloud.com/csm/en-ie-manage-service-account?id=kb_article_view&sysparm_article=KB0059346) document. In short:

1. Create a service account via a `POST` API query to `/me/api/oauth2/client`.
2. Get its `arn` via a `GET` to `/me/api/oauth2/client/{client_id}` (using the `client_id` from above).
3. Set minimum permissions for the `arn` via a `POST` to `/iam/policy`, e.g.:

```json
{
  "description": "Minimum permissions for sc-data",
  "identities": ["{your_urn}"],
  "name": "sc-data",
  "permissions": {
    "allow": [
      {
        "action": "account:apiovh:me/get"
      },
      {
        "action": "publicCloudProject:apiovh:get"
      },
      {
        "action": "publicCloudProject:apiovh:region/get"
      },
      {
        "action": "publicCloudProject:apiovh:region/volumeType/get"
      },
      {
        "action": "publicCloudProject:apiovh:flavor/get"
      },
      {
        "action": "publicCloudProject:apiovh:database/capabilities/get"
      },
      {
        "action": "publicCloudProject:apiovh:database/availability/get"
      }
    ]
  },
  "resources": [
    {
        "urn": "urn:v1:eu:resource:account:{your_account_id}-ovh"
    }
  ]
}
```

Then configure the following environment variables:

- `OVH_ENDPOINT` (e.g. "ovh-eu")
- `OVH_CLIENT_ID`
- `OVH_CLIENT_SECRET`

By default, the first project found in the account will be used.
Optionally, you can also specify the project ID to override that behavior
via the `OVH_PROJECT_ID` environment variable.

For the price catalog, we default to using the `IE` (Ireland) OVH subsidiary,
which can be overridden via the `OVH_SUBSIDIARY` environment variable.
This choice affects the currency used for prices.

</details>

<details markdown="1">

<summary>Oracle Cloud Infrastructure</summary>

Create a user (preferably in a dedicated group, e.g. `sc-crawler`) with an
[API signing key](https://docs.oracle.com/en-us/iaas/Content/API/Concepts/apisigningkey.htm),
and allow the group to list the regions, availability domains and compute shapes
of the tenancy with the following policy statements:

```text
Allow group sc-crawler to inspect tenancies in tenancy
Allow group sc-crawler to inspect compartments in tenancy
Allow group sc-crawler to inspect instance-family in tenancy
```

Then configure the following environment variables:

- `OCI_USER_OCID`
- `OCI_TENANCY_OCID`
- `OCI_FINGERPRINT`
- `OCI_REGION`: the home region of the tenancy (e.g. `eu-frankfurt-1`)
- `OCI_PRIVATE_KEY` (the content of the PEM file) or `OCI_PRIVATE_KEY_PATH`

Without the `OCI_TENANCY_OCID` environment variable, the standard
`~/.oci/config` file is used, with the profile optionally set in
`OCI_CONFIG_PROFILE`.

No further policy is needed for the managed PostgreSQL databases: any
authenticated user can list the shapes of the OCI Database with PostgreSQL
service, and its default configurations are also listed with the above policy.

The collected data depends on the tenancy:

- Availability domains, compute and database shapes can be listed only in the
  regions the tenancy is subscribed to, so the other regions are stored as
  inactive, without zones, servers and databases. Note that a region
  subscription cannot be removed.
- Only the compute shapes that can be launched in the tenancy are listed, e.g.
  GPU, HPC and VM Dense I/O shapes might be missing without the related service
  limits.

The prices are from the public price list, which does not require
authentication.

</details>

<details markdown="1">

<summary>Vultr</summary>

Regions, servers and their prices are collected from the public endpoints of
the Vultr API without authentication. Listing the managed PostgreSQL database
plans and versions requires an API key, which can be created in the API
settings of the Vultr customer portal, and is to be stored in the following
environment variable:

- `VULTR_API_KEY`

</details>

<details markdown="1">

<summary>Alibaba Cloud</summary>

Create a RAM user with the `AliyunBSSReadOnlyAccess`, `AliyunECSReadOnlyAccess` and `AliyunRDSReadOnlyAccess` system policies (or a custom policy with at least the `bss:DescribeProduct` and `ecs:DescribePrice` permissions), then configure the following environment variables:

- `ALIBABA_CLOUD_ACCESS_KEY_ID`
- `ALIBABA_CLOUD_ACCESS_KEY_SECRET`

Optionally, you can also specify the default region to use via the `ALIBABA_CLOUD_REGION_ID` environment variable, otherwise the default region (`eu-central-1`) will be used.

</details>

Fetch and standardize datacenter, zone, servers, traffic, storage etc data from AWS into a single SQLite file:

```shell
sc-crawler pull --connection-string sqlite:///sc-data-all.db --include-vendor aws
```

If you need to run this many times, set the `SC_CRAWLER_INSPECTOR_DATA_PATH`
environment variable to a directory for caching the inspector data, so that it
won't be downloaded multiple times.

Such an up-to-date SQLite database is managed by the Spare Cores team in the
[`sc-data`](https://github.com/SpareCores/sc-data) repository, or you can also
find it at <https://cdn.sparecores.net/sc-data/latest/sc-data-all.sql.xz>.

Example run:

<div id="asciicast-sc-crawler-pull-demo" style="z-index: 1; position: relative; max-width: 80%;"></div>

### Hash data

Every table has a `content_hash` column with the hash of the row's content
(all columns except the primary key, `status` and `observed_at`), which the
Crawler sets whenever it writes a row. See [sc_crawler.content_hash][] for
details.

Database content can be hashed via the `sc-crawler hash` command. It will provide
a single SHA1 hash value based on the stored content hashes and statuses of all
records of all Crawler tables, which is useful to track if database content has
changed.

```shell
$ sc-crawler hash --connection-string sqlite:///sc-data-all.db
0cfa8d5ba46b37622a038901a49ffdb4baf57521
```

For advanced usage, check [sc_crawler.utils.hash_database][] to hash tables or rows.

The stored hashes need to be recomputed after a schema upgrade, and in the
published database dumps, which have no hashes: `hash`, `pull`, `sync` and
`copy` stop until `sc-crawler rehash` has recomputed the out-of-date tables.

```shell
sc-crawler schemas upgrade --connection-string sqlite:///sc-data-all.db
sc-crawler rehash --connection-string sqlite:///sc-data-all.db
```

Use `sc-crawler rehash --check` to compare the stored hashes with the rows,
without writing anything.

### Copy and sync data

To copy data from a database to another one or sync data between two databases, you can use the `copy` and `sync` subcommands, which also support feeding SCD tables.

<div id="asciicast-sc-crawler-sync-demo" style="z-index: 1; position: relative; max-width: 80%;"></div>
<script>
  window.onload = function(){
    AsciinemaPlayer.create(
      'sc-crawler-pull.cast',
      document.getElementById('asciicast-sc-crawler-pull-demo'));
    AsciinemaPlayer.create(
      'sc-crawler-sync.cast',
      document.getElementById('asciicast-sc-crawler-sync-demo'));
}
</script>

### Database migrations

To generate `CREATE TABLE` statements using the current version of the Crawler schemas,
e.g. for a MySQL database:

```shell
sc-crawler schemas create --dialect mysql
```

See `sc-crawler schemas create --help` for all supported database engines
(mainly thanks to SQLAlchemy), and other options.

`sc-crawler schemas` also supports many other subcommands based on Alembic,
e.g. `upgrade` or `downgrade` schemas in a database (either just printing
the related SQL commands via the `--sql` flag), printing the current version,
setting a database version to a specific revision, or auto-generating migration
scripts (for Crawler developers).

## ORM

The Crawler uses [SQLModel](https://sqlmodel.tiangolo.com/) /
[SQLAlchemy](https://docs.sqlalchemy.org/) as the ORM to interact with the underlying
database, and you can also use the defined schemas and models to actually read/filter
a previously pulled DB. Quick examples:
<!-- fmt:off -->
```{ .py .repl hl_lines="6" }
from sc_crawler.tables import Server
from sqlmodel import create_engine, Session, select

engine = create_engine("sqlite:///sc-data-all.db") # (1)!
session = Session(engine) # (2)!
server = session.exec(select(Server).where(Server.server_id == 'trn1.32xlarge')).one() # (3)!

from rich import print as pp # (4)!
pp(server)
pp(server.vendor) # (5)!
```
<!-- fmt:on -->
1. Creating a [connection (pool)][sqlalchemy.create_engine] to the SQLite database.
2. Define an [in-memory representation of the database][sqlalchemy.orm.Session] for the ORM objects.
3. Query the database for the [Server][sc_crawler.tables.Server] with the `trn1.32xlarge` id.
4. Use `rich` to pretty-print the objects.
5. The `vendor` is a [Vendor][sc_crawler.tables.Vendor] relationship of the [Server][sc_crawler.tables.Server], in this case being [aws][sc_crawler.vendors.aws].
