import SwiftUI

struct PoolSection: View {
  @Environment(\.privacyMask) private var privacyMask
  let summary: UsageSummary?
  let projections: ProjectionsResponse?
  let scope: ProviderScope
  let scopedAccounts: [Account]
  let arbitrage: ArbitrageStats?
  let hasError: Bool
  let retry: () -> Void
  var menuPools: [PoolEntry] = []
  var plan: PoolPlan? = nil
  var menuNow: Date = .now
  var menuTimeZone: TimeZone = .current
  var vendorPools: [PoolEntry] = []
  var seats: [SeatAccount] = []
  var pacePools: [PoolEntry] = []
  var googleUsage: GoogleUsage? = nil

  private var isScoped: Bool { scope != .all }
  var showsPoolTiles: Bool { scope == .all && !menuPools.isEmpty }
  var displayedWindows: [ProviderScope.Window] {
    scope == .openai ? [.secondary] : [.primary, .secondary]
  }

  var body: some View {
    VStack(alignment: .leading, spacing: PanelMetrics.poolSpacing) {
      if hasError && summary == nil && !isScoped && menuPools.isEmpty {
        RetryRow(retry: retry)
      } else {
        card
        strip
        if hasError {
          RetryRow(retry: retry)
        }
      }
    }
  }

  private var card: some View {
    let rows = paceRows
    return VStack(alignment: .leading, spacing: 0) {
      Group {
        if showsPoolTiles {
          poolTiles.frame(height: PanelMetrics.tileRow)
        } else {
          gauges.frame(height: PanelMetrics.gaugeRow)
        }
      }
      ForEach(rows) { row in
        PaceRowView(row: row, showsName: scope == .all || rows.count > 1, now: menuNow)
          .frame(height: PanelMetrics.paceRow)
          .padding(.top, PanelMetrics.paceGap)
      }
    }
    .padding(.horizontal, 12)
    .padding(.vertical, PanelMetrics.poolPadding)
    .frame(maxWidth: .infinity, alignment: .leading)
    .panelSurface()
  }

  @ViewBuilder
  private var gauges: some View {
    if scope.isSeatVendor {
      let vendor = seatVendor
      if vendor.cards.isEmpty {
        HStack {
          Text(vendor.quietLine ?? "")
          Spacer(minLength: 8)
          Text(vendor.seatsText).foregroundStyle(.tertiary)
        }
        .font(.system(size: 11))
        .foregroundStyle(.secondary)
        .lineLimit(1)
        .minimumScaleFactor(0.85)
      } else {
        HStack(spacing: 12) {
          ForEach(vendor.cards) { card in
            GaugeCell(
              title: card.detail ?? card.title,
              percent: card.remainingPercent,
              value: card.valueText,
              detail: card.resetText,
              help: card.help + " · " + card.seatsText
            )
          }
        }
      }
    } else {
      windowGauges
    }
  }

  @ViewBuilder
  private var strip: some View {
    if scope.isSeatVendor {
      VStack(alignment: .leading, spacing: PanelMetrics.metricsSpacing) {
        ForEach(Array(seatVendor.stripLines.enumerated()), id: \.offset) { _, line in
          Text(line).frame(height: PanelMetrics.metricsLine)
        }
      }
      .font(.system(size: 10, design: .monospaced))
      .foregroundStyle(.secondary)
      .lineLimit(1)
      .minimumScaleFactor(0.85)
      .padding(.horizontal, 2)
    } else if scope == .google {
      GoogleUsageStrip(usage: googleUsage)
        .padding(.horizontal, 2)
    } else {
      metricsStrip
    }
  }

  var seatVendor: SeatVendorSummary {
    SeatVendorSummary.build(scope: scope, pools: vendorPools, seats: seats, summary: summary, now: menuNow)
  }

  var paceRows: [WeeklyPaceRow] {
    WeeklyPace.visibleRows(pools: pacePools, scope: scope, now: menuNow)
  }

  static func metricsLineCount(
    scope: ProviderScope, summary: UsageSummary?, googleUsage: GoogleUsage? = nil
  ) -> Int {
    if scope == .google {
      return GoogleUsage.metricsLineCount(googleUsage)
    }
    if scope.isSeatVendor {
      return max(1, SeatVendorSummary.stripLines(summary: summary).count)
    }
    return 1
  }

