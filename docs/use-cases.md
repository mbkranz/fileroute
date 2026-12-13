# Use cases

Run these examples from the checkout root with the matching version of
Fileroute. The saved catalogs in `examples/use-cases/` use synthetic
locations. Replace them and configure the relevant identities before online
operations. Run `pull` and `push` separately so you can inspect or build
the files between them.

## Transfer only registered files

A team receives a monthly report and internal notes from S3. It builds an
index locally and publishes just the report and index to a Drive folder.

<!-- example:registered-members:start -->
```yaml
# yaml-language-server: $schema=../../schemas/fileroute-catalog.schema.json
catalogs:
  reports:
    path: build/reports
    sources:
      intake:
        uri: s3://example-input/ready/
    targets:
      release:
        uri: https://drive.google.com/drive/folders/EXAMPLE_FOLDER_ID
    resources:
      monthly:
        path: public/monthly.csv
      notes:
        path: internal/notes.txt
        targets: {}
      index:
        path: index.csv
        sources: {}
```
<!-- example:registered-members:end -->

<!-- diagram:registered-members:start -->
```mermaid
flowchart LR
    n0["build/reports"]
    n1["S3: ready/"]
    n2["Google Drive: EXAMPLE_FOLDER_ID"]
    n3["build/reports/public/monthly.csv"]
    n4["S3: example-input/ready/ :: public/monthly.csv"]
    n5["Google Drive: monthly.csv"]
    n6["build/reports/internal/notes.txt"]
    n7["S3: example-input/ready/ :: internal/notes.txt"]
    n8["build/reports/index.csv"]
    n9["Google Drive: EXAMPLE_FOLDER_ID :: index.csv"]
    n1 --> n0
    n0 --> n2
    n0 --> n3
    n4 --> n3
    n3 --> n5
    n0 --> n6
    n7 --> n6
    n0 --> n8
    n8 --> n9
```
<!-- diagram:registered-members:end -->

| Resource | Local file under `build/reports/` | Pull from `ready/` | Push to Drive |
| --- | --- | --- | --- |
| `monthly` | `public/monthly.csv` | Yes | Yes |
| `notes` | `internal/notes.txt` | Yes | No |
| `index` | `index.csv` | No | Yes |
| Unregistered file | `debug.log` | No | No |

Inspect a single file and preview both downloads offline.

```bash
uv run --frozen fileroute resolve examples/use-cases/registered-members.yaml --select reports.monthly
uv run --frozen fileroute pull examples/use-cases/registered-members.yaml --select reports --dry-run
```

Both counterparts for `monthly` show `declaredAt: reports` and
`relativePath: public/monthly.csv`. The local prefix `build/reports/` stays
local. Once the report and index exist, preview the two uploads.

```bash
uv run --frozen fileroute push examples/use-cases/registered-members.yaml --select reports --dry-run
```

To publish a generated tracker, index and glossary, use the same pattern
with `sources: {}` on the product catalog. Keep `targets: {}` until the
publication folder is approved. With no eligible destination the push
planner stops. Register each product and preview again after configuration.

## One SharePoint source and two SharePoint targets

Retrieve a report, then publish copies to two SharePoint sites. This is a
supported end-to-end transfer if credentials grant access to all sites.

<!-- example:sharepoint-two-targets:start -->
```yaml
# yaml-language-server: $schema=../../schemas/fileroute-catalog.schema.json
resources:
  monthly-report:
    path: artifacts/monthly-report.csv
    sources:
      reporting_export:
        uri: https://contoso.sharepoint.com/sites/data/Shared%20Documents/monthly-report.csv
    targets:
      published_copy:
        uri: https://contoso.sharepoint.com/sites/reports/Shared%20Documents/monthly-report.csv
      retention_copy:
        uri: https://contoso.sharepoint.com/sites/archive/Shared%20Documents/monthly-report.csv
```
<!-- example:sharepoint-two-targets:end -->

<!-- diagram:sharepoint-two-targets:start -->
```mermaid
flowchart LR
    n0["artifacts/monthly-report.csv"]
    n1["SharePoint: monthly-report.csv"]
    n2["SharePoint: monthly-report.csv"]
    n3["SharePoint: monthly-report.csv"]
    n1 --> n0
    n0 --> n2
    n0 --> n3
```
<!-- diagram:sharepoint-two-targets:end -->

