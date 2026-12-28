# Python API

Auto-generated from source signatures and docstrings.

## `fileroute.clients`

### Functions

- `def client_class_for(service_type: ServiceType) -> type[Client]`
  - Select a client class without constructing it or authenticating.
- `def managed_clients(*, preflight: Iterable[tuple[type[BaseClient], str | None]] = (), validate_profile: ProfileValidator | None = None) -> Generator[ClientResolver, None, None]`
  - Preflight requested clients, then share one per class and profile until exit.

### Classes

#### `ClientResolver`
- Return a borrowed client of the requested class for the active context.


## `fileroute.clients.sharepointrest`

### Functions

- `def resource_version(entity: dict) -> str | None`
- `def is_computed_title_alias(field: dict) -> bool`
- `def sign_in(target: SharePointTarget, browser: str, *, wait_for_user: Callable[[], None])`
- `def check_site(page, target: SharePointTarget) -> None`
- `def open_library_settings(page, target: SharePointTarget, library: str) -> None`
  - Open settings for a verified list or library ID on the signed-in site.

### Classes

#### `SharePointRest`
- Borrow a signed-in page for same-origin REST metadata operations.
- Methods:
  - `def request(self, path: str) -> dict`
  - `def create(self, path: str, payload: dict) -> str`
  - `def delete(self, path: str, *, etag: str | None) -> None`
  - `def merge(self, path: str, payload: dict, *, etag: str | None) -> str | None`
  - `def write_form_setting(self, path: str, payload: dict, *, fields: str, expected: dict) -> None`
    - Recheck one explicitly approved form setting and retain any observed tag.
  - `def post(self, path: str, payload: dict, *, etag: str | None = None) -> str | None`
  - `def collection(self, path: str) -> list[dict]`
  - `def resolve(self, path: str, base_type: int) -> str`
  - `def lookup(self, path: str, base_type: int) -> str | None`
  - `def check_creation_title(self, path: str, base_type: int, *, replacing: str | None = None) -> None`
  - `def list_body(path: str, base_type: int) -> dict`
    - Use the configured path leaf for the list or library name.
  - `def create_list(self, path: str, base_type: int, *, record: Callable[[str], None] | None = None) -> str`
  - `def checked_version(self, entity: dict, endpoint: str, fields: str) -> str | None`
    - Require a resource tag and reject endpoints ignoring conditional reads.

#### `SharePointTarget`
- Fields:
  - `origin: str`
  - `site: str`
  - `list_path: str`
  - `library_path: str`
- Methods:
  - `def list_uri(self) -> str`
    - Canonical list address under the verified tenant.
  - `def from_urls(cls, list_uri: str, library_uri: str)`
    - Bind a list and lookup library (or its child folder) to one HTTPS site.

#### `SharePointConflict`
- Configuration changed or the requested target is unsafe.

#### `SharePointUnconfirmed`
- Verify the resource before any subsequent write.

#### `SharePointRejected`
- The server rejected a metadata write.


## `fileroute.clients.listform`

### Functions

- `def field_xml(column: Column, library: str) -> str`

### Classes

#### `Column`
- Fields:
  - `name: str`
  - `kind: str`
  - `help: str`
  - `required: bool`
  - `choices: tuple[str, ...]`
  - `max_length: int | None`
  - `builtin_title: bool`
  - `hidden_input: bool`
  - `minimum: int | None`
  - `decimals: int | None`
  - `indexed: bool`
  - `default: str | None`
- Methods:
  - `def creation_body(self, library: str) -> dict`
    - Use identical XML and field options for preview and creation.

#### `ListForm`
- Bind list reconciliation to one borrowed session and the requested field contract.
- Fields:
  - `client: SharePointRest`
  - `columns: tuple[Column, ...]`
  - `choice: str`
  - `layout: Callable[[str], dict]`
  - `lookup_list: UUID | None`
- Methods:
  - `def create_list(self, *, record: Callable[[str], None]) -> str`
    - Allocate only the blank list under this session's validated site and record its ID.
  - `def provision(self, *, record: Callable[[str], None]) -> str`
    - Create and verify one new list. Reconcile an ambiguous edit without replay.
  - `def plan(self, list_id: str | None = None, library: str | None = None) -> ListFormPlan`
  - `def apply(self, plan: ListFormPlan, *, allow_unversioned: bool = False)`
    - Recheck the preview. Opt in only after reviewing its unversioned settings.
  - `def verify(self, plan: ListFormPlan, *, published: bool)`

#### `ListFormPlan`
- Fields:
  - `list_id: str`
  - `library_id: str`
  - `content_type: str`
  - `columns: list[Change]`
  - `previous: dict`
  - `layout: dict`
  - `baseline: tuple`
  - `layout_etag: str | None`
- Methods:
  - `def unversioned(self) -> list[str]`
  - `def require_versions(self) -> None`
  - `def summary(self)`


## `fileroute.clients.googleforms`

### Classes

#### `GoogleForms`
- Use caller-supplied eligible choices per branch for one lookup question.
- Fields:
  - `lookup: str`
  - `choices: dict[str, list[str]]`
- Methods:
  - `def destination(target: Location) -> tuple[dict, str]`
    - Validate and return the authored Drive scope and relative form path.
  - `def check_destination(drive: GoogleDriveClient, target: Location) -> str`
    - Return the verified parent ID using a borrowed Drive client.
  - `def verify(self, client: GoogleDriveClient, schema: FormSchema, target: Location, *, published: bool = False) -> str`
    - Check placement, routing, verified collection and the expected state.
  - `def publish(self, client: GoogleDriveClient, schema: FormSchema, target: Location) -> str`
    - Open a verified bound draft once. Reconcile an uncertain write by reading.
  - `def responses(self, client: GoogleDriveClient, schema: FormSchema, target: Location, *, response_id: str | None = None) -> list[dict]`
    - Read one response or all pages from an open form, checking for drift.
  - `def create(self, client: GoogleDriveClient, schema: FormSchema, target: Location, *, record: Callable[[str], None]) -> str`
    - Create an unbound draft, checkpoint its ID, place and verify it once.
  - `def plan(self, schema: FormSchema, target: Location) -> dict`
    - Create sections first, then insert the routing question at index zero.


## `fileroute.clients.sharepointforms`

### Classes

#### `SharePointForms`
- Reuse the built-in Title and bind one lookup to a same-site list GUID.
- Fields:
  - `title_field: str`
  - `lookup: str`
  - `lookup_list: UUID | None`
- Methods:
  - `def create(self, client: SharePointRest, schema: FormSchema, target: Location, *, record: Callable[[str], None]) -> str`
    - Allocate and configure an unbound list on a borrowed REST session.
  - `def verify(self, client: SharePointRest, schema: FormSchema, target: Location) -> str`
    - Check a bound list, lookup, columns and layout without writing.
  - `def setup(self, client: SharePointRest, schema: FormSchema, *, extra: tuple[Column, ...] = (), layout: Callable[[str], dict] | None = None) -> ListForm`
    - Prepare a reviewable diff for existing list fields and the default item layout.
  - `def columns(self, schema: FormSchema) -> tuple[Column, ...]`
    - Map the respondent schema to field definitions shared by creation and repair.
  - `def plan(self, schema: FormSchema, target: Location) -> dict`
    - Preview creation without opening a browser. The URL names the list.


## `fileroute.forms`

### Functions

- `def form_source(catalog: Catalog, selector: str, *, root: Path) -> tuple[FormSchema, dict[str, Location]]`
  - Read the selected respondent schema and its explicit authored destinations.
