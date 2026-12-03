# get.sms

A self-hosted SMS gateway for **get.ride** and any other app, over one REST API.
Android phones with ordinary SIMs send and receive the SMS; get.sms queues them, routes them to
phones, retries, tells your apps what happened by signed webhook, and gives you an admin console
at **`https://sms.getcdn.link/admin`**. No SMS provider, no per-message fees beyond your SIM's own.

It is GET.ride's gateway made standalone: the Android app and the queue are ported from
`getgroupmy/get.ride` (`gateway/` and migrations `0120`, `0190`, `0236`), and the server follows
`getgroupmy/get.ekyc` (FastAPI and SQLite in one Docker container, API clients with keys,
signed webhooks, a console with sign-in sessions and roles, a hash-chained audit trail, `/guide`,
a Cloudflare tunnel to a `*.getcdn.link` hostname).

| | |
|---|---|
| **Send** | `POST /v1/messages` (or `/batch`, up to 100). Numbers are normalised (`012-345 6789` → `+60123456789`); long texts are split into parts on the phone |
| **OTP** | `POST /v1/otp` sends a code, `POST /v1/otp/verify` checks it. Only a keyed hash of the code is stored; in the console log only owners see the digits |
| **OTP by SMS** | Users text the app's number: the keyword (get.sms texts a code back), or a code the app shows (nothing sent back). Switched on or off per app, by the console or the app itself; only allowed country codes ever get a reply |
| **Receive** | SMS the phones receive reach the apps that take them (`sms.received` webhook, `GET /v1/inbox`) |
| **Routing** | Each app picks its phones (or any phone). Several phones share the load and cover for each other |
| **Reliability** | A failed SMS goes back to the queue for any of the app's phones, up to 3 tries. A phone that dies mid-send has its SMS taken again after 5 minutes. A received SMS leaves the phone only once the server has it |
| **Priority** | OTP first, then transactional and support, then marketing |
| **Limits** | Per-app daily limit; one OTP per number every 30 s; messages expire if no phone sent them in time |
| **Privacy** | Message text encrypted at rest (AES-256-GCM), erased 30 days after it is finished; API keys, device keys and pairing codes stored as hashes only; sign-in code digits are shown to owners only in the console |
| **App download** | `https://sms.getcdn.link/app`: a QR code and a download button for the Gateway APK, to open on the phone itself. Owners upload the APK in Phones → Gateway app (or fetch it from the GitHub release) |
| **Console** | Overview, Phones (pair, pause, remove), Apps (keys, webhooks, phones, limits), Messages (search, cancel, retry), Inbox, Send, Users and roles, Audit, Changelog |
| **Updates** | Changelog tab: every version the server has run, and for owners a one-tap update (pull, install, check the new version starts, roll back if not, restart), as in get.ekyc |
| **App builds** | Changelog tab → Gateway app: says whether the APK on `/app` was built from the latest app code, lists the app changes since, and builds a new APK on GitHub Actions with one tap (reusing a CI build of the same code when there is one) |

## How it works

This is how get.ride's gateway works, kept as it is:

1. **Pairing.** An admin gets an 8-character code in the console (**Phones → Get a pairing code**,
   valid 10 minutes). The Gateway app sends it to `POST /gateway/pair` and gets a device key of its
   own (only its hash is stored). The phone never signs in; removing it in the console unpairs it.
2. **The loop** (`gateway/lib/src/engine.dart`). The phone sends a heartbeat every minute, and every
   5 s while busy (easing to 15 s when quiet) it hands over received SMS (`/gateway/receive`),
   claims the SMS routed to it (`/gateway/claim`), sends each from the chosen SIM and reports it
   (`/gateway/report`). Nothing pushes to the phone, so the quiet wait is also the longest an OTP
   waits. A failed call backs off (5 s doubling to 2 min); an unpaired key stops the gateway with
   the reason.
3. **On the phone** (`gateway/android/.../*.kt`). `SmsSender` sends multipart SMS and waits for the
   radio's answer for every part. `SmsReceiver` stores every incoming SMS on disk (`InboxStore`)
   even while the app is closed. A foreground service with a wake lock keeps it running with the
   screen off; a watchdog brings it back after a reboot, an update or the app being swiped away.
