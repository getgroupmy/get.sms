# get.sms Gateway

An Android app that turns a phone with a SIM into a get.sms gateway: it sends the SMS the server
routes to it (sign-in codes, notifications, marketing) and hands every SMS the phone receives to
the server.

Ported from GET.ride's gateway (`getgroupmy/get.ride`, `gateway/`): the same engine, SMS sending
and receiving, foreground service and watchdog. What changed: it talks to get.sms's REST API
(`/gateway/*`, with the device key in `X-Device-Key`) instead of Supabase RPCs, the server address
can be set when pairing (default `https://sms.getcdn.link`), and the internet-sharing relay for
test sessions is left out.

It is its own app because Google Play only lets the default SMS app send SMS in the background. It
is installed from its APK instead, from get.sms's download page **<https://sms.getcdn.link/app>**
(a QR code and a download button). An owner puts the APK there in the console (Phones → Gateway
app): an upload, or fetched from the `gateway-latest` release that `.github/workflows/gateway.yml`
publishes on every change to `main` once a release key is set.

## Setting up a gateway phone

1. Install the APK (allow "install unknown apps" for the browser once).
2. Pair it: in the get.sms console open **Phones → Get a pairing code** and type the code into the
   app (once; the code lasts 10 minutes). The phone keeps a device key of its own and never needs a
   sign-in; removing it in the console disconnects it.
3. Allow SMS, phone and notifications; allow unrestricted battery use, or Android pauses the
   gateway while the screen is off.
4. On a dual-SIM phone pick the sending SIM; type the SIM's number and a name, as the console
   will show them.
5. Turn the gateway on. In the console's **Apps**, tick this phone for the apps it should carry.

While online it shows an ongoing notification. It comes back by itself after a restart, an app
update or being swiped away, as long as it was left on and battery use is unrestricted.

## Updates

The app updates itself from the get.sms server's download page (`lib/src/engine.dart`, `AppUpdater.kt`):
- **Knowing an update exists:** each heartbeat sends this app's versionCode, and the server answers with a newer one when there is one.
- **Installing:** when no SMS is in hand, the app downloads it, checks its SHA-256 and installs it with Android's PackageInstaller. From Android 12, after the first self-update, no tap is needed.
- **Allowing it:** the first time, allow "Install unknown apps" from the app's **Allow app updates** button.
- **Signing:** builds must be signed with the same release key (`scripts/setup_signing_key.sh`).

## How it works

- `lib/src/engine.dart`: the loop. A heartbeat every minute, then every 5 s while busy (easing to
  the server's `poll_max_seconds` when quiet) it hands over received SMS, claims the SMS routed to
  it, sends each and reports it. A lost connection backs off and retries; a refusal (the phone was
  unpaired) stops it with the reason. A received SMS leaves the phone's queue only once the server
  has it; a sent SMS is never sent twice because its report was lost.
- `lib/src/backend.dart`: the REST calls (`pair`, `heartbeat`, `claim`, `report`, `receive`).
- `android/app/src/main/kotlin/…`: sending (`SmsSender`, multipart, one answer per SMS), receiving
  (`SmsReceiver` → `InboxStore`, on disk), SIMs, the foreground service (`GatewayService`) and the
  watchdog (`GatewayWatchdog`).

```bash
flutter test            # core, backend, engine and screen tests
flutter build apk --release
```

A build for another server address by default: `flutter build apk --dart-define=GETSMS_SERVER_URL=https://sms.example.com`.