- `def plan_forms(catalog: Catalog, selector: str, *, root: Path, providers: Mapping[ServiceType, FormPlanner]) -> dict[str, dict]`
  - Render all explicit targets without provider I/O.

### Classes

#### `FormCreationUnconfirmed`
- Reconcile the recorded ID before retrying. Never infer ownership by name.

#### `FormPlanner`
- Render a provider preview without credentials or a transport.
- Methods:
  - `def plan(self, schema: FormSchema, target: Location) -> dict`
    - Return provider payloads and the bindings needed for readback.

#### `FormSchema`
- Closed string variants. Omitted properties are forbidden on that path.
- Fields:
  - `title: str`
  - `discriminator: dict[Literal['propertyName'], str]`
  - `oneOf: list[_Variant]`
- Methods:
  - `def branches(self) -> dict[str, _Variant]`
    - Index the input by discriminator value, rejecting ambiguous paths.


## `fileroute.tabular`

### Constants

- `Cell = str | int | float | bool | None`
- `Row = tuple[Cell, ...]`
- `Grid = tuple[Row, ...]`

### Functions

- `def table_from_grid(grid: Grid, *, header_row: int = 1) -> Table`
  - Use the one-based header within a range, retaining every subsequent row.
- `def select(table: Table, columns: Sequence[str]) -> Table`
  - Project exact column names in the requested order.
- `def filter_rows(table: Table, predicate: Callable[[Mapping[str, Cell]], bool]) -> Table`
  - Apply a local predicate to each read-only record, preserving order and duplicates.
- `def where_eq(table: Table, column: str, value: Cell) -> Table`
  - Match scalar values, keeping booleans distinct from numeric zero and one.
- `def slice_rows(table: Table, *, offset: int = 0, limit: int | None = None) -> Table`
  - Return a zero-based window without changing the schema.

### Classes

#### `Table`
- Immutable scalar rows with unique, ordered, case-sensitive labels.
- Fields:
  - `columns: tuple[str, ...]`
  - `rows: Grid`

#### `TabularReader`
- A single bound worksheet. Addresses are local, bounded A1 rectangles.
- Methods:
  - `def read_range(self, address: str) -> Grid`
    - Return row-major computed values with blanks padded to the requested size.

#### `Tabular`
- Writable worksheet with positional updates and no record version checks.
- Methods:
  - `def write_range(self, address: str, values: Grid) -> None`
    - Write an exact rectangle, skipping None cells. Reconcile uncertain writes.


## `fileroute.clients.googlesheets`

### Classes

#### `GoogleSheetsClient`
- Borrow the authenticated HTTP operation from GoogleDriveClient.sheets.
- Methods:
  - `def worksheet(self, spreadsheet_id: str, sheet_id: int, *, max_cells: int = DEFAULT_MAX_CELLS) -> 'GoogleWorksheet'`
    - Bind the spreadsheet ID and numeric tab ID (gid), including zero.
  - `def get(self, spreadsheet_id: str, *, fields: str, ranges: tuple[str, ...] = (), include_grid_data: bool = False) -> dict`
    - Read only the named spreadsheet fields; grid data only for explicit ranges.
  - `def batch_update(self, spreadsheet_id: str, requests: list[dict]) -> dict`
    - Send one atomic batch once. Reconcile WorksheetWriteUnconfirmed by reading.
  - `def create(self, title: str, sheet_titles: tuple[str, ...] = ()) -> dict`
    - Create one spreadsheet once. Never retried: a retry could create a second file.

#### `GoogleWorksheet`
- A tab bound by identity even when a user changes its title.
- Fields:
  - `spreadsheet_id: str`
  - `sheet_id: int`
  - `max_cells: int`
- Methods:
  - `def read_literal_grid(self, address: str, *, title: str, companion: tuple[int, str] | None = None) -> Grid`
    - Read a dedicated, visible, text-only sheet of exactly the specified shape.
  - `def replace_grid(self, address: str, values: Grid) -> None`
    - Atomically replace a managed text rectangle, clearing None and trailing rows.
  - `def refresh_literal_grid(self, address: str, values: Grid, *, title: str, confirm: Callable[[], None], companion: tuple[int, str] | None = None) -> bool`
    - Refresh an exclusively managed text grid and verify all values and blanks.
  - `def read_range(self, address: str) -> Grid`
    - Read unformatted values with date serials and pad omitted trailing cells.
  - `def write_range(self, address: str, values: Grid) -> None`
    - Write RAW literals using one GridRange. None skips a cell.


## `fileroute.clients.graphexcel`

### Classes

#### `GraphExcelClient`
- Borrow the authenticated Graph operation from SharePointClient.excel.
- Methods:
  - `def worksheet(self, drive_id: str, item_id: str, worksheet_id: str, *, max_cells: int = DEFAULT_MAX_CELLS) -> 'ExcelWorksheet'`
    - Bind a drive, workbook item and worksheet ID without downloading the file.

#### `ExcelWorksheet`
- A worksheet bound to one workbook item. Workbook edits are positional.
- Fields:
  - `drive_id: str`
  - `item_id: str`
  - `worksheet_id: str`
  - `max_cells: int`
- Methods:
  - `def read_range(self, address: str) -> Grid`
    - Read calculated values, mapping Excel Empty to None and retaining error strings.
  - `def write_range(self, address: str, values: Grid) -> None`
    - Patch only values. Reject formula-like strings and implicit clearing.


## `fileroute.conversion`

### Functions

- `def records_to_table(records: Sequence[Mapping[str, Cell]], *, columns: Sequence[str]) -> Table`
  - Require exact fields and preserve explicit column order even without records.
- `def table_to_records(table: Table) -> list[dict[str, Cell]]`
  - Return independent field dictionaries in row order.
- `def docx_to_markdown(request: DocxToMarkdownRequest) -> ConversionResult`
  - Import comments, named styles, media, and source evidence into review-v1.
- `def markdown_to_docx(request: MarkdownToDocxRequest) -> ConversionResult`
  - Export review-v1 with native Word comments and the retained named styles.

### Classes

#### `DocxToMarkdownRequest`
- Import a local DOCX into a review-profile Markdown file and retained assets.
- Fields:
  - `source: Path`
  - `output: Path`
  - `timeout_seconds: float`

#### `MarkdownToDocxRequest`
- Export a review-profile Markdown document using its pinned style reference.
- Fields:
  - `source: Path`
  - `output: Path`
  - `timeout_seconds: float`

#### `ConversionResult`
- Actual local output and integrity evidence, independent of publication.
- Fields:
  - `source: Path`
  - `output: Path`
  - `source_sha256: str`
  - `output_sha256: str`
  - `assets: Path | None`
  - `unsupported: list[str]`

#### `ReviewProfile`
- The review-v1 YAML header; assets are relative to the Markdown's directory.
- Fields:
  - `docx_profile: Literal['fileroute-review-v1']`
  - `schema_version: Literal[1]`
  - `source: RetainedFile`
  - `reference_docx: RetainedFile`
  - `converter: str`
  - `styles: dict[str, str]`
  - `comments: dict[str, ReviewComment]`
  - `assets: dict[str, str]`
  - `unsupported: list[str]`
  - `properties: dict[str, JsonValue]`
- Methods:
  - `def comment_ids(cls, value: dict[str, ReviewComment]) -> dict[str, ReviewComment]`
  - `def asset_files(cls, value: dict[str, str]) -> dict[str, str]`

