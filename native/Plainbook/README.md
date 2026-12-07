# Plainbook native companion

An iOS 17+ SwiftUI app with a WidgetKit extension. It offers three widgets: upcoming bills and paydays, recent
transactions, and safe-to-spend. The server does every calculation; the app only formats the amounts it receives.

**Status: untested.** This app has not yet been built or run on a Mac, a simulator or a device. Expect to fix build
errors the first time you try it, and please report what you find.

## Connect it to your server

The widgets read `GET /api/agent/v1/widgets` with a token whose only scope is `widgets/read`. Create the token while
signed in to your Plainbook server, with `POST /api/agents/tokens`:

```json
{"label":"Phone widgets","ttl_days":30,"scopes":[{"data_type":"widgets","mode":"read","redaction":"full"}]}
```

This full-household scope is needed for the upcoming and safe-to-spend widgets. You can limit the scope to chosen
accounts and dates (`"accounts": [...]`, `"date_from"`, `"date_to"`); the recent-transactions widget then shows only
those rows, and the other two show "unavailable". Forecasts need balances in USD.

The token is shown once. Paste it into the app's "Widget grant" field together with your server's HTTPS address. The
app checks the token before saving it. Revoke the token on the server to stop access.

## Privacy

- The token, the server address and the show-amounts setting are stored in one Keychain item shared by the app and the
  widget (this device only, not synced). Nothing is kept in UserDefaults or in files.
- Amounts start hidden. When the Keychain is locked, or the server cannot be reached, the widgets show a status
  message, never old amounts.
- Widget taps open `plainbook://widget/safe`, `/upcoming` or `/recent`. These links carry no secrets and never change
  anything.
- WidgetKit keeps its own rendered copies of widgets. Remove the widgets if you need them gone from the screen at once.

## Build and test on a Mac

Requirements:

- A Mac with Xcode and an iOS 17 or later simulator runtime.
- For the shared Keychain to work at runtime, a signing team. Set `DEVELOPMENT_TEAM`, and if you like the bundle IDs
  and `WIDGET_KEYCHAIN_NAME`, in `Config.xcconfig`. An unsigned build compiles but cannot share the token between the
  app and the widget.

Pick a simulator with `xcrun simctl list devices available`, then build both targets from the repository root:

```sh
SIMULATOR_ID=<simulator UUID>
DERIVED_DATA=/tmp/plainbook-build
xcodebuild -project native/Plainbook/Plainbook.xcodeproj -scheme Plainbook -configuration Debug -sdk iphonesimulator -destination "platform=iOS Simulator,id=$SIMULATOR_ID" -derivedDataPath "$DERIVED_DATA" CODE_SIGNING_ALLOWED=NO build
xcodebuild -project native/Plainbook/Plainbook.xcodeproj -target PlainbookWidgets -configuration Debug -sdk iphonesimulator SYMROOT="$DERIVED_DATA/extension-products" CODE_SIGNING_ALLOWED=NO build
```

Install and launch it on the simulator:

```sh
xcrun simctl boot "$SIMULATOR_ID"
xcrun simctl install "$SIMULATOR_ID" "$DERIVED_DATA/Build/Products/Debug-iphonesimulator/Plainbook.app"
```

To try it with made-up data, run the server with the demo data set (`moneyhub demo`) behind HTTPS, create a widget
token as above, and add the three widgets to the simulator's Home Screen. Never test with real financial data.

## Apple documentation

- [Creating a widget extension](https://developer.apple.com/documentation/widgetkit/creating-a-widget-extension)
- [Keeping a widget up to date](https://developer.apple.com/documentation/widgetkit/keeping-a-widget-up-to-date)
- [Sharing access to Keychain items among a collection of apps](https://developer.apple.com/documentation/security/sharing-access-to-keychain-items-among-a-collection-of-apps)
- [Common ISO currency codes](https://developer.apple.com/documentation/foundation/locale/commonisocurrencycodes)
