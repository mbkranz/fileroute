# Release notes

## 0.4.0

Catalog and resource paths now compose through their parents, including across
descriptor links. A resource under `path: data` uses `path: report.csv` for
the artifact at `data/report.csv`. Preview conversion of existing descriptors
with `fileroute migrate OLD_DESCRIPTOR NEW_DIRECTORY --dry-run`.
Catalogs accept `basePath` as an input alias and save it as `path`. Migration
preserves the parent-relative paths already in use under `basePath`.

Relative path templates match from the directory of the catalog that declares
them. Typed captures, URI and absolute templates, discovery captures, and
selected writes to the physical descriptor remain supported.
[Descriptor paths and templates](descriptors.md).

## 0.3.0

### Breaking catalog contract

- Catalogs, resources, locations, descriptor links, and discovery observations reject unknown fields. Put custom properties in the optional `meta` object. It accepts nested JSON and is preserved on save. Use `path` for the catalog directory.
- Sources and targets are maps keyed by registered identifiers. Update CLI selectors, JSON consumers, and Python callers to use keys. For example, use `$.resources.guide.targets.mirrored_guide_on_spo` in the CLI or `catalog.resources["guide"].targets["mirrored_guide_on_spo"]` in Python. Selected resolution reports `effectiveTargets` as a map.
- Source URLs now use `uri`. Use `path` for a scoped or local path and `serviceId` for a provider ID. With multiple locators, `locateBy` selects the authoritative one. Migration preserves the effective address of 0.2.6 sources.
- Omitted or null targets inherit the nearest catalog's targets. An empty target map opts out. An explicit child map replaces inherited targets. Pull still requires one source for each selected artifact it retrieves.

Preview conversion with `fileroute migrate OLD_DESCRIPTOR NEW_DIRECTORY --dry-run`.
Review any metadata conflicts and give ambiguous locations distinct `name`
fields, then rerun without `--dry-run` to write the converted graph. The output
uses a new directory. Point editor integrations at the schema that matches the
installed Fileroute version. [Migration guide](descriptors.md#migrate-the-old-format).


### Publication

Push prepares every payload before uploading. Each receipt records the SHA-256 of
the staged bytes. Use `--run-dir` to retain the prepared files and receipts. A
lost upload response leaves that entry’s outcome unknown and preserves earlier
completed receipts. S3 accepts explicit object targets and preserves literal key
characters such as `%20`.