#### `ReviewComment`
- Comment Markdown and original reviewer attributes, keyed by stable body ID.
- Fields:
  - `text: str`
  - `author: str`
  - `date: str | None`
  - `initials: str | None`

#### `RetainedFile`
- An unmodified local input, identified by a relative path and SHA-256.
- Fields:
  - `path: str`
  - `sha256: str`
- Methods:
  - `def relative_path(cls, value: str) -> str`


## `fileroute.acquisition`

### Functions

- `def discovered_drive_file(row: DiscoveryObservation) -> googledrive.SourceObservation`
  - Read a positive Drive listing observation without another API call.
- `def acquire_verified(client: googledrive.GoogleDriveClient, expected: googledrive.SourceObservation, destination: Path, *, export_mime: str | None = None) -> VerifiedReceipt`
  - Stage raw media or explicit native export and promote only after a second stable observation.
- `def plan_incremental_pull(observations: list[DiscoveryObservation], *, verified: tuple[VerifiedContent, ...] = (), export_mime: str | None = None) -> list[PullDecision]`
  - Plan selected observations. Callers supply receipts only after verifying their raw artifact or durable pointer.

### Classes

#### `VerifiedReceipt`
- A completed Drive acquisition, its exact local output and verification time.
- Fields:
  - `source: googledrive.SourceObservation`
  - `raw: Path`
  - `sha256: str`
  - `export_mime: str | None`
  - `observed_at: datetime`

#### `VerifiedContent`
- Identity of previously verified raw bytes in a caller-verified durable store.
- Fields:
  - `service_type: ServiceType`
  - `service_id: str`
  - `drive_id: str | None`
  - `version: str`
  - `mime_type: str`
  - `export_mime: str | None`
  - `raw: Path | None`
  - `sha256: str`

#### `PullDecision`
- Fields:
  - `observation: DiscoveryObservation`
  - `action: Literal['acquire', 'reuse', 'unavailable']`


## `fileroute.discovery`

### Constants

- `DiscoveryStatus = Literal['new', 'changed', 'renamed', 'moved', 'missing_from_scope', 'unchanged', 'unknown']`

### Functions

- `def discover_resources(descriptor: Path, *, root: Path | None = None, selector: str | None = None, profile: str | None = None) -> Catalog`
  - Find remote files and build a catalog without downloading file contents.
- `def match_source_path(location: Location, relative_path: str) -> dict[str, Any] | None`
  - Apply the catalog source template to an exact ID's verified root-relative path.
- `def reconcile_discovery(request: ReconcileDiscoveryRequest) -> DiscoveryResult`
  - Preserve registered identity and authored resource metadata while updating observations.
- `def discover_report(descriptor: Path, *, root: Path | None = None, selector: str | None = None, profile: str | None = None, previous: DiscoveryInventory | None = None, client: BaseClient | None = None) -> DiscoveryResult`
  - Acquire remote metadata and propose stable-identity catalog reconciliation.

### Classes

#### `DiscoveryInventory`
- Positive observations from the last complete scan, keyed by provider identity on comparison.
- Fields:
  - `roots: dict[str, str]`
  - `files: list[DiscoveryObservation]`

#### `DiscoveryRequest`
- Metadata inventory request; no downloads or descriptor writes are implied.
- Fields:
  - `descriptor: Path`
  - `root: Path | None`
  - `selector: str | None`
  - `profile: str | None`

#### `DiscoveryScan`
- One scope's observed files; incomplete inventory cannot establish absence.
- Fields:
  - `scope: str`
  - `resources: dict[str, Resource]`
  - `complete: bool`
  - `error: str | None`
  - `root: Location | None`

#### `DiscoveryObservation`
- Fields:
  - `resource: str`
  - `scope: str`
  - `service_type: ServiceType | None`
  - `service_id: str | None`
  - `drive_id: str | None`
  - `local_path: str | None`
  - `observed: bool`
  - `statuses: list[DiscoveryStatus]`
  - `path_properties: dict[str, Any]`
  - `metadata: dict[str, Any]`
  - `error: str | None`

#### `ReconcileDiscoveryRequest`
- Reconcile an expanded catalog against previously acquired metadata.
- Fields:
  - `catalog: Catalog`
  - `scans: list[DiscoveryScan]`
  - `descriptor: Path`
  - `root: Path`

#### `DiscoveryResult`
- Reviewable proposal; only callers explicitly requesting writes persist it.
- Fields:
  - `catalog: Catalog`
  - `observations: list[DiscoveryObservation]`
  - `complete: bool`
  - `errors: list[str]`
  - `writes: dict[Path, Catalog]`
  - `inventory: DiscoveryInventory | None`
- Methods:
  - `def as_dict(self) -> dict[str, Any]`
    - JSON-ready report, with proposed owner filenames and catalog metadata.


## `fileroute.clients.base`

### Classes

#### `BaseClient`
- Contract for catalog providers. Native conditional writes stay provider-specific.
- Fields:
  - `service_type: ClassVar[ServiceType]`
  - `export_formats: ClassVar[Mapping[str, str]]`
- Methods:
  - `def close(self) -> None`
    - Release owned transport resources; providers without any need no action.
  - `def open(cls, profile: str | None = None, *, interactive: bool = False, config_path: Path | None = None, validate_profile: ProfileValidator | None = None) -> Self`
    - Open an owned client. Only an explicit profile may use a config path.
  - `def get_by_url(self, url: str) -> ServiceItem`
  - `def recognizes_url(cls, url: str) -> bool`
  - `def parse_location(cls, location: 'Location', *, source: bool = False) -> 'ResolvedLocation'`
  - `def get_item(self, location: 'Location') -> ServiceItem`
  - `def resolve_location(self, location: 'Location') -> 'ResolvedLocation'`


## `fileroute.transfer`

### Constants

- `DocumentConversion = Literal['docx-to-md', 'md-to-docx']`

### Functions

- `def plan_pull(descriptor: Path | Catalog, *, root: Path | None = None, selector: str | None = None, recursive: bool = False) -> tuple[PullEntry, ...]`
  - Plan remote sources to local paths, offline.
- `def plan_push(descriptor: Path | Catalog, *, root: Path | None = None, selector: str | None = None, recursive: bool = False) -> tuple[PushEntry, ...]`
  - Publish path to targets, never sources; validate everything before auth.
- `def pull(entries: tuple[PullEntry, ...], *, profile: str | None = None, run_dir: Path | None = None, write: bool = False) -> tuple[PullReceipt, ...]`
  - Download planned files after resolving paths and selected credentials.
- `def push(files: tuple[PushEntry, ...], *, profile: str | None = None, run_dir: Path | None = None, get_client: ClientResolver | None = None) -> tuple[PushReceipt, ...]`
  - Publish a plan using location profiles ahead of the run's default.

### Classes

#### `PullEntry`
- Fields:
  - `local: Path`
  - `remote: str`
  - `service_type: ServiceType`
  - `directory: bool`
  - `location: Location | None`
  - `root: Path | None`
  - `resource: str | None`
  - `conversion: DocumentConversion | None`
  - `origin_descriptor: Path | None`
  - `source_pointer: str | None`
  - `reference_chain: tuple[Path, ...]`
  - `route: Counterpart | None`

