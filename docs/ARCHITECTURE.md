# Architecture

One Python process holds the web panel and the worker. The database is the only state.

```mermaid
flowchart LR
  phone["Phone or browser"]
  subgraph server["Your server"]
    panel["Control panel (FastAPI)"]
    db[("SQLite or Postgres<br/>queue, settings, encrypted tokens")]
    worker["Worker<br/>holds about one 8 MB chunk"]
  end
  drive["Google Drive API"]
  photos["Google Photos Picker API"]
  yt["YouTube Data API"]
  phone -- "clicks and status only" --> panel
  panel <--> db
  db <--> worker
  drive == "video bytes" ==> worker
  photos == "video bytes" ==> worker
  worker == "8 MB chunks" ==> yt
```

Thick lines carry video. None of them touch the phone.

## One video, start to finish

```mermaid
sequenceDiagram
  participant W as Worker
  participant D as Database
  participant S as Drive or Photos
  participant Y as YouTube
  W->>D: claim next job (90 s lease, renewed while working)
  W->>S: open download at byte N
  W->>Y: start resumable upload
  Y-->>W: upload address
  W->>D: save address (encrypted)
  loop each 8 MB
    S-->>W: bytes
    W->>Y: PUT chunk
    Y-->>W: 308, received up to byte N
    W->>D: save N
  end
  W->>D: mark "last chunk sent"
  W->>Y: PUT last chunk
  Y-->>W: 201, video ID
  W->>D: save video ID
  W->>Y: add to playlist, poll until processed
```

## Statuses

`Queued` > `Streaming` (opening the source) > `Uploading` > `Processing on YouTube` > `Completed`, or `Failed`. `Skipped` covers duplicates and cancelled videos.

## Decisions

**Retry and restart are the same path.** Any temporary failure puts the job back in the queue with a delay of 2, 4, 8... seconds, up to an hour, with jitter. The next attempt asks YouTube how many bytes it holds and reopens the source there. A crash, deploy or Cloud Run timeout follows the same route. After 8 failures in a row with no progress, the job is marked failed.

**Never uploading twice** rests on four things:
1. A unique constraint on source and file ID. Rows are never deleted.
2. Drive's MD5 checksum, which catches copies under another name.
3. A lease, so two workers can't hold one job.
4. The "last chunk sent" mark. If the final reply is lost, the worker asks the upload address whether the video exists. If that address has expired too, the job stops and asks you to look.

A Drive file and a Photos copy of the same clip can't be matched, because Photos re-encodes it.

**Quota.** A quota error, or reaching your daily limit, stops new uploads until 00:05 Pacific. Uploads YouTube has already accepted carry on. The job isn't counted as failed.

**Memory.** Chunks are released as soon as they're sent. A 400 MB test file peaked at 116 MB for the whole process, against 87 MB idle.

**Security.** Google tokens and upload addresses are encrypted with `SECRET_KEY` and never sent to the browser. The panel needs `ADMIN_PASSWORD`. Drive access is read-only unless you turn on moving files.

## Files

| File | Job |
|---|---|
| `app/worker.py` | Queue loop, streaming relay, retries, quota pause |
| `app/youtube.py` | Resumable upload protocol, status, playlists |
| `app/sources.py` | Drive and Photos listing and ranged downloads |
| `app/google.py` | OAuth, token refresh, error parsing |
| `app/db.py` | Tables, atomic claim, leases |
| `app/main.py` | Panel API, sign-in, `/tasks/tick` |
| `tests/fake_google.py` | Fake Google with faults on demand |
