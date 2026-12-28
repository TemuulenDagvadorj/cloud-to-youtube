# Cloud to YouTube

Moves videos from Google Drive and Google Photos to YouTube, server to server. Your phone only opens a small control panel. No video passes through it, and it can be off while the queue runs.

**Want it free, with no server and no card?** Use the [free edition](free/README.md). It's Drive only and uploads for about 80 minutes a day.

## Read this first

Google's rules set four limits that no code can get around.

| Limit | What it means for you |
|---|---|
| **Uploads are locked to private until your project is audited.** This applies to API projects created after 28 July 2020. | Fine for a private archive. For public or unlisted videos, apply for the [YouTube API audit](https://support.google.com/youtube/contact/yt_api_form) **before** uploading your library. Google says locked videos can't be appealed: they have to be uploaded again. The panel tells you when it sees a lock. |
| **Google Photos albums can't be watched.** Google removed that access in 2025. | You choose videos in Google's own picker, up to 2,000 at a time, and the server fetches them. Hands-off watching works with Drive folders. |
| **Google Photos gives apps a re-encoded copy**, not the original file. | For originals, put the file in Drive. |
| **About 100 uploads a day per project** by default. | The queue pauses at the limit and restarts after midnight Pacific time. Check your real figure in Cloud Console under YouTube Data API v3 > Quotas, and set it in the panel. |

## 1. Choose where to run it

| | Good for | Queue storage | Watch out for |
|---|---|---|---|
| **VPS with Docker** (recommended) | Large libraries | SQLite file | You need a domain name; a free DuckDNS one works |
| **Google Cloud Run** | No server to look after | Postgres (Neon and Supabase have free plans) | New files are noticed every 5 minutes |
| **Railway or Render** | Quickest setup | SQLite on a volume | Outgoing traffic is usually billed, and every video goes out once |

If the VPS is a Google Compute Engine VM, Google lists traffic to YouTube and Drive as [free of charge](https://cloud.google.com/vpc/network-pricing). Elsewhere, check the price per GB of outgoing traffic first.

**New to servers?** Follow [Run it on a free Google Cloud VM](docs/GOOGLE-VM.md) instead of the steps below. It works from a phone.

Decide the address now, because Google needs it in the next step, for example `https://videos.example.com`.

## 2. Set up Google Cloud

1. In [Cloud Console](https://console.cloud.google.com), create a project.
2. In **APIs & Services > Library**, enable **Google Drive API**, **Google Photos Picker API** and **YouTube Data API v3**. (The older "Photos Library API" isn't used.)
3. Open **Google Auth Platform** and fill in the app name and your email. Set the audience to **External**.
4. Under **Data access**, add these scopes:
   - `https://www.googleapis.com/auth/drive.readonly` (or `.../auth/drive` if you want finished files moved)
   - `https://www.googleapis.com/auth/photospicker.mediaitems.readonly`
   - `https://www.googleapis.com/auth/youtube`
5. Under **Audience**, press **Publish app** so the status is **In production**. If it stays in *Testing*, Google cancels the sign-in after 7 days and uploads stop. You don't need to submit it for verification for your own use.
6. Under **Clients**, create a client of type **Web application**. Add one authorised redirect URI: your address followed by `/oauth/callback`, for example `https://videos.example.com/oauth/callback`.
7. Copy the client ID and secret.

When you connect, Google shows **"Google hasn't verified this app"**. It's your own app, so choose **Advanced**, then **Go to (app name)**. Tick every permission box.

## 3. Deploy

### VPS with Docker

Point your domain at the server, open ports 80 and 443, copy this folder over, then:

```bash
cp .env.example .env && nano .env
```

```bash
mkdir -p data && sudo chown 1000:1000 data && docker compose up -d --build
```

HTTPS certificates are automatic. To update, copy the new files and run the second command again: uploads pick up where they stopped.

### Google Cloud Run

You need a Postgres connection string and the [gcloud CLI](https://cloud.google.com/sdk/docs/install) (Cloud Shell has it).

```bash
PROJECT_ID=my-project REGION=us-central1 ./deploy/cloudrun.sh
```

The script first prints the redirect URI to add in step 2.6, then asks for your secrets, keeps them in Secret Manager, deploys, and schedules the worker. Cloud Run stops the CPU between requests, so Cloud Scheduler calls the app every 5 minutes and each call works for up to 25. A video that needs longer continues in the next call from the byte it reached.

### Railway or Render

1. Push this folder to a **private** GitHub repository and create a service from it. Both detect the Dockerfile.
2. Attach a volume (Render: a disk, on a paid plan) mounted at `/data`. **Without it, every deploy wipes the queue and the record of what was uploaded.**
3. Set `BASE_URL`, `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `ADMIN_PASSWORD` and `SECRET_KEY`.
4. Keep it at one instance and turn off sleeping when idle.

## 4. Use it

1. Open your address, sign in, and connect both accounts in **Settings**. They're separate so that a brand channel, or a channel on another Google account, works.
2. Set the title template and who can watch. **Private** is the default.
3. In **Add videos**, tick Drive files, watch a folder, or choose from Google Photos.
4. **Upload one video first** and check it in YouTube Studio before queueing the rest.

Then close the page.

## If something goes wrong

| You see | Do this |
|---|---|
| `redirect_uri_mismatch` | The URI in the client must match `BASE_URL` + `/oauth/callback` exactly, including `https`. |
| "Google signed this app out" | Connect again. If it happens weekly, the app is still in *Testing* (step 2.5). |
| "YouTube made this video private" | Your project needs the audit described at the top. |
| "This video may already be on your channel" | The connection dropped as YouTube was confirming. Check Studio before pressing Retry. The app won't guess, because guessing wrong uploads it twice. |
| "Google's access to this pick has expired" | Choose the video in Google Photos again. It goes back in the same place in the queue. |
| The channel reached its own upload limit | That's YouTube's per-channel limit, separate from the API's. The queue tries again every 6 hours. |

## Settings on the server

Every variable is described in [`.env.example`](.env.example). Back up `data/queue.db`: it's the record that prevents repeat uploads. Keep `SECRET_KEY` with it.

## Development

```bash
pip install -r requirements-dev.txt && pytest -n auto
```

To try the panel with no Google account, run `python -m tests.fake_google`, then start the app with `GOOGLE_ACCOUNTS_URL`, `GOOGLE_OAUTH_URL`, `GOOGLE_APIS_URL` and `GOOGLE_PHOTOS_URL` all set to `http://localhost:9099`. How it works inside: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).