#### `PullReceipt`
- Observed input and output of one pull; absent metadata stays unknown.
- Fields:
  - `resource: str | None`
  - `outcome: Literal['complete', 'failed']`
  - `stage: str`
  - `source_url: str | None`
  - `source_id: str | None`
  - `source_version: str | None`
  - `source_sha256: str | None`
  - `raw_source: Path | None`
  - `output: Path`
  - `output_sha256: str | None`
  - `error: str | None`
  - `report: Path | None`
  - `conversion: DocumentConversion | None`
  - `unsupported: tuple[str, ...]`
  - `source_path: str | None`
  - `source_scope: dict[str, str]`
  - `completed_at: str | None`
  - `metadata_written: bool`
  - `metadata_error: str | None`

#### `PushEntry`
- Immutable upload route and local input path. Replan to change the target.
- Fields:
  - `local: Path`
  - `route: Counterpart`
  - `relative: Path | None`
  - `resource: str | None`
  - `conversion: DocumentConversion | None`
- Methods:
  - `def location(self) -> Location`
  - `def service_type(self) -> ServiceType`
  - `def destination(self) -> str`

#### `PushReceipt`
- One independently prepared publication and its truthful effect status.
- Fields:
  - `resource: str | None`
  - `outcome: Literal['prepared', 'complete', 'failed', 'unknown']`
  - `stage: str`
  - `input: Path`
  - `input_sha256: str | None`
  - `output: Path`
  - `output_sha256: str | None`
  - `destination: str`
  - `error: str | None`
  - `report: Path | None`
  - `conversion: DocumentConversion | None`


## `fileroute.descriptor`

### Functions

- `def load(path: Path | str, *, resolve_references: bool = False) -> Catalog`
  - Load keyed YAML/JSON; optionally expand links with per-entry provenance.
- `def save(catalog: Catalog, path: Path | str) -> None`
  - Atomically save canonical metadata, including authored defaults/extensions.
- `def walk(catalog: Catalog, *, include_self: bool = False) -> Iterator[EntityPath]`
  - Walk keyed metadata without I/O, retaining origins from load().
- `def counterparts(catalog: Catalog, row: EntityPath, direction: Literal['pull', 'push']) -> dict[str, Counterpart]`
  - Resolve named membership for one row, retaining enclosing scopes across opt-outs.
- `def find(catalog: Catalog, name: str, *, kind: type[Catalog] | type[Resource] | type[Location] | None = None) -> Catalog | Resource | CatalogLink | Location`
  - Find one registered name, JSON Pointer, or exact JSONPath (optional $).
- `def resolve(catalog: Catalog, *, direction: Literal['pull', 'push'] | None = None, online: bool = False, profile: str | None = None) -> Catalog`
  - Return resolved metadata without mutating the input or authored paths.
- `def select(catalog: Catalog, selector: str) -> Selection`
  - Select a node with origin and inherited target context; never perform I/O.
- `def resolve_selection(path: Path | str, selector: str, *, online: bool = False, write: bool = False, profile: str | None = None) -> Selection`
  - Resolve one selected scope; optional writes affect its origin file only.
- `def local_path(path: str, root: Path, *, reject_symlinks: bool = False) -> Path`
  - Resolve a local artifact inside root; never accept URLs or escapes.

### Classes

#### `Counterpart`
- An authored location, its scope and its parsed address for offline planning.
- Fields:
  - `location: Location`
  - `owner: str`
  - `relative: str | None`
  - `boundaries: tuple[Location, ...]`
  - `address: Location | None`
- Methods:
  - `def as_dict(self) -> dict`

#### `EntityPath`
- Registered identity and editable physical origin of an expanded entry.
- Fields:
  - `name_path: str`
  - `model: Catalog | Resource | CatalogLink`
  - `json_pointer: str`
  - `origin_descriptor: Path | None`
  - `origin_pointer: str`
  - `reference_chain: tuple[Path, ...]`
  - `effective_path: str | None`
- Methods:
  - `def name(self) -> str | None`
  - `def json_path(self) -> str`
  - `def entity_type(self) -> str`

#### `Selection`
- One selected entity/location and its physical source address.
- Fields:
  - `model: Catalog | Resource | CatalogLink | Location`
  - `entry: EntityPath`
  - `origin_pointer: str`
  - `effective_targets: dict[str, Location]`
  - `requested_selector: str`
  - `sources: dict[str, Counterpart]`
  - `targets: dict[str, Counterpart]`
- Methods:
  - `def effective_path(self) -> str | None`
    - Composed artifact path, including the selected entry's catalog ancestors.
  - `def as_dict(self) -> dict`


## `fileroute.resolution`

### Functions

- `def resolve_path_properties(catalog: Catalog) -> None`
  - Derive resource metadata in place without I/O or changing authored paths.
- `def parse_location(location: Location, *, required: bool = False) -> Location`
  - Parse a target address without constructing clients or authenticating.
- `def target_address(target: Location) -> Location`
  - Resolve only the authored binding into a private provider execution address.
- `def resolve_online(location: Location, client: BaseClient) -> Location`
  - Verify a target's metadata without transfer side effects.
- `def check_source_boundaries(client: BaseClient, item: ServiceItem, boundaries: tuple[Location, ...]) -> None`
- `def lookup_item(client: BaseClient, location: Location) -> ServiceItem`
  - Read the item using the selected source locator.
- `def relative_path(path: str) -> str`
  - Normalize a remote path without changing the authored locator.

### Classes

#### `ResolvedLocation`
- Fields:
  - `service_type: ServiceType`
  - `remote_path: str | None`
  - `service_id: str | None`
  - `entity_type: str | None`
  - `context: dict[str, str]`
  - `uri: str | None`
- Methods:
  - `def from_location(cls, location: Location) -> 'ResolvedLocation'`
  - `def apply(self, location: Location) -> None`
    - Merge known fields, rejecting contradictory authored metadata.


## `fileroute.migration`

### Functions

- `def migrate(path: Path | str, output: Path | str, *, dry_run: bool = False, input_paths: str | None = None) -> list[dict[str, Any]]`
  - Convert legacy locators, location lists, custom metadata and links atomically.


## `fileroute.exceptions`

### Classes

#### `WriteUnconfirmed`
- A write may have taken effect. Reconcile known identity before any retry.

#### `WorksheetWriteUnconfirmed`
- A range write may have succeeded. Inspect the target before any retry.

#### `AmbiguousPathError`
- Raised when a path segment matches more than one remote item.

#### `GoogleApiError`
- Base exception for Google API failures.

#### `GoogleAuthError`
- Raised when Google credentials cannot be acquired or refreshed.

#### `GoogleDriveError`
- Raised when a Google Drive request fails.

#### `GoogleRefreshError`
- Raised when Google credentials cannot be refreshed.

#### `GraphApiDriveError`

#### `GraphApiError`
- Base exception for Microsoft Graph failures.

#### `GraphApiSiteError`

#### `GraphAuthError`

#### `RemoteApiError`
- Shared HTTP metadata for provider-specific exceptions.

#### `SharePointWriteUnconfirmed`
- A possibly applied write could not be verified at the exact destination.


## `fileroute.diagram`

### Functions

- `def build_graph(catalog: Catalog) -> DescriptorGraph`
  - Project descriptor sources, artifacts, inherited targets, and nesting.
- `def load_graph(path: Path | str) -> DescriptorGraph`
  - Load references, resolve provider metadata offline, and build a graph.
- `def render_svg(graph: DescriptorGraph, output: Path | str) -> Path`
  - Render a compact left-to-right SVG with no optional runtime dependency.
- `def render_mermaid(graph: DescriptorGraph, output: Path | str) -> Path`
  - Write Mermaid flowchart source from the same resolved descriptor graph.