```bash
uv run --frozen fileroute pull examples/use-cases/sharepoint-two-targets.yaml --dry-run
uv run --frozen fileroute pull examples/use-cases/sharepoint-two-targets.yaml
uv run --frozen fileroute push examples/use-cases/sharepoint-two-targets.yaml --dry-run
uv run --frozen fileroute push examples/use-cases/sharepoint-two-targets.yaml
```

## SharePoint source and Google Drive target

Retrieve from SharePoint, then replace an existing Google Drive file by its ID.
To create a new Drive file instead, target its existing folder URL.

<!-- example:sharepoint-google-drive:start -->
```yaml
# yaml-language-server: $schema=../../schemas/fileroute-catalog.schema.json
resources:
  partner-report:
    path: artifacts/partner-report.csv
    sources:
      reporting_export:
        uri: https://contoso.sharepoint.com/sites/data/Shared%20Documents/partner-report.csv
    targets:
      partner_review_copy:
        uri: https://drive.google.com/file/d/GOOGLE_FILE_ID/view
```
<!-- example:sharepoint-google-drive:end -->

<!-- diagram:sharepoint-google-drive:start -->
```mermaid
flowchart LR
    n0["artifacts/partner-report.csv"]
    n1["SharePoint: partner-report.csv"]
    n2["Google Drive: GOOGLE_FILE_ID"]
    n1 --> n0
    n0 --> n2
```
<!-- diagram:sharepoint-google-drive:end -->

## SharePoint source, SharePoint and Google Drive targets

One artifact can declare both destinations. `push` publishes to both when
credentials permit access; it never deletes files outside the descriptor.

<!-- example:sharepoint-mixed-targets:start -->
```yaml
# yaml-language-server: $schema=../../schemas/fileroute-catalog.schema.json
resources:
  partner-report:
    path: artifacts/partner-report.csv
    sources:
      reporting_export:
        uri: https://contoso.sharepoint.com/sites/data/Shared%20Documents/partner-report.csv
    targets:
      published_copy:
        uri: https://contoso.sharepoint.com/sites/reports/Shared%20Documents/partner-report.csv
      partner_review_copy:
        uri: https://drive.google.com/file/d/GOOGLE_FILE_ID/view
```
<!-- example:sharepoint-mixed-targets:end -->

<!-- diagram:sharepoint-mixed-targets:start -->
```mermaid
flowchart LR
    n0["artifacts/partner-report.csv"]
    n1["SharePoint: partner-report.csv"]
    n2["SharePoint: partner-report.csv"]
    n3["Google Drive: GOOGLE_FILE_ID"]
    n1 --> n0
    n0 --> n2
    n0 --> n3
```
<!-- diagram:sharepoint-mixed-targets:end -->

## Local authoring source, three remote targets

Render `docs/guide.qmd` to `docs/_output/guide.docx` with Quarto first.
The local source is provenance; `pull` neither copies nor renders it.

<!-- example:local-three-targets:start -->
```yaml
# yaml-language-server: $schema=../../schemas/fileroute-catalog.schema.json
resources:
  guide:
    path: docs/_output/guide.docx
    sources:
      quarto_draft:
        path: docs/guide.qmd
    targets:
      mirrored_guide_on_spo:
        uri: https://contoso.sharepoint.com/sites/docs/Shared%20Documents/guide.docx
      partner_review_copy:
        uri: https://drive.google.com/file/d/GOOGLE_FILE_ID/view
      archived_guide:
        uri: s3://example-docs/guide.docx
```
<!-- example:local-three-targets:end -->

<!-- diagram:local-three-targets:start -->
```mermaid
flowchart LR
    n0["docs/_output/guide.docx"]
    n1["docs/guide.qmd"]
    n2["SharePoint: guide.docx"]
    n3["Google Drive: GOOGLE_FILE_ID"]
    n4["S3: guide.docx"]
    n1 --> n0
    n0 --> n2
    n0 --> n3
    n0 --> n4
```
<!-- diagram:local-three-targets:end -->

After rendering the document, preview all three destinations with
`uv run --frozen fileroute push examples/use-cases/local-three-targets.yaml --dry-run`.
The SharePoint destination is a file path, the Google Drive ID identifies an
existing file, and the S3 URI gives the exact object key. Configure credentials
with write access to each target before running `push` without `--dry-run`.

