import AppKit
import SwiftUI

struct AccountRow: View {
  @Environment(AppState.self) private var appState
  @Environment(\.privacyMask) private var privacyMask
  let account: Account
  var now: Date = .now
  var height: Double = PanelMetrics.accountRow
  @State private var pendingAction = false
  @State private var actionFailed = false
  @State private var isHovered = false
  @State private var refreshPhase = RefreshPhase.idle

  private enum RefreshPhase: Equatable {
    case idle, inFlight, success, failure
  }

  private var presentation: RowPresentation {
    if account.isSubscriptionCanceled { return .unsubscribed }
    if account.status == "paused" { return .paused }
    if account.status == "exchange_uncertain" { return .reconnecting }
    if account.status == "deactivated" && (account.deactivationReason ?? "").hasPrefix("Account on hold") {
      return .onHold
    }
    if account.isDisconnected {
      let reauth = account.status == "reauth_required"
        || (account.deactivationReason ?? "").localizedCaseInsensitiveContains("auth")
      return .deactivated(reauth: reauth)
    }
    if account.status == "rate_limited" || account.status == "quota_exceeded" {
      return .rateLimited(account.displayRateLimitResetAt)
    }
    return .active
  }

  var body: some View {
    HStack(alignment: .center, spacing: 8) {
      lead
      Text(displayName)
        .font(.system(size: 12))
        .lineLimit(1)
        .truncationMode(.middle)
        .layoutPriority(-1)
      sharedChip
      resetCreditsChip
      Spacer(minLength: 4)
      RowWindows(
        cells: windowCells,
        now: now,
        status: statusText,
        strongStatus: actionFailed || needsAttention,
        emptyText: "quota not reported"
      )
    }
    .modifier(RowSurface(height: height, dimmed: presentation.isDimmed, hovered: isHovered))
    .onHover { isHovered = $0 }
    .contextMenu { menuItems }
    .help(rowHelp)
  }

  private var statusText: String? {
    if actionFailed { return "failed" }
    return presentation.label(now: now, activeText: subscriptionStatus) {
      Format.countdownCompact(to: $0, relativeTo: now)
    }
  }

  private var needsAttention: Bool {
    switch presentation {
    case .rateLimited, .deactivated, .onHold: true
    default: false
    }
  }

  private var rowHelp: String {
    var parts = [account.planType, account.deactivationReason].compactMap { $0 }.filter { !$0.isEmpty }
    if case .rateLimited(let reset?) = presentation {
      parts.append("limited until \(Format.easternDateTime(reset)) ET")
    }
    return parts.joined(separator: " · ")
  }

  @ViewBuilder
  private var lead: some View {
    ZStack {
      if pendingAction {
        ProgressView().controlSize(.mini)
      } else if let action = AccountRefreshAction.action(for: account), isHovered || refreshPhase != .idle {
        Button {
          runRefresh(action)
        } label: {
          refreshGlyph
            .frame(width: 16, height: 16)
            .contentShape(.rect)
        }
        .buttonStyle(.plain)
        .disabled(refreshPhase != .idle)
        .help(refreshTitle(action))
        .accessibilityLabel(refreshTitle(action))
      } else {
        RowMark(provider: account.provider)
      }
    }
    .frame(width: 16, height: 16)
  }

  private func refreshTitle(_ action: AccountRefreshAction) -> String {
    action == .checkSubscription ? "Re-check subscription" : "Probe account now"
  }

  private var isCodex: Bool { account.provider.lowercased() == "openai" }
  private var supportsBankedResetCredits: Bool {
    ["openai", "anthropic"].contains(account.provider.lowercased())
  }

  private var displayName: String {
    privacyMask.name(for: account, real: realDisplayName)
  }

  private var realDisplayName: String {
    guard account.isEmailDuplicate == true else { return account.displayName }
    if let tag = account.alias ?? account.workspaceLabel {
      return account.displayName + " · " + tag
    }
    return account.displayName + " ·2"
  }

  @ViewBuilder
  private var sharedChip: some View {
    if let label = privacyMask.sharedChipText(for: account),
       let help = privacyMask.sharedChipHelp(for: account) {
      RowTag(text: label.lowercased())
        .help(help)
        .accessibilityLabel(help)
    }
  }

