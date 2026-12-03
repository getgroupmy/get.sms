// The server's side of the gateway: get.sms's /gateway API, called with the
// device key this phone got when it was paired (X-Device-Key). The calls and
// their answers have the shape of GET.ride's gateway RPCs (migrations 0120 /
// 0190), so the engine is the same.
import 'dart:async';
import 'dart:convert';

import 'package:http/http.dart' as http;

import 'core.dart';
import 'settings.dart';

abstract class GatewayBackend {
  /// Says this phone is here and can send SMS; returns its device id and the
  /// longest quiet wait between asks the server set.
  Future<GatewayHeartbeat> heartbeat({
    required String deviceId,
    String? label,
    String? simNumber,
    String? appVersion,
    int? appBuild,
    String? appCert,
    int? updateRefused,
    Map<String, Object?>? status,
  });

  /// The next jobs routed to this gateway, marked as sending.
  Future<List<SmsJob>> claim(String device, {int limit = 10});

  Future<void> report(String device, String jobId, {required bool ok, String? error});

  /// Hands the server an SMS this phone received.
  Future<void> receive(String device, IncomingSms sms);
}

/// A refusal or failure the server answered with; [toString] carries its
/// code (GATEWAY_KEY_INVALID…), which [gatewayRefusal] reads.
class GatewayHttpException implements Exception {
  GatewayHttpException(this.status, this.code, [this.hint]);

  final int status;
  final String code;
  final String? hint;

  @override
  String toString() => 'HTTP $status $code${hint == null ? '' : ': $hint'}';
}

/// get.sms over HTTPS. [server] and [key] are read on every call, so pairing
/// again takes effect at once.
class HttpGatewayBackend implements GatewayBackend {
  HttpGatewayBackend({
    required this.server,
    required this.key,
    http.Client? client,
    this.timeout = const Duration(seconds: 20),
  }) : _http = client ?? http.Client();

  final String Function() server;
  final String? Function() key;
  final http.Client _http;
  final Duration timeout;

  Future<Object?> _post(String path, Map<String, Object?> body) async {
    final k = key();
    if (k == null) throw GatewayHttpException(401, 'GATEWAY_KEY_INVALID');
    final r = await _http
        .post(
          Uri.parse('${server()}/gateway/$path'),
          headers: {'Content-Type': 'application/json', 'X-Device-Key': k},
          body: jsonEncode(body),
        )
        .timeout(timeout);
    return decodeAnswer(r.statusCode, r.body);
  }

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
    final row = await _post('heartbeat', {
      'status': ?status,
      'label': label,
      'sim_number': simNumber,
      'app_version': appVersion,
      'app_build': appBuild,
      'app_cert': ?appCert,
      'update_refused': ?updateRefused,
    });
    final hb = GatewayHeartbeat.fromRow(row);
    if (hb.device.isEmpty) throw GatewayHttpException(500, 'NOT_A_GATEWAY');
    return hb;
  }

  @override
  Future<List<SmsJob>> claim(String device, {int limit = 10}) async {
    final rows = await _post('claim', {'limit': limit});
    return [
      if (rows is List)
        for (final r in rows)
          if (r is Map) ?SmsJob.fromRow(Map<String, dynamic>.from(r)),
    ];
  }

  @override
  Future<void> report(String device, String jobId, {required bool ok, String? error}) =>
      _post('report', {'id': jobId, 'ok': ok, 'error': error});

  @override
  Future<void> receive(String device, IncomingSms sms) =>
      _post('receive', {'from': sms.from, 'body': sms.body, 'received_at': sms.at.toUtc().toIso8601String()});
}

/// The body of a 2xx answer, or the server's refusal as an exception. Pure.
Object? decodeAnswer(int status, String body) {
  Object? json;
  try {
    json = body.isEmpty ? null : jsonDecode(body);
  } on FormatException {
    json = null;
  }
  if (status >= 200 && status < 300) return json;
  final map = json is Map ? json : const {};
  final code = map['error'] ?? map['detail'] ?? 'HTTP_$status';
  final hint = map['hint'];
  throw GatewayHttpException(status, '$code', hint is String ? hint : null);
}

/// Pairs this phone with a code from the get.sms console; null when paired
/// (the key and server are kept in [settings]), else what to show.
Future<String?> pairGateway(
  GatewaySettings settings,
  String code, {
  required String server,
  String? appVersion,
  http.Client? client,
}) async {
  final c = client ?? http.Client();
  try {
    final r = await c
        .post(
          Uri.parse('$server/gateway/pair'),
          headers: {'Content-Type': 'application/json'},
          body: jsonEncode({
            'code': normalizePairCode(code),
            'device_id': settings.deviceId,
            'label': settings.label,
            'sim_number': settings.simNumber,
            'app_version': appVersion,
          }),
        )
        .timeout(const Duration(seconds: 20));
    Object? body;
    try {
      body = jsonDecode(r.body);
    } on FormatException {
      body = null;
    }
    final p = pairResult(body);
    if (p.key == null) return r.statusCode == 404 ? 'That address is not a get.sms server.' : p.error;
    settings.serverUrl = server;
    settings.gatewayKey = p.key;
    return null;
  } catch (_) {
    return "Couldn't reach $server. Check the address and this phone's connection, then try again.";
  } finally {
    if (client == null) c.close();
  }
}
