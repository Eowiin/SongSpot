# Release Process

Version format in `pubspec.yaml`: **`major.minor.patch+build`**

| Segment | Meaning | Example |
|---|---|---|
| `major` | Breaking redesign | 1.x.x → 2.0.0 |
| `minor` | New feature | 1.1.x → 1.2.0 |
| `patch` | Bug fix | 1.1.0 → 1.1.1 |
| `+build` | Incremented by each bump | +3 → +4 |

---

## Deploy

One script releases both stores, from `songspot_mobile/`:

```bash
./release.sh beta patch    # bump, build, upload to TestFlight + Play internal
./release.sh prod          # once tested: same builds to production, no rebuild

./release.sh full patch    # both steps in one go
```

| Option | Effect |
|---|---|
| `patch` / `minor` / `major` | Bumps `pubspec.yaml` first. Leave it out to keep the current version. |
| `--only ios` / `--only android` | One store only, e.g. to retry the one that failed |
| `--rollout 0.2` | Android: share of players who get the update (default: 1.0, i.e. everyone) |

`prod` asks for confirmation, submits the iOS build to review (released
automatically once approved) and promotes Play `internal` to `production`.

Android goes to every player at once. For a risky release, start smaller with
`--rollout 0.2`, then open it to everyone before the next release:
`./release.sh prod --only android`. A release that replaces an unfinished
rollout leaves the other players on the last version that reached 100%.

### Gems

The script installs missing gems at the versions in `Gemfile.lock`. It never
updates them: run `bundle update fastlane` in `ios/` and `android/` between releases.

### Release notes

Both stores read `songspot_mobile/release_notes/<version>/fr-FR.txt` and
`en-GB.txt`, 500 characters at most (Google Play's limit). The script opens
`$EDITOR` when they are missing. Commit them with the version bump.

The locales must match the store listings. When a language is added to a
listing, add it to `release_notes/shared.rb` and `release.sh`.

### Build numbers

Each store's build number is its latest one + 1, whatever `pubspec.yaml` says.

### After the release

Once a store serves the version to everyone, set it in the Django admin
(App release). Doing so earlier locks out players who cannot update yet.

---

## CI (GitHub Actions — future)

When adding mobile CI, pass the bump as a workflow input:

```yaml
# .github/workflows/deploy-ios.yml
on:
  workflow_dispatch:
    inputs:
      bump:
        description: 'Version bump type'
        default: 'patch'
        type: choice
        options: [patch, minor, major]

jobs:
  deploy:
    steps:
      - uses: actions/checkout@v4
      - run: cd songspot_mobile && ./release.sh beta ${{ inputs.bump }} --only ios
```

Required secrets for iOS CI: `ASC_KEY_ID`, `ASC_ISSUER_ID`, `ASC_P8_FILE`
Required secrets for Android CI: `GOOGLE_PLAY_KEY_JSON` (content of `google-play-key.json`)
