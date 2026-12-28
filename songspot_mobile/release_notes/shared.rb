# Imported by both Fastfiles, so iOS and Android publish the same notes for the
# same version. Notes live in release_notes/<version>/<locale>.txt.

# Must be the locales of the store listings. Any other one (en-US...) makes
# fastlane add an empty language to the App Store version, which Apple then
# refuses to review.
RELEASE_LOCALES = %w[en-GB fr-FR].freeze unless defined?(RELEASE_LOCALES)

# Google Play's limit, the stricter of the two stores.
MAX_NOTES_LENGTH = 500 unless defined?(MAX_NOTES_LENGTH)

def mobile_root
  File.expand_path("..", __dir__)
end

# Version name in pubspec.yaml, without the +build suffix.
def app_version_name
  File.read(File.join(mobile_root, "pubspec.yaml"))[/^version:\s*([\d.]+)/, 1] ||
    UI.user_error!("No version found in pubspec.yaml")
end

def release_notes_by_locale
  RELEASE_LOCALES.to_h do |locale|
    path = File.join(mobile_root, "release_notes", app_version_name, "#{locale}.txt")
    text = File.exist?(path) ? File.read(path, encoding: "UTF-8").strip : ""
    UI.user_error!("Missing release notes: #{path}") if text.empty?
    if text.length > MAX_NOTES_LENGTH
      UI.user_error!("#{path} is #{text.length} characters long, the limit is #{MAX_NOTES_LENGTH}")
    end
    [locale, text]
  end
end
