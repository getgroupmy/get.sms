// The REST side: what the phone sends to get.sms and how it reads the answers.
import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:getsms_gateway/src/backend.dart';
import 'package:getsms_gateway/src/core.dart';
import 'package:getsms_gateway/src/settings.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:shared_preferences/shared_preferences.dart';

void main() {
  late List<http.Request> seen;
  late Map<String, (int, Object?)> answers;

  MockClient mock() => MockClient((req) async {
    seen.add(req);
    final (status, body) = answers[req.url.path] ?? (404, {'detail': 'Not Found'});
    return http.Response(jsonEncode(body), status, headers: {'content-type': 'application/json'});
  });

  setUp(() {
    seen = [];
    answers = {};
  });

  test('every call carries the device key; claim reads the rows', () async {
    answers['/gateway/heartbeat'] = (200, {'id': 'dev_1', 'poll_max_seconds': 20});
    answers['/gateway/claim'] = (
      200,
      [
        {'id': 'msg_1', 'channel': 'otp', 'to_phone': '+60123456789', 'body': 'Code 1234', 'attempts': 1},
        {'id': '', 'to_phone': 'x', 'body': 'skipped'},
      ],
    );
    answers['/gateway/report'] = (200, {'ok': true});
    answers['/gateway/receive'] = (200, {'id': 'in_1'});
    final b = HttpGatewayBackend(server: () => 'https://sms.test', key: () => 'k' * 64, client: mock());

    final hb = await b.heartbeat(deviceId: 'install', label: 'Office', simNumber: '+601', appVersion: '1.0.0');
    expect((hb.device, hb.pollQuietMax), ('dev_1', const Duration(seconds: 20)));
    final jobs = await b.claim('dev_1', limit: 5);
    expect(jobs.single.id, 'msg_1');
    expect(jsonDecode(seen[1].body), {'limit': 5});
    await b.report('dev_1', 'msg_1', ok: false, error: 'No mobile service.');
    expect(jsonDecode(seen[2].body), {'id': 'msg_1', 'ok': false, 'error': 'No mobile service.'});
    await b.receive('dev_1', IncomingSms(id: 'p1', from: '+6019', body: 'STOP', at: DateTime.utc(2026, 12, 1, 10)));
    expect(jsonDecode(seen[3].body), {'from': '+6019', 'body': 'STOP', 'received_at': '2026-12-01T10:00:00.000Z'});
    await b.heartbeat(deviceId: 'install', status: {'battery': 41, 'charging': true});
    expect(jsonDecode(seen[4].body)['status'], {'battery': 41, 'charging': true});
    expect(seen.every((r) => r.headers['X-Device-Key'] == 'k' * 64), isTrue);
  });

  test('an unpaired phone is a refusal the engine stops on; a 5xx is worth retrying', () async {
    answers['/gateway/heartbeat'] = (401, {'error': 'GATEWAY_KEY_INVALID', 'hint': 'Pair again.'});
    final b = HttpGatewayBackend(server: () => 'https://sms.test', key: () => 'k' * 64, client: mock());
    Object? err;
    try {
      await b.heartbeat(deviceId: 'install');
    } catch (e) {
      err = e;
    }
    expect(gatewayRefusal(err!), contains('no longer paired'));
    expect(() => decodeAnswer(502, '<html>Bad gateway</html>'), throwsA(isA<GatewayHttpException>()));
    try {
      decodeAnswer(502, '');
    } catch (e) {
      expect(gatewayRefusal(e), isNull);
    }
  });

  test('no key at all is the same refusal, without calling the server', () async {
    final b = HttpGatewayBackend(server: () => 'https://sms.test', key: () => null, client: mock());
    await expectLater(b.claim('d'), throwsA(predicate((e) => gatewayRefusal(e!) != null)));
    expect(seen, isEmpty);
  });

  test('pairing keeps the key and the server, or shows the server\'s sentence', () async {
    SharedPreferences.setMockInitialValues({});
    final settings = await GatewaySettings.load();
    answers['/gateway/pair'] = (400, {'error': 'GATEWAY_PAIR_CODE', 'hint': 'That code is wrong or has expired.'});
    expect(
      await pairGateway(settings, 'abcd-2345', server: 'https://sms.test', client: mock()),
      'That code is wrong or has expired.',
    );
    expect(settings.paired, isFalse);
    expect(jsonDecode(seen.single.body)['code'], 'ABCD2345');

    answers['/gateway/pair'] = (200, {'key': 'k' * 64, 'device': 'dev_1', 'label': 'Office'});
    expect(await pairGateway(settings, 'ABCD-2345', server: 'https://sms.test', client: mock()), isNull);
    expect((settings.gatewayKey, settings.serverUrl), ('k' * 64, 'https://sms.test'));
  });

  test('a server that is not get.sms says so', () async {
    SharedPreferences.setMockInitialValues({});
    final settings = await GatewaySettings.load();
    expect(
      await pairGateway(settings, 'ABCD2345', server: 'https://other.test', client: mock()),
      'That address is not a get.sms server.',
    );
  });
}
