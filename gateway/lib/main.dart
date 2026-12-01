import 'package:flutter/material.dart';

import 'src/app.dart';
import 'src/backend.dart';
import 'src/engine.dart';
import 'src/keeper.dart';
import 'src/permissions.dart';
import 'src/settings.dart';
import 'src/sms_platform.dart';

Future<void> main() async {
  WidgetsFlutterBinding.ensureInitialized();
  final settings = await GatewaySettings.load();
  final platform = MethodChannelSmsPlatform();
  final permissions = PluginGatewayPermissions();
  final appBuild = await platform.appBuild();
  final appCert = await platform.appCert();
  // Made here, not by the screen: Android may run this with no screen at all
  // (the service brings the gateway back after a restart or the app being
  // ended), and the gateway runs on after the screen is closed.
  final engine = GatewayEngine(
    backend: HttpGatewayBackend(server: () => settings.serverUrl, key: () => settings.gatewayKey),
    platform: platform,
    config: settings.config,
    appVersion: gatewayVersion,
    appBuild: appBuild,
    appCert: appCert,
  );
  final keeper = GatewayKeeper(
    engine: engine,
    settings: settings,
    platform: platform,
    permissions: permissions,
    signedIn: () => settings.paired,
  );
  platform.onResume(keeper.resume);
  runApp(GatewayApp(settings: settings, platform: platform, permissions: permissions, engine: engine));
  await keeper.resume();
}
