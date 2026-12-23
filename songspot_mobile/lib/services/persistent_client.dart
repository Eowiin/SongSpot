import 'package:http/http.dart' as http;

import 'http_transport_web.dart'
    if (dart.library.io) 'http_transport_io.dart' as transport;

/// One HTTP client for the whole app, so requests share a connection.
///
/// The top-level `http.get` and `http.post` open a connection per call. That
/// is two extra round trips each time: unnoticed near the server, close to a
/// second from Latin America.
///
/// A connection kept open can die without the app hearing of it: the phone
/// changed network, or the app slept in the background. So it is not reused
/// after [idleTimeout], nor after a request failed on it.
class PersistentClient extends http.BaseClient {
  PersistentClient({
    (http.Client, void Function()) Function(Duration)? create,
    DateTime Function()? now,
  })  : _create = create ?? transport.createTransport,
        _now = now ?? DateTime.now;

  /// Replaceable so tests can answer requests themselves.
  static PersistentClient shared = PersistentClient();

  /// Long enough to span a round, and under nginx's 75 seconds so the app is
  /// the one to close first.
  static const idleTimeout = Duration(seconds: 50);

  final (http.Client, void Function()) Function(Duration) _create;
  final DateTime Function() _now;

  http.Client? _client;
  void Function()? _closeWhenDone;
  DateTime? _lastUsed;

  @override
  Future<http.StreamedResponse> send(http.BaseRequest request) async {
    final now = _now();
    final last = _lastUsed;
    // Checked against the clock because timers stop while the app sleeps.
    if (last != null && now.difference(last).abs() >= idleTimeout) reset();
    _lastUsed = now;

    var client = _client;
    if (client == null) {
      final (created, closeWhenDone) = _create(idleTimeout);
      client = _client = created;
      _closeWhenDone = closeWhenDone;
    }
    try {
      return await client.send(request);
    } catch (_) {
      if (identical(client, _client)) reset();
      rethrow;
    }
  }

  /// Start the next request on a new connection. Requests already running are
  /// left to finish.
  void reset() {
    _closeWhenDone?.call();
    _client = null;
    _closeWhenDone = null;
  }

  @override
  void close() => reset();
}
