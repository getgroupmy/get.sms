import 'dart:async';

import 'package:getsms_gateway/src/backend.dart';
import 'package:getsms_gateway/src/core.dart';
import 'package:getsms_gateway/src/permissions.dart';
import 'package:getsms_gateway/src/sms_platform.dart';

class FakeBackend implements GatewayBackend {
  final heartbeats = <String>[];
  final queue = <SmsJob>[];
  final reports = <(String, bool, String?)>[];
  final received = <IncomingSms>[];

  /// How many times the phone asked for new SMS.
  int claims = 0;

  /// Thrown by the next call(s) while set.
  Object? failWith;

  /// Fails only report calls while set.
  Object? failReports;

  void _maybeFail() {
    final f = failWith;
    if (f != null) throw f;
  }

  /// What the heartbeat answers as the admin's longest quiet wait, in
  /// seconds (null: the field is missing, as from a database before 0236).
  Object? pollMaxSeconds;

  /// What the heartbeat offers as a newer app (the server's `update`).
  Map<String, Object?>? update;

  /// The build numbers, certificates and refused builds the phone sent.
  final appBuilds = <int?>[];
  final appCerts = <String?>[];
  final refusals = <int?>[];
  final statuses = <Map<String, Object?>?>[];

  @override
  Future<GatewayHeartbeat> heartbeat({
    required String deviceId,
    String? label,
    String? simNumber,
    String? appVersion,
    int? appBuild,
    String? appCert,
    int? updateRefused,
    Map<String, Object?>? status,
  }) async {
    _maybeFail();
    heartbeats.add(deviceId);
    statuses.add(status);
    appBuilds.add(appBuild);
    appCerts.add(appCert);
    refusals.add(updateRefused);
    return GatewayHeartbeat.fromRow({'id': 'dev-1', 'poll_max_seconds': ?pollMaxSeconds, 'update': ?update});
  }

  @override
  Future<List<SmsJob>> claim(String device, {int limit = 10}) async {
    _maybeFail();
    claims++;
    final jobs = queue.take(limit).toList();
    queue.removeRange(0, jobs.length);
    return jobs;
  }

  @override
  Future<void> report(String device, String jobId, {required bool ok, String? error}) async {
    _maybeFail();
    final f = failReports;
    if (f != null) throw f;
    reports.add((jobId, ok, error));
  }

  @override
  Future<void> receive(String device, IncomingSms sms) async {
    _maybeFail();
    received.add(sms);
  }
}

class FakeSms implements SmsPlatform {
  final sent = <(String, String, int?)>[];
  final acked = <String>[];
  final pendingList = <IncomingSms>[];
  final _incoming = StreamController<IncomingSms>.broadcast();
  final failTo = <String>{};
  String? serviceText;
  bool serviceRunning = false;
  bool optimized = true;
  List<SimCard> simList = const [];

  void receive(IncomingSms s) => _incoming.add(s);

  @override
  Future<SmsSendResult> send(String to, String body, {int? subscriptionId}) async {
    sent.add((to, body, subscriptionId));
    return failTo.contains(to) ? const SmsSendResult.failed('Radio off') : const SmsSendResult.sent();
  }

  @override
  Stream<IncomingSms> get incoming => _incoming.stream;

  @override
  Future<List<IncomingSms>> pending() async => List.of(pendingList);

  @override
  Future<void> acknowledge(List<String> ids) async {
    acked.addAll(ids);
    pendingList.removeWhere((s) => ids.contains(s.id));
  }

  @override
  Future<List<SimCard>> sims() async => simList;

  @override
  Future<void> startService(String text) async {
    serviceRunning = true;
    serviceText = text;
  }

  @override
  Future<void> stopService() async => serviceRunning = false;

  @override
  Future<bool> batteryOptimized() async => optimized;

  @override
  Future<void> requestBatteryExemption() async => optimized = false;

  Future<void> Function()? resume;

  @override
  void onResume(Future<void> Function() resume) => this.resume = resume;

  int? build = 3;

  /// What the phone says about its battery and network.
  Map<String, Object?> status = const {'battery': 80, 'charging': false, 'operator': 'Maxis', 'network_type': '5G'};

  @override
  Future<Map<String, Object?>> phoneStatus() async => status;
  bool canInstall = true;
  int installSettingsOpened = 0;

  /// Every install asked (url, sha256), and what the phone answers.
  final installs = <(String, String)>[];
  (UpdateOutcome, String?) installAnswer = (UpdateOutcome.installing, null);

  void Function(String error)? updateFailed;

  @override
  void onUpdateFailed(void Function(String error) handle) => updateFailed = handle;

  @override
  Future<int?> appBuild() async => build;

  String? cert = 'a' * 64;

  @override
  Future<String?> appCert() async => cert;

  @override
  Future<bool> canInstallUpdates() async => canInstall;

  @override
  Future<void> openInstallSettings() async => installSettingsOpened++;

  @override
  Future<(UpdateOutcome, String?)> installUpdate(String url, String sha256) async {
    installs.add((url, sha256));
    return installAnswer;
  }
}

class FakePermissions implements GatewayPermissions {
  FakePermissions([Map<GatewayPermission, bool>? state]) : state = {...?state};

  final Map<GatewayPermission, bool> state;
  final requested = <GatewayPermission>[];

  /// What a request grants.
  bool grantOnRequest = true;

  @override
  Future<bool> granted(GatewayPermission p) async => state[p] ?? false;

  @override
  Future<bool> request(GatewayPermission p) async {
    requested.add(p);
    if (grantOnRequest) state[p] = true;
    return state[p] ?? false;
  }

  @override
  Future<void> openSettings() async {}
}
