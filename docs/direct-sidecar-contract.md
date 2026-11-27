# Direct sidecar contract (v1)

Dewarr core knows **roles and capabilities**, never a provider. A direct
sidecar is an HTTP/JSON service that owns the provider account and the
transfer. Dewarr stores its endpoint and an optional shared token; everything
provider-specific stays in the sidecar.

The current reference implementation is `chomikujd`, but the contract is
generic: a local HTTP mirror, a private tracker downloader, or any other
file-list source can implement the same endpoints.

## Configuration

A direct downloader is an `Integration` with:

```text
kind      = "direct"
name      = administrator-chosen display name
base_url  = sidecar base URL
secret    = optional shared token (sent raw in the Authorization header)
```

The integration is mirrored into a `SourceConnection` with
`source_type = "direct"` and `integration_id` pointing at the downloader.
The source row makes the sidecar searchable; it does not duplicate settings.

Dewarr does not interpret the provider name. `GET /capabilities` supplies the
provider identity used in diagnostics and release evidence.

## Version negotiation

`GET /capabilities` (or the legacy `GET /health`) returns:

```json
{
  "contract": "direct-v1",
  "provider": "example-direct",
  "version": "1.4.0",
  "roles": ["source", "download"],
  "operations": ["attempt-tagging", "byte-progress", "manifest", "extraction"],
  "protocols": ["direct"],
  "languages": ["pl", "en"],
  "limitations": []
}
```

Rules:

- `contract` is required for new implementations. A sidecar that answers only
  `/health` is accepted as a legacy implementation; its missing fields stay
  unknown (languages are then not filtered) instead of being guessed.
- An unsupported major version is rejected explicitly. Never guess.
- `languages` is a list of ISO 639-1 codes. An empty list means "unknown", not
  "English". Dewarr sends language-specific queries only when the sidecar
  declares a matching language (or declares none).
- The sidecar holds provider credentials. Dewarr never receives them.

## Endpoints

All request and response bodies are JSON. Every response is bounded and
redaction-safe: no credentials, cookie values, raw upstream URLs containing a
token, or arbitrary local paths.

### `POST /search`

```json
{
  "query": "Bratobójca",
  "author": null,
  "medium": "audio"
}
```

`medium` is `audio`, `ebook`, or `null`. `author` is omitted or null when the
caller wants no author filter.

Response:

```json
{
  "results": [
    {
      "source_id": "folder:12196866:1783",
      "title": "Wojna Lotosowa",
      "raw_title": "Wojna Lotosowa",
      "folder_id": "1783",
      "folder_name": "Wojna Lotosowa",
      "account_id": "12196866",
      "medium": "audio",
      "formats": ["mp3"],
      "language": "pl",
      "web_url": "https://example.invalid/uploader",
      "size_exact": false,
      "files": [
        {"file_id": "1", "name": "01.mp3", "size_bytes": 1024}
      ],
      "details": {}
    }
  ]
}
```

- `source_id` is stable within the sidecar and names the downloadable scope.
- Search sizes may be estimates. `size_exact` says whether `files` is the
  byte-exact transfer list. A search result is never frozen unless the
  manifest is exact.
- `medium`, `formats`, `language`, and `web_url` are provider claims. Dewarr
  keeps them as evidence, not proof of the book's identity.
- `details` is opaque to Dewarr and is preserved in the release snapshot. It
  must not contain secrets.
- A single physical folder may be split into one result per matching file.
  Use `single_file`, `bulk_folder`, and `folder_source_id` in `details` to
  keep that scope explicit.

### `POST /manifest`

Resolve byte-exact names and sizes before anything is frozen.

```json
{
  "source_id": "folder:12196866:1783",
  "files": [{"file_id": "1", "name": "01.mp3"}]
}
```

Response:

```json
{
  "exact": true,
  "name": "Wojna Lotosowa",
  "files": [
    {"file_id": "1", "name": "01.mp3", "size_bytes": 12345678, "size_exact": true}
  ]
}
```

An inexact answer (`exact: false`) cannot be frozen. Dewarr fails loudly
instead of inventing sizes.

### `POST /transfers`

```json
{
  "transfer_id": "de-warr-attempt-uuid",
  "source_id": "folder:12196866:1783",
  "files": [
    {"file_id": "1", "name": "01.mp3", "size_bytes": 12345678}
  ],
  "destination": "/downloads",
  "folder_name": "Wojna Lotosowa",
  "extract": true
}
```

