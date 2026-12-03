// The gateway loop. While online it:
//   - says the phone is here (a heartbeat every minute), so the admin page
//     shows it online and the server knows which device row it is;
//   - asks every few seconds for the SMS routed to it, sends each from the
//     chosen SIM and reports how it went (every 5 s while there is work and
//     for a minute after, easing to every 10 s and then to the admin's
//     SMS_POLL_MAX_SECONDS when quiet, 15 s unless set, which each
//     heartbeat brings: `pollAfter`);
//   - hands every SMS the phone receives to the server, and only then drops
//     it from the phone's own queue, so nothing received is lost to a
//     dropped connection.
// A failed call to the server backs off (5 s doubling to 2 min) and keeps
// trying; a refusal (the phone was unpaired in the console) stops the
// gateway and says why, since retrying cannot fix it.
//
// Ported from GET.ride's gateway (get.ride/gateway/lib/src/engine.dart),
// whose loop this keeps; the server is get.sms's REST API instead of
// Supabase RPCs, and the internet-sharing relay is left out.
import 'dart:async';

import 'package:flutter/foundation.dart';

import 'backend.dart';
import 'core.dart';
import 'sms_platform.dart';

enum GatewayState { off, starting, online, reconnecting }

/// What the engine reads from the phone's settings when it needs it.
class GatewayConfig {
  const GatewayConfig({required this.deviceId, this.label, this.simNumber, this.subscriptionId});

  /// This install's stable id (not the server's device row id).
  final String deviceId;
  final String? label;
  final String? simNumber;
  final int? subscriptionId;
}

class GatewayEngine extends ChangeNotifier {
  GatewayEngine({
    required this.backend,
    required this.platform,
    required this.config,
    this.appVersion,
    this.appBuild,
    this.appCert,
    this.pollEvery = const Duration(seconds: 5),
    this.pollQuietMax = defaultPollQuietMax,
    this.heartbeatEvery = const Duration(minutes: 1),
    this.schedule = true,
    DateTime Function()? now,
  }) : _now = now ?? DateTime.now {
    platform.onUpdateFailed((error) {
      if (isSignatureRefusal(error) && _lastUpdateCode != null) {
        _refuse(_lastUpdateCode!);
      } else {
        _updateStatus = 'Update failed: $error';
        log.add(GatewayLogEntry(_now(), GatewayLogKind.error, _updateStatus!));
      }
      notifyListeners();
    });
  }

  final GatewayBackend backend;
  final SmsPlatform platform;
  final GatewayConfig Function() config;
  final String? appVersion;

  /// This app's versionCode, sent with each heartbeat, so the server offers
  /// only a newer app (in-app updates).
  final int? appBuild;

  /// SHA-256 of this app's signing certificate: the server offers only updates signed with it.
  final String? appCert;

  /// A build found signed with another key: never tried again, and told to the server.
  int? _refusedCode;
  int? get refusedCode => _refusedCode;

  /// A newer app the server offers, until it is installed.
  AppUpdate? _update;
  AppUpdate? get update => _update;

  /// What happened to the last install attempt, for the screen.
  String? _updateStatus;
  String? get updateStatus => _updateStatus;
  bool _updating = false;
  bool get updating => _updating;
  DateTime? _lastUpdateTry;
  int? _lastUpdateCode;

  /// How often to ask for new SMS while busy, and at most how long to wait
  /// once quiet (`pollAfter`) while the server hasn't said otherwise: the
  /// second is the longest a sign-in code can wait for this phone.
  final Duration pollEvery;
  final Duration pollQuietMax;

  /// The longest quiet wait in use: the admin's, as the last heartbeat
  /// answered it, else [pollQuietMax].
  Duration? _serverQuietMax;
  Duration get quietMax => _serverQuietMax ?? pollQuietMax;
  final Duration heartbeatEvery;

  /// False in tests, which drive [tick] themselves.
  final bool schedule;
  final DateTime Function() _now;

