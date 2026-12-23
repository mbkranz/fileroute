# Authentication

Configure a named profile once, sign in when required, and select it for
transfers. A profile describes a provider identity and authentication method.
Session tokens are cached privately per profile. Source and target locations
remain in the catalog.

Offline `list`, `resolve`, diagrams, and transfer dry runs do not read profiles
or require provider credentials. Online resolution reads metadata; actual
transfers download or upload content.

## Check a URL

`fileroute auth check --url URL` infers the provider and reads metadata using
the current environment or provider defaults. SharePoint supports direct file
and folder URLs and canonical list URLs on the configured host. Google Drive
uses ADC by default and S3 uses the AWS credential chain. Supply
`--profile NAME` to use only that profile. `--config PATH` requires a profile.
With no URL, `auth check` requires a profile and checks credentials alone.

For SharePoint schema inspection, use the same credentials with
`fileroute sharepoint columns URL [TITLES]...`. The JSON contains `siteId`,
`listId` and an array of Graph column definitions, including internal names
and lookup settings when present. For a folder, `listId` identifies the
backing document library. Use direct URLs without view or sharing parameters.
Inspect all columns first if an exact title is missing or ambiguous.

These checks do not start interactive sign-in. For delegated Microsoft access,
sign in to a named profile first. They read no list rows or file contents.
A successful check does not establish write access.

## Configure and use a profile

```bash
uv run fileroute auth configure work --provider sharepoint --mode delegated
uv run fileroute auth login sharepoint --profile work
uv run fileroute auth show work
uv run fileroute auth check --profile work
uv run fileroute pull config/fileroute.yaml --profile work
```

`configure` prompts for missing settings in an interactive terminal. Complete
flag-based configuration works in scripts. With no `--mode`, SharePoint uses
`app_only`, Google Drive uses `adc`, and S3 uses `default`. Choose `delegated`
for an interactive Microsoft account or `user_oauth` for a Google user.
An existing profile requires `--replace` to update it.

```bash
uv run fileroute auth configure work-reader --provider sharepoint \
  --mode delegated --tenant-id YOUR_TENANT_ID --client-id YOUR_CLIENT_ID \
  --host-url contoso.sharepoint.com
uv run fileroute auth login sharepoint --profile work-reader
uv run fileroute auth check --profile work-reader \
  --url 'https://contoso.sharepoint.com/sites/data/Shared%20Documents/report.csv'
uv run fileroute auth list
```

Configuration does not register cloud applications, grant permissions, or
contact the provider. A successful authentication check establishes that
credentials can be acquired. Adding `--url` also checks read access to that
location. It does not write a test file or prove publication permission.

## Clear a cached session

```bash
uv run fileroute auth logout --profile work-reader
uv run fileroute auth login sharepoint --profile work-reader
```