4. **On the server** (`app/service.py`). Claiming hands each SMS to one phone (queued SMS of the
   apps that phone carries, highest priority first). A report marks it sent, or puts it back in the
   queue until it has been tried `SMS_MAX_ATTEMPTS` times. Final states go to the app's webhook
   after the database commits.

```
your app ──POST /v1/messages──▶ get.sms ◀──claim / report / receive (HTTPS, device key)── Android phone + SIM ──SMS──▶ people
          ◀── signed webhooks ──         (queue, routing, retries, console)
```

## Quick start

Two ways to run it: **natively on the Mac mini** (how `sms.getcdn.link` runs today, next to
get.ekyc and get.ocr) or **with Docker** (Synology NAS, or any machine with Docker).

### On the Mac mini (native, no Docker)

`sms.getcdn.link` is served by the Mac mini's existing `getride-ekyc` Cloudflare tunnel, which
sends it to `http://localhost:8510` (`ekyc.getcdn.link` → 8080 and `ocr.getcdn.link` → 8090 share
that tunnel; 8100 is taken by GET.route). Once:

```bash
git clone https://github.com/getgroupmy/get.sms.git ~/get.sms
```

```bash
~/get.sms/scripts/install_macos.sh
```

The script asks for your Mac password once and then:
- installs Python 3.12 with Homebrew if needed, and get.sms's packages in `.venv`;
- creates `.env`, making `SMS_ADMIN_TOKEN` and `SMS_STORAGE_KEY` on the Mac without showing
  them. It never replaces secrets already there.
- installs get.sms as a startup service (`/Library/LaunchDaemons/link.getcdn.sms.plist`), like
  get.ekyc's: it starts at boot before anyone logs in, runs as you, and restarts if it stops;
- checks that it answers.

Run it again at any time; it is safe. `scripts/install_macos.sh --uninstall` removes the service
and keeps `.env` and `data/`.

Then:

1. **Back up `SMS_STORAGE_KEY`** from `~/get.sms/.env` to your password manager. Without it the
   stored message text cannot be read.
2. Open `https://sms.getcdn.link/admin` and choose **Use the admin token instead**. The token is
   shown on the Mac with `grep ^SMS_ADMIN_TOKEN ~/get.sms/.env`. Create your owner user under
   **Users**, then sign in with it.

**Updating:** use **Changelog → Check for updates → Update now** in the console (owners). Or,
from the terminal:

```bash
cd ~/get.sms && git pull && .venv/bin/pip install -r requirements.txt && sudo launchctl kickstart -k system/link.getcdn.sms
```

Either way, the Changelog tab records what changed.

| | |
|---|---|
| Logs | `~/get.sms/data/getsms.log` |
| Status | `sudo launchctl print system/link.getcdn.sms \| grep -E "state\|last exit"` |
| Restart | `sudo launchctl kickstart -k system/link.getcdn.sms` |
| Another port | Set `SMS_PORT` in `.env`, point the tunnel's `sms.getcdn.link` route at it, run the script again |

If `https://sms.getcdn.link` shows Cloudflare **502**, get.sms is not answering on its port: check
the log. A 502 with a log that says `SMS_ADMIN_TOKEN must be at least 24 characters` means `.env`
has no secrets, and running the script again fills them in. A JSON error that is not get.sms's
(e.g. `X-Route-Key`) means another program has the port.

### With Docker

```bash
cp .env.example .env
```

Put two secrets in `.env`:

```bash
openssl rand -hex 32      # SMS_ADMIN_TOKEN
```

```bash
openssl rand -base64 32   # SMS_STORAGE_KEY
```

```bash
docker compose up -d --build
```

Open `http://localhost:8090/admin`, choose **Use the admin token instead**, and create the first
console user (an **owner**) under **Users**. Sign in with it from then on; the token stays as a
fallback. Then pair a phone under **Phones** and link an app under **Apps**.

### On the GET Synology (instead of the Mac mini)

Only one machine can serve `sms.getcdn.link`. To move it to the NAS, remove the
`sms.getcdn.link` route from the Mac's `getride-ekyc` tunnel first, then:

1. In File Station create `docker/sms` on volume1. Make the data folder over SSH and hand it to the
   container's user (uid 10001):

   ```bash
   cd /volume1/docker/sms && mkdir -p data && sudo chown 10001 data && chmod 700 data
   ```

