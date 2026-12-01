// The get.sms Gateway's rules, with no Flutter or HTTP in them: what a
// job is, how a phone number is shown in the log, how long to wait after a
// failure, and what a server refusal means to the person holding the phone.

/// An SMS the server handed this gateway to send (POST /gateway/claim).
class SmsJob {
  const SmsJob({required this.id, required this.channel, required this.to, required this.body, this.attempts = 1});

  final String id;

  /// `otp`, `transactional`, `support`, `marketing` or `console`.
  final String channel;
  final String to;
  final String body;

  /// How many times it has been claimed, this one included.
  final int attempts;

  /// Null for a row that is not a job this app can send.
  static SmsJob? fromRow(Map<String, dynamic> r) {
    final id = '${r['id'] ?? ''}';
    final to = '${r['to_phone'] ?? ''}'.trim();
    final body = '${r['body'] ?? ''}';
    if (id.isEmpty || to.isEmpty || body.isEmpty) return null;
    return SmsJob(
      id: id,
      channel: '${r['channel'] ?? ''}',
      to: to,
      body: body,
      attempts: (r['attempts'] as num?)?.toInt() ?? 1,
    );
  }
}

/// An SMS this phone received, waiting to be handed to the server. [id] is
/// the phone's own, so a message is acknowledged (and dropped from the
/// phone's queue) only once the server has it.
class IncomingSms {
  const IncomingSms({required this.id, required this.from, required this.body, required this.at});

  final String id;
  final String from;
  final String body;
  final DateTime at;

  static IncomingSms? fromMap(Map<Object?, Object?> m) {
    final id = '${m['id'] ?? ''}';
    final from = '${m['from'] ?? ''}'.trim();
    if (id.isEmpty || from.isEmpty) return null;
    final ms = m['at'];
    return IncomingSms(
      id: id,
      from: from,
      body: '${m['body'] ?? ''}',
      at: ms is num ? DateTime.fromMillisecondsSinceEpoch(ms.toInt()) : DateTime.now(),
    );
  }
}

/// A SIM in the phone, as Android lists it.
class SimCard {
  const SimCard({required this.subscriptionId, required this.label, this.number, this.slot});

  final int subscriptionId;
  final String label;
  final String? number;
  final int? slot;

  String get title {
    final n = number?.trim() ?? '';
    final s = slot == null ? '' : 'SIM ${slot! + 1} · ';
    return n.isEmpty ? '$s$label' : '$s$label ($n)';
  }

  static SimCard? fromMap(Map<Object?, Object?> m) {
    final id = m['id'];
    if (id is! num) return null;
    final number = '${m['number'] ?? ''}'.trim();
    return SimCard(
      subscriptionId: id.toInt(),
      label: '${m['label'] ?? 'SIM'}'.trim().isEmpty ? 'SIM' : '${m['label']}'.trim(),
      number: number.isEmpty ? null : number,
      slot: (m['slot'] as num?)?.toInt(),
    );
  }
}

/// How a send went on the phone's radio.
class SmsSendResult {
  const SmsSendResult.sent() : ok = true, error = null;
  const SmsSendResult.failed(this.error) : ok = false;

  final bool ok;
  final String? error;
}

/// A phone number as the log shows it: the country code and the last three
/// digits, the rest hidden (`+6012*****789`). The log is on a phone that may
/// sit on a desk; it should not be a list of everyone's numbers.
String maskPhone(String phone) {
  final p = phone.trim();
  final digits = p.replaceAll(RegExp(r'\D'), '');
  if (digits.length <= 5) return p;
  final head = p.startsWith('+') ? '+${digits.substring(0, 4)}' : digits.substring(0, 3);
  final tail = digits.substring(digits.length - 3);
  final hidden = digits.length - (head.replaceAll('+', '').length) - 3;
  return '$head${'*' * (hidden < 0 ? 0 : hidden)}$tail';
}

/// What the log says about a job: its channel and masked number, never the
/// text of a sign-in code.
String jobSummary(SmsJob j) {
  final what = switch (j.channel) {
    'otp' => 'Sign-in code',
    'marketing' => 'Marketing',
    'support' || 'support_message' => 'Support message',
    'transactional' => 'Notification',
    'console' => 'Test from the console',
    _ => 'SMS',
  };
  return '$what to ${maskPhone(j.to)}';
}

/// How long a quiet gateway waits between asks for new SMS, by how long it
/// has been since the last one came in ([quiet]): [every] (5 s) for the
/// first minute, twice that for the next, then [max] (15 s unless the admin
/// set another, [pollQuietMaxFrom]). Never longer than [max], so a max under
/// 10 s caps the second step too. Work resets it, so a burst of sign-ins and
/// resends is served at full speed.
///
/// Nothing tells the phone an SMS is queued (no push, no realtime: the
/// paired phone has no account session to subscribe with), so this is also
/// the longest a sign-in code waits for the phone: [max] is kept low for
/// that, not raised to a minute. Pure.
Duration pollAfter(Duration quiet, {Duration every = const Duration(seconds: 5), Duration max = defaultPollQuietMax}) {
  final d = quiet < const Duration(minutes: 1)
      ? every
      : quiet < const Duration(minutes: 2)
      ? every * 2
      : max;
  if (d > max) return max < every ? every : max;
  return d < every ? every : d;
}

