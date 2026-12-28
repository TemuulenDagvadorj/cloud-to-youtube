# Free edition: no server, no card

This runs on Google's own computers as an Apps Script. It copies videos from Google Drive folders to YouTube in the background, with your phone and computer off.

**What you give up compared with the server version**
- About 80 minutes of uploading a day, Google's limit for free accounts. Large files carry on the next day.
- Google Drive only, not Google Photos.
- Uploads are locked to private, as with any new project.

## Set it up

A computer is easiest, for about 10 minutes. On a phone, use Chrome with **Desktop site** turned on.

1. Sign in to the Google account that has your Drive videos **and** your YouTube channel. Open [script.google.com](https://script.google.com) and press **New project**.
2. Delete everything in `Code.gs`. Open [this Code.gs](https://raw.githubusercontent.com/TemuulenDagvadorj/cloud-to-youtube/main/free/Code.gs), copy all of it, and paste it in.
3. Press **+** next to **Files**, choose **HTML**, and name it `Page` (capital P, without `.html`). Replace its contents with [this Page.html](https://raw.githubusercontent.com/TemuulenDagvadorj/cloud-to-youtube/main/free/Page.html).
4. Open **Project Settings** (the gear) and tick **Show "appsscript.json" manifest file in editor**. Go back to the editor, open `appsscript.json`, and replace its contents with [this appsscript.json](https://raw.githubusercontent.com/TemuulenDagvadorj/cloud-to-youtube/main/free/appsscript.json).
5. Press **Save**.
6. Press **Deploy > New deployment**, choose **Web app** with the gear, and press **Deploy**. "Execute as" should say **Me**, and "Who has access" should say **Only myself**.
7. Press **Authorize access** and choose your account. Google says it hasn't verified the app. It's yours, so choose **Advanced**, then **Go to** your project. Tick every box.
8. Open the **web app URL** and bookmark it. This is your control page, and it works on a phone.

## Use it

1. Put **one short clip** in a Drive folder. In the Drive app, open the folder's menu and choose **Copy link**.
2. On your control page, paste the link, choose what's in it, and press **Add folder**.
3. Press **Start uploading** and check that it names the right channel. The first upload starts within about 10 minutes.
4. Check the clip in [YouTube Studio](https://studio.youtube.com). Then put in one large file, and after that the rest.

Verify your channel at [youtube.com/verify](https://www.youtube.com/verify) first, or YouTube rejects videos longer than 15 minutes.

The newest videos go first. **Upload first** above the list switches to the oldest. A video that is partly uploaded always finishes first.

You can close the page at any time. Your Drive files are only read, never changed.

The page shows your speed and a rough number of days left after the first few pieces have gone up. The list has room for roughly 1,500 to 2,000 videos.

## Update to a newer version

Keep the same project, because it holds your list. Replace the contents of `Code.gs` and `Page.html` with the new ones and press **Save**. Then press **Deploy > Manage deployments**, the pencil, choose **New version** under Version, and press **Deploy**. The address stays the same and uploads carry on.

## If something goes wrong

| You see | Do this |
|---|---|
| "YouTube or Drive isn't switched on under Services" | In the editor, press **+** next to **Services** and add **Drive API** and **YouTube Data API v3**. Then press Start uploading again. |
| The wrong channel name | The script uses the default channel of the account you signed in with. Set it up again from the right account. |
| "Google hasn't verified this app" with no way on | Accounts in Google's Advanced Protection can't approve personal scripts. |
| "Google is slowing this script down" | Nothing. It waits 10 minutes, then longer if needed, and resumes the same video. Google doesn't publish how much data a free script may move, so watch "sent today" to see what you really get. |
| An email about a failed trigger | Usually the daily limit. It carries on by itself the next day. |
| "This video may already be on your channel" | Check YouTube Studio before pressing Retry. |

To stop for good, press **Pause**, then delete the project at script.google.com.

Keep the project while you're still uploading. It holds the list of finished videos that prevents repeats.