### Classes

#### `DescriptorGraph`
- Provider-independent graph derived from one resolved descriptor.
- Fields:
  - `nodes: tuple[DiagramNode, ...]`
  - `edges: tuple[DiagramEdge, ...]`

#### `DiagramEdge`
- A semantic relationship between two descriptor nodes.
- Fields:
  - `source: str`
  - `target: str`
  - `kind: str`
  - `inherited_from: str | None`

#### `DiagramNode`
- One artifact, source, target, or unresolved catalog reference.
- Fields:
  - `key: str`
  - `label: str`
  - `kind: str`
  - `path: str | None`
  - `service_type: ServiceType | None`
  - `entity_type: str | None`
  - `anchor: str`
  - `metadata: dict[str, Any]`
  - `uri: str | None`


## `fileroute.diagram_reports`

### Functions

- `def render_html(graph: DescriptorGraph, output: Path | str, *, detail: Detail = 'summary') -> Path`
  - Write a self-contained searchable SVG and metadata inspector, usable offline.
- `def render_markdown(graph: DescriptorGraph, output: Path | str, *, detail: Detail = 'summary') -> Path`
  - Write a file dictionary and companion SVG; dictionary anchors are portable.


## `fileroute.models`

### Constants

- `CATALOG_PROFILE = 'fileroute-catalog'`
- `EntityTypeValue = Annotated[str, BeforeValidator(normalize_entity_type)]`

### Functions

- `def validate_name(name: object) -> str`
  - Registered names are stable map keys; titles hold display text.
- `def normalize_entity_type(value: str | None) -> str | None`
  - Normalize OpenMetadata-style drive/storage entity names.

### Classes

#### `ServiceType`

#### `Catalog`
- Keyed resources and catalogs with parent-relative artifact paths.
- Fields:
  - `path: str | None`
  - `schema_uri: str | None`
  - `resource_path_template: str | None`
  - `profile: str`
  - `resources: dict[str, Resource]`
  - `catalogs: dict[str, Catalog | CatalogLink]`

#### `Resource`
- A materialized artifact and its provenance/publication locations.
- Fields:
  - `path: str`
  - `format: str | None`
  - `path_properties: dict[str, Any]`

#### `Location`
- Upstream input or downstream destination, with optional provider metadata.
- Fields:
  - `path: str | None`
  - `uri: str | None`
  - `format: str | None`
  - `service_type: ServiceTypeField | None`
  - `resource_path_template: str | None`
  - `match_path_segments: bool`
  - `auth_profile: str | None`
  - `service_id: str | None`
  - `locate_by: LocatorField | None`
  - `entity_type: EntityTypeValue | None`
  - `remote_path: str | None`
  - `site: str | None`
  - `site_id: str | None`
  - `drive: str | None`
  - `drive_id: str | None`
  - `root_id: str | None`
  - `bucket: str | None`
  - `discovery: _DiscoveryMetadata | None`
  - `last_pull_date_time: AwareDatetime | None`
- Methods:
  - `def source_locator(self) -> tuple[LocatorField, str]`
    - Return the sole authoritative locator, without provider I/O.
  - `def target_path(self) -> str`
    - Return the required target address.

#### `CatalogLink`
- Link to a local catalog document, relative to its containing file.
- Fields:
  - `descriptor: str`


## `fileroute.item`

### Classes

#### `FileMatch`
- A file, its POSIX path below the searched root, and named captures.
- Fields:
  - `item: ServiceItem`
  - `relative_path: str`
  - `path_properties: dict[str, Any]`

#### `ServiceItem`
- Base interface for files and directories in a remote service.
- Methods:
  - `def id(self) -> str`
  - `def name(self) -> str`
  - `def path(self) -> str`
  - `def service_type(self) -> ServiceType`
  - `def source_url(self) -> str`
  - `def is_directory(self) -> bool`
  - `def refresh(self, *, include_children: bool = True) -> 'ServiceItem'`
    - Refresh this runtime item from its backing service.
  - `def children(self) -> list['ServiceItem']`
    - Direct child items for directories; always empty for files.
  - `def parent_id(self) -> str | None`
    - Best-known parent identifier for this item, when available.
  - `def parent(self) -> ServiceItem | None`
    - Best-known parent item from the active traversal snapshot.
  - `def drive_id(self) -> str | None`
    - Provider namespace, when present.
  - `def version(self) -> str | None`
    - Observed change token. Historical version IDs are provider-specific.
  - `def require_descendant_of(self, root: ServiceItem) -> None`
    - Prove the live parent chain including the collection itself.
  - `def check_discovery_root(self) -> None`
    - Enforce native restrictions before listing a collection.
  - `def include_child(self, child: ServiceItem) -> bool`
    - Exclude provider aliases and reject invalid hierarchy edges.
  - `def get_path(self, relative_path: str | Path) -> 'ServiceItem'`
    - Resolve a descendant item by traversing child names in *relative_path*.
  - `def iter_items(self, *, recursive: bool = True) -> Iterator['ServiceItem']`
    - Yield child files and directories in deterministic path order.
  - `def iter_files(self, *, recursive: bool = True) -> Iterator['ServiceItem']`
    - Yield file descendants, excluding directories and the starting item.
  - `def iter_file_matches(self, resource_path_template: str) -> Iterator[FileMatch]`
    - Match files below this folder or prefix using a source-relative template.
  - `def download(self, target: Path | str) -> None`
    - Download this item to *target*.
  - `def source_metadata(self, source: Location | None = None) -> ResolvedLocation`
    - Report known provider facts; a runtime display path is not evidence.
  - `def to_catalog(self) -> Catalog | Resource`
    - Export local artifact paths and canonical remote sources.


## `fileroute.clients.s3`

### Classes

#### `S3Client`
- Methods:
  - `def close(self) -> None`
  - `def get_by_url(self, url: str) -> 'S3Item'`
  - `def recognizes_url(cls, url: str) -> bool`
  - `def parse_location(cls, location: Location, *, source: bool = False) -> ResolvedLocation`
  - `def get_from_id(self, item_id: str, *, entity_type: str | None = None) -> 'S3Item'`
  - `def download_object(self, bucket: str, key: str, destination: Path) -> None`
    - Fetch a literal inventory key directly. Adopt bytes only on success.
  - `def get_item(self, location: Location) -> 'S3Item'`
  - `def resolve_location(self, location: Location) -> ResolvedLocation`
    - Resolve target metadata using the unchanged target key rules.
  - `def get_from_path(self, *, bucket: str, key: str = '', entity_type: str | None = None) -> 'S3Item'`
  - `def resolve_descendant(self, *, bucket: str, parent_key: str, name: str) -> 'S3Item'`
  - `def list_children(self, *, bucket: str, prefix: str) -> tuple[list[dict[str, Any]], list[str]]`
  - `def scan_descendants(self, *, bucket: str, prefix: str) -> list[dict[str, Any]]`

#### `S3Item`
- Methods:
  - `def require_descendant_of(self, root: ServiceItem) -> None`
  - `def include_child(self, child: ServiceItem) -> bool`
  - `def move(self, new_parent_id: str) -> 'S3Item'`
  - `def id(self) -> str`
  - `def name(self) -> str`
  - `def path(self) -> str`
  - `def service_type(self) -> ServiceType`
  - `def source_url(self) -> str`
  - `def is_directory(self) -> bool`
  - `def source_metadata(self, source: Location | None = None) -> ResolvedLocation`
  - `def children(self) -> list['ServiceItem']`
  - `def refresh(self, *, include_children: bool = True) -> 'S3Item'`
  - `def download(self, target: str | Path) -> None`


