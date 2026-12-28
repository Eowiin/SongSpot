#!/usr/bin/env bash
# Release the mobile app on both stores.
#
#   ./release.sh full patch     bump, build, upload for testing, then production
#   ./release.sh beta patch     bump, build, upload to TestFlight + Play internal
#   ./release.sh beta           same, without changing the version
#   ./release.sh prod           send the tested builds to production, no rebuild
#
# Options:
#   --only ios|android          one store only (e.g. to retry the one that failed)
#   --rollout 0.2               Android: share of players who get the update (default 1.0, everyone)

set -euo pipefail
cd "$(dirname "$0")"

LOCALES="fr-FR en-GB"
MAX_NOTES_LENGTH=500
export LC_ALL=en_US.UTF-8 FASTLANE_SKIP_UPDATE_CHECK=1

usage() { sed -n '2,12s/^# \{0,1\}//p' "$0"; exit 1; }
die() { echo "Error: $*" >&2; exit 1; }

command="${1:-}"; [ $# -gt 0 ] && shift
case "$command" in full|beta|prod) ;; *) usage ;; esac

part="" platforms="ios android" rollout="1.0"
while [ $# -gt 0 ]; do
  case "$1" in
    major|minor|patch) part="$1"; shift ;;
    --only)
      case "${2:-}" in ios|android) platforms="$2" ;; *) usage ;; esac
      shift 2 ;;
    --rollout)
      [[ "${2:-}" =~ ^(0\.[0-9]*[1-9][0-9]*|1|1\.0)$ ]] || die "--rollout takes a share such as 0.2, up to 1.0"
      rollout="$2"; shift 2 ;;
    *) usage ;;
  esac
done
[ "$command" = prod ] && [ -n "$part" ] && die "prod publishes the tested version, it cannot bump it"

# Install missing gems before anything changes. Frozen: Gemfile.lock decides the
# versions, updating them stays a manual step (bundle update).
for platform in $platforms; do
  (cd "$platform" && export BUNDLE_FROZEN=true && { bundle check >/dev/null 2>&1 || bundle install; }) ||
    die "could not install the $platform gems"
done

[ -n "$part" ] && ./bump_version.sh "$part"
version=$(sed -n 's/^version: *\([0-9.]*\).*/\1/p' pubspec.yaml)
notes_dir="release_notes/$version"

# --- Release notes: open the editor when they are not written yet -------------
mkdir -p "$notes_dir"
missing=()
for locale in $LOCALES; do
  file="$notes_dir/$locale.txt"
  grep -q '[^[:space:]]' "$file" 2>/dev/null || { touch "$file"; missing+=("$file"); }
done
if [ ${#missing[@]} -gt 0 ] && [ -t 0 ]; then
  echo "Write the $version release notes in: ${missing[*]}"
  ${EDITOR:-nano} "${missing[@]}"
fi
for locale in $LOCALES; do
  file="$notes_dir/$locale.txt"
  grep -q '[^[:space:]]' "$file" || die "$file is empty. Fill it in, then run: ./release.sh $command (no bump: the version is already $version)"
  length=$(wc -m < "$file" | tr -d ' ')
  [ "$length" -le $((MAX_NOTES_LENGTH + 1)) ] || die "$file: $length characters, the limit is $MAX_NOTES_LENGTH"
  printf '\n[%s]\n%s\n' "$locale" "$(cat "$file")"
done

if [ "$command" != beta ]; then
  printf '\nPublish %s to PRODUCTION (%s, Android rollout %s)? [y/N] ' "$version" "$platforms" "$rollout"
  read -r answer
  [[ "$answer" =~ ^[yYoO]$ ]] || die "cancelled"
fi

# --- Stores: one failing must not stop the other ------------------------------
failed=""
lane() { # platform, lane, options...
  local platform="$1"; shift
  echo; echo "==> $platform: $*"
  (cd "$platform" && bundle exec fastlane "$@")
}

for platform in $platforms; do
  if [ "$command" != prod ]; then
    beta_lane=testflight; [ "$platform" = android ] && beta_lane=internal
    lane "$platform" "$beta_lane" || { failed="$failed  ./release.sh $command --only $platform\n"; continue; }
  fi
  if [ "$command" != beta ]; then
    if [ "$platform" = android ]; then
      lane android production "rollout:$rollout" || failed="$failed  ./release.sh prod --only android --rollout $rollout\n"
    else
      lane ios production || failed="$failed  ./release.sh prod --only ios\n"
    fi
  fi
done

echo
if [ -n "$failed" ]; then
  echo "$version failed. Once fixed, retry with:" >&2
  printf "$failed" >&2
  exit 1
fi
echo "$version: $command done on $platforms."
if [ "$command" = beta ]; then
  echo "Once tested: ./release.sh prod"
else
  [[ "$platforms" != *android* || "$rollout" == 1* ]] ||
    echo "Android is at $rollout. To reach everyone: ./release.sh prod --only android --rollout 1.0"
  echo "Once each store serves it to everyone, set the version in the Django admin (App release)."
fi