/// The longest a quiet gateway waits between asks when the server doesn't
/// say ([pollAfter]).
const defaultPollQuietMax = Duration(seconds: 15);

/// The server's SMS_POLL_MAX_SECONDS, as the heartbeat answers it in seconds; null when missing or not a whole number
/// of 5–60 seconds, so the gateway keeps [defaultPollQuietMax]. Pure.
Duration? pollQuietMaxFrom(Object? seconds) {
  final n = seconds is num ? seconds : (seconds is String ? num.tryParse(seconds.trim()) : null);
  if (n == null || !n.isFinite || n != n.roundToDouble()) return null;
  final s = n.toInt();
  if (s < 5 || s > 60) return null;
  return Duration(seconds: s);
}

/// What the server answers a heartbeat with: this phone's device row id, and
/// the longest quiet wait the admin set (null: not said, or not valid).
class GatewayHeartbeat {
  const GatewayHeartbeat(this.device, {this.pollQuietMax, this.update});

  /// Reads the heartbeat's answer; [device] is empty when it has no id.
  factory GatewayHeartbeat.fromRow(Object? row) => GatewayHeartbeat(
    row is Map ? '${row['id'] ?? ''}' : '',
    pollQuietMax: row is Map ? pollQuietMaxFrom(row['poll_max_seconds']) : null,
    update: row is Map ? AppUpdate.fromMap(row['update']) : null,
  );

  final String device;
  final Duration? pollQuietMax;

  /// A newer Gateway app the server offers (null: this one is the latest).
  final AppUpdate? update;
}

/// How the server wants a newer app installed.
enum UpdateInstall {
  /// The console asked: install at once.
  now,

  /// Install by itself at a quiet moment.
  auto,

  /// Only offer it: the person holding the phone taps Update.
  manual,
}

/// A newer Gateway app on the server's download page (heartbeat's `update`).
class AppUpdate {
  const AppUpdate({
    required this.versionCode,
    required this.url,
    required this.sha256,
    this.versionName,
    this.size,
    this.install = UpdateInstall.manual,
  });

  final int versionCode;
  final String? versionName;
  final String url;

  /// Checked before installing: a changed or broken download is never installed.
  final String sha256;
  final int? size;
  final UpdateInstall install;

  String get label => versionName == null ? 'build $versionCode' : '$versionName ($versionCode)';

  /// Null for anything that is not a usable offer (an https URL, a SHA-256). Pure.
  static AppUpdate? fromMap(Object? m) {
    if (m is! Map) return null;
    final code = m['version_code'];
    final url = '${m['url'] ?? ''}';
    final sha = '${m['sha256'] ?? ''}'.toLowerCase();
    final u = Uri.tryParse(url);
    if (code is! num || code <= 0 || u == null || !(u.scheme == 'https' || u.scheme == 'http') || u.host.isEmpty) {
      return null;
    }
    if (!RegExp(r'^[0-9a-f]{64}$').hasMatch(sha)) return null;
    return AppUpdate(
      versionCode: code.toInt(),
      versionName: m['version_name'] is String ? m['version_name'] as String : null,
      url: url,
      sha256: sha,
      size: (m['size'] as num?)?.toInt(),
      install: switch (m['install']) {
        'now' => UpdateInstall.now,
        'auto' => UpdateInstall.auto,
        _ => UpdateInstall.manual,
      },
    );
  }
}

/// What the phone's side answered when asked to install an update.
enum UpdateOutcome {
  /// Handed to Android; the app restarts as the new version (or Android asks first).
  installing,

  /// "Install unknown apps" is off for this app: the person must allow it once.
  needsPermission,

  /// Not installed (download failed, checksum wrong, refused); see the error.
  failed,

  /// Signed with another key than this app: Android will never install it over
  /// this app. Not tried again; the app must be reinstalled from the download page once.
  signatureMismatch,
}

/// Whether Android's own answer to an install means "signed with another key". Pure.
bool isSignatureRefusal(String error) =>
    error.contains('UPDATE_INCOMPATIBLE') || error.toLowerCase().contains('signatures do not match');

/// What the app says when an update is signed with another key. Pure.
const reinstallAdvice =
    'This update is signed with another key, so Android will not install it over this app. '
    'Uninstall this app, install it again from the download page (/app) and pair it again, once; '
    'after that, updates install by themselves.';

