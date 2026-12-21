import 'package:flutter/material.dart';
import 'package:flutter_localizations/flutter_localizations.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:songspot_mobile/config/category_style.dart';
import 'package:songspot_mobile/l10n/app_localizations.dart';
import 'package:songspot_mobile/models/category.dart';
import 'package:songspot_mobile/models/solo_setup.dart';
import 'package:songspot_mobile/providers/auth_provider.dart';
import 'package:songspot_mobile/screens/game/style_picker_screen.dart';

Category _category(String key, String name) =>
    Category(id: key, name: name, description: '', category: key, trackCount: 10);

void main() {
  test('decade keys are recognised and get their own icon', () {
    expect(isDecade('decade_2010s'), isTrue);
    expect(isDecade('pop'), isFalse);
    expect(isDecade(null), isFalse);
    expect(categoryIcon('decade_1980s'), Icons.history_rounded);
  });

  testWidgets('decades are listed under their own heading, after the genres', (tester) async {
    SharedPreferences.setMockInitialValues({});
    final categories = Future.value([
      _category('pop', 'Pop'),
      _category('rock', 'Rock'),
      _category('decade_1980s', '80s'),
      _category('decade_2010s', '2010s'),
    ]);
    await tester.pumpWidget(MultiProvider(
      providers: [ChangeNotifierProvider(create: (_) => AuthProvider())],
      child: MaterialApp(
        locale: const Locale('en'),
        localizationsDelegates: const [
          AppLocalizations.delegate,
          GlobalMaterialLocalizations.delegate,
          GlobalWidgetsLocalizations.delegate,
          GlobalCupertinoLocalizations.delegate,
        ],
        supportedLocales: AppLocalizations.supportedLocales,
        home: StylePickerScreen(current: SoloSetup.initial, categories: categories),
      ),
    ));
    await tester.pumpAndSettle();

    final heading = tester.getTopLeft(find.text('DECADES')).dy;
    expect(tester.getTopLeft(find.text('Rock')).dy, lessThan(heading));
    expect(tester.getTopLeft(find.text('80s')).dy, greaterThan(heading));
    expect(tester.getTopLeft(find.text('2010s')).dy,
        greaterThan(tester.getTopLeft(find.text('80s')).dy));
  });

  testWidgets('no heading when the server has no decades yet', (tester) async {
    SharedPreferences.setMockInitialValues({});
    await tester.pumpWidget(MultiProvider(
      providers: [ChangeNotifierProvider(create: (_) => AuthProvider())],
      child: MaterialApp(
        locale: const Locale('en'),
        localizationsDelegates: const [
          AppLocalizations.delegate,
          GlobalMaterialLocalizations.delegate,
          GlobalWidgetsLocalizations.delegate,
          GlobalCupertinoLocalizations.delegate,
        ],
        supportedLocales: AppLocalizations.supportedLocales,
        home: StylePickerScreen(
          current: SoloSetup.initial,
          categories: Future.value([_category('pop', 'Pop')]),
        ),
      ),
    ));
    await tester.pumpAndSettle();
    expect(find.text('DECADES'), findsNothing);
  });
}
