import Foundation
import Security

struct WidgetRow: Codable, Identifiable {
    let id: String
    let date: String
    let amountCents: Int64?
    let currency: String?
    let label: String?
    let kind: String?
}

struct WidgetRows: Codable {
    let status: String?
    let reason: String?
    let items: [WidgetRow]
    let total: Int?
    let truncated: Bool
}

struct SafeAmount: Codable {
    let status: String
    let reason: String?
    let amountCents: Int64?
    let currency: String?
    let until: String?
}

struct WidgetSnapshot: Codable {
    let version: Int
    let asOf: String
    let calculatedAt: String
    let revision: String
    let recent: WidgetRows
    let upcoming: WidgetRows
    let safeToSpend: SafeAmount
}

struct WidgetConnection: Codable {
    let instance: String
    let token: String
    var showAmounts: Bool

    var baseURL: URL? {
        guard let parts = URLComponents(string: instance), parts.scheme == "https",
              let host = parts.host, !host.isEmpty, parts.user == nil, parts.password == nil,
              parts.query == nil, parts.fragment == nil,
              parts.path.isEmpty || parts.path == "/" else { return nil }
        return parts.url
    }
}

enum WidgetFailure: LocalizedError {
    case configuration, keychain(OSStatus), access, unavailable, invalidResponse
    var errorDescription: String? {
        switch self {
        case .configuration: return "Connect in Plainbook"
        case .keychain: return "Unlock and reconnect"
        case .access: return "Access expired or revoked"
        case .unavailable: return "Offline. Open to retry."
        case .invalidResponse: return "Server response unavailable"
        }
    }
}

enum WidgetKeychain {
    private static func query() throws -> [String: Any] {
        guard let group = Bundle.main.object(forInfoDictionaryKey: "WidgetKeychainGroup") as? String,
              !group.isEmpty, !group.contains("$(") else { throw WidgetFailure.configuration }
        return [kSecClass as String: kSecClassGenericPassword,
                kSecAttrService as String: "Plainbook.WidgetConnection",
                kSecAttrAccount as String: "connection", kSecAttrAccessGroup as String: group]
    }

    static func load() throws -> WidgetConnection {
        var attributes = try query()
        attributes[kSecReturnData as String] = true
        attributes[kSecMatchLimit as String] = kSecMatchLimitOne
        var result: CFTypeRef?
        let status = SecItemCopyMatching(attributes as CFDictionary, &result)
        if status == errSecItemNotFound { throw WidgetFailure.configuration }
        guard status == errSecSuccess, let data = result as? Data else { throw WidgetFailure.keychain(status) }
        return try JSONDecoder().decode(WidgetConnection.self, from: data)
    }

    static func save(_ connection: WidgetConnection) throws {
        let attributes = try query()
        let values: [String: Any] = [kSecValueData as String: try JSONEncoder().encode(connection),
                                    kSecAttrAccessible as String: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly]
        let status = SecItemUpdate(attributes as CFDictionary, values as CFDictionary)
        if status == errSecItemNotFound {
            var added = attributes
            values.forEach { added[$0.key] = $0.value }
            let addStatus = SecItemAdd(added as CFDictionary, nil)
            guard addStatus == errSecSuccess else { throw WidgetFailure.keychain(addStatus) }
        } else if status != errSecSuccess { throw WidgetFailure.keychain(status) }
    }

    static func remove() throws {
        let status = SecItemDelete(try query() as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else { throw WidgetFailure.keychain(status) }
    }
}

private final class NoRedirects: NSObject, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest,
                    completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}

enum WidgetClient {
    static func fetch(_ connection: WidgetConnection) async throws -> WidgetSnapshot {
        guard let base = connection.baseURL, connection.token.hasPrefix("mha_"),
              !connection.token.contains(where: { $0.isWhitespace }) else { throw WidgetFailure.configuration }
        let config = URLSessionConfiguration.ephemeral
        config.urlCache = nil
        config.httpShouldSetCookies = false
        config.timeoutIntervalForRequest = 15
        config.timeoutIntervalForResource = 20
        let session = URLSession(configuration: config, delegate: NoRedirects(), delegateQueue: nil)
        defer { session.invalidateAndCancel() }
        var request = URLRequest(url: base.appendingPathComponent("api/agent/v1/widgets"))
        request.cachePolicy = .reloadIgnoringLocalAndRemoteCacheData
        request.setValue("Bearer \(connection.token)", forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        let data: Data
        let response: URLResponse
        do { (data, response) = try await session.data(for: request) }
        catch { throw WidgetFailure.unavailable }
        guard let http = response as? HTTPURLResponse else { throw WidgetFailure.invalidResponse }
        if http.statusCode == 401 || http.statusCode == 403 { throw WidgetFailure.access }
        guard http.statusCode == 200, data.count <= 131_072 else { throw WidgetFailure.invalidResponse }
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        let snapshot = try decoder.decode(WidgetSnapshot.self, from: data)
        guard snapshot.version == 1, snapshot.recent.items.count <= 6, snapshot.upcoming.items.count <= 6,
              let stamp = ISO8601DateFormatter().date(from: snapshot.calculatedAt),
              abs(stamp.timeIntervalSinceNow) < 1800 else { throw WidgetFailure.invalidResponse }
        return snapshot
    }
}

func unavailableMessage(_ reason: String?) -> String {
    switch reason {
    case "unsupported_household_currency": return "Forecasts require USD"
    case "requires_full_household_scope": return "Full household scope needed"
    case "incomplete_source_data": return "Source data incomplete"
    default: return "Unavailable"
    }
}

func displayMoney(_ cents: Int64?, currency: String?, visible: Bool) -> String {
    guard visible else { return "Hidden" }
    guard let cents, let currency,
          Locale.commonISOCurrencyCodes.contains(currency) else { return "Unavailable" }
    let formatter = NumberFormatter()
    formatter.numberStyle = .currency
    formatter.currencyCode = currency
    formatter.minimumFractionDigits = 2
    formatter.maximumFractionDigits = 2
    return formatter.string(from: NSDecimalNumber(value: cents).dividing(by: NSDecimalNumber(value: 100))) ?? "Unavailable"
}
