import 'package:http/http.dart' as http;

/// In a browser, the browser itself keeps and reuses the connections.
(http.Client, void Function()) createTransport(Duration idleTimeout) =>
    (http.Client(), () {});