## `fileroute.clients.googledrive`

### Functions

- `def observe_drive(client: GoogleDriveClient, file_id: str, *, root_id: str | None = None) -> SourceObservation`
  - Inspect exact ID and, optionally, its current path below root. 404 remains ambiguous.
- `def ensure_reserved_binary(client: GoogleDriveClient, file_id: str, *, parent: str, name: str, source: bytes | Path, mime_type: str, properties: dict[str, str], retain_revision_sha256: str | None = None) -> SourceObservation`
  - Create or recover one binary by reserved ID without replaying an uncertain write.
- `def checked_move(client: GoogleDriveClient, expected: SourceObservation, destination: str, *, conditional_supported: bool = False) -> MoveResult`
  - Move only with operator-verified conditional support, then read back the exact ID.

### Classes

#### `GoogleMimeTypes`
- Google-native MIME types.

#### `GoogleDriveClient`
- ID-first Google Drive operations. Borrowed sessions remain caller-owned.
- Methods:
  - `def sheets(self) -> GoogleSheetsClient`
    - Bind Sheets ranges without a Drive lookup, borrowing this client's session.
  - `def close(self) -> None`
    - Close an internally created session; leave injected sessions open.
  - `def refresh(self) -> None`
  - `def list_files(self, folder_file_id: str | None = None, queries: list[str] | None = None, params: Dict[str, Any] | None = None, page_size: int = 100) -> list[GDriveApiFile]`
    - List all files the authenticated user has access to.
  - `def list_children(self, parent_id: str, *, drive_id: str | None = None, name: str | None = None) -> list[GDriveApiFile]`
  - `def scan_descendants(self, *, drive_id: str | None = None) -> list[GDriveApiFile]`
  - `def resolve_descendant(self, *, parent_id: str, name: str, drive_id: str | None = None) -> list[GDriveApiFile]`
  - `def list_drives(self, *, page_size: int = 100) -> list[GDriveApiDrive]`
    - List all Shared Drives the authenticated user has access to.
  - `def reserve_file_id(self) -> str`
    - Reserve one ID for a retryable binary file creation.
  - `def current_user_email(self) -> str`
    - Return the effective Drive identity, including delegated credentials.
  - `def get_file_with_etag(self, file_id: str) -> tuple[GDriveApiFile, str | None]`
  - `def move_if_match(self, file_id: str, parent: str, destination: str, etag: str) -> None`
    - Send one conditional move. Checked callers must verify provider support and outcome.
  - `def get_file(self, file_id: str, **kwargs) -> GDriveApiFile`
  - `def read_binary_revision(self, file_id: str, revision_id: str, *, retain: bool = False) -> bytes`
    - Read one retained Drive blob revision, never the current file by fallback.
  - `def infer_export_mime_type(self, file_id: str) -> Optional[str]`
  - `def download_file(self, file_id: str, output_path: Optional[str] = None, mime_type: Optional[str] = None, acknowledge_abuse: bool = False, byte_range: Optional[str] = None, supports_all_drives: bool = True, **kwargs) -> Union[bytes, str]`
  - `def export_file(self, file_id: str, mime_type: Optional[str] = None, output_path: Optional[str] = None, supports_all_drives: bool = True, **kwargs) -> Union[bytes, str]`
  - `def create_file(self, name: str, parent_id: str, content: bytes | Path, mime_type: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None, supports_all_drives: bool = True, **kwargs) -> GDriveItem`
    - Create a binary file in a folder, including an empty file.
  - `def rename_binary_if_match(self, expected: SourceObservation, name: str) -> SourceObservation`
    - Rename one verified binary by ID. Never replay a lost PATCH.
  - `def replace_binary_if_match(self, expected: SourceObservation, content: bytes) -> SourceObservation`
    - Return the verified observation after checking or replacing a small binary.
  - `def update_file(self, id: str, params: Optional[Dict[str, Any]] = None, metadata: Optional[Dict[str, Any]] = None, file_in_bytes_or_path: str | Path | bytes | None = None, mime_type: Optional[str] = None, **kwargs) -> GDriveItem`
    - Replace content by file ID, or patch metadata/move without content.
  - `def create_folder(self, parent_folder_id: str, name: str) -> GDriveItem`
  - `def get_by_url(self, url: str) -> GDriveItem`
    - Resolve a Google Drive file or folder URL.
  - `def recognizes_url(cls, url: str) -> bool`
  - `def parse_location(cls, location: Location, *, source: bool = False) -> ResolvedLocation`
  - `def get_item(self, location: Location) -> GDriveItem`
  - `def resolve_location(self, location: Location) -> ResolvedLocation`
  - `def get_from_id(self, file_id: str) -> GDriveItem`
    - Resolve a Google Drive item ID.
  - `def get_from_path(self, drive_name: str, path: str = '') -> GDriveItem`
    - Resolve a path relative to a My Drive or Shared Drive root.

#### `GDriveItem`
- A Google Drive file or folder item backed by the Drive REST API.
- Methods:
  - `def observed_metadata(self) -> dict[str, Any]`
    - Return listed Drive facts, omitting unavailable optional fields.
  - `def version(self) -> str | None`
    - Last observed provider version; never a downloaded-content checksum.
  - `def client(self) -> 'GoogleDriveClient'`
  - `def mime_type(self) -> str | None`
  - `def children(self) -> list['ServiceItem']`
    - Direct children of this directory; empty list for files.
  - `def drive_id(self) -> str | None`
  - `def check_discovery_root(self) -> None`
  - `def include_child(self, child: ServiceItem) -> bool`
  - `def id(self) -> str`
  - `def name(self) -> str`
  - `def path(self) -> str`
  - `def source_url(self) -> str`
  - `def source_metadata(self, source: Location | None = None) -> ResolvedLocation`
  - `def is_directory(self) -> bool`
  - `def service_type(self) -> ServiceType`
  - `def refresh(self, *, include_children: bool = True) -> 'GDriveItem'`
    - Re-fetch raw metadata (and optionally children) from the API.
  - `def export(self, target_mime_type: Optional[str] = None, output_path: Optional[str] = None) -> Union[bytes, str]`
    - Export this item if it's a Google Workspace file, otherwise download it.
  - `def download(self, target: str | Path) -> None`
    - Download this item.
  - `def move(self, new_parent_id: str) -> 'ServiceItem'`
    - Move this item to a new parent directory.
  - `def add_comment(self, body: str) -> 'ServiceItem'`
    - Post a comment on this file via the Drive v3 comments API.

#### `SourceObservation`
- Exact item facts. relative_path is populated only with verified root ancestry.
- Fields:
  - `id: str`
  - `url: str`
  - `mime_type: str`
  - `name: str`
  - `parent_ids: tuple[str, ...]`
  - `version: str | None`
  - `trashed: bool`
  - `properties: dict[str, str]`
  - `root_id: str | None`
  - `relative_path: str | None`
  - `checksum: str | None`
  - `revision_id: str | None`
- Methods:
  - `def same_revision(self, other: SourceObservation) -> bool`
    - Compare provider identity, content and location facts independent of presentation URLs.

#### `DriveEffectUnconfirmed`
- The provider could not confirm the requested effect by exact identity.