2. Copy this repository's files into `/volume1/docker/sms`. Copy `.env.example` to `.env` there and
   fill in `SMS_ADMIN_TOKEN`, `SMS_STORAGE_KEY`, `SMS_DATA_PATH=/volume1/docker/sms/data` and
   `TUNNEL_TOKEN`. Type the secrets on the NAS; never send them through chat, email or git.
   **Back up `SMS_STORAGE_KEY` separately**: without it the stored message text cannot be read.
3. In Cloudflare Zero Trust, create a tunnel (for example `getsms`) and add the public hostname
   `sms.getcdn.link` with service **HTTP** `sms:8080`. Copy its token into `TUNNEL_TOKEN`.
4. Over SSH: `docker compose --profile tunnel up -d --build` (Container Manager's Project screen
   does not pass `--profile`).
5. Check `https://sms.getcdn.link/health`. It answers `"service": "get.sms"` (so installers and monitors can
   tell it from another program on the port) and `"status": "ok"` once a phone is online
   (`"no_phone_online"` before).

No router port is opened and Cloudflare provides HTTPS. The `/v1/*` and `/gateway/*` paths must stay
reachable from the internet (apps and phones call them). Put `/admin*` behind Cloudflare Access or a
WAF rule if you want the console reachable only by your team; it has its own sign-in either way
(scrypt passwords, lock-out after repeated failures, `SameSite=Strict` session cookie).

**Docker on a Mac** also works (OrbStack or Docker Desktop, with "start at login"). The Mac mini
runs get.sms natively instead (above), so its tunnel points at `localhost:8510`, not at the
compose service.

## Gateway phones