## Separate source and target identities

Read SharePoint as `work-reader`, publish to Google Drive as `partner-writer`,
and retrieve another report through the AWS-backed `archive-reader` profile.
Configure these names locally using [Authentication](authentication.md).
The synthetic [profile template](https://github.com/mbkranz/fileroute/blob/main/examples/auth/profiles.yaml)
shows their settings. Each location selects its identity explicitly.

<!-- example:profile-identities:start -->
```yaml
# yaml-language-server: $schema=../../schemas/fileroute-catalog.schema.json
resources:
  partner-report:
    path: artifacts/partner-report.csv
    sources:
      reporting_export:
        uri: https://contoso.sharepoint.com/sites/data/Shared%20Documents/partner-report.csv
        authProfile: work-reader
    targets:
      partner_dropoff:
        uri: https://drive.google.com/drive/folders/GOOGLE_FOLDER_ID
        authProfile: partner-writer
  archive-report:
    path: artifacts/archive-report.csv
    sources:
      archived_report:
        uri: s3://example-reports/monthly/archive-report.csv
        authProfile: archive-reader
```
<!-- example:profile-identities:end -->

<!-- diagram:profile-identities:start -->
```mermaid
flowchart LR
    n0["artifacts/partner-report.csv"]
    n1["SharePoint: partner-report.csv"]
    n2["Google Drive: GOOGLE_FOLDER_ID"]
    n3["artifacts/archive-report.csv"]
    n4["S3: monthly/archive-report.csv"]
    n1 --> n0
    n0 --> n2
    n4 --> n3
```
<!-- diagram:profile-identities:end -->

```bash
uv run --frozen fileroute pull examples/use-cases/profile-identities.yaml --dry-run
uv run --frozen fileroute resolve examples/use-cases/profile-identities.yaml
uv run --frozen fileroute auth login sharepoint --profile work-reader
uv run --frozen fileroute auth login gdrive --profile partner-writer
aws sso login --profile team-dev
uv run --frozen fileroute pull examples/use-cases/profile-identities.yaml
uv run --frozen fileroute push examples/use-cases/profile-identities.yaml --select partner-report
```

The first two commands need no credentials. Replace the synthetic URLs and
configure the profiles before running the online commands. The diagram shows
locations and transfer intent; authentication profiles do not alter file identity.

To regenerate and check these blocks after editing a saved descriptor:

```bash
poe docs-update
poe docs-check
```

See [Transfers](transfers.md) for inheritance and execution details and
[Descriptor diagrams](diagram.md) for SVG, HTML, and Markdown output.

## Discover files and pull a concrete catalog

A single catalog can declare SharePoint, S3 and Google Drive roots. Replace the
example locators and profile names with your own for an online run.
Discovery finds remote files and builds a catalog; it does not download file
contents. Use `pull` to download the files to their catalog paths.

<!-- example:discover:start -->
```yaml
# yaml-language-server: $schema=../../schemas/fileroute-catalog.schema.json
profile: fileroute-catalog
catalogs:
  specifications:
    path: data/specifications
    sources:
      specification_library:
        uri: https://contoso.sharepoint.com/sites/docs/Shared%20Documents/Specs
        resourcePathTemplate: "{survey_id}/{title}-v{revision:d}.docx"
        authProfile: sharepoint-reader
  definitions:
    path: data/definitions
    sources:
      definition_prefix:
        uri: s3://example-survey-source/definitions/
        resourcePathTemplate: "{environment}/{survey_id}/definition_v{revision:d}.json"
        authProfile: s3-reader
  drive_references:
    path: data/references
    sources:
      reference_folder:
        uri: https://drive.google.com/drive/folders/EXAMPLE_FOLDER_ID
        resourcePathTemplate: "{survey_id}/{title}-v{revision:d}.docx"
        authProfile: drive-reader
```
<!-- example:discover:end -->

<!-- diagram:discover:start -->
```mermaid
flowchart LR
    n0["data/specifications"]
    n1["SharePoint: Specs"]
    n2["data/definitions"]
    n3["S3: definitions/"]
    n4["data/references"]
    n5["Google Drive: EXAMPLE_FOLDER_ID"]
    n1 --> n0
    n3 --> n2
    n5 --> n4
```
<!-- diagram:discover:end -->

Preview the roots and templates
offline. Run discovery to save the matches, then preview and run the pull.
Use the same working root for each command.

```bash
uv run --frozen fileroute discover examples/use-cases/discover.yaml --select definitions --dry-run
uv run --frozen fileroute discover examples/use-cases/discover.yaml --select definitions --output reports/definitions.yaml
uv run --frozen fileroute pull reports/definitions.yaml --dry-run
uv run --frozen fileroute pull reports/definitions.yaml
```

The following excerpt shows one S3 match. The output retains the source
prefix as a boundary. Its resource has a concrete binding and a path
relative to `definitions`. The resulting local file is
`data/definitions/dev/2001/definition_v27.json`. Pull reads the object at
that key when the transfer runs.

```yaml
targets: {}
catalogs:
  definitions:
    path: data/definitions
    sources:
      definition_prefix:
        uri: s3://example-survey-source/definitions/
        authProfile: s3-reader
    targets: {}
    resources:
      dev-2001-definition_v27-json:
        path: dev/2001/definition_v27.json
        sources:
          definition_prefix:
            uri: s3://example-survey-source/definitions/dev/2001/definition_v27.json
            serviceType: S3
            serviceId: "example-survey-source:definitions/dev/2001/definition_v27.json"
            locateBy: serviceId
            entityType: File
            path: definitions/dev/2001/definition_v27.json
            bucket: example-survey-source
            authProfile: s3-reader
        pathProperties:
          environment: dev
          survey_id: "2001"
          revision: 27
```

From Python, use the same descriptor operation. If you already own a resolved
folder or prefix item, iterate matches directly.

```python
from pathlib import Path

from fileroute.descriptor import save
from fileroute.discovery import discover_resources

result = discover_resources(Path("examples/use-cases/discover.yaml"), selector="definitions")
save(result, Path("reports/definitions.yaml"))
```

```python
# root_item is a resolved ServiceItem from your provider client.
for match in root_item.iter_file_matches("{environment}/{survey_id}/definition_v{revision:d}.json"):
    print(match.relative_path, match.path_properties)
```

## Select documents for review

A survey team can retrieve known workbooks directly and discover versioned
specifications separately. Keep one catalog per search root. Set
`matchPathSegments: true` on a source when deeper archive folders must be
excluded. The template in `specifications` captures the survey ID, title and
integer revision. First inspect the search, then use the configured reader
to export a separate inventory.

```bash
uv run --frozen fileroute discover examples/use-cases/discover.yaml --select specifications --dry-run
uv run --frozen fileroute discover examples/use-cases/discover.yaml --select specifications --output reports/matches.yaml
```

The following selection keeps one approved survey revision. Filtering the
resource map preserves the catalog folder, item IDs, captured metadata and
authentication profile. The application supplies the approved ID and revision.

```python
from fileroute.descriptor import load, save

matches = load("reports/matches.yaml")
specs = matches.catalogs["specifications"]
chosen = {
    key: item for key, item in specs.resources.items()
    if item.path_properties["survey_id"] == "2001"
    and item.path_properties["revision"] == 27
}
if len(chosen) != 1:
    raise ValueError("Expected one approved specification")
specs.resources = chosen
save(matches, "reports/selected.yaml")
```

Preview with `uv run --frozen fileroute pull reports/selected.yaml --dry-run`.
After acquisition, check the provider revision and sign-off before processing
the Word document. A filename capture alone cannot establish approval or byte
identity. Keep the original document for evidence. Use the
[DOCX review format](processing.md) only for an editable Markdown copy.

## Inspect a nested report

A study can keep reference files and run directories in the catalog as local
metadata and give only the report a remote source. Use
`fileroute resolve catalog.yaml --select study.poc.report` to check the
composed path. For example, a parent directory `projects/study/poc` and
resource path `reports/results.docx` produce
`projects/study/poc/reports/results.docx`. If both a URI and an observed
provider path are present, keep `locateBy: uri` to follow the URI.
Preview that single download with
`fileroute pull catalog.yaml --select study.poc.report --dry-run`.
A sibling run directory with no registered members stays untouched.