#### `MoveResult`
- Fields:
  - `outcome: Literal['completed', 'stale', 'unsupported', 'unconfirmed']`
  - `observation: SourceObservation | None`


## `fileroute.auth.google`

### Classes

#### `GoogleAuth`
- Google credential holder with named constructors for each auth mode.
- Methods:
  - `def refresh(self) -> None`
    - Refresh the access token
  - `def from_adc(cls, scopes: Sequence[str] | str | None = None) -> 'GoogleAuth'`
    - Build from Application Default Credentials (``gcloud auth application-default login``).
  - `def from_service_account(cls, credentials_path: str | Path, scopes: Sequence[str] | str | None = None) -> 'GoogleAuth'`
    - Build from a service account JSON key file.
  - `def from_user_oauth(cls, scopes: Sequence[str] | str | None, client_secrets_path: str | Path | None = None, token_path: str | Path | None = None, token_store: Any = None, *, interactive: bool = True, use_local_server: bool = True) -> 'GoogleAuth'`
    - Load/refresh scoped user credentials, prompting only when permitted.
  - `def from_settings(cls, config: auth.GoogleAuthConfig | None = None) -> 'GoogleAuth'`
    - Build from environment variables or a :class:`~fileroute.auth.settings.GoogleAuthConfig`.
  - `def credentials(self) -> Credentials`
    - The underlying :class:`~google.auth.credentials.Credentials` object.
  - `def ensure_valid(self) -> None`
    - Refresh credentials when the current token is not valid.


## `fileroute.auth.microsoft`

### Classes

#### `MicrosoftAuth`
- Microsoft access-token holder with named constructors for each auth mode.
- Methods:
  - `def from_app_only(cls, tenant_id: str, client_id: str, client_secret: str, scopes: Sequence[str] | str | None = None, *, cache_path: Path | None = None) -> 'MicrosoftAuth'`
    - Build renewable app-only auth; MSAL checks its cache on acquisition.
  - `def from_delegated(cls, tenant_id: str, client_id: str, scopes: Sequence[str] | str | None = None, *, cache_path: Path | None = None, interactive: bool = True) -> 'MicrosoftAuth'`
    - Acquire silently from a persistent MSAL cache before optional consent.
  - `def from_settings(cls, config: auth.MicrosoftAuthConfig | None = None) -> 'MicrosoftAuth'`
    - Build from environment variables or a :class:`~fileroute.auth.settings.MicrosoftAuthConfig`.
  - `def access_token(self) -> str`
    - The most recently acquired Bearer token, without performing I/O.
  - `def get_access_token(self) -> str`
    - Acquire a usable token through MSAL without interactive login.

#### `MicrosoftCacheError`
- A local Microsoft cache must be cleared before authenticating again.

#### `MicrosoftRefreshError`
- A silent acquisition failure that browser login would not resolve.


## `fileroute.auth.token_store`

### Functions

- `def atomic_private_write(path: Path, content: str) -> None`
  - Atomically replace a UTF-8 file with owner-only permissions.
- `def private_file_lock(path: Path, *, timeout: float = 10.0) -> Generator[None, None, None]`
  - Serialize local updates with an exclusive lock file and bounded waiting.

### Classes

#### `JsonTokenStore`
- Persist Google authorized-user credentials privately as JSON.
- Methods:
  - `def locked(self) -> AbstractContextManager[None]`
    - Lock the complete load/refresh/save operation.
  - `def load(self) -> UserCredentials | None`
  - `def save(self, creds: UserCredentials | ExternalCredentials) -> None`


## `fileroute.auth.settings`

### Classes

#### `GoogleAuthConfig`
- Fields:
  - `auth_mode: GoogleAuthMode`
  - `service_account_credentials: Path | None`
  - `oauth_client_secrets: Path | None`
  - `oauth_token_path: Path`
  - `scopes: Annotated[list[str], NoDecode]`
  - `use_local_server: bool`
- Methods:
  - `def to_scope_list(cls, value: str | list[str] | tuple[str, ...] | None) -> list[str]`
  - `def validate_for_mode(self) -> GoogleAuthConfig`
  - `def to_auth(self, *, interactive: bool = True) -> GoogleAuth`
    - Return a :class:`~fileroute.auth.google.GoogleAuth` for this configuration.

#### `GoogleAuthMode`

#### `MicrosoftAuthConfig`
- Fields:
  - `auth_mode: MicrosoftAuthMode`
  - `tenant_id: str | None`
  - `client_id: str | None`
  - `client_secret: SecretStr | None`
  - `host_url: str | None`
  - `scopes: Annotated[list[str], NoDecode]`
- Methods:
  - `def empty_string_to_none(cls, value: str | None) -> str | None`
  - `def to_scope_list(cls, value: str | list[str] | tuple[str, ...] | None) -> list[str]`
  - `def validate_for_mode(self) -> MicrosoftAuthConfig`
  - `def to_auth(self, *, interactive: bool = True) -> MicrosoftAuth`
    - Return a :class:`~fileroute.auth.microsoft.MicrosoftAuth` for this configuration.

#### `MicrosoftAuthMode`


## `fileroute.auth.profiles`

### Constants

- `PROFILE_NAME_PATTERN = '^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$'`

### Functions

- `def load_profiles(*, config_path: Path | None = None) -> ProfileConfig`
  - Read named profiles; a missing config is an empty validated configuration.
- `def save_profile(name: str, profile: AuthProfile, *, config_path: Path | None = None, replace: bool = False) -> ProfileReceipt`
  - Save privately with a preserved or default editor ``$schema`` association.
- `def get_profile(name: str, *, config_path: Path | None = None) -> AuthProfile`
  - Find one profile without resolving credentials or creating a client.
- `def remove_profile(name: str, *, config_path: Path | None = None) -> ProfileReceipt`
  - Remove the profile and its private token cache; external credentials are untouched.
- `def logout_profile(name: str, *, config_path: Path | None = None) -> ProfileReceipt`
  - Clear one profile's local token cache while retaining its settings.
- `def authenticate_profile(name: str, *, expected_provider: ServiceType | None = None, config_path: Path | None = None, interactive: bool = False) -> ProfileReceipt`
  - Acquire or refresh credentials, with user consent only when explicitly allowed.

### Classes

#### `AuthProfile`
- Provider-specific auth choices, never merged with legacy ``.env`` settings.
- Fields:
  - `provider: Annotated[ServiceType, BeforeValidator(_provider_alias)]`
  - `mode: ProfileMode | None`
  - `tenant_id: str | None`
  - `client_id: str | None`
  - `host_url: str | None`
  - `scopes: list[str] | None`
  - `credentials_file: Path | None`
  - `oauth_client_secrets: Path | None`
  - `client_secret_env: str | None`
  - `aws_profile: str | None`
  - `use_local_server: bool | None`
- Methods:
  - `def nonempty_text(cls, value: str | None) -> str | None`
  - `def nonempty_scopes(cls, value: list[str] | None) -> list[str] | None`
  - `def environment_reference(cls, value: str | None) -> str | None`
  - `def tenant_reference(cls, value: str | None) -> str | None`
  - `def normalize_host(cls, value: str | None) -> str | None`
  - `def provider_configuration(self) -> AuthProfile`

#### `ProfileConfig`
- Validated contents of a profiles YAML file; parsing performs no auth I/O.
- Fields:
  - `schema_uri: str | None`
  - `profiles: dict[ProfileName, AuthProfile]`

#### `ProfileError`
- Actionable profile failure whose message contains no credential payload.

