// Pair this phone: a code from the get.sms console → Phones → "Get a pairing
// code", typed once. The phone keeps the device key it gets back and never
// needs a sign-in. The server is sms.getcdn.link unless changed here.
import 'package:flutter/material.dart';

import 'core.dart';

/// Pairs with [code] at [server]; null when paired, else what to show.
typedef PairGateway = Future<String?> Function(String code, String server);

class PairScreen extends StatefulWidget {
  const PairScreen({super.key, required this.pair, this.server = defaultServerUrl});

  final PairGateway pair;

  /// The server address the field starts with.
  final String server;

  @override
  State<PairScreen> createState() => _PairScreenState();
}

class _PairScreenState extends State<PairScreen> {
  final _code = TextEditingController();
  late final _server = TextEditingController(text: widget.server);
  bool _busy = false;
  String? _error;

  @override
  void dispose() {
    _code.dispose();
    _server.dispose();
    super.dispose();
  }

  bool get _ready => isPairCode(_code.text) && normalizeServerUrl(_server.text) != null;

  Future<void> _pair() async {
    if (!_ready || _busy) return;
    setState(() {
      _busy = true;
      _error = null;
    });
    try {
      final error = await widget.pair(_code.text, normalizeServerUrl(_server.text)!);
      if (error != null && mounted) setState(() => _error = error);
    } catch (e) {
      if (mounted) setState(() => _error = describeError(e));
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final t = Theme.of(context);
    return Scaffold(
      body: SafeArea(
        child: Center(
          child: SingleChildScrollView(
            padding: const EdgeInsets.all(24),
            child: ConstrainedBox(
              constraints: const BoxConstraints(maxWidth: 420),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  Icon(Icons.sim_card_outlined, size: 56, color: t.colorScheme.primary),
                  const SizedBox(height: 16),
                  Text(
                    'get.sms Gateway',
                    textAlign: TextAlign.center,
                    style: t.textTheme.headlineSmall?.copyWith(fontWeight: FontWeight.w700),
                  ),
                  const SizedBox(height: 8),
                  Text(
                    'This phone sends and receives SMS for your apps from its SIM. Pair it once: in the get.sms '
                    'console open Phones → Get a pairing code, and type the code here. No sign-in is needed after that.',
                    textAlign: TextAlign.center,
                    style: t.textTheme.bodyMedium?.copyWith(color: t.colorScheme.onSurfaceVariant),
                  ),
                  const SizedBox(height: 28),
                  TextField(
                    key: const ValueKey('pair-code'),
                    controller: _code,
                    textCapitalization: TextCapitalization.characters,
                    autocorrect: false,
                    enableSuggestions: false,
                    maxLength: 9,
                    textAlign: TextAlign.center,
                    style: t.textTheme.headlineSmall?.copyWith(letterSpacing: 4, fontWeight: FontWeight.w600),
                    decoration: const InputDecoration(
                      labelText: 'Pairing code',
                      hintText: 'XXXX-XXXX',
                      border: OutlineInputBorder(),
                      counterText: '',
                    ),
                    onChanged: (_) => setState(() {}),
                    onSubmitted: (_) => _pair(),
                  ),
                  const SizedBox(height: 16),
                  TextField(
                    key: const ValueKey('pair-server'),
                    controller: _server,
                    keyboardType: TextInputType.url,
                    autocorrect: false,
                    enableSuggestions: false,
                    decoration: InputDecoration(
                      labelText: 'Server',
                      border: const OutlineInputBorder(),
                      errorText: _server.text.isEmpty || normalizeServerUrl(_server.text) != null
                          ? null
                          : 'An https:// address (http:// only on your own network).',
                    ),
                    onChanged: (_) => setState(() {}),
                  ),
                  if (_error != null) ...[
                    const SizedBox(height: 16),
                    Text(
                      _error!,
                      key: const ValueKey('pair-error'),
                      style: TextStyle(color: t.colorScheme.error),
                    ),
                  ],
                  const SizedBox(height: 24),
                  FilledButton(
                    key: const ValueKey('pair-submit'),
                    onPressed: _ready && !_busy ? _pair : null,
                    style: FilledButton.styleFrom(minimumSize: const Size.fromHeight(52)),
                    child: _busy
                        ? const SizedBox.square(dimension: 22, child: CircularProgressIndicator(strokeWidth: 2.5))
                        : const Text('Pair this phone'),
                  ),
                ],
              ),
            ),
          ),
        ),
      ),
    );
  }
}
