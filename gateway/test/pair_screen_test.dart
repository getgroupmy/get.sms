// Pairing: the code typed once, the key kept, no sign-in.
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:getsms_gateway/src/app.dart';
import 'package:getsms_gateway/src/pair_screen.dart';
import 'package:getsms_gateway/src/settings.dart';
import 'package:shared_preferences/shared_preferences.dart';

void main() {
  for (final b in Brightness.values) {
    testWidgets('the code goes to pairing once it is whole, and a refusal is shown (${b.name})', (tester) async {
      final tried = <(String, String)>[];
      await tester.pumpWidget(
        MaterialApp(
          theme: gatewayTheme(b),
          home: PairScreen(
            pair: (code, server) async {
              tried.add((code, server));
              return 'That code is wrong or has expired.';
            },
          ),
        ),
      );
      final button = find.byKey(const ValueKey('pair-submit'));
      await tester.enterText(find.byKey(const ValueKey('pair-code')), 'abcd-234');
      await tester.pump();
      expect(tester.widget<FilledButton>(button).onPressed, isNull, reason: 'not a whole code yet');
      await tester.enterText(find.byKey(const ValueKey('pair-code')), 'abcd-2345');
      await tester.pump();
      await tester.tap(button);
      await tester.pumpAndSettle();
      expect(tried, [('abcd-2345', 'https://sms.getcdn.link')]);
      expect(find.text('That code is wrong or has expired.'), findsOneWidget);
    });
  }

  testWidgets('another server can be given; a bad address holds the button', (tester) async {
    final tried = <(String, String)>[];
    await tester.pumpWidget(
      MaterialApp(
        home: PairScreen(
          pair: (code, server) async {
            tried.add((code, server));
            return null;
          },
        ),
      ),
    );
    final button = find.byKey(const ValueKey('pair-submit'));
    await tester.enterText(find.byKey(const ValueKey('pair-code')), 'ABCD2345');
    await tester.enterText(find.byKey(const ValueKey('pair-server')), 'http://sms.example.com');
    await tester.pump();
    expect(tester.widget<FilledButton>(button).onPressed, isNull, reason: 'no plain http over the internet');
    await tester.enterText(find.byKey(const ValueKey('pair-server')), 'sms.example.com/');
    await tester.pump();
    await tester.tap(button);
    await tester.pumpAndSettle();
    expect(tried, [('ABCD2345', 'https://sms.example.com')]);
  });

  test('the device key is kept until the phone is unpaired', () async {
    SharedPreferences.setMockInitialValues({});
    final settings = await GatewaySettings.load();
    expect(settings.paired, isFalse);
    settings.gatewayKey = 'k' * 64;
    expect((await GatewaySettings.load()).paired, isTrue);
    settings.gatewayKey = null;
    expect((await GatewaySettings.load()).gatewayKey, isNull);
    expect(settings.serverUrl, 'https://sms.getcdn.link');
    settings.serverUrl = 'https://sms.example.com';
    expect((await GatewaySettings.load()).serverUrl, 'https://sms.example.com');
  });
}