  private var poolTiles: some View {
    let rows = PoolMenu.rows(pools: menuPools, now: menuNow, timeZone: menuTimeZone)
    return HStack(alignment: .top, spacing: 0) {
      ForEach(Array(rows.enumerated()), id: \.offset) { _, row in
        PoolTileView(row: row)
          .frame(maxWidth: .infinity)
      }
    }
    .help(PoolMenu.footer(plan: plan) ?? "")
  }

  private var windowGauges: some View {
    let now = Date.now
    return HStack(spacing: 12) {
      if displayedWindows.contains(.primary) {
        windowGauge(.primary, title: "5-hour", now: now)
      }
      windowGauge(.secondary, title: secondaryTitle, now: now)
    }
  }

  private func windowGauge(_ window: ProviderScope.Window, title: String, now: Date) -> some View {
    let usage = window == .primary ? primaryWindow(now: now) : secondaryWindow(now: now)
    return GaugeCell(
      title: title,
      percent: usage?.remainingPercent,
      value: usage?.remainingPercent.map(Format.percent) ?? "—",
      detail: windowDetail(window, usage: usage, now: now),
      help: scheduleTooltip(window, now: now)
    )
  }

  private func windowDetail(_ window: ProviderScope.Window, usage: UsageWindow?, now: Date) -> String {
    if scope == .google, usage == nil { return "no quota from Google" }
    var parts: [String] = []
    if let remaining = usage?.remainingCredits, let capacity = usage?.capacityCredits {
      parts.append(Format.credits(remaining: remaining, capacity: capacity))
    }
    if knownFull(window) {
      parts.append("full")
    } else if let resetAt = usage?.resetAt, resetAt > now {
      let countdown = Format.countdownCompact(to: resetAt, relativeTo: now)
      if scope != .google, let credits = recovered(window, now: now), credits > 0 {
        parts.append("\(ResetDisplay.recoveryCredits(credits)) in \(countdown)")
      } else {
        parts.append("resets in \(countdown)")
      }
    }
    if window == .primary, !isScoped, let risk = elevatedRisk {
      parts.append("risk: \(risk)")
    }
    return parts.isEmpty ? "no reset reported" : parts.joined(separator: " · ")
  }

  private var secondaryTitle: String {
    if isScoped { return "weekly" }
    return summary?.secondaryWindow == nil && summary?.monthlyWindow != nil ? "monthly" : "weekly"
  }

  private func primaryWindow(now: Date) -> UsageWindow? {
    if scope == .google { return GoogleUsage.reportedWindow(scopedAccounts, window: .primary) }
    return isScoped
      ? ProviderScope.summarizeWindow(scopedAccounts, window: .primary, now: now).usage
      : summary?.primaryWindow
  }

  private func secondaryWindow(now: Date) -> UsageWindow? {
    if scope == .google { return GoogleUsage.reportedWindow(scopedAccounts, window: .secondary) }
    return isScoped
      ? ProviderScope.summarizeWindow(scopedAccounts, window: .secondary, now: now).usage
      : summary?.secondaryWindow ?? summary?.monthlyWindow
  }

  private func recovered(_ window: ProviderScope.Window, now: Date) -> Double? {
    guard isScoped else { return nil }
    return ProviderScope.summarizeWindow(scopedAccounts, window: window, now: now)
      .recoveredCredits
  }

  private func knownFull(_ window: ProviderScope.Window) -> Bool {
    if isScoped {
      return ResetDisplay.allKnownFull(scopedAccounts, window: window)
    }
    let usage = window == .primary ? summary?.primaryWindow : summary?.secondaryWindow ?? summary?.monthlyWindow
    return usage.map(ResetDisplay.isKnownFull) ?? false
  }

  private func scheduleTooltip(_ window: ProviderScope.Window, now: Date) -> String {
    let byId = Dictionary(scopedAccounts.map { ($0.accountId, $0) }, uniquingKeysWith: { first, _ in first })
    return ProviderScope.resetSchedule(scopedAccounts, window: window, now: now)
      .map { entry in
        let name = byId[entry.accountId]
          .map { privacyMask.name(for: $0, real: entry.displayName) } ?? entry.displayName
        var line = "\(name) · \(Format.hhmm(entry.resetAt))"
        if let recovery = entry.recoveredCredits, recovery > 0 {
          line += " · \(ResetDisplay.recoveryCredits(recovery))"
        }
        return line
      }
      .joined(separator: "\n")
  }

