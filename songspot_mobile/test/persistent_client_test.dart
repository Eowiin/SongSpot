import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:songspot_mobile/services/persistent_client.dart';

void main() {
  test('requests in a row share one connection', () async {
    final ports = <int>{};
    final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
    server.listen((request) {
      ports.add(request.connectionInfo!.remotePort);
      request.response
        ..write('ok')
        ..close();
    });
    final client = PersistentClient();
    final uri = Uri.parse('http://127.0.0.1:${server.port}/');
    await HttpOverrides.runZoned(() async {
      for (var i = 0; i < 4; i++) {
        expect((await client.get(uri)).body, 'ok');
      }
      expect(ports, hasLength(1));

      client.reset();
      await client.post(uri);
      expect(ports, hasLength(2));
    }, createHttpClient: (context) => _RealOverrides().createHttpClient(context));
    client.close();
    await server.close(force: true);
  });

  group('connection lifetime', () {
    late int created;
    late int closed;
    late DateTime clock;
    late bool fail;
    late PersistentClient client;
    final uri = Uri.parse('http://test/');

    setUp(() {
      created = closed = 0;
      fail = false;
      clock = DateTime(2026);
      client = PersistentClient(
        now: () => clock,
        create: (_) {
          created++;
          return (
            MockClient((_) async =>
                fail ? throw http.ClientException('gone') : http.Response('ok', 200)),
            () => closed++,
          );
        },
      );
    });

    test('is replaced after a long pause, such as a sleeping app', () async {
      await client.get(uri);
      clock = clock.add(const Duration(seconds: 40));
      await client.get(uri);
      expect(created, 1);
      clock = clock.add(const Duration(minutes: 10));
      await client.get(uri);
      expect((created, closed), (2, 1));
    });

    test('is replaced after a failure, which still reaches the caller', () async {
      fail = true;
      await expectLater(client.get(uri), throwsA(isA<http.ClientException>()));
      fail = false;
      expect((await client.get(uri)).body, 'ok');
      expect((created, closed), (2, 1));
    });
  });
}

/// flutter_test answers 400 to every real request; this restores dart:io's.
class _RealOverrides extends HttpOverrides {}
