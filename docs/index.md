# Fileroute

Describe local artifacts, their upstream sources, and their publication
destinations in one versioned YAML or JSON descriptor. Fileroute can inspect
that descriptor offline, draw a workflow diagram, pull remote inputs, and push
to supported targets.

Pull from SharePoint, Google Drive, or S3. Push to SharePoint, Google Drive,
or [explicit S3 object keys](transfers.md#s3-publication).
Fileroute supports a [DOCX and Markdown review workflow](processing.md).
Build other derived files in your application before publication.

| Your task | Start here |
| --- | --- |
| Author a catalog or inspect a linked resource | [Paths and selectors](descriptors.md#discover-and-select) |
| Preview a release without uploading extra files | [Registered transfers](use-cases.md#transfer-only-registered-files) |
| Collect selected document revisions | [Discovery and filtering](use-cases.md#select-documents-for-review) |
| Archive approved bytes or retry an interrupted handoff | [Verified handoffs](transfers.md#verified-sharepoint-handoffs) |
| Upgrade automation or editor schemas | [Release notes](release-notes.md#unreleased) |

## Start with a descriptor

For unreleased features use `uv run --frozen fileroute` in the matching checkout.
For a published version, install it in a project with `uv add fileroute`, or run the CLI without adding
a dependency using `uvx fileroute`. The project installation is appropriate
when Python code also imports Fileroute or automation must use a locked version.

```yaml
resources:
  report:
    path: artifacts/report.csv
    sources:
      archived_report:
        uri: s3://my-bucket/exports/report.csv
```

Save this as `config/fileroute.yaml` and preview the transfer:

```bash
uvx fileroute pull config/fileroute.yaml --dry-run
uvx fileroute diagram config/fileroute.yaml
```

These commands do not authenticate. Run `pull` without `--dry-run` when
credentials are configured and you want to download the file. Configure a named
identity with `fileroute auth configure work --provider s3 --aws-profile team-dev`,
then select it with `fileroute pull config/fileroute.yaml --profile work`.
Fileroute reuses the AWS profile; sign in through `aws sso login --profile team-dev`
first when it uses IAM Identity Center. See
[Descriptors](descriptors.md) for paths and references, [Use cases](use-cases.md)
for multi-destination examples, and [Transfers](transfers.md) for the exact
execution rules. The [README](https://github.com/mbkranz/fileroute#readme)
also gives a quick start for GitHub visitors.

## Go further

Find remote files and build a catalog with `fileroute discover`; it does not
download file contents. The
[discovery walkthrough](use-cases.md#discover-files-and-pull-a-concrete-catalog)
shows how to save the matching resources as a catalog and download them with `pull`.

- [Descriptor diagrams](diagram.md): SVG, Mermaid, HTML, Markdown, and graph API.
- [Authentication](authentication.md): SharePoint, Google Drive, and S3 setup.
- [CLI reference](cli.md) and [Python API](api.md): generated from the code.
- [JSON Schemas and editors](schemas.md): field suggestions, validation, and templates.
- [Contributing and releases](contributing.md): development, migration, CI.
