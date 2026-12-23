import 'dart:io';

import 'package:http/http.dart' as http;
import 'package:http/io_client.dart';

/// A client that keeps idle connections open for [idleTimeout], and a way to
/// close it that lets requests still running finish.
(http.Client, void Function()) createTransport(Duration idleTimeout) {
  final inner = HttpClient()..idleTimeout = idleTimeout;
  return (IOClient(inner), () => inner.close());
}
