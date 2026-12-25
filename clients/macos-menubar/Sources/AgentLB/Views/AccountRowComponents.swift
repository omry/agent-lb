import SwiftUI

enum RowPresentation: Equatable, Sendable {
  case active
  case rateLimited(Date?)
  case paused
  case reconnecting
  case deactivated(reauth: Bool)
  case onHold
  case unsubscribed

  static func forSeat(_ seat: SeatAccount) -> RowPresentation {
    switch seat.displayStatus {
    case "rate_limited": .rateLimited(seat.displayStatusResetAt)
    case "paused": .paused
    case "exchange_uncertain": .reconnecting
    case "reauth_required": .deactivated(reauth: true)
    default: .active
    }
  }

  var isDimmed: Bool {
    switch self {
    case .paused, .unsubscribed: true
    default: false
    }
  }

  func label(now: Date, activeText: String?, reset: (Date) -> String) -> String? {
    switch self {
    case .active:
      return activeText
    case .rateLimited(let resetAt):
      guard let resetAt, resetAt > now else { return "limited" }
      return "limited · \(reset(resetAt))"
    case .paused:
      return "paused"
    case .reconnecting:
      return "reconnecting"
    case .deactivated(let reauth):
      return reauth ? "re-auth needed" : "inactive"
    case .onHold:
      return "on hold"
    case .unsubscribed:
      return "unsubscribed"
    }
  }
}

struct RowMark: View {
  let provider: String
  var size: CGFloat = 13

  var body: some View {
    Group {
      if let logo = ProviderLogo(provider: provider) {
        ProviderLogoView(logo: logo, size: size)
      } else {
        Text(provider.prefix(1).uppercased())
          .font(.system(size: 9, weight: .bold))
          .frame(width: size, height: size)
          .overlay(Circle().stroke(.secondary, lineWidth: 1))
      }
    }
    .foregroundStyle(.secondary)
  }
}

struct RowTag: View {
  let text: String
  var strong = false

  var body: some View {
    Text(text)
      .font(.system(size: 9, weight: strong ? .bold : .medium))
      .foregroundStyle(strong ? .primary : .secondary)
      .padding(.horizontal, 5)
      .padding(.vertical, 1)
      .background(Capsule().fill(Color.primary.opacity(strong ? 0.16 : 0.08)))
      .lineLimit(1)
      .fixedSize()
  }
}

struct RowSurface: ViewModifier {
  let height: Double
  let dimmed: Bool
  let hovered: Bool

  func body(content: Content) -> some View {
    content
      .opacity(dimmed ? 0.5 : 1)
      .padding(.horizontal, 8)
      .frame(height: height)
      .background(Color.primary.opacity(hovered ? 0.08 : 0), in: .rect(cornerRadius: 6))
      .padding(.horizontal, 4)
      .contentShape(.rect)
  }
}

struct RowWindow: Equatable, Identifiable, Sendable {
  let id: String
  let label: String
  let percent: Double?
  var knownFull = false
  let resetAt: Date?
  var help: String? = nil

  static func tightestTwo(_ cells: [RowWindow]) -> [RowWindow] {
    guard cells.count > 2 else { return cells }
    let keep = Set(cells.sorted { ($0.percent ?? 101) < ($1.percent ?? 101) }.prefix(2).map(\.id))
    return cells.filter { keep.contains($0.id) }
  }
}

struct RowWindows: View {
  static let slot: CGFloat = 118
  static let gap: CGFloat = 12

  let cells: [RowWindow]
  let now: Date
  var status: String? = nil
  var strongStatus = false
  var emptyText: String? = nil

  var body: some View {
    let shown = RowWindow.tightestTwo(cells)
    HStack(spacing: Self.gap) {
      if shown.isEmpty {
        Text(status ?? emptyText ?? "—")
          .font(.system(size: 10, weight: strongStatus ? .bold : .regular, design: .monospaced))
          .foregroundStyle(strongStatus ? .primary : .secondary)
          .minimumScaleFactor(0.8)
          .frame(width: Self.slot * 2 + Self.gap, alignment: .trailing)
      } else {
        leading(shown)
          .frame(width: Self.slot, alignment: .leading)
        if let last = shown.last {
          WindowCell(cell: last, now: now)
            .frame(width: Self.slot)
        }
      }
    }
    .lineLimit(1)
  }

  @ViewBuilder
  private func leading(_ shown: [RowWindow]) -> some View {
    if let status {
      Text(status)
        .font(.system(size: 10, weight: strongStatus ? .bold : .regular, design: .monospaced))
        .foregroundStyle(strongStatus ? .primary : .secondary)
        .minimumScaleFactor(0.8)
    } else if shown.count > 1 {
      WindowCell(cell: shown[0], now: now)
    } else {
      Color.clear
    }
  }
}

private struct WindowCell: View {
  let cell: RowWindow
  let now: Date

  var body: some View {
    HStack(spacing: 4) {
      Text(cell.label)
        .font(.system(size: 9, weight: .medium))
        .foregroundStyle(.tertiary)
        .minimumScaleFactor(0.8)
        .frame(width: 20, alignment: .leading)
      MonoMeter(percent: cell.percent)
      Text(cell.percent.map(Format.wholePercent) ?? "—")
        .font(.system(size: 11, weight: low ? .bold : .medium))
        .foregroundStyle(cell.percent == nil ? .tertiary : .primary)
        .frame(width: 33, alignment: .trailing)
      Text(countdown)
        .font(.system(size: 10))
        .foregroundStyle(.tertiary)
        .frame(width: 25, alignment: .trailing)
    }
    .monospacedDigit()
    .help(cell.help ?? "")
    .accessibilityElement(children: .combine)
  }

  private var low: Bool { (cell.percent ?? 100) < 15 }

  private var countdown: String {
    guard !cell.knownFull, let resetAt = cell.resetAt, resetAt > now else { return "" }
    return Format.countdownCompact(to: resetAt, relativeTo: now)
  }
}
