import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:getsms_gateway/src/app.dart';
import 'package:getsms_gateway/src/core.dart';

void main() {
  test('a job reads off a claimed outbox row', () {
    final j = SmsJob.fromRow({
      'id': 'a1',
      'channel': 'otp',
      'to_phone': ' +60123456789 ',
      'body': 'Your code is 1234',
      'attempts': 2,
    })!;
    expect(j.to, '+60123456789');
    expect(j.attempts, 2);
    expect(SmsJob.fromRow({'id': 'a2', 'to_phone': '', 'body': 'x'}), isNull);
  });

  test('the log hides numbers and never shows a sign-in code', () {
    expect(maskPhone('+60123456789'), '+6012****789');
    expect(maskPhone('0123456789'), '012****789');
    expect(maskPhone('12345'), '12345');
    final s = jobSummary(const SmsJob(id: 'x', channel: 'otp', to: '+60123456789', body: 'Your code is 4321'));
    expect(s, 'Sign-in code to +6012****789');
    expect(s, isNot(contains('4321')));
  });

  test('backoff doubles from five seconds to at most two minutes', () {
    expect([for (var i = 0; i <= 7; i++) backoffAfter(i).inSeconds], [0, 5, 10, 20, 40, 80, 120, 120]);
  });

  test('server refusals stop the gateway with a reason; network errors do not', () {
    expect(gatewayRefusal(Exception('HTTP 401 GATEWAY_KEY_INVALID: unpaired')), contains('no longer paired'));
    expect(gatewayRefusal(Exception('NOT_A_GATEWAY')), isNotNull);
    expect(gatewayRefusal(Exception('SocketException: Failed host lookup')), isNull);
    expect(describeError(Exception('SocketException: Failed host lookup')), 'No connection to the server.');
  });

  test('pairing codes are read as typed, and the pairing answer gives the key or why not', () {
    expect(normalizePairCode('abcd-2345 '), 'ABCD2345');
    expect(isPairCode('ABCD-2345'), isTrue);
    expect(isPairCode('ABCD-234'), isFalse);
    final key = 'k' * 64;
    expect(pairResult({'key': key, 'device': 'd1'}).key, key);
    expect(
      pairResult({'error': 'GATEWAY_PAIR_CODE', 'hint': 'That code is wrong or has expired.'}).error,
      'That code is wrong or has expired.',
    );
    expect(pairResult(null).error, contains('Please try again'));
    expect(gatewayRefusal(Exception('GATEWAY_KEY_INVALID')), contains('no longer paired'));
  });

  test('incoming SMS and SIMs read off the platform maps', () {
    final s = IncomingSms.fromMap({'id': 'p1', 'from': '+60199999999', 'body': 'Hi', 'at': 1700000000000})!;
    expect(s.at, DateTime.fromMillisecondsSinceEpoch(1700000000000));
    expect(IncomingSms.fromMap({'id': '', 'from': 'x'}), isNull);
    final sim = SimCard.fromMap({'id': 3, 'label': 'Maxis', 'number': '+60111', 'slot': 1})!;
    expect(sim.title, 'SIM 2 · Maxis (+60111)');
    expect(SimCard.fromMap({'label': 'x'}), isNull);
  });

  test('asking for new SMS eases off when quiet, never past 15 s', () {
    expect(pollAfter(Duration.zero), const Duration(seconds: 5));
    expect(pollAfter(const Duration(seconds: 59)), const Duration(seconds: 5));
    expect(pollAfter(const Duration(minutes: 1)), const Duration(seconds: 10));
    expect(pollAfter(const Duration(seconds: 119)), const Duration(seconds: 10));
    expect(pollAfter(const Duration(minutes: 2)), const Duration(seconds: 15));
    expect(pollAfter(const Duration(hours: 5)), const Duration(seconds: 15));
    expect(pollAfter(const Duration(minutes: 1), max: const Duration(seconds: 8)), const Duration(seconds: 8));
    expect(pollAfter(const Duration(hours: 1), every: const Duration(seconds: 20)), const Duration(seconds: 20));
  });

  test('with the admin\'s longest wait: 5 s, then 10 s, then that; under 10 s it caps the ramp', () {
    const m30 = Duration(seconds: 30);
    expect(pollAfter(Duration.zero, max: m30), const Duration(seconds: 5));
    expect(pollAfter(const Duration(seconds: 90), max: m30), const Duration(seconds: 10));
    expect(pollAfter(const Duration(minutes: 3), max: m30), m30);
    const m5 = Duration(seconds: 5);
    for (final q in [Duration.zero, const Duration(seconds: 90), const Duration(minutes: 3)]) {
      expect(pollAfter(q, max: m5), m5);
    }
    const m10 = Duration(seconds: 10);
    expect(pollAfter(const Duration(seconds: 30), max: m10), const Duration(seconds: 5));
    expect(pollAfter(const Duration(minutes: 3), max: m10), m10);
  });

  test('the longest wait reads off the heartbeat, else stays 15 s', () {
    expect(defaultPollQuietMax, const Duration(seconds: 15));
    expect(pollQuietMaxFrom(8), const Duration(seconds: 8));
    expect(pollQuietMaxFrom(60), const Duration(seconds: 60));
    expect(pollQuietMaxFrom(5.0), const Duration(seconds: 5));
    expect(pollQuietMaxFrom(' 20 '), const Duration(seconds: 20));
    for (final bad in [null, 4, 61, 0, -5, 7.5, double.nan, double.infinity, 'soon', '', true, const <int>[]]) {
      expect(pollQuietMaxFrom(bad), isNull, reason: '$bad');
    }
    final hb = GatewayHeartbeat.fromRow({'id': 'dev-9', 'label': 'Office', 'poll_max_seconds': 30});
    expect((hb.device, hb.pollQuietMax), ('dev-9', const Duration(seconds: 30)));
    final old = GatewayHeartbeat.fromRow({'id': 'dev-9', 'label': 'Office'});
    expect((old.device, old.pollQuietMax), ('dev-9', null), reason: 'a database before 0236');
    expect(GatewayHeartbeat.fromRow(null).device, isEmpty);
    expect(GatewayHeartbeat.fromRow({'id': 'dev-9', 'poll_max_seconds': 999}).pollQuietMax, isNull);
  });

  test('a server address as typed becomes a base URL; plain http only on the LAN', () {
    expect(normalizeServerUrl('sms.getcdn.link'), 'https://sms.getcdn.link');
    expect(normalizeServerUrl(' https://sms.getcdn.link/ '), 'https://sms.getcdn.link');
    expect(normalizeServerUrl('https://example.com:8443/sms/'), 'https://example.com:8443/sms');
    expect(normalizeServerUrl('http://192.168.1.20:8080'), 'http://192.168.1.20:8080');
    expect(normalizeServerUrl('http://nas.local:8080'), 'http://nas.local:8080');
    expect(normalizeServerUrl('http://sms.getcdn.link'), isNull, reason: 'no plain http over the internet');
    expect(normalizeServerUrl('ftp://x.y'), isNull);
    expect(normalizeServerUrl(''), isNull);
    expect(defaultServerUrl, 'https://sms.getcdn.link');
  });

  test('the version the admin page shows matches pubspec.yaml', () {
    final pubspec = File('pubspec.yaml').readAsStringSync();
    expect(RegExp(r'^version:\s*(\S+)', multiLine: true).firstMatch(pubspec)!.group(1), startsWith('$gatewayVersion+'));
  });
}
