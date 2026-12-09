# Google Drive credentials

This page explains how to set up Google Drive credentials for `fileroute`.
For the SharePoint and S3 options, start with [Authentication](authentication.md).

`fileroute` supports three Google auth modes:

- `adc`: Application Default Credentials.
- `service_account`: non-interactive automation via service account JSON.
- `user_oauth`: installed-app OAuth with a user browser login.

## Choose the right mode

- Use `user_oauth` when you need access as a specific human user.
- Use `service_account` when you need fully automated, non-interactive jobs.
- Use `adc` when your runtime environment already provides Google credentials.

## Reusable authentication profiles

After completing the provider setup below, save a profile so login and transfers
use the same mode, credential file, scopes, and private token cache:

```bash
uv run fileroute auth configure personal-drive --provider gdrive \
  --mode user_oauth --oauth-client-secrets /secure/google-desktop.json \
  --scope https://www.googleapis.com/auth/drive
uv run fileroute auth login gdrive --profile personal-drive
uv run fileroute auth check --profile personal-drive \
  --url https://drive.google.com/drive/folders/FOLDER_ID
uv run fileroute pull config/fileroute.yaml --profile personal-drive
```

Replace `FOLDER_ID` and the credential path. You can also set
`authProfile: personal-drive` on a source or target. Relative credential paths
in hand-authored profile configuration resolve beside that configuration file;
tokens are cached per profile outside the project. Transfers reuse or refresh
saved credentials without starting browser consent. Run explicit login when
consent or a new scope grant is needed. Configuration does not replace the
Google Cloud project, consent screen, OAuth client, or resource sharing steps.
See [Authentication](authentication.md) for storage, precedence, ADC/service
account profiles, and CI. The environment-based setup below remains supported.

## Discover and pull files

Use a folder URL or ID for a folder in My Drive or a shared drive. The
configured identity needs access to that folder. For a folder shown in
**Shared with me**, use the folder's own locator. Discovery requires direct
access without a resource key.

Use the Drive `drive.metadata.readonly` scope for metadata-only discovery and
`drive.readonly` when the same profile will also pull content. The `drive.file`
scope limits results to files the app can access. Discovery skips shortcuts and
matches native Google files by their displayed names. Pull applies its usual
native document export rules.

See the [discovery walkthrough](use-cases.md#discover-files-and-pull-a-concrete-catalog)
and [Drive scopes](https://developers.google.com/workspace/drive/api/guides/api-specific-auth).

## Manual setup (user OAuth)

This is the most common setup for local development.

1. In Google Cloud Console, create or select a project.
2. Enable the Google Drive API.
3. Configure OAuth consent screen.
4. Add your account as a test user if the app is in testing mode.
5. Create an OAuth Client ID of type **Desktop app**.
6. Download the client JSON.
7. Save it at `.google/oauth-credentials.json` in your repo root (or name you wish to specify in oauth client secret variable).

Example `.env` values:

```env
GOOGLE_AUTH_MODE=user_oauth
GOOGLE_OAUTH_CREDENTIALS=.google/oauth-credentials.json
GOOGLE_OAUTH_TOKEN_PATH=.google/oauth-token.json
GOOGLE_SCOPES=https://www.googleapis.com/auth/drive
GOOGLE_OAUTH_USE_LOCAL_SERVER=true
```

Run interactive login from a project that includes Fileroute:

```bash
uv run fileroute auth login gdrive \
  --oauth-client-secrets .google/oauth-credentials.json \
  --oauth-token-path .google/oauth-token.json
```

Installed-app OAuth uses a browser and a local callback server. For unattended
jobs, use ADC or service-account authentication. The retained
`--no-local-server` option does not enable the retired Google console flow;
the settings-based installed-app flow continues to use a local callback.

For standalone use, substitute `uvx fileroute` for `uv run fileroute`.
See the [README](https://github.com/mbkranz/fileroute#readme) for the
difference between the project environment and a separate tool environment.

## Programmatic and CI setup (service account)

If you need fully automated jobs with no browser step, use `service_account` mode.

1. Create a service account in Google Cloud.
2. Grant it access to required Drive resources (share folders/files with the service account email, or use domain-wide delegation if appropriate).
3. Download service account JSON and store it securely.
4. Configure env vars:

```env
GOOGLE_AUTH_MODE=service_account
GOOGLE_SERVICE_ACCOUNT_CREDENTIALS=.google/service-account.json
GOOGLE_SCOPES=https://www.googleapis.com/auth/drive.readonly
```

You can also use `GOOGLE_APPLICATION_CREDENTIALS` instead of `GOOGLE_SERVICE_ACCOUNT_CREDENTIALS`.
The read-only scope in this example is for `pull` and online resolution. To
run `push`, use a credential with permission to write to the destination and
configure `GOOGLE_SCOPES=https://www.googleapis.com/auth/drive`. The narrower
`drive.file` scope only covers files the app created or the user opened with it;
it does not grant access to every existing Drive file named in a descriptor.

## Verify a publication target

Point a resource at an existing folder to create or replace a file within it:

```yaml
resources:
  report:
    path: artifacts/report.csv
    targets:
      team_folder:
        path: https://drive.google.com/drive/folders/FOLDER_ID
```

Replace `FOLDER_ID` with a real folder ID. Once the local file exists, preview
the local plan and optionally verify access to the folder before publishing:

```bash
uv run fileroute push config/fileroute.yaml --dry-run
uv run fileroute resolve config/fileroute.yaml --online
uv run fileroute push config/fileroute.yaml
```

The dry run does not authenticate or determine whether it will create or update
the remote file. Online resolution reads the folder metadata without writing.
An exact file URL targets an **existing** file by ID and preserves its remote
name; see [Google Drive publication](transfers.md#google-drive-publication).

## What can and cannot be fully automated

- Creating local files and `.env` values can be scripted.
- Calling `fileroute auth login gdrive` can be scripted.
- Reusing saved OAuth token JSON is automatic.
- The first user consent grant for `user_oauth` is interactive by Google design.

## Common path issue

If you see `No such file or directory: '.google/oauth-credentials.json'`, your current working directory is likely not the repo root.

- Run commands from the project root.
- Or set an absolute path in `GOOGLE_OAUTH_CREDENTIALS`.