  @ViewBuilder
  private var resetCreditsChip: some View {
    if supportsBankedResetCredits, let count = account.resetCreditsAvailable, count > 0 {
      let tag = RowTag(text: "⟲ \(count)", strong: account.canRedeemResetCredit)
      if account.isRoutable {
        Button(action: manageResets) { tag }
          .buttonStyle(.plain)
          .help("Manage account and Fable reset credits; review scope and eligibility")
          .accessibilityLabel("Manage resets, \(count) banked")
      } else {
        tag.help("Banked rate-limit reset credits")
      }
    }
  }

  private func manageResets() {
    ResetCreditsWindow.show(account: account, appState: appState)
  }

  @ViewBuilder
  private var refreshGlyph: some View {
    switch refreshPhase {
    case .idle:
      Image(systemName: "arrow.clockwise")
        .font(.system(size: 10, weight: .medium))
        .foregroundStyle(.secondary)
    case .inFlight:
      ProgressView()
        .controlSize(.mini)
    case .success:
      Image(systemName: "checkmark")
        .font(.system(size: 10, weight: .semibold))
        .foregroundStyle(.secondary)
    case .failure:
      Image(systemName: "exclamationmark.circle")
        .font(.system(size: 10, weight: .semibold))
        .foregroundStyle(.secondary)
    }
  }

  private func runRefresh(_ action: AccountRefreshAction) {
    guard refreshPhase == .idle else { return }
    refreshPhase = .inFlight
    Task {
      let succeeded = await appState.refresh(accountId: account.accountId, via: action)
      refreshPhase = succeeded ? .success : .failure
      try? await Task.sleep(for: .seconds(2))
      refreshPhase = .idle
    }
  }

  private var subscriptionStatus: String? {
    guard let subscription = account.subscription else { return nil }
    switch subscription.status {
    case "pause_pending":
      return "pause pending"
    case "paused":
      return "sub paused"
    case "canceled":
      return "unsubscribed"
    default:
      return nil
    }
  }

  private var windowCells: [RowWindow] {
    if account.provider.lowercased() == "kimi"
      && account.usage.primaryRemainingPercent == nil
      && account.usage.monthlyRemainingPercent == nil {
      return []
    }
    var cells: [RowWindow] = []
    if !isCodex {
      cells.append(RowWindow(
        id: "primary",
        label: "5H",
        percent: account.usage.primaryRemainingPercent,
        knownFull: ResetDisplay.isKnownFull(account, window: .primary),
        resetAt: account.resetAtPrimary
      ))
    }
    if account.provider.lowercased() == "kimi", let monthly = account.usage.monthlyRemainingPercent {
      cells.append(RowWindow(id: "monthly", label: "MO", percent: monthly,
                             knownFull: monthly >= 100, resetAt: account.resetAtMonthly))
    } else if account.provider.lowercased() != "kimi" || account.usage.secondaryRemainingPercent != nil {
      cells.append(RowWindow(
        id: "secondary",
        label: "WK",
        percent: account.usage.secondaryRemainingPercent,
        knownFull: ResetDisplay.isKnownFull(account, window: .secondary),
        resetAt: account.resetAtSecondary
      ))
    }
    return cells
  }

  @ViewBuilder
  private var menuItems: some View {
    if let action = AccountRefreshAction.action(for: account) {
      Button(refreshTitle(action)) { runRefresh(action) }
    }
    switch presentation {
    case .active, .rateLimited:
      Button("Pause") {
        run { await appState.pause(accountId: account.accountId) }
      }
    case .paused, .deactivated, .onHold:
      Button("Reactivate") {
        run { await appState.reactivate(accountId: account.accountId) }
      }
    case .unsubscribed, .reconnecting:
      EmptyView()
    }
    if account.isRoutable && (account.resetCreditsAvailable ?? 0) > 0 {
      Button("Manage Resets (\(account.resetCreditsAvailable ?? 0) banked)…") {
        manageResets()
      }
    }
    Button("Copy Account ID") {
      NSPasteboard.general.clearContents()
      NSPasteboard.general.setString(account.accountId, forType: .string)
    }
    Button("Open in Dashboard") {
      if let url = URL(string: appState.dashboardURL.absoluteString + "#accounts") {
        NSWorkspace.shared.open(url)
      }
    }
  }

  private func run(_ action: @escaping () async -> Bool) {
    pendingAction = true
    actionFailed = false
    Task {
      let succeeded = await action()
      pendingAction = false
      if !succeeded {
        actionFailed = true
        try? await Task.sleep(for: .seconds(3))
        actionFailed = false
      }
    }
  }
}
