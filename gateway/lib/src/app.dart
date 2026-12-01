// The app: not paired → pair with a code from the get.sms console; paired →
// the gateway.
import 'package:flutter/material.dart';

import 'backend.dart';
import 'engine.dart';
import 'home_screen.dart';
import 'pair_screen.dart';
import 'permissions.dart';
import 'settings.dart';
import 'sms_platform.dart';

/// Kept with `version:` in pubspec.yaml (a test checks); the admin page
/// shows it beside the device.
const gatewayVersion = '1.0.0';

ThemeData gatewayTheme(Brightness b) => ThemeData(
  useMaterial3: true,
  colorScheme: ColorScheme.fromSeed(seedColor: const Color(0xFF2DABE2), brightness: b),
);

class GatewayApp extends StatefulWidget {
  const GatewayApp({super.key, required this.settings, this.platform, this.permissions, this.engine, this.pair});

  final GatewaySettings settings;

  /// Pairs with a code (tests give their own); default: [pairGateway].
  final Future<String?> Function(String code, String server)? pair;
  final SmsPlatform? platform;
  final GatewayPermissions? permissions;

  /// The process's gateway (main.dart), which outlives this screen; made
  /// here when not given (tests).
  final GatewayEngine? engine;

  @override
  State<GatewayApp> createState() => _GatewayAppState();
}

class _GatewayAppState extends State<GatewayApp> {
  late final SmsPlatform _platform = widget.platform ?? MethodChannelSmsPlatform();
  late final GatewayPermissions _permissions = widget.permissions ?? PluginGatewayPermissions();
  late final GatewayEngine _engine =
      widget.engine ??
      GatewayEngine(
        backend: HttpGatewayBackend(server: () => widget.settings.serverUrl, key: () => widget.settings.gatewayKey),
        platform: _platform,
        config: widget.settings.config,
        appVersion: gatewayVersion,
      );

  @override
  void dispose() {
    if (widget.engine == null) _engine.dispose();
    super.dispose();
  }

  Future<String?> _pair(String code, String server) async {
    final error =
        await (widget.pair ?? (c, s) => pairGateway(widget.settings, c, server: s, appVersion: gatewayVersion))(
          code,
          server,
        );
    if (error == null && mounted) setState(() {});
    return error;
  }

  Future<void> _unpair() async {
    widget.settings.wantOnline = false;
    await _engine.stop();
    widget.settings.gatewayKey = null;
    if (mounted) setState(() {});
  }

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'get.sms Gateway',
      debugShowCheckedModeBanner: false,
      theme: gatewayTheme(Brightness.light),
      darkTheme: gatewayTheme(Brightness.dark),
      themeMode: ThemeMode.system,
      home: widget.settings.paired
          ? HomeScreen(
              engine: _engine,
              settings: widget.settings,
              platform: _platform,
              permissions: _permissions,
              account:
                  'Paired with ${Uri.tryParse(widget.settings.serverUrl)?.host ?? widget.settings.serverUrl}'
                  '${widget.settings.label == null ? '' : ' · ${widget.settings.label}'}',
              onSignOut: _unpair,
            )
          : PairScreen(pair: _pair, server: widget.settings.serverUrl),
    );
  }
}
