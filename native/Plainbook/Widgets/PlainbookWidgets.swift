import SwiftUI
import WidgetKit

struct MoneyEntry: TimelineEntry {
    let date: Date
    let snapshot: WidgetSnapshot?
    let visible: Bool
    let status: String
}

struct MoneyProvider: TimelineProvider {
    func placeholder(in context: Context) -> MoneyEntry {
        MoneyEntry(date: .now, snapshot: nil, visible: false, status: "Open Plainbook to connect")
    }
    func getSnapshot(in context: Context, completion: @escaping (MoneyEntry) -> Void) {
        if context.isPreview { completion(placeholder(in: context)) }
        else { load { completion($0) } }
    }
    func getTimeline(in context: Context, completion: @escaping (Timeline<MoneyEntry>) -> Void) {
        load { entry in
            let sourceDate = entry.snapshot.flatMap { ISO8601DateFormatter().date(from: $0.calculatedAt) } ?? entry.date
            let stale = MoneyEntry(date: sourceDate.addingTimeInterval(1800), snapshot: nil, visible: false, status: "Out of date. Open to refresh.")
            completion(Timeline(entries: [entry, stale], policy: .after(entry.date.addingTimeInterval(900))))
        }
    }
    private func load(_ completion: @escaping (MoneyEntry) -> Void) {
        Task {
            do {
                let connection = try WidgetKeychain.load()
                let snapshot = try await WidgetClient.fetch(connection)
                completion(MoneyEntry(date: .now, snapshot: snapshot, visible: connection.showAmounts, status: "Updated"))
            } catch {
                completion(MoneyEntry(date: .now, snapshot: nil, visible: false, status: error.localizedDescription))
            }
        }
    }
}

struct MoneyWidgetView: View {
    let entry: MoneyEntry
    let kind: String
    private var title: String { kind == "safe" ? "Safe to spend" : kind == "recent" ? "Recent transactions" : "Coming up" }
    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text(title).font(.headline)
            if let snapshot = entry.snapshot {
                if kind == "safe" {
                    Text(displayMoney(snapshot.safeToSpend.amountCents, currency: snapshot.safeToSpend.currency, visible: entry.visible))
                        .font(.title2).monospacedDigit()
                    if snapshot.safeToSpend.status != "available" { Text(unavailableMessage(snapshot.safeToSpend.reason)).font(.caption).foregroundStyle(.secondary) }
                } else {
                    let rows = kind == "recent" ? snapshot.recent.items : snapshot.upcoming.items
                    ForEach(Array(rows.prefix(3))) { row in
                        HStack {
                            VStack(alignment: .leading) {
                                Text(entry.visible ? row.label ?? (row.kind == "pay" ? "Payday" : "Transaction") : "Transaction").lineLimit(1)
                                Text(row.date).font(.caption2).foregroundStyle(.secondary)
                            }
                            Spacer()
                            Text(displayMoney(row.amountCents, currency: row.currency, visible: entry.visible)).monospacedDigit().lineLimit(1)
                        }.font(.caption)
                    }
                    if rows.isEmpty { Text(kind == "upcoming" && snapshot.upcoming.status != "available" ? unavailableMessage(snapshot.upcoming.reason) : "No available rows").font(.caption).foregroundStyle(.secondary) }
                }
                Spacer(minLength: 0)
                Text("As of \(snapshot.asOf)").font(.caption2).foregroundStyle(.secondary)
            } else {
                Text(entry.status).font(.caption).foregroundStyle(.secondary)
                Spacer(minLength: 0)
            }
        }
        .privacySensitive()
        .containerBackground(.background, for: .widget)
        .widgetURL(URL(string: "plainbook://widget/\(kind)"))
    }
}

struct SafeWidget: Widget {
    var body: some WidgetConfiguration {
        StaticConfiguration(kind: "Plainbook.Safe", provider: MoneyProvider()) { MoneyWidgetView(entry: $0, kind: "safe") }
            .configurationDisplayName("Safe to spend").description("Your server-calculated available spending.")
            .supportedFamilies([.systemSmall, .systemMedium])
    }
}
struct UpcomingWidget: Widget {
    var body: some WidgetConfiguration {
        StaticConfiguration(kind: "Plainbook.Upcoming", provider: MoneyProvider()) { MoneyWidgetView(entry: $0, kind: "upcoming") }
            .configurationDisplayName("Coming up").description("Upcoming bills and paydays.").supportedFamilies([.systemMedium])
    }
}
struct RecentWidget: Widget {
    var body: some WidgetConfiguration {
        StaticConfiguration(kind: "Plainbook.Recent", provider: MoneyProvider()) { MoneyWidgetView(entry: $0, kind: "recent") }
            .configurationDisplayName("Recent transactions").description("Recent transactions in your approved scope.").supportedFamilies([.systemMedium])
    }
}
@main struct PlainbookWidgets: WidgetBundle {
    var body: some Widget { SafeWidget(); UpcomingWidget(); RecentWidget() }
}

struct MoneyPreviews: PreviewProvider {
    static var previews: some View {
        MoneyWidgetView(entry: MoneyEntry(date: .now, snapshot: nil, visible: false, status: "Synthetic preview · connect to refresh"), kind: "safe")
            .previewContext(WidgetPreviewContext(family: .systemSmall))
    }
}