  private var elevatedRisk: String? {
    guard let level = projections?.depletionPrimary?.riskLevel,
          ["warning", "danger", "critical"].contains(level) else { return nil }
    return level
  }

  private var metricsStrip: some View {
    HStack(alignment: .firstTextBaseline, spacing: 12) {
      Text("7d").foregroundStyle(.tertiary)
      if let requests = summary?.metrics?.requests7d {
        Text("\(Format.compact(requests)) req")
      }
      if let rate = summary?.metrics?.errorRate7d {
        Text("\(String(format: "%.2f", rate * 100))% err")
      }
      if let tokens = summary?.metrics?.tokensSecondaryWindow {
        Text("\(Format.compactLarge(tokens)) tok")
        if let cached = summary?.metrics?.cachedTokensSecondaryWindow,
           let share = Format.cachedPercent(cached: cached, total: tokens) {
          Text(share)
        }
      }
      if let runs = allTabSeatRuns {
        Text("\(Format.compact(runs)) seat runs")
      }
      Spacer(minLength: 0)
      if let arbitrage {
        HStack(spacing: 4) {
          Text(arbitrage.multipleLabel)
            .fontWeight(.semibold)
            .foregroundStyle(.primary)
          Text("value")
        }
        .help(arbitrageTooltip(arbitrage))
      }
    }
    .font(.system(size: 10, design: .monospaced))
    .foregroundStyle(.secondary)
    .lineLimit(1)
    .minimumScaleFactor(0.8)
    .frame(height: PanelMetrics.metricsLine)
    .padding(.horizontal, 2)
  }

  private var allTabSeatRuns: Int? {
    guard scope == .all, let runs = summary?.seatActivity?.runs, runs > 0 else { return nil }
    return runs
  }

  private func arbitrageTooltip(_ stats: ArbitrageStats) -> String {
    let base = "Tokens used in the weekly window, priced at API rates, "
      + "divided by what the \(stats.planCount) subscriptions cost for the same 7 days."
    return stats.estimated
      ? base + " Plan prices estimated from plan type."
      : base
  }
}

private struct GaugeCell: View {
  let title: String
  let percent: Double?
  let value: String
  let detail: String
  let help: String

  var body: some View {
    HStack(spacing: 10) {
      RingGauge(percent: percent, lineWidth: 4)
        .frame(width: 36, height: 36)
      VStack(alignment: .leading, spacing: 1) {
        HStack(alignment: .firstTextBaseline, spacing: 6) {
          Text(value)
            .font(.system(size: 20, weight: (percent ?? 100) < 15 ? .bold : .semibold))
            .monospacedDigit()
          Text(title)
            .font(.system(size: 11, weight: .medium))
            .foregroundStyle(.secondary)
        }
        Text(detail)
          .font(.system(size: 10, design: .monospaced))
          .foregroundStyle(.secondary)
          .minimumScaleFactor(0.8)
      }
      .lineLimit(1)
    }
    .frame(maxWidth: .infinity, alignment: .leading)
    .contentShape(.rect)
    .help(help)
    .accessibilityElement(children: .combine)
  }
}

private struct PoolTileView: View {
  let row: PoolMenuRow

  var body: some View {
    VStack(spacing: 3) {
      ZStack {
        RingGauge(percent: row.percent, lineWidth: 3)
        if let logo = row.logo {
          ProviderLogoView(logo: logo, size: 12)
        }
      }
      .frame(width: 32, height: 32)
      Text(row.value == "out" ? "out" : row.percent.map(Format.percent) ?? "—")
        .font(.system(size: 12, weight: lowRemaining ? .bold : .semibold))
        .monospacedDigit()
      Text(row.shortName)
        .font(.system(size: 10))
        .foregroundStyle(.secondary)
        .minimumScaleFactor(0.8)
    }
    .lineLimit(1)
    .contentShape(.rect)
    .help(row.help)
    .accessibilityElement(children: .combine)
  }

  private var lowRemaining: Bool {
    row.value == "out" || (row.percent ?? 100) < 15
  }
}