  final log = GatewayLog();
  final stats = GatewayStats();

  GatewayState _state = GatewayState.off;
  GatewayState get state => _state;

  /// Why the gateway stopped by itself, until it is started again.
  String? _stopReason;
  String? get stopReason => _stopReason;

  /// The server's id for this phone, once a heartbeat has been accepted.
  String? _device;
  String? get device => _device;

  Timer? _timer;
  StreamSubscription<IncomingSms>? _incomingSub;
  bool _busy = false;
  int _failures = 0;
  DateTime? _retryAt;
  DateTime? _lastHeartbeat;

  /// Battery and network for the admin page; never stops a heartbeat.
  Future<Map<String, Object?>?> _phoneStatus() async {
    try {
      final s = await platform.phoneStatus().timeout(const Duration(seconds: 3));
      return s.isEmpty ? null : s;
    } catch (_) {
      return null;
    }
  }

  /// When an SMS last came to be sent or was received (or the gateway
  /// started): how quiet it is, for [pollAfter].
  DateTime _lastWork = DateTime.fromMillisecondsSinceEpoch(0);

  /// When the next timed round is due ([_timer] is armed for it; rounds the
  /// phone starts itself, such as on a received SMS, do not wait for it).
  DateTime? _nextPoll;

  /// Received SMS not yet accepted by the server, by the phone's id.
  final _inbound = <String, IncomingSms>{};

  /// Jobs sent (or failed) whose report did not reach the server yet: not
  /// sent again, only reported again.
  final _unreported = <String, SmsSendResult>{};

  bool get running => _state != GatewayState.off;

  Future<void> start() async {
    if (running) return;
    _stopReason = null;
    _failures = 0;
    _retryAt = null;
    _lastHeartbeat = null;
    _lastWork = _now();
    _nextPoll = null;
    _setState(GatewayState.starting);
    _info('Gateway started.');
    await _safe(() => platform.startService('Starting…'));
    _incomingSub = platform.incoming.listen((sms) {
      _inbound.putIfAbsent(sms.id, () => sms);
      unawaited(tick());
    });
    for (final sms in await _safeValue(platform.pending, const <IncomingSms>[])) {
      _inbound.putIfAbsent(sms.id, () => sms);
    }
    // The round arms the timer for the next one (_arm).
    await tick();
  }

  Future<void> stop({String? reason}) async {
    if (!running) return;
    _timer?.cancel();
    _timer = null;
    // Not awaited: nothing depends on the cancel finishing, and a platform
    // stream may only acknowledge it later.
    unawaited(_incomingSub?.cancel());
    _incomingSub = null;
    _stopReason = reason;
    _device = null;
    if (reason != null) {
      log.add(GatewayLogEntry(_now(), GatewayLogKind.error, reason));
    } else {
      _info('Gateway stopped.');
    }
    _setState(GatewayState.off);
    await _safe(platform.stopService);
  }

  /// How long the next timed round waits, as quiet as it is now.
  Duration get pollInterval => pollAfter(_now().difference(_lastWork), every: pollEvery, max: quietMax);

  /// Arms one timer for the next round: when the backoff after a failure
  /// ends, else [pollInterval] after the last round ([pollAfter]: 5 s while
  /// busy, easing to [quietMax] when quiet). Every round that runs re-arms it, so
  /// a received or claimed SMS moves it to the busy interval at once, and
  /// nothing wakes the gateway between due times.
  void _arm() {
    _timer?.cancel();
    _timer = null;
    if (!schedule || !running) return;
    final now = _now();
    final retry = _retryAt;
    final due = retry != null && retry.isAfter(now) ? retry : (_nextPoll ?? now);
    final wait = due.difference(now);
    _timer = Timer(wait.isNegative ? Duration.zero : wait, () {
      _timer = null;
      unawaited(tick());
    });
  }