Logout clears the selected profile's Fileroute-managed token cache and keeps
its settings. Use it to reset an unusable cache or before switching accounts
on a delegated SharePoint profile. Use `auth remove NAME` to delete the
profile and its cache. Both commands operate locally. Revoke provider grants
or credentials through the provider when needed. Finish active Fileroute
commands using the profile before logging out, replacing, or removing it.
See the [CLI reference](cli.md#fileroute-auth) for exact flags.

## Storage and selection

`fileroute discover` uses a source's `authProfile` before the command's
`--profile`. Discovery dry-run validates the declarations offline. Discovery
uses the configured credentials to list metadata and records the selected
profile on each resulting file source for pull.

The default configuration is `$XDG_CONFIG_HOME/fileroute/profiles.yaml`, or
`~/.config/fileroute/profiles.yaml` when `XDG_CONFIG_HOME` is unset.
`FILEROUTE_CONFIG_DIR` selects a different directory. Auth-management commands
also accept `--config PATH`; set `FILEROUTE_CONFIG_DIR` for subsequent transfers
to find that configuration. Relative credential paths resolve beside the
configuration file. Credential paths passed to `auth configure` are anchored to
the invocation's working directory. Guided setup records credential references,
not raw secrets.

YAML profiles saved by `auth configure` include an editor schema comment for
field suggestions and validation. Stable packages pin their release schema;
source checkouts use their local schema. For `.json` configuration files,
Fileroute writes JSON and you associate the schema in editor settings. The
[JSON Schemas guide](schemas.md) includes local/released schema URLs and starter
configurations for both formats. Schema hints do not load credentials.

Profile names are case-sensitive and use 1–64 ASCII letters, digits, `.`, `_` or
`-`, starting with a letter or digit. See the synthetic
[profile configuration template](https://github.com/mbkranz/fileroute/blob/main/examples/auth/profiles.yaml).
Do not commit live configuration, downloaded credential files, or token caches.
Local file protection is not encryption or a replacement for a secret manager.

Selection order is:

1. The source or target location's `authProfile`.
2. The invocation's `--profile` default, or `profile=` in the Python API.
3. Existing provider environment/settings when neither selects a profile.

```yaml
resources:
  report:
    path: artifacts/report.csv
    sources:
      reporting_export:
        uri: https://contoso.sharepoint.com/sites/data/Shared%20Documents/report.csv
        authProfile: work-reader
    targets:
      partner_dropoff:
        uri: https://drive.google.com/drive/folders/FOLDER_ID
        authProfile: partner-writer
```

The two locations can use different providers or different accounts of the
same provider. Inherited sources and targets retain their profile.
Two target aliases for the same file must agree on the publishing identity. An explicitly selected
profile must exist and match the provider; failure never silently selects
another identity. A single `--profile` applies to all locations without their
own `authProfile`, so mixed-provider catalogs should select profiles per location.
The catalog's top-level `profile: fileroute-catalog` is unrelated metadata.

Named profile settings are authoritative. Legacy `GOOGLE_*`, `AZURE_*`, and
`SHAREPOINT_*` settings do not override their fields. Explicit secret environment
references, Google ADC, and the native AWS credential chain still resolve through
their corresponding environment/provider mechanisms. Named-profile transfers
and checks never open a browser; run explicit login when a cached session
cannot be used. Offline commands preserve profile references without looking
them up, so offline success is not an authentication check.

## SharePoint and Microsoft Graph

Register an Entra application and grant the Microsoft Graph permissions needed
for the intended sites. For local delegated use, the registration must permit
interactive public-client sign-in. Configure the tenant, client, host, and
appropriate scopes. `auth login sharepoint --profile NAME` persists its MSAL
session so later commands can acquire tokens silently. Run explicit login
when the cached session no longer works, for example after grant revocation
or when new consent is needed. A delegated profile accepts one Microsoft
account at a time. If a sign-in selects a different account, clear the cached
session before retrying. `auth login microsoft` is an alias for the same
provider.

For app-only automation, name the environment variable that supplies the secret:

```bash
uv run fileroute auth configure work-automation --provider sharepoint \
  --mode app_only --tenant-id YOUR_TENANT_ID --client-id YOUR_CLIENT_ID \
  --host-url contoso.sharepoint.com --client-secret-env WORK_AZURE_CLIENT_SECRET
uv run fileroute auth check --profile work-automation
```

Supply `WORK_AZURE_CLIENT_SECRET` through your runtime or secret manager before
the check. Configuration stores its name only. Repeat `--scope` to specify
multiple Graph scopes; the default is `https://graph.microsoft.com/.default`.
Token acquisition does not prove access to a particular site, library, or file.
Use `auth check --url` or online resolution to verify the location's read access.

## Google Drive

Choose `adc` for Application Default Credentials, `service_account` for a
credential-file reference, or `user_oauth` for an interactive user account.

```bash
uv run fileroute auth configure partner-writer --provider gdrive \
  --mode user_oauth --oauth-client-secrets /secure/google-desktop.json \
  --scope https://www.googleapis.com/auth/drive
uv run fileroute auth login gdrive --profile partner-writer
```

OAuth tokens are saved per profile and refreshed when possible. Changing scopes
can require another consent grant; editing configuration cannot grant access.
For service accounts use `--mode service_account --credentials-file PATH` and
share the relevant resources with that account. For ADC use `--mode adc` and
prepare credentials with your Google runtime tooling. See
[Google Drive setup](google-auth.md) for provider prerequisites and scope limits.

## S3 and AWS profiles

Reuse an existing AWS profile, including its IAM Identity Center session:

```bash
aws configure sso --profile team-dev
aws sso login --profile team-dev
uv run fileroute auth configure archive-reader --provider s3 --aws-profile team-dev
uv run fileroute auth check --profile archive-reader
uv run fileroute pull config/fileroute.yaml --profile archive-reader
```

Fileroute selects a Boto3 session bound to `team-dev`; it does not copy AWS keys
or manage AWS SSO login. `auth login s3 --profile archive-reader` checks the
existing credential chain and points to native AWS login when needed. Omitting
`--aws-profile` uses Boto3's default credential chain, suitable for an attached
role in automation. A credentials-only check does not prove bucket permissions;
add a concrete S3 URL with `--url` for a location read check. For
[S3 publication](transfers.md#s3-publication), choose a profile with write
access to the target object key. The dry run checks the upload plan offline.

AWS SSO profiles refer to an `sso-session` and an account/role. Fileroute adds a
provider-independent identity name above that existing AWS configuration. See
[AWS configuration](https://docs.aws.amazon.com/cli/latest/userguide/cli-configure-sso.html).

## Existing environment workflows and CI

Profiles are optional. Existing `.env`, runtime environment, provider login,
and direct Python auth-object workflows remain available when no profile is
selected. Start from the repository's
[sample environment file](https://github.com/mbkranz/fileroute/blob/main/.env-sample).

For example, legacy Microsoft app-only setup still uses
`SHAREPOINT_AUTH_MODE`, `AZURE_TENANT_ID`, `AZURE_CLIENT_ID`,
`AZURE_CLIENT_SECRET`, `SHAREPOINT_HOST_URL`, and `SHAREPOINT_SCOPES`.
Legacy S3 use can select `AWS_PROFILE=team-dev`. An explicit `--env-file`
overrides the process environment.

Legacy delegated Microsoft settings keep the MSAL session in memory for the
current invocation. To persist future sign-ins across CLI invocations,
configure a delegated profile using `AZURE_TENANT_ID`, `AZURE_CLIENT_ID`,
and `SHAREPOINT_HOST_URL` as the tenant, client, and host values. Pass each
`SHAREPOINT_SCOPES` value with a separate `--scope` flag for custom scopes. Run
`auth login sharepoint --profile NAME` once, then select the profile with
`--profile NAME` or a location's `authProfile`.

Credential loading depends on the entry point:

| Entry point | Dotenv behavior | Precedence |
| --- | --- | --- |
| CLI default | Discovers `.env` from the working directory or its parents | Existing environment wins |
| CLI explicit `--env-file` | Loads the selected file | Selected file overrides the environment |
| Python named profiles | Reads named secret references from `os.environ`; no dotenv discovery | Caller controls loading |
| Python legacy `BaseSettings` configuration | Reads `.env` in the working directory | Explicit settings, then environment, then dotenv |

For Python named-profile use, load the intended private file explicitly. This
keeps filesystem discovery and environment mutation under application control;
there is no additional Fileroute settings source or implicit secret fallback.

```python
from dotenv import load_dotenv
from fileroute.auth.profiles import build_profile_client
from fileroute.models import ServiceType

load_dotenv("/absolute/private/path/.env", override=False)

with build_profile_client("work-automation", ServiceType.SHAREPOINT) as client:
    item = client.get_from_weburl("https://contoso.sharepoint.com/sites/data/Shared%20Documents/report.csv")
    item.download("report.csv")
```

For CI and cloud workloads, inject the named variable through the existing
secret manager or runner environment instead. Keep profile configuration as
YAML/JSON references; neither a catalog nor a profile should contain raw secrets.

For CI, generate private profile configuration in the runner's configuration
directory and inject secrets or credential files through the runner's existing
secret mechanism. Choose noninteractive ADC, service-account, app-only, or
AWS role/profile authentication. Avoid depending on an interactive user's
cached tokens. Configuration, offline plans, and synthetic tests do not
establish that a deployed account has the required cloud permissions.

## Python client lifecycle

Reuse one provider client for an operation and scope it with `with` or explicitly
call `close()`. SharePoint and Google clients close only Requests sessions they
create. A session supplied via `session=` remains caller-owned and can be shared
across client scopes. Closing an owned session more than once has no effect.
Finish downloading items while their client scope is open. Transfers, online
resolution, and authentication checks clean up their internally created HTTP
clients on success and failure, including a failure while preparing another
profile. Other providers inherit a no-op `close()` unless they own resources
that require cleanup.

```python
import requests
from fileroute.auth.microsoft import MicrosoftAuth
from fileroute.clients.sharepoint import SharepointClient

auth = MicrosoftAuth.from_settings()
with requests.Session() as session:
    with SharepointClient(auth=auth, session=session) as client:
        item = client.get_from_weburl("https://contoso.sharepoint.com/sites/data/Shared%20Documents/report.csv")
        item.download("report.csv")
    # The outer session is still open here.
```

Microsoft auth constructed with `from_app_only` or `from_delegated` retains its
MSAL application and token cache. `auth.get_access_token()` asks MSAL for a usable
token; SharePoint calls it before every authenticated request attempt. App-only
uses MSAL's cache-aware `acquire_token_for_client`; delegated auth uses
`acquire_token_silent`. Configured persistent caches are reloaded and saved under
the existing private-file lock. MSAL handles expiry and renewal; no custom expiry
timer or JWT parser is added. `auth.access_token` remains the most recently
acquired token and performs no I/O.

Runtime acquisition never opens a browser, even for an object initially created
with `interactive=True`. If silent acquisition fails, run the explicit login
command again. Raw-token constructors (`MicrosoftAuth(token)` or
`SharepointClient(access_token=token)`) have no renewal source. Presigned
downloads do not acquire or attach a Microsoft token, and authentication errors
do not trigger automatic replay of mutations.

See [MSAL token acquisition](https://learn.microsoft.com/en-us/entra/msal/python/getting-started/acquiring-tokens)
and [Requests session management](https://requests.readthedocs.io/en/latest/user/advanced/#session-objects).
Fileroute's file-backed token cache uses private permissions, locking, and
atomic writes. It stores tokens as unencrypted JSON. To track the remaining
platform storage requirement, see [issue #48](https://github.com/mbkranz/fileroute/issues/48).
