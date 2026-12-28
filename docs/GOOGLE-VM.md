# Run it on a free Google Cloud VM

You can do all of this from a phone browser. You copy and paste five commands and never need to install anything. Use Wi-Fi if you can; the setup pages use a little data, and the videos never touch your phone.

**Cost:** Google's [free tier](https://cloud.google.com/free/docs/compute-getting-started) covers one `e2-micro` VM, its address and a 30 GB disk in the regions used here, and Google lists traffic to YouTube and Drive as [free](https://cloud.google.com/vpc/network-pricing). You still need a billing account with a card. In **Billing > Budgets & alerts**, add a small budget such as $5 so that Google emails you about any charge.

## Part A: create the server

1. Open [console.cloud.google.com](https://console.cloud.google.com). Create a project called `cloud-to-youtube` and turn on billing when asked.
2. Check that the project's name shows at the top. Open [Cloud Shell](https://shell.cloud.google.com) and wait for the prompt. If it isn't using your project, run this with your own project ID:

   ```bash
   gcloud config set project YOUR-PROJECT-ID
   ```

3. Turn on the services. Press **Authorize** if asked.

   ```bash
   gcloud services enable compute.googleapis.com drive.googleapis.com photospicker.googleapis.com youtube.googleapis.com
   ```

4. Create the server and let web traffic in:

   ```bash
   gcloud compute addresses create c2y-ip --region us-central1 && gcloud compute firewall-rules create c2y-web --allow tcp:80,tcp:443 --target-tags c2y && gcloud compute instances create cloud-to-youtube --zone us-central1-a --machine-type e2-micro --image-family debian-12 --image-project debian-cloud --boot-disk-size 30GB --boot-disk-type pd-standard --address c2y-ip --tags c2y --no-service-account --no-scopes
   ```

   The result includes an **EXTERNAL_IP**, such as `34.12.34.56`. Copy it.

## Part B: get a free address

1. Open [duckdns.org](https://www.duckdns.org) and sign in.
2. Type a name, such as `myvideos`, and press **add domain**.
3. Replace the **current ip** with your EXTERNAL_IP and press **update ip**.

Your address is `myvideos.duckdns.org`. Use your own name wherever you see it below.

## Part C: let the app use your Google account

1. Open [Google Auth Platform](https://console.cloud.google.com/auth/overview) and press **Get started**. Enter an app name and your email, choose **External**, and finish.
2. Open **Data access > Add or remove scopes**. Paste these into the manual box, add them, and press **Save**:

   ```text
   https://www.googleapis.com/auth/drive.readonly
   https://www.googleapis.com/auth/photospicker.mediaitems.readonly
   https://www.googleapis.com/auth/youtube
   ```

3. Open **Audience** and press **Publish app**. It must say **In production**, or the sign-in stops working after 7 days. You can ignore requests to verify the app: it's only for you.
4. Open **Clients > Create client** and choose **Web application**. Under **Authorised redirect URIs** add this, with your name in it:

   ```text
   https://myvideos.duckdns.org/oauth/callback
   ```

5. Press **Create**. Keep the **client ID** and **client secret** on screen or in a password manager. Don't share the secret.

## Part D: install the app

1. Back in [Cloud Shell](https://shell.cloud.google.com), connect to the server. The first time, answer `y` if asked.

   ```bash
   gcloud compute ssh cloud-to-youtube --zone us-central1-a
   ```

2. When the prompt changes to the server's name, run:

   ```bash
   curl -fsSL https://raw.githubusercontent.com/TemuulenDagvadorj/cloud-to-youtube/main/deploy/vm-setup.sh -o setup.sh && bash setup.sh
   ```

3. Answer the questions: your address, the client ID, the client secret, and a new password for the app. The secret and password stay invisible as you paste them.

It takes several minutes on this small server. It's finished when it says **Ready**.

## Part E: first uploads

1. Check that your channel is verified at [youtube.com/verify](https://www.youtube.com/verify), so that videos over 15 minutes are accepted.
2. Open your address and sign in with the password you chose.
3. In **Settings**, connect **Drive and Photos**, then **YouTube**. Google says it hasn't verified the app. It's yours, so choose **Advanced**, then **Go to** your app. Tick every box.
4. In **Add videos**, add one short clip. Check it in YouTube Studio.
5. Add one large video and check that too. Then queue the rest and close the page.

## Later

**Update the app.** Connect as in Part D step 1, then run this. Your settings and queue are kept, and uploads carry on from where they stopped.

```bash
bash setup.sh
```

**Something isn't working.** Connect to the server and look at the latest messages:

```bash
cd cloud-to-youtube && sudo docker compose logs --tail 40
```

| Problem | Fix |
|---|---|
| The script says the address isn't answering | Check that DuckDNS shows your EXTERNAL_IP, then run `bash setup.sh` again. |
| `redirect_uri_mismatch` | The URI in Part C step 4 must match your address exactly, starting with `https://`. |
| You typed a wrong ID, secret or password | Run `rm ~/cloud-to-youtube/.env` on the server, then `bash setup.sh`. You'll need to connect both accounts again. The queue is kept. |

**Remove everything.** This deletes the server and its record of what was uploaded. Your Drive, Photos and YouTube videos stay.

```bash
gcloud compute instances delete cloud-to-youtube --zone us-central1-a && gcloud compute addresses delete c2y-ip --region us-central1 && gcloud compute firewall-rules delete c2y-web
```