  /// One round: heartbeat when due, then received SMS, unsent reports and
  /// new jobs. Rounds never overlap.
  Future<void> tick() async {
    // A round already running re-arms the timer when it ends.
    if (!running || _busy) return;
    final now = _now();
    if (_retryAt != null && now.isBefore(_retryAt!)) {
      _arm();
      return;
    }
    _busy = true;
    try {
      if (_device == null || _lastHeartbeat == null || now.difference(_lastHeartbeat!) >= heartbeatEvery) {
        final c = config();
        final status = await _phoneStatus();
        final hb = await backend.heartbeat(
          deviceId: c.deviceId,
          label: c.label,
          simNumber: c.simNumber,
          appVersion: appVersion,
          appBuild: appBuild,
          appCert: appCert,
          updateRefused: _refusedCode,
          status: status,
        );
        _device = hb.device;
        _lastHeartbeat = now;
        _setQuietMax(hb.pollQuietMax);
        _setUpdate(hb.update);
      }
      final device = _device!;
      await _flushInbound(device);
      await _flushReports(device);
      await _sendJobs(device);
      _recovered();
      _nextPoll = _now().add(pollInterval);
      // Nothing in hand now: every SMS of this round is sent and reported.
      final u = _update;
      if (u != null &&
          u.versionCode != _refusedCode &&
          _unreported.isEmpty &&
          _inbound.isEmpty &&
          shouldAutoInstall(
            u,
            appBuild: appBuild,
            lastTry: _lastUpdateTry,
            lastTriedCode: _lastUpdateCode,
            now: _now(),
          )) {
        unawaited(installUpdate());
      }
    } catch (e) {
      final refusal = gatewayRefusal(e);
      if (refusal != null) {
        _busy = false;
        await stop(reason: refusal);
        return;
      }
      _failed(e);
    } finally {
      _busy = false;
    }
    _arm();
  }

  Future<void> _flushInbound(String device) async {
    for (final sms in _inbound.values.toList()) {
      await backend.receive(device, sms);
      _inbound.remove(sms.id);
      _lastWork = _now();
      stats.received++;
      log.add(GatewayLogEntry(_now(), GatewayLogKind.received, 'SMS from ${maskPhone(sms.from)}'));
      await _safe(() => platform.acknowledge([sms.id]));
      notifyListeners();
    }
  }

  Future<void> _flushReports(String device) async {
    for (final e in _unreported.entries.toList()) {
      await backend.report(device, e.key, ok: e.value.ok, error: e.value.error);
      _unreported.remove(e.key);
    }
  }

  Future<void> _sendJobs(String device) async {
    final jobs = await backend.claim(device);
    if (jobs.isEmpty) return;
    _lastWork = _now();
    final sub = config().subscriptionId;
    for (final job in jobs) {
      final result = await platform.send(job.to, job.body, subscriptionId: sub);
      if (result.ok) {
        stats.sent++;
        log.add(GatewayLogEntry(_now(), GatewayLogKind.sent, jobSummary(job)));
      } else {
        stats.failed++;
        log.add(GatewayLogEntry(_now(), GatewayLogKind.failed, '${jobSummary(job)}: ${result.error}'));
      }
      // Held until the server has it: a lost report must not send it twice.
      _unreported[job.id] = result;
      notifyListeners();
      await backend.report(device, job.id, ok: result.ok, error: result.error);
      _unreported.remove(job.id);
    }
    await _safe(() => platform.startService(_serviceText()));
  }

  /// [code] is signed with another key: stop trying it, and tell the server at once.
  void _refuse(int code) {
    _refusedCode = code;
    _updateStatus = reinstallAdvice;
    _lastHeartbeat = null; // the next round's heartbeat carries update_refused
    log.add(GatewayLogEntry(_now(), GatewayLogKind.error, 'Build $code is signed with another key: not installed.'));
  }

