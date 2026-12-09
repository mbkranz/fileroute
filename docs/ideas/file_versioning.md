# Optional file versioning with DVC

Status: future enhancement idea; no DVC integration is implemented.

## Motivation

Fileroute could offer opt-in file versioning through a DVC extension that
automatically records a snapshot after each successful pull or push for configured
resources.

The responsibilities are complementary:

- `locateBy` answers **which address should Fileroute use to fetch the file?**
  See [source locators](../descriptors.md#source-locators).
- A DVC snapshot answers **which exact bytes did we fetch or publish?**

Following a file ID or path does not preserve its contents. A snapshot would let
users recover the original bytes even if a Drive file was later edited or replaced.
Fileroute would continue to own remote lookup, transfers, and provenance; DVC would
preserve content versions, with Git recording their history.

## Small first iteration

Start with one explicitly configured resource in a project already using DVC:

1. Perform the normal Fileroute pull or push.
2. After a successful transfer, record the transferred bytes in DVC with
   `dvc add`. Use the downloaded original on pull and the actual uploaded artifact
   on push, rather than assuming the resource's local path contains those bytes.
3. Link the resulting `.dvc` pointer to the Fileroute transfer receipt. Preserve
   the snapshot's content identity so later pointer updates do not make an older
   receipt ambiguous.
4. Let the project's existing Git workflow commit the pointer, receipt, and
   associated DVC tracking changes. Do not automatically create Git commits.
5. If durable shared recovery is required, retain the DVC objects in an explicitly
   configured DVC remote. A committed pointer alone does not preserve the bytes;
   the referenced objects must remain available in a cache or remote.

For the [Word review workflow](../processing.md), distinguish the downloaded DOCX,
local Markdown review, and prepared DOCX publication. Snapshot the exact transferred
DOCX for transfer provenance; tracking the editable review and its required assets
could be a separate project choice.

## Boundaries and questions

- Keep the integration optional, with no change to ordinary pull/push behavior
  when it is disabled. Configuration and packaging remain to be designed.
- Dry runs and failed transfers must not create successful-transfer snapshots.
- Report snapshot failures separately from transfer results. A successful upload
  followed by a DVC failure must not be reported as a fully versioned success or
  automatically retried as another upload.
- Decide how receipts, pointer history, retention, and DVC garbage collection fit
  together before promising long-term recovery.
- Keep DVC remote publication separate from Fileroute target publication; remote
  storage, credentials, and sensitive-file retention need explicit configuration.
- Defer multi-resource orchestration, historical browsing, and automatic restore
  commands until the single-resource workflow proves useful.

## Suggested pilot

The PPSC Word evidence workflow is a candidate once the source locator rollout is
complete. Pilot one resource: pull and snapshot it, change or replace the remote
file, then verify that the receipt and committed pointer history can recover the
original bytes. Also verify that a successful push records the published DOCX,
not merely its Markdown authoring input.

## Reference

- [DVC file tracking: `dvc add`](https://doc.dvc.org/command-reference/add)
