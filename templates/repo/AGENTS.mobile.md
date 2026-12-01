## Mobile

This repo is an Android and iOS app. These rules apply to every change in it.

### Cross-platform behaviour

- A change to shared code must work on both Android and iOS. Say in `## Verified` which platforms you ran and which you did not.
- Keep platform-specific code behind one interface with an implementation per platform. Do not scatter platform checks through shared logic.
- Do not assume one platform's behaviour: permissions and their prompts, background execution limits, the back gesture or button, keyboard and safe-area insets, notification channels, file paths, and deep link handling all differ.
- Request a permission only when the feature is used, handle denial and "ask every time", and update both `AndroidManifest.xml` and `Info.plist` usage strings.
- Respect the minimum OS versions this project declares. Guard newer APIs with availability checks on both sides.
- Lay out for varied screen sizes, densities, orientation, dark mode, text scaling and right-to-left languages. Do not hard-code dimensions or strings.
- Keep native dependency versions in step across the Gradle and CocoaPods or Swift Package files, and note any native change that needs a rebuild.

### Mobile security

- Store credentials and tokens only in the Android Keystore or iOS Keychain. Never store them in SharedPreferences, UserDefaults, plain files or bundled config.
- Assume the app binary is public, and put no API secrets or private keys in it. Anything secret belongs on the server.
- Use HTTPS only. Do not add cleartext exceptions (`usesCleartextTraffic`, App Transport Security exemptions).
- Validate every deep link, intent extra and URL scheme parameter before acting on it. Do not export Android components that need not be exported.
- Keep sensitive data out of logs, crash reports, screenshots, the clipboard and backups.
- In WebViews, disable JavaScript and file access unless required, and never load untrusted content with a native bridge attached.