/// Whether an offer should be installed now, by itself. Pure.
///
/// [now]: the console asked: at once, but not more than every 5 minutes.
/// [auto]: once per version every 30 minutes, so a refused install
/// (Android asked and nobody tapped) is not repeated every minute.
bool shouldAutoInstall(AppUpdate u, {int? appBuild, DateTime? lastTry, int? lastTriedCode, required DateTime now}) {
  if (appBuild != null && u.versionCode <= appBuild) return false;
  if (u.install == UpdateInstall.manual) return false;
  if (lastTry == null || lastTriedCode != u.versionCode) return true;
  final gap = u.install == UpdateInstall.now ? const Duration(minutes: 5) : const Duration(minutes: 30);
  return now.difference(lastTry) >= gap;
}

/// How long to wait before talking to the server again after [failures]
/// failures in a row: 5 s, doubling, at most two minutes.
Duration backoffAfter(int failures) {
  if (failures <= 0) return Duration.zero;
  final s = 5 * (1 << (failures - 1).clamp(0, 10));
  return Duration(seconds: s > 120 ? 120 : s);
}

/// Why the server refused, in words for the person holding the phone; null
/// when it is not a refusal (a network failure, worth retrying).
String? gatewayRefusal(Object error) {
  final s = '$error';
  if (s.contains('NOT_A_GATEWAY')) {
    return 'The server does not know this phone as a gateway. Turn the gateway off and on again.';
  }
  if (s.contains('GATEWAY_KEY_INVALID')) {
    return 'This phone is no longer paired. Unpair it, then pair it again from the get.sms console → Phones.';
  }
  return null;
}

/// A short, readable form of a failure for the log.
String describeError(Object error) {
  final s = '$error'.replaceAll(RegExp(r'\s+'), ' ').trim();
  if (s.contains('SocketException') || s.contains('ClientException') || s.contains('Failed host lookup')) {
    return 'No connection to the server.';
  }
  return s.length > 160 ? '${s.substring(0, 157)}...' : s;
}

enum GatewayLogKind { sent, failed, received, info, error }

class GatewayLogEntry {
  const GatewayLogEntry(this.at, this.kind, this.text);

  final DateTime at;
  final GatewayLogKind kind;
  final String text;
}

/// The newest [capacity] entries, newest first.
class GatewayLog {
  GatewayLog({this.capacity = 200});

  final int capacity;
  final List<GatewayLogEntry> _entries = [];

  List<GatewayLogEntry> get entries => List.unmodifiable(_entries);

  void add(GatewayLogEntry e) {
    _entries.insert(0, e);
    if (_entries.length > capacity) _entries.removeRange(capacity, _entries.length);
  }
}

/// What this session has done.
class GatewayStats {
  int sent = 0;
  int failed = 0;
  int received = 0;
}

/// A pairing code as typed: letters and digits only, in capitals
/// (`abcd-2345` → `ABCD2345`). Pure.
String normalizePairCode(String typed) => typed.toUpperCase().replaceAll(RegExp(r'[^A-Z0-9]'), '');

/// Whether [typed] is a whole pairing code (8 characters, from the get.sms
/// console → Phones → Get a pairing code).
bool isPairCode(String typed) => normalizePairCode(typed).length == 8;

/// What POST /gateway/pair answered: the device key to keep, or the
/// sentence to show. Pure.
({String? key, String? error}) pairResult(Object? body) {
  final map = body is Map ? body : const {};
  final key = map['key'];
  if (key is String && key.length >= 32) return (key: key, error: null);
  final hint = map['hint'];
  if (hint is String && hint.trim().isNotEmpty) return (key: null, error: hint.trim());
  return (key: null, error: 'Pairing did not answer properly. Please try again.');
}

/// The get.sms server this phone talks to, unless set at pairing.
const defaultServerUrl = String.fromEnvironment('GETSMS_SERVER_URL', defaultValue: 'https://sms.getcdn.link');

/// A server address as typed, made into a base URL (`sms.example.com/` →
/// `https://sms.example.com`); null when it cannot be one. Plain http only
/// for a LAN or local address. Pure.
String? normalizeServerUrl(String typed) {
  var t = typed.trim();
  if (t.isEmpty) return null;
  if (!t.contains('://')) t = 'https://$t';
  final u = Uri.tryParse(t);
  if (u == null || u.host.isEmpty || (u.scheme != 'https' && u.scheme != 'http')) return null;
  if (u.scheme == 'http' && !_isLocalHost(u.host)) return null;
  final path = u.path.endsWith('/') ? u.path.substring(0, u.path.length - 1) : u.path;
  return '${u.scheme}://${u.host}${u.hasPort ? ':${u.port}' : ''}$path';
}

bool _isLocalHost(String host) =>
    host == 'localhost' ||
    host.endsWith('.local') ||
    host.startsWith('10.') ||
    host.startsWith('192.168.') ||
    RegExp(r'^172\.(1[6-9]|2\d|3[01])\.').hasMatch(host) ||
    host.startsWith('127.');
