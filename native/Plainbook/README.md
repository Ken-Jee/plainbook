# Plainbook iOS companion

An iOS 17+ SwiftUI app with three Home Screen widgets: **Safe to spend**, **Coming up** (bills and paydays), and **Recent transactions**. Plainbook's server calculates every number; the iOS app only displays what it receives.

> **Status: untested.** This app has not been built or run on a Mac, simulator, or iPhone yet. Expect build fixes on your first try, and please report what you find.

## Connect to your server

The widgets read `GET /api/agent/v1/widgets` using a **widget key** whose only permission is `widgets/read`. While signed in to Plainbook, create one with `POST /api/agents/tokens`:

```json
{"label": "Phone widgets", "ttl_days": 30, "scopes": [{"data_type": "widgets", "mode": "read", "redaction": "full"}]}
```

Full-account access is required for **Safe to spend** and **Coming up**. If you limit the key to chosen accounts or dates (`"accounts": [...]`, `"date_from"`, `"date_to"`), **Recent transactions** shows only those rows and the other two widgets show "Needs full access". Forecasts require USD balances.

The widget key is shown once. Paste it into the app's **Widget key** field along with your server's `https://` address. The app verifies the key before saving it. Revoke the key on your server to cut off access.

## Privacy

- The widget key, server address, and show-amounts switch live in one Keychain item shared between the app and widgets (this device only, not synced to iCloud). Nothing is stored in `UserDefaults` or plain files.
- Amounts start hidden. If the Keychain is locked or your server is unreachable, widgets show a status message instead of old numbers.
- Tapping a widget opens `plainbook://widget/safe`, `/upcoming`, or `/recent` (no secrets, read-only).
- iOS WidgetKit caches rendered widget snapshots — remove the widgets if you want them cleared from your screen immediately.

## Build and test on a Mac

**Requirements:**
- A Mac with Xcode and an iOS 17+ Simulator runtime.
- An Apple signing team for the shared Keychain to work at runtime (set `DEVELOPMENT_TEAM`, and optionally bundle IDs and `WIDGET_KEYCHAIN_NAME`, in `Config.xcconfig`). Unsigned builds compile, but cannot share the widget key between the app and widget extension.

List available simulators with `xcrun simctl list devices available`, then build both targets from the repo root:

```sh
SIMULATOR_ID=<simulator UUID>
DERIVED_DATA=/tmp/plainbook-build
xcodebuild -project native/Plainbook/Plainbook.xcodeproj -scheme Plainbook -configuration Debug -sdk iphonesimulator -destination "platform=iOS Simulator,id=$SIMULATOR_ID" -derivedDataPath "$DERIVED_DATA" CODE_SIGNING_ALLOWED=NO build
xcodebuild -project native/Plainbook/Plainbook.xcodeproj -target PlainbookWidgets -configuration Debug -sdk iphonesimulator SYMROOT="$DERIVED_DATA/extension-products" CODE_SIGNING_ALLOWED=NO build
```

Boot the simulator and install the app:

```sh
xcrun simctl boot "$SIMULATOR_ID"
xcrun simctl install "$SIMULATOR_ID" "$DERIVED_DATA/Build/Products/Debug-iphonesimulator/Plainbook.app"
```

To test safely, run `moneyhub demo` (made-up data only) behind HTTPS, create a widget key as above, and add the three widgets to the simulator's Home Screen. Never test with real financial data.

## Apple documentation

- [Creating a widget extension](https://developer.apple.com/documentation/widgetkit/creating-a-widget-extension)
- [Keeping a widget up to date](https://developer.apple.com/documentation/widgetkit/keeping-a-widget-up-to-date)
- [Sharing access to Keychain items among a collection of apps](https://developer.apple.com/documentation/security/sharing-access-to-keychain-items-among-a-collection-of-apps)
- [Common ISO currency codes](https://developer.apple.com/documentation/foundation/locale/commonisocurrencycodes)