`transfer_id` is Dewarr's attempt id and is also the idempotency key.
Repeating the same request must not create a second transfer. The sidecar
must accept the destination folder selected by Dewarr and write exactly the
frozen names under `folder_name`.

### `GET /transfers/{transfer_id}`

```json
{
  "transfer_id": "de-warr-attempt-uuid",
  "state": "transferring",
  "completed": false,
  "save_path": "/downloads/Wojna Lotosowa",
  "total_bytes": 12345678,
  "bytes_downloaded": 1000000,
  "files": [
    {"relative_path": "Wojna Lotosowa/01.mp3", "size_bytes": 12345678, "complete": false}
  ],
  "extraction": {
    "state": "ok",
    "archive": "Wojna Lotosowa.rar",
    "files": 12,
    "bytes": 12345678,
    "members": [{"path": "Wojna Lotosowa/01.mp3", "size_bytes": 12345678}]
  }
}
```

`state` is one of `queued`, `transferring`, `finalizing`, `complete`,
`failed`, `paused`. `completed` is independent of `state` so a completed but
failed extraction stays visible. `extraction` is optional.

### `GET /transfers?tag={attempt_tag}`

Return a list (or `{"transfers": [...]}`) of transfer states associated with
the tag. Dewarr uses this to reconcile an uncertain submission; it never
re-adds a transfer that is already visible.

### `DELETE /transfers/{transfer_id}`

Cancel or remove a transfer. A missing transfer is not an error when the
caller is reconciling.

### `POST /folder-url` (optional)

Resolve a public web location for a folder result:

```json
{"source_id": "folder:12196866:1783", "folder_name": "Wojna Lotosowa"}
```

Response is a JSON object (for example `{"web_url": "...", "path": ["..."]}`)
or `501 Not Implemented`. Dewarr never constructs provider URLs itself.

## Error contract

Use HTTP status codes and a JSON body with a safe `detail` string:

- `400` malformed request or unresolvable manifest
- `401`/`403` authentication or permission
- `404` unknown transfer/source
- `409` conflicting transfer or changed source
- `422` unsupported operation
- `429` rate limited (optionally `Retry-After`)
- `5xx` unavailable

Dewarr maps these to `AdapterError` kinds. It never logs request bodies that
may contain credentials.

## First-class direct in Dewarr core

`direct` is a downloader kind like `torrent`, `nzb`, and `soulseek`:

| Surface | Direct behavior |
| --- | --- |
| `domain/downloaders.py` | `DIRECT_KINDS = {"direct"}`, protocol `direct`, capabilities, connection test |
| `api/downloaders.py` | create/update/test/sync, optional bearer token, folder mapping |
| `domain/download_attempts.py` | one submission, then observation; `direct-file-list` descriptor |
| `importing/reuse.py` | verify an existing direct transfer, no torrent probe |
| `domain/automatic_selection.py` | route resolution, manifest persistence, protocol rejection |
| `domain/automatic_routes.py` | direct clients can be primary, never a torrent/NZB fallback |
| `domain/downloader_defaults.py` | `direct_downloader_id` default |
| `domain/book_sources.py` | every enabled direct source is searchable |
| `adapters/source_releases.py` | `DirectRelease` plus legacy direct snapshot normalization |
| web UI | "Direct sidecar" client, generic labels, no provider-specific copy |

## Migration matrix

| Existing data | New representation |
| --- | --- |
| `integrations.kind = "chomikuj"` | `kind = "direct"` (migration) |
| `source_connections.key = "chomikuj"` | kept as a stable legacy key; `source_type = "direct"`, linked to the downloader |
| new direct integrations | `source_connections.key = "direct:<short-id>"` |
| `release_snapshot.source = "chomikuj"` | normalized on read to `DirectRelease(provider="chomikuj")` |
| descriptor `parser = "chomikuj-file-list"` | rewritten to `direct-file-list` where stored; legacy values still read |
| frozen `details["edition_resolution"]` | unchanged; generic evidence reader accepts it |
| profile source names | legacy `"chomikuj"` remains valid; new releases use `"direct"` |

Provider-specific parsing lives outside the core. The optional
`adapters/chomikuj.py` compatibility module exists only for old imports and
old snapshots; core modules must not import it.
