import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:songspot_mobile/services/recent_songs.dart';

List<String> _ids(int n, [String prefix = 't']) => [for (var i = 0; i < n; i++) '$prefix$i'];

void main() {
  group('RecentSongs.pick', () {
    test('leaves out songs this game already played', () {
      expect(RecentSongs.pick(['a', 'b', 'c'], ['b']), ['a', 'c']);
    });
  });

  group('RecentSongs.remember', () {
    setUp(() {
      SharedPreferences.setMockInitialValues({});
      RecentSongs.instance.resetForTest();
    });

    test('moves a song heard again to the end and keeps the newest ones', () async {
      for (final id in _ids(RecentSongs.maxRemembered + 5)) {
        await RecentSongs.instance.remember(id);
      }
      await RecentSongs.instance.remember('t50');

      final sent = await RecentSongs.instance.forRequest(const []);
      expect(sent.length, RecentSongs.maxRemembered);
      expect(sent.last, 't50');
      expect(sent, isNot(contains('t0')));

      // Survives the app restarting.
      RecentSongs.instance.resetForTest();
      expect((await RecentSongs.instance.forRequest(const [])).last, 't50');
    });
  });
}