#### `ProfileReceipt`
- Safe, serializable evidence of a completed profile operation.
- Fields:
  - `name: ProfileName`
  - `provider: ServiceType`
  - `mode: ProfileMode`
  - `action: Literal['saved', 'removed', 'authenticated', 'logged_out']`
  - `config_path: Path`


## `fileroute.clients.sharepoint`

### Classes

#### `FileSnapshot`
- Current bytes and portable audit metadata for the same observed file.
- Fields:
  - `content: bytes`
  - `metadata: dict[str, Any]`

#### `SharePointClient`
- SharePoint / OneDrive client backed by the Microsoft Graph API.
- Methods:
  - `def excel(self) -> GraphExcelClient`
    - Bind Excel workbooks using this client's delegated Graph session.
  - `def close(self) -> None`
    - Close an internally created session; leave injected sessions open.
  - `def get_site_id(self, site_name, *, host_url: str | None = None)`
  - `def list_site_drives(self, site_id: str) -> list[dict[str, Any]]`
  - `def get_drive_id(self, site_id, drive_name: str | None = None)`
    - Retrieves the default document drive associated with a SharePoint site.
  - `def parse_list_url(cls, url: str, *, host_url: str | None = None) -> str`
    - Validate a canonical list URL offline and return its decoded site name.
  - `def resolve_list(self, url: str) -> SharePointList`
    - Resolve a canonical /sites/<site>/Lists/<name> URL on this tenant.
  - `def library_list_id(self, drive_id: str) -> str`
    - Identify the backing list for a document library lookup.
  - `def lookup_drive_item(self, library: SharePointList, item_id: str) -> dict`
    - Resolve a lookup's list item ID to its drive item and parent reference.
  - `def list_item_ids(self, source: SharePointList, field: str, value: str) -> list[str]`
    - Read all matches for an indexed text field, following Graph pagination.
  - `def signed_in_user_id(self) -> str`
    - Identify the delegated Graph user. Application tokens cannot call /me.
  - `def create_list_item(self, source: SharePointList, fields: dict) -> None`
    - Post once. Reconcile by a unique indexed field before any retry.
  - `def get_list_item(self, source: SharePointList | str, item_id: str, fields: Iterable[str]) -> dict`
    - Read fields and ETag by list/item IDs or by drive/drive-item IDs.
  - `def update_fields_if_match(self, source: SharePointList | str, item_id: str, fields: dict, etag: str) -> None`
    - Patch once using the observed list item ETag. Read back to verify the result.
  - `def move_if_match(self, drive_id: str, item_id: str, parent_id: str, etag: str) -> None`
    - Request one same-drive move using the observed drive item ETag.
  - `def resolve_column_names(self, drive_id: str, titles: Iterable[str]) -> dict[str, str]`
    - Map exact visible library column titles to Graph field names.
  - `def column_definitions(self, source: SharePointList | str) -> list[dict]`
    - Read all pages, retaining duplicate display titles. Drive IDs select names only.
  - `def list_columns(self, source: SharePointList | str, titles: Iterable[str]) -> dict[str, dict]`
    - Return columns by display title. Drive IDs select library names only.
  - `def get_item_metadata(self, drive: str, *, item_path: str | None = None, item_id: str | None = None, fields: list[str] | None = None)`
    - get item metadata based on relative file path or item id within the drive
  - `def list_children(self, drive_id: str, item_id: str, *, fields: list[str] | None = None) -> list[dict[str, Any]]`
  - `def scan_descendants(self, *, drive_id: str) -> list[dict[str, Any]]`
  - `def resolve_descendant(self, *, drive_id: str, parent_path: str, name: str) -> dict[str, Any]`
  - `def get_by_url(self, url: str) -> 'SharePointItem'`
  - `def recognizes_url(cls, url: str) -> bool`
  - `def parse_location(cls, location: Location, *, source: bool = False) -> ResolvedLocation`
    - Parse site paths, including Office /:w:/r/ links, without I/O.
  - `def get_from_id(self, item_id: str, *, drive_id: str, path: str = '') -> 'SharePointItem'`
  - `def get_item(self, location: Location) -> 'SharePointItem'`
  - `def resolve_location(self, location: Location) -> ResolvedLocation`
  - `def get_from_path(self, *, site_name: str, item_path: str = '/', library_name: str | None = None) -> 'SharePointItem'`
  - `def download_content(self, drive_id = None, item_id = None, download_url = None)`
    - takes in the components needed to download content --
  - `def latest_version(self, drive_id: str, item_id: str) -> dict`
    - Read the newest version metadata in Graph's newest-first order.
  - `def read_current(self, location: Location) -> FileSnapshot`
    - Check identity, parent and ETag across a read without requesting history.
  - `def download_current_version(self, drive_id: str, item_id: str, *, expected: dict) -> tuple[dict, bytes]`
    - Return the latest version and bytes only for the previously observed file.
  - `def download_version(self, drive_id: str, item_id: str, version_id: str) -> tuple[dict[str, Any], bytes]`
    - Read an exact version, including a current version absent from the history endpoint.
  - `def get_file_metadata(self, drive_id: str, item_id: str) -> dict`
    - Read a direct file by ID with its parent, ETag and web URL. No byte check.
  - `def file_in_folder(self, drive_id: str, folder_id: str, name: str) -> SharePointItem`
    - Inspect an exact file by parent ID and name without creating or claiming it.
  - `def replace_file_if_match(self, drive_id: str, expected: dict, content: bytes) -> tuple[dict, str]`
    - Replace one observed file via Graph createUploadSession with If-Match.
  - `def create_file_if_absent(self, drive_id: str, folder_id: str, name: str, content: bytes, *, verify_content: bool = False) -> tuple['SharePointItem', bool]`
    - Return the item at the exact location and whether Graph confirmed creation.
  - `def create_file(self, *, site_name: str, folder_path: str, local_file_path: str | Path) -> 'SharePointItem'`
    - Create or replace a file at a drive-relative folder path.
  - `def update_file(self, *, site_name: str, folder_path: str, local_file_path: str | Path) -> 'SharePointItem'`
    - Replace the content of an existing file.
  - `def upload_file(self, *, site_name: str, folder_path: str, local_file_path: str | Path, create_if_missing: bool = True) -> 'SharePointItem'`
    - Update a file, optionally creating it when it does not exist.

#### `SharePointItem`
- A SharePoint file or folder item backed by Microsoft Graph.
- Methods:
  - `def drive_id(self) -> str | None`
  - `def version(self) -> str | None`
  - `def check_discovery_root(self) -> None`
  - `def include_child(self, child: ServiceItem) -> bool`
  - `def move(self, new_parent_id: str) -> 'SharePointItem'`
  - `def id(self) -> str`
  - `def name(self) -> str`
  - `def path(self) -> str`
  - `def service_type(self) -> ServiceType`
  - `def source_url(self) -> str`
  - `def source_metadata(self, source: Location | None = None) -> ResolvedLocation`
  - `def is_directory(self) -> bool`
  - `def children(self) -> list['ServiceItem']`
    - Direct children of this directory; empty list for files.
  - `def refresh(self, *, include_children: bool = True) -> 'SharePointItem'`
    - Re-fetch the API payload (and optionally children) from Graph.
  - `def download(self, target: str | Path) -> None`
    - Download this item.

#### `SharePointList`
- Graph list identity. Library item operations can instead use a drive ID.
- Fields:
  - `site_id: str`
  - `list_id: str`
- Methods:
  - `def endpoint(self) -> str`
