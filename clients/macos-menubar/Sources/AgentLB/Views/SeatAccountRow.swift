import SwiftUI

struct SeatAccountRow: View {
  @Environment(\.privacyMask) private var privacyMask
  let seat: SeatAccount
  var now: Date = .now
  var height: Double = PanelMetrics.accountRow
  @State private var isHovered = false

  var body: some View {
    let cells = Self.cells(for: seat)
    HStack(alignment: .center, spacing: 8) {
      RowMark(provider: seat.vendor)
        .frame(width: 16, height: 16)
      Text(displayName)
        .font(.system(size: 12))
        .lineLimit(1)
        .truncationMode(.middle)
        .layoutPriority(-1)
      if seat.quota?.stale == true {
        RowTag(text: "stale")
      }
      Spacer(minLength: 4)
      RowWindows(
        cells: cells,
        now: now,
        status: statusText(cellCount: cells.count),
        strongStatus: needsAttention,
        emptyText: emptyText
      )
    }
    .modifier(RowSurface(height: height, dimmed: presentation.isDimmed, hovered: isHovered))
    .onHover { isHovered = $0 }
    .contextMenu {
      Button("Copy Seat ID") {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(seat.id, forType: .string)
      }
    }
    .help(help)
  }

  var presentation: RowPresentation {
    RowPresentation.forSeat(seat)
  }

  var displayName: String {
    privacyMask.name(for: seat, real: seat.displayId)
  }

  private var needsAttention: Bool {
    switch presentation {
    case .rateLimited, .deactivated, .onHold: true
    default: false
    }
  }

  private func statusText(cellCount: Int) -> String? {
    presentation.label(now: now, activeText: cellCount == 1 ? Self.todayText(seat) : nil) {
      Format.countdownCompact(to: $0, relativeTo: now)
    }
  }

  var emptyText: String {
    let cutoff = now.addingTimeInterval(-7 * 24 * 60 * 60)
    let formatter = DateFormatter()
    formatter.locale = Locale(identifier: "en_US_POSIX")
    formatter.timeZone = TimeZone(secondsFromGMT: 0)
    formatter.dateFormat = "yyyy-MM-dd"
    let firstDay = formatter.string(from: cutoff)
    let lastDay = formatter.string(from: now)
    let runs = (seat.daily ?? [:]).filter { $0.key > firstDay && $0.key <= lastDay }
      .values.reduce(0) { $0 + $1.values.reduce(0) { $0 + $1.runs } }
    var text = "\(runs) \(runs == 1 ? "run" : "runs") · 7d"
    if let lastRun = seat.lastRunAt {
      text += " · last run \(Format.easternTime(lastRun))"
    }
    return text
  }

  private var help: String {
    var parts = [seat.vendorLabel]
    if let plan = seat.planLabel ?? seat.tier { parts.append(plan) }
    if let email = privacyMask.email(for: seat) { parts.append(email) }
    if let observed = seat.quota?.observedAt {
      parts.append("usage as of \(Format.easternDateTime(observed)) ET")
    }
    if let models = seat.today?.models, !models.isEmpty {
      parts.append(models.map { "\($0.model) \($0.runs)" }.joined(separator: ", "))
    }
    return parts.joined(separator: " · ")
  }

  static func todayText(_ seat: SeatAccount) -> String? {
    let runs = seat.todayRuns
    guard runs > 0 else { return nil }
    return "\(runs) \(runs == 1 ? "run" : "runs")"
  }

  static func cells(for seat: SeatAccount) -> [RowWindow] {
    seat.quotaWindows.map { window in
      RowWindow(
        id: window.id,
        label: shortLabel(window),
        percent: window.remainingPercent,
        knownFull: (window.remainingPercent ?? 0) >= 100,
        resetAt: window.resetsAt,
        help: [
          window.label,
          window.remainingPercent.map { "\(Format.percent($0)) left" },
          window.resetsAt.map { "resets \(Format.easternDateTime($0)) ET" },
          window.source == "estimate" ? "estimate" : nil,
        ].compactMap { $0 }.joined(separator: " · ")
      )
    }
  }

  static func shortLabel(_ window: SeatQuotaWindow) -> String {
    switch window.id {
    case "cursor-models": return "CUR"
    case "cursor-other": return "OTH"
    default: break
    }
    switch window.kind {
    case "session": return window.durationMins == 300 ? "5H" : "SES"
    case "daily": return "DAY"
    case "weekly": return "WK"
    case "monthly": return "MO"
    default: return String(window.kind.prefix(3)).uppercased()
    }
  }
}
