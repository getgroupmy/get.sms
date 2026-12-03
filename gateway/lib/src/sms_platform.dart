// The phone's side of the gateway: sending and receiving SMS, listing SIMs,
// and the foreground service that keeps the gateway running with the screen
// off. Implemented in Kotlin (android/app/src/main/kotlin/.../MainActivity.kt);
// an interface so the engine can be tested without a phone.
import 'dart:async';

import 'package:flutter/services.dart';

import 'core.dart';

abstract class SmsPlatform {
  /// Sends [body] to [to] from the SIM [subscriptionId] (the default SIM when
  /// null) and completes once the radio has reported every part.
  Future<SmsSendResult> send(String to, String body, {int? subscriptionId});

  /// SMS as they arrive, while the app is running.
  Stream<IncomingSms> get incoming;

  /// SMS received but not yet acknowledged, including any that arrived while
  /// the app was closed.
  Future<List<IncomingSms>> pending();

  /// Drops SMS the server now has from the phone's queue.
  Future<void> acknowledge(List<String> ids);

  Future<List<SimCard>> sims();

  /// Starts (or updates the text of) the ongoing "Gateway online" notification
  /// that keeps the app running in the background.
  Future<void> startService(String text);

  Future<void> stopService();

  /// Whether Android may pause the app to save battery, which would stop the
  /// gateway while the screen is off.
  Future<bool> batteryOptimized();

  /// Asks Android to let the gateway run unrestricted.
  Future<void> requestBatteryExemption();

  /// Calls [resume] whenever the service is restarted without the gateway
  /// asking (by Android, after a restart, or by the watchdog).
  void onResume(Future<void> Function() resume);

  /// This app's versionCode (null when Android does not say).
  Future<int?> appBuild();

  /// Battery, mobile network and internet connection, for the admin page:
  /// battery (0-100), charging, operator, network_type (2G…5G), signal_level
  /// (0-4), signal_dbm, internet (wifi, mobile…). What Android does not say is left out.
  Future<Map<String, Object?>> phoneStatus();

  /// SHA-256 of this app's signing certificate (null when Android does not say).
  Future<String?> appCert();

  /// Whether Android lets this app install updates ("Install unknown apps").
  Future<bool> canInstallUpdates();

  /// Opens Android's "Install unknown apps" switch for this app.
  Future<void> openInstallSettings();

  /// Downloads [url], checks its SHA-256 is [sha256], and hands it to
  /// Android's installer. On success the app is replaced and restarts.
  Future<(UpdateOutcome, String?)> installUpdate(String url, String sha256);

  /// Calls [handle] when Android refuses an update after it was handed over
  /// (e.g. signed with another key).
  void onUpdateFailed(void Function(String error) handle);
}

class MethodChannelSmsPlatform implements SmsPlatform {
  static const _methods = MethodChannel('getsms.gateway/sms');
  static const _events = EventChannel('getsms.gateway/sms_in');

  @override
  Future<SmsSendResult> send(String to, String body, {int? subscriptionId}) async {
    try {
      final r = await _methods.invokeMapMethod<String, Object?>('send', {
        'to': to,
        'body': body,
        'subscriptionId': subscriptionId,
      });
      if (r?['ok'] == true) return const SmsSendResult.sent();
      return SmsSendResult.failed('${r?['error'] ?? 'The phone did not send it.'}');
    } on PlatformException catch (e) {
      return SmsSendResult.failed(e.message ?? e.code);
    }
  }

  @override
  Stream<IncomingSms> get incoming => _events
      .receiveBroadcastStream()
      .map((e) {
        return e is Map ? IncomingSms.fromMap(e) : null;
      })
      .where((e) => e != null)
      .cast<IncomingSms>();

  @override
  Future<List<IncomingSms>> pending() async {
    final list = await _methods.invokeListMethod<Object?>('pending') ?? const [];
    return [
      for (final m in list)
        if (m is Map) ?IncomingSms.fromMap(m),
    ];
  }

  @override
  Future<void> acknowledge(List<String> ids) => _methods.invokeMethod('acknowledge', {'ids': ids});

  @override
  Future<List<SimCard>> sims() async {
    try {
      final list = await _methods.invokeListMethod<Object?>('sims') ?? const [];
      return [
        for (final m in list)
          if (m is Map) ?SimCard.fromMap(m),
      ];
    } on PlatformException {
      return const [];
    }
  }

  @override
  Future<void> startService(String text) => _methods.invokeMethod('startService', {'text': text});

  @override
  Future<void> stopService() => _methods.invokeMethod('stopService');

  @override
  Future<bool> batteryOptimized() async => await _methods.invokeMethod<bool>('batteryOptimized') ?? false;

  @override
  Future<void> requestBatteryExemption() => _methods.invokeMethod('requestBatteryExemption');

  Future<void> Function()? _resume;
  void Function(String error)? _updateFailed;
  bool _handling = false;

  @override
  void onUpdateFailed(void Function(String error) handle) {
    _updateFailed = handle;
    _handle();
  }

  @override
  Future<int?> appBuild() async {
    try {
      return (await _methods.invokeMethod<num>('appBuild'))?.toInt();
    } on PlatformException {
      return null;
    }
  }

  @override
  Future<Map<String, Object?>> phoneStatus() async {
    try {
      return await _methods.invokeMapMethod<String, Object?>('phoneStatus') ?? const {};
    } on PlatformException {
      return const {};
    } on MissingPluginException {
      return const {};
    }
  }

  @override
  Future<String?> appCert() async {
    try {
      return await _methods.invokeMethod<String>('appCert');
    } on PlatformException {
      return null;
    }
  }

  @override
  Future<bool> canInstallUpdates() async => await _methods.invokeMethod<bool>('canInstallUpdates') ?? false;

  @override
  Future<void> openInstallSettings() => _methods.invokeMethod('openInstallSettings');

  @override
  Future<(UpdateOutcome, String?)> installUpdate(String url, String sha256) async {
    try {
      final r = await _methods.invokeMapMethod<String, Object?>('installUpdate', {'url': url, 'sha256': sha256});
      final error = r?['error'] as String?;
      return switch (r?['status']) {
        'installing' => (UpdateOutcome.installing, null),
        'needs_permission' => (UpdateOutcome.needsPermission, error),
        'signature_mismatch' => (UpdateOutcome.signatureMismatch, error),
        _ => (UpdateOutcome.failed, error ?? 'The phone could not install it.'),
      };
    } on PlatformException catch (e) {
      return (UpdateOutcome.failed, e.message ?? e.code);
    }
  }

  @override
  void onResume(Future<void> Function() resume) {
    _resume = resume;
    _handle();
  }

  /// One handler for everything native calls on the channel.
  void _handle() {
    if (_handling) return;
    _handling = true;
    _methods.setMethodCallHandler((call) async {
      switch (call.method) {
        case 'resume':
          await _resume?.call();
        case 'updateResult':
          final a = call.arguments;
          if (a is Map && a['status'] == 'failed') _updateFailed?.call('${a['error'] ?? 'not installed'}');
      }
    });
  }
}
