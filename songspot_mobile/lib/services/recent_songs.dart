import 'package:flutter/foundation.dart';
import 'package:shared_preferences/shared_preferences.dart';

/// The songs this player heard in their last few games, kept on the phone.
///
/// A game only ever excluded its own rounds, so the next game drew from the
/// whole pool again and players heard the songs they had just played ("they
/// always give me the same songs"). This list is sent in each next-song
/// request body as `recent`; the server avoids it while the pool has anything
/// else, and lets it back in rather than ending a game on a small pool.
class RecentSongs {
  RecentSongs._();
  static final RecentSongs instance = RecentSongs._();

  static const String _key = 'recent_track_ids';

  /// How many songs are remembered. Matches the server's MAX_RECENT.
  static const int maxRemembered = 200;

  List<String>? _ids;

  Future<List<String>> _load() async {
    if (_ids != null) return _ids!;
    final prefs = await SharedPreferences.getInstance();
    return _ids = List<String>.from(prefs.getStringList(_key) ?? const []);
  }

  /// Record a song as heard. Never throws: losing one entry is harmless.
  Future<void> remember(String trackId) async {
    try {
      final ids = await _load();
      ids.remove(trackId);
      ids.add(trackId);
      if (ids.length > maxRemembered) {
        ids.removeRange(0, ids.length - maxRemembered);
      }
      final prefs = await SharedPreferences.getInstance();
      await prefs.setStringList(_key, ids);
    } catch (e) {
      debugPrint('[RecentSongs] remember failed: $e');
    }
  }

  /// The recent IDs to send alongside this game's [sessionIds].
  Future<List<String>> forRequest(List<String> sessionIds) async {
    try {
      return pick(await _load(), sessionIds);
    } catch (_) {
      return const [];
    }
  }

  /// The remembered songs, minus those already in [sessionIds] (the server
  /// excludes those anyway).
  @visibleForTesting
  static List<String> pick(List<String> recent, List<String> sessionIds) {
    final session = sessionIds.toSet();
    return recent.where((id) => !session.contains(id)).toList();
  }

  @visibleForTesting
  void resetForTest() => _ids = null;
}