The app is in [`gateway/`](gateway/README.md). Every push to `main` builds it (the APK is in the
run's artifacts) and, with a release key in the repository's secrets, publishes it as the
`gateway-latest` release.

Phones install it from **`https://sms.getcdn.link/app`**: a QR code to scan with the phone, and a
download button on the phone itself. get.sms serves the APK from its own data folder. An owner adds
it in the console under **Phones → Gateway app**: **Upload APK**, or **Fetch from GitHub** once the
release is published (`SMS_APK_SOURCE_URL`). Uploads must be a real APK, and every upload is in the
audit trail. Only owners can upload, because every gateway phone installs what is there.

**When the app's code changes**, the console's **Changelog → Gateway app** says so. It compares
the code the APK on `/app` was built from (`gateway/lib`, `gateway/android` and the pubspec files)
with the latest code, and lists the app commits since. **Build new APK** then:
1. reuses a CI build of exactly that code if one exists (CI builds on every push that changes
   `gateway/`); otherwise it starts the "Gateway app" workflow on GitHub and waits for it
   (about 5–10 minutes);
2. downloads the APK and puts it on `/app`, with the commit and run it came from;
3. adds an entry to the changelog.

Phones get the new version by downloading it again from `/app`.

This needs `SMS_GITHUB_TOKEN` in `.env`: a fine-grained GitHub token for `getgroupmy/get.sms` with
**Actions: read and write**. GitHub requires a token to download build files even from a public
repository. Restart get.sms after adding it.

### Battery, network, alerts and the hourly report

With app 1.2.0 or later, each phone reports its battery (and whether it is charging), its mobile
network (carrier, 2G/3G/4G/5G, signal 0–4 and dBm, of the SIM that sends SMS) and how it reaches the
internet (Wi-Fi or mobile data) once a minute. The **Overview** and **Phones** tables show them; a
phone with an older app shows "app too old".

**Phones → Alerts and reports by SMS** (owners, admins, operators):

- **Send to**: up to 10 numbers, and a **brand name** for the `RM0 <brand>:` that SMS to Malaysian
  numbers start with.
- **Battery alerts** at one or more levels, e.g. `50, 20, 10`: when a phone that is not charging falls
  to a level, one SMS names the phone, its battery and its network. Each level alerts once; charging
  the phone (or 5 points back above the level) arms it again.
- **Hourly report**: just after each hour in which SMS went out, the SMS sent in that hour, today and
  this month, overall, by channel and by phone (Bulk360 as one), and the failed ones:

  ```
  get.sms report 19:00-20:00 3 Dec
  Sent hour/today/month
  All: 3/4/5
  otp: 2/3/3
  transactional: 1/1/1
  Samsung S25Ultra: 2/3/4
  Bulk360: 1/1/1
  Failed hour/today: 1/1
  ```

  Hours, days and months are in `SMS_TIMEZONE` (`Asia/Kuala_Lumpur` unless set). The card previews
  this hour so far and can send a test SMS or the report at once.

Alerts and reports go out like any SMS: from the phones, or "Phones, then Bulk360" when Bulk360 is set
up. They use the channels `alert` and `report`, which the report itself does not count.

### In-app updates

Phones update the Gateway app themselves, from the APK on `/app`:

1. In each check-in (every minute) the phone sends its build number. If `/app` has a newer build,
   get.sms answers with its version, download address and SHA-256.
2. With `SMS_APP_AUTO_UPDATE=true` (the default), the phone installs it by itself at the end of a
   round, when no SMS is in hand. With `false`, the app only shows **Update to …**. Either way,
   **Phones → Update app** in the console makes a phone install it at its next check-in.
3. The phone downloads the APK, checks the SHA-256, and hands it to Android's installer. Android
   installs it only over an app signed with the same key, so the release key (below) must be set.
4. The first time, the app needs **Allow app updates** ("Install unknown apps") once, and Android
   asks **Update?** on the phone. On Android 12 and newer, later updates install without a tap.
5. The app restarts as the new version and the gateway comes back on by itself. Pairing, SIM and
   settings stay. The console shows each phone's version, and the audit trail records each update.

**Signing keys are checked first.** get.sms reads the signing certificate of the APK on `/app`, and
each phone reports its app's certificate in its check-ins. An update signed with another key is not
offered, because Android would refuse it ("signatures do not match"). The console shows that phone as
**needs reinstall**. The app checks again after downloading, before installing. If the key differs,
or Android refuses for that reason, it stops trying that build and tells get.sms. A phone marked
needs reinstall must uninstall the app, install it from `/app` and pair again, once. The cure for
good is the release signing key below.

CI numbers every build with its run number, so each one is newer than the last. get.sms reads
the version from the APK's manifest (uploads included), and refuses an APK that isn't the Gateway
app (`my.getgroup.getsms_gateway`).

### The app's release signing key

Android installs an update only if it is signed with the same key as the installed app. Without a
release key, each CI build gets a throwaway key, so phones have to uninstall and pair again. Set it
up once, on your own computer (the private key goes straight from there to GitHub's encrypted
secrets):

```bash
brew install gh && gh auth login
```

```bash
~/get.sms/scripts/setup_signing_key.sh
```

The script:
- makes a 4096-bit key valid for 30 years;
- keeps a copy in `~/get.sms-signing` (readable only by you);
- sets the four `ANDROID_KEY*` Actions secrets;
- prints the certificate's SHA-256.

It refuses to replace an existing key unless given `--replace`.

**Back up `~/get.sms-signing`** (password manager or encrypted backup). If the key is lost, the
next key forces every phone to uninstall and pair again.

From then on, every CI build is release-signed, and on `main` it is published as the
`gateway-latest` release. Each build marks itself `release` or `debug` (`signing.txt` in the
artifact). **Build new APK** reuses only release-signed builds, and asks for a new build while the
APK on `/app` has a temporary key. Phones with an older build uninstall it once, install from
`/app` and pair again; after that, updates install over it.

1. Open `https://sms.getcdn.link/app` on an Android 8+ phone with a SIM (or scan its QR), tap
   **Download the app** and install it (allow "install unknown apps" for the browser once).
2. Type the pairing code from **Phones**. The server field is `https://sms.getcdn.link` unless you
   change it (plain `http://` is accepted only for a LAN address, for testing).
3. Allow SMS, phone and notifications, and **unrestricted battery use**, or Android pauses the
   gateway while the screen is off.
4. On a dual-SIM phone choose the sending SIM; type the SIM's number and a name.
5. Turn the gateway on. In **Apps**, tick this phone for the apps it should carry (or leave none
   ticked so an app uses any phone).

It is its own app, not part of any store app, because Google Play only lets the default SMS app send
SMS in the background. Carriers cap how many SMS a SIM may send; spread bulk sending over several
phones and SIMs.

## Linking an app

Full walk-through with curl, Node/Deno, Python, PHP and a Supabase edge function: **`/guide`**
(`https://sms.getcdn.link/guide`). Interactive API reference: **`/docs`**.

```bash
curl -X POST https://sms.getcdn.link/v1/messages \
  -H "X-API-Key: sk_…" -H "Content-Type: application/json" \
  -d '{"to": "+60123456789", "body": "Your driver Ali is 2 minutes away.", "external_ref": "booking-1042"}'
```

| Call | What it does |
|---|---|
| `POST /v1/messages` | Queue one SMS: `to`, `body`, optional `channel` (`otp`, `transactional`, `support`, `marketing`), `external_ref`, `ttl_minutes`, `device_id`, `route` (`phones`, `bulk360`, `fallback`) |
| `POST /v1/messages/batch` | Up to 100, all or nothing |
| `GET /v1/messages/{id}`, `GET /v1/messages` | Status: `queued`, `sending`, `sent`, `failed`, `expired`, `cancelled` |
| `DELETE /v1/messages/{id}` | Cancel one no phone has taken |
| `POST /v1/otp`, `POST /v1/otp/verify`, `GET /v1/otp/{id}` | One-time codes |
| `GET /v1/inbox` | SMS the app's phones received (when the app takes them) |
| `GET /v1/sms-otp`, `PATCH /v1/sms-otp`, `POST /v1/otp/inbound` | OTP by SMS request: settings and numbers, switch on or off, start an inbound check |
| `GET /v1/devices`, `GET /v1/me` | The app's phones and whether they are online; its limit and use today |

Webhooks: `message.sent`, `message.failed`, `message.expired`, `message.cancelled`,
`message.delivered` and `message.undelivered` (Bulk360 only), `sms.received`,
`otp.requested`, `otp.verified`, `otp.refused`,
signed `X-GetSMS-Signature: sha256=HMAC(secret, timestamp + "." + body)` with `X-GetSMS-Timestamp`,
retried after 5 s, 30 s and 2 min. Message events never include the text.

### Branding (Malaysian numbers)

Malaysian rules (MCMC) want an SMS to start with the price and the sender's brand. Every SMS the
gateway phones send to a `+60` number therefore starts with **`RM0 <brand>: `**, e.g.
`RM0 GET.ride: Your GET.ride code is 547849. Do not share it.` Set the brand per app under
**Apps → Edit → Brand name** (up to 20 characters; the Apps list shows it, or a red *needed*).

- An app without a brand cannot send to `+60` numbers through the phones (`422`); other countries
  need none and get none. Console sends without an app take a brand in the Send form.
- Your `body` stays as you sent it; the phone gets the branded text. The prefix counts towards
  `segments`. A text that already starts with `RM0` is left as it is.
- Bulk360 adds its own `RM0` line, so SMS sent through Bulk360 (route `bulk360`, or `fallback` when
  Bulk360 takes over) are not branded again.

### get.ride

get.ride today queues SMS in its own `sms_outbox` (Supabase) for its own gateway phone. To move a
channel onto get.sms without changing the app: create an app here for get.ride, keep its key in the
edge functions' secrets (`GETSMS_KEY`), and where get.ride queues an SMS for the gateway, call
`POST /v1/messages` instead (the guide has the edge-function code). OTP can stay get.ride's own
(send its text with `channel: "otp"`) or use `/v1/otp`. That change is get.ride work and has not
been made in that repository. As with get.ekyc, get.ride's rule from `docs/NAS.md` applies: the app
must keep working when the NAS is off, so keep a fallback for sign-in codes.

## Bulk360 (paid route)

Besides the phones, get.sms can send through [Bulk360](https://sms.360.my/developers/v3.0), a
Malaysian SMS provider (paid per SMS). Each app chooses in **Apps → Sends by**, and one message can
override it with `"route"` in `POST /v1/messages`:

| Route | |
|---|---|
| `phones` | The gateway phones only (the default) |
| `bulk360` | Bulk360 only; phones never take these |
| `fallback` | Phones first. Bulk360 takes it when none of the app's phones is online, when no phone took it within `SMS_FALLBACK_AFTER_SECONDS` (60), or when the phones used up their tries. A message sent to a chosen `device_id` never falls back |

Set up in the console's **Bulk360** tab (owners and admins):

1. In Bulk360: **Configurations → HTTP API**, turn the API on and **Create Connection** (APP_KEY and
   APP_SECRET). **Configurations → Whitelist IPs**: add the server's outgoing IP
   (`curl -4 ifconfig.me` on the server: Bulk360 has no IPv6, so it sees the IPv4 address). Without
   it every send is refused with 403 ("Message API not enabled, requested IP not whitelisted").
2. **Bulk360 tab → Add an account**: name, APP_KEY and APP_SECRET. The secret is stored encrypted and
   never shown again. The balance is checked at once. Add as many accounts as you like.
3. **Delivery reports → Make the address**, and paste it into Bulk360's **Delivery Notification Hook**
   for every account. Or set `SMS_BULK360_DN_TOKEN` in `.env` (`openssl rand -hex 24`).
4. Only with Bulk360's 2-way messaging: **Incoming messages (2-way) → Make the address**, paste it into
   Bulk360's **Incoming Message Hook**, and save the 2-way number. Or set `SMS_BULK360_MO_TOKEN`.
   SMS sent to that number show in the Inbox (phone column: Bulk360), go to apps that take received SMS
   (`sms.received`, with `provider: "bulk360"` and `sim_number` the 2-way number), and can be OTP by SMS
   requests for apps that tick **Bulk360 2-way number** under **Apps → OTP by SMS**. Bulk360 does not
   publish the hook's fields, so get.sms reads the usual names; if one arrives it cannot read, the audit
   trail records `bulk360.incoming_unrecognised` with the field names (never the values).
5. Set an app to **Bulk360** or **Phones, then Bulk360** under **Apps → Edit**. Optionally tie it to one
   account (e.g. to bill one app to its own account).

Accounts are tried from the top of the list (↑/↓ to reorder; **Turn off** to skip one). If an account
cannot send for an account reason (out of credit, suspended, wrong key, IP not whitelisted), the same
SMS goes to the next account at once. A content refusal fails the message, as another account would
refuse it too. An app tied to one account never moves to another; if that account is off, its SMS
fail and say why. A key in `.env` (`SMS_BULK360_KEY`, `SMS_BULK360_SECRET`) still works: it shows as
"From .env", tried first, and is changed in `.env`.

Bulk360's "OK" only means accepted: the message is `sent` with `provider: "bulk360"`. Its delivery
report then fills `delivery` (`delivered` or `undelivered`, with `operator`) and sends the app a
`message.delivered` or `message.undelivered` webhook; a later `SENT` report never undoes
`delivered`. Account errors (wrong key, IP not whitelisted, out of credit, suspended) fail the
message at once and show under **Overview → Bulk360**; a network error or Bulk360 500 is tried
again every 30 s until the message expires. Bulk360 puts `RM0 ` in front of texts to Malaysian
numbers, so 156 characters fit in one SMS.

## Console roles

| Role | Can |
|---|---|
| owner | Everything, including console users and updates |
| admin | Everything except console users and updates |
| operator | Phones and the queue (cancel, retry, send); no API keys, no message text |
| developer | Their own apps, keys and those apps' messages |
| auditor | Read only, including the audit trail; no message text |

## Configuration

All settings are `SMS_*` environment variables; see [`.env.example`](.env.example). The important ones:
`SMS_DEFAULT_COUNTRY_CODE` (60), `SMS_MAX_ATTEMPTS` (3), `SMS_DEFAULT_TTL_MINUTES` (60),
`SMS_POLL_MAX_SECONDS` (15), `SMS_RETENTION_DAYS` (30), `SMS_OTP_TTL_SECONDS` (300).

## Development

```bash
python -m venv .venv && . .venv/bin/activate && pip install -r requirements-dev.txt
```

```bash
pytest -q && ruff check app tests
```

```bash
SMS_ADMIN_TOKEN=dev-admin-token-0123456789abcdef SMS_STORAGE_KEY=$(openssl rand -base64 32) SMS_DATA_DIR=./data uvicorn app.main:app --reload --port 8090
```

The gateway app: `cd gateway && flutter test` (see [`gateway/README.md`](gateway/README.md)).

| Path | |
|---|---|
| `app/service.py` | The queue: pairing, claim, report, receive, OTP, housekeeping |
| `app/routers/messages.py` | The apps' API (`/v1`) |
| `app/routers/gateway.py` | The phones' API (`/gateway`) |
| `app/routers/admin.py`, `session.py` | The console's API and sign-in |
| `app/static/admin.html`, `guide.html` | The console and the integration guide |
| `app/system.py` | Version, one-tap update and the changelog |
| `scripts/install_macos.sh` | Native install on a Mac as a startup service |
| `app/apk.py`, `app/routers/download.py`, `app/static/app.html` | The Gateway app download page (`/app`) |
| `gateway/` | The Android Gateway app (Flutter + Kotlin) |
