# Give Fileroute source paths and URIs distinct meanings

**Status** Proposed

**Tags** `fileroute` `catalogs` `provenance`

At the Fileroute revision pinned by this project, `Location.path` is required and
can hold either a provider URL or a scoped path. `remotePath` adds a second path
field. Discovery can write a URL into `path` alongside `serviceId`. Give `path`
one meaning for remote sources so operators can read a source's location and
paste a provider link without overloading the same field. [Dependency pin](../../pyproject.toml) · [Project catalog](../../projects/allofus-term-registry/catalog.yaml)

Use `path` for a human-readable path relative to a known bucket, drive, or
folder. Use `uri` for a supported provider locator, such as an `s3://` URI or a
Drive or SharePoint HTTPS link. Keep `serviceId` for the provider's item
identifier in its required scope. Fileroute currently represents S3 IDs as
`bucket:key`, so the ID and URI address the same key. Microsoft Graph item IDs
are scoped to a drive. [AWS CLI S3 URIs](https://docs.aws.amazon.com/cli/latest/reference/s3/) · [Microsoft Graph item references](https://learn.microsoft.com/en-us/graph/api/resources/itemreference?view=graph-rest-1.0)

Require one locator for an ordinary authored source, together with any provider
and scope information it needs. Resolve through the existing `Location` and
provider clients and return verified or reliably derivable fields through the
existing resolution result. A Drive ID can resolve even when the reader cannot
see its ancestors. Drive path lookup must fail on ambiguous names. Generated
discovery output can include observed metadata, with its scope when known.
[Google Drive files](https://developers.google.com/workspace/drive/api/reference/rest/v3/files) · [Shared drive visibility](https://developers.google.com/workspace/drive/api/guides/shared-drives-diffs)

Use `locateBy` to select the authored locator when a source includes several
locators. Lookup by ID tolerates a move or rename where the provider permits
it. If the workflow requires the same ID at a reviewed path, verify both
under the reviewed root and fail if the path cannot be confirmed. Resolving
a path yields an observed ID and preserves the selected locator.
[Source locators](../descriptors.md#source-locators) · [Verified intake specification](../specs/fileroute-source-bindings-and-verified-intake.md#2-keep-the-git-acceptance-check-and-carry-the-full-location)

Evaluate this upstream in Fileroute before migrating project catalogs. Check
read-only resolution and discovery for all three providers, including ID-only
inputs with sufficient scope, a Drive item with an inaccessible parent, and
S3 keys with URI delimiters. Check the existing URL-in-`path` descriptors and
the shared `Location` model's target callers before adopting the new schema.