  void _setUpdate(AppUpdate? u) {
    final offer = u != null && (appBuild == null || u.versionCode > appBuild!) ? u : null;
    if (offer?.versionCode == _update?.versionCode && offer?.install == _update?.install) return;
    _update = offer;
    if (offer != null) _info('App update available: ${offer.label}.');
    notifyListeners();
  }

  /// Installs the offered update: downloads it, checks it, hands it to
  /// Android. On success Android replaces the app and it starts again by
  /// itself (MY_PACKAGE_REPLACED); the gateway comes back on if it was on.
  Future<UpdateOutcome?> installUpdate() async {
    final u = _update;
    if (u == null || _updating) return null;
    if (u.versionCode == _refusedCode) {
      _updateStatus = reinstallAdvice;
      notifyListeners();
      return UpdateOutcome.signatureMismatch;
    }
    _updating = true;
    _lastUpdateTry = _now();
    _lastUpdateCode = u.versionCode;
    _updateStatus = 'Downloading ${u.label}…';
    _info('Updating the app to ${u.label}.');
    notifyListeners();
    try {
      final (outcome, error) = await platform.installUpdate(u.url, u.sha256);
      _updateStatus = switch (outcome) {
        UpdateOutcome.installing => 'Installing ${u.label}… If Android asks, tap Update.',
        UpdateOutcome.needsPermission => 'Allow this app to install updates (Install unknown apps), then try again.',
        UpdateOutcome.failed => 'Update failed: ${error ?? 'unknown error'}',
        UpdateOutcome.signatureMismatch => reinstallAdvice,
      };
      if (outcome == UpdateOutcome.signatureMismatch) _refuse(u.versionCode);
      log.add(
        GatewayLogEntry(
          _now(),
          outcome == UpdateOutcome.failed || outcome == UpdateOutcome.signatureMismatch
              ? GatewayLogKind.error
              : GatewayLogKind.info,
          _updateStatus!,
        ),
      );
      return outcome;
    } finally {
      _updating = false;
      notifyListeners();
    }
  }

  /// Takes the admin's longest quiet wait from a heartbeat (null: keep
  /// [pollQuietMax]); the round that brought it arms the next one with it.
  void _setQuietMax(Duration? max) {
    final before = quietMax;
    _serverQuietMax = max;
    if (quietMax != before) {
      _info('Longest wait between asks: ${quietMax.inSeconds} s.');
      notifyListeners();
    }
  }

  void _recovered() {
    if (_failures > 0) _info('Connected again.');
    _failures = 0;
    _retryAt = null;
    if (_state != GatewayState.online) {
      _setState(GatewayState.online);
      unawaited(_safe(() => platform.startService(_serviceText())));
    }
  }

  void _failed(Object e) {
    _failures++;
    _retryAt = _now().add(backoffAfter(_failures));
    if (_failures == 1) log.add(GatewayLogEntry(_now(), GatewayLogKind.error, describeError(e)));
    if (_state != GatewayState.reconnecting) {
      _setState(GatewayState.reconnecting);
      unawaited(_safe(() => platform.startService('Reconnecting…')));
    } else {
      notifyListeners();
    }
  }

  String _serviceText() => 'Online · ${stats.sent} sent · ${stats.received} received';

  void _info(String text) => log.add(GatewayLogEntry(_now(), GatewayLogKind.info, text));

  void _setState(GatewayState s) {
    _state = s;
    notifyListeners();
  }

  /// The phone's side failing must not take the loop down with it.
  Future<void> _safe(Future<void> Function() f) async {
    try {
      await f();
    } catch (e) {
      if (kDebugMode) debugPrint('gateway platform: $e');
    }
  }

  Future<T> _safeValue<T>(Future<T> Function() f, T fallback) async {
    try {
      return await f();
    } catch (_) {
      return fallback;
    }
  }

  @override
  void dispose() {
    _timer?.cancel();
    unawaited(_incomingSub?.cancel());
    super.dispose();
  }
}
