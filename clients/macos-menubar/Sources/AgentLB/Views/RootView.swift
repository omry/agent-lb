import AppKit
import SwiftUI

struct RootView: View {
  @Environment(AppState.self) private var appState
  @Environment(\.accessibilityReduceTransparency) private var reduceTransparency

  @AppStorage("providerScope") private var providerScopeRaw = ProviderScope.all.rawValue

  @AppStorage("privacyMode") private var privacyMode = false

  @State private var accountStatus: AccountFilter.Status = .all
  @State private var accountQuery = ""
  @State private var searchVisible = false
  @AppStorage("recentOpen") private var recentExpanded = false

  private var scope: ProviderScope {
    providerScopeRaw == "muse" ? .other : (ProviderScope(rawValue: providerScopeRaw) ?? .all)
  }

  private var privacyMask: PrivacyMask {
    PrivacyMask.build(enabled: privacyMode, accounts: appState.accounts, seats: appState.seatAccounts)
  }

  private var arbitrage: ArbitrageStats? {
    guard !scope.isSeatVendor else { return nil }
    return ArbitrageStats.compute(
      summary: appState.summary,
      accounts: scope == .all ? appState.accounts : scope.filter(appState.accounts)
    )
  }

  var body: some View {
    let layout = currentLayout
    ZStack {
      backdrop
      VStack(spacing: 0) {
        HeaderView()
        if showsScopeBar {
          ProviderScopeBar(
            scopeRaw: $providerScopeRaw,
            counts: ProviderScope.counts(in: appState.accounts, seats: appState.seatAccounts)
          )
          .frame(height: PanelMetrics.scopeControl)
          .padding(.horizontal, 14)
          .padding(.bottom, PanelMetrics.scopeGap)
        }
        bodyContent(layout)
        Spacer(minLength: 0)
      }
    }

    .environment(\.privacyMask, privacyMask)
    .frame(height: layout.panelHeight)
    .onChange(of: layout.panelHeight) { _, height in
      PanelResizer.apply(height)
    }
    .onChange(of: providerScopeRaw) { _, _ in
      appState.scopeChanged(scope)
    }
    .onAppear {
      appState.scopeChanged(scope)
      appState.popoverOpened()
      PanelResizer.apply(layout.panelHeight)
    }
    .onDisappear { appState.popoverClosed() }
  }

  private var scopedAccounts: [Account] {
    scope.filter(appState.accounts)
  }

  private var scopedRecent: [RequestLogEntry] {
    guard scope != .all else { return appState.recent }
    let ids = Set(scopedAccounts.map(\.accountId))
    return appState.recent.filter { entry in
      entry.accountId.map { ids.contains($0) } ?? false
    }
  }

  private var scopedSeats: [SeatAccount] {
    scope.filter(appState.seatAccounts)
  }

  private var filteredAccountRows: Int {
    AccountFilter(provider: .all, status: accountStatus, query: accountQuery, sort: .resetSoonest)
      .apply(to: scopedAccounts, seats: scopedSeats, now: .now)
      .count
  }

  private var accountsHaveError: Bool {
    appState.sectionErrors.contains(.accounts)
      || ((scope == .all || scope.isSeatVendor)
        && (!appState.sectionErrors.isDisjoint(with: [.seatAccounts, .pools])))
  }

  private var currentLayout: PanelLayout {
    var inputs = PanelLayout.Inputs()
    inputs.maxHeight = PanelResizer.availableHeight()
    switch appState.serviceStatus {
    case .stopped, .unreachable, .starting:
      inputs.mode = .serviceDown
    case .running, .degraded:
      inputs.mode = hasAnyData ? .content : .loading
      inputs.degraded = appState.serviceStatus == .degraded
    }
    inputs.showsScopeBar = showsScopeBar

    inputs.metricsLines = PoolSection.metricsLineCount(
      scope: scope, summary: appState.summary, googleUsage: appState.googleUsage
    )
    inputs.paceRows = WeeklyPace.visibleRows(pools: appState.pools, scope: scope, now: .now).count
    inputs.showsPoolTiles = scope == .all && !appState.pools.isEmpty
    inputs.poolHasError = appState.sectionErrors.contains(.pool)
    inputs.poolHasData = appState.summary != nil || scope != .all || !appState.pools.isEmpty
    inputs.scopedAccountCount = scopedAccounts.count + scopedSeats.count
    inputs.filteredAccountRows = filteredAccountRows
    inputs.searchVisible = searchVisible
    inputs.accountsHaveError = accountsHaveError
    inputs.recentExpanded = recentExpanded
    inputs.recentRows = min(scopedRecent.count, 5)
    inputs.recentHasError = appState.sectionErrors.contains(.recent)
    return PanelLayout.compute(inputs)
  }

  private var showsScopeBar: Bool {
    switch appState.serviceStatus {
    case .running, .degraded: hasAnyData
    case .starting, .stopped, .unreachable: false
    }
  }

  private var backdrop: some View {
    Rectangle()
      .fill(.regularMaterial)
      .overlay(Color(nsColor: .windowBackgroundColor).opacity(reduceTransparency ? 1 : 0.7))
      .ignoresSafeArea()
  }

  @ViewBuilder
  private func bodyContent(_ layout: PanelLayout) -> some View {
    switch appState.serviceStatus {
    case .stopped, .unreachable, .starting:
      ServiceDownView()
    case .degraded:
      VStack(spacing: 0) {
        Text("Service not ready")
          .font(.system(size: 11))
          .foregroundStyle(.secondary)
          .frame(maxWidth: .infinity)
          .frame(height: PanelMetrics.degradedBanner)
          .background(.thinMaterial)
        if hasAnyData {
          content(layout).opacity(0.7)
        } else {
          LoadingPlaceholders()
        }
      }
    case .running:
      if hasAnyData {
        content(layout)
      } else {
        LoadingPlaceholders()
      }
    }
  }

  private var hasAnyData: Bool {
    appState.summary != nil || !appState.accounts.isEmpty || !appState.seatAccounts.isEmpty
      || !appState.pools.isEmpty || appState.lastSyncAt != nil
  }

  private func content(_ layout: PanelLayout) -> some View {
    ScopeTabContent(
      scope: scope,
      summary: appState.summary,
      googleUsage: appState.googleUsage,
      projections: appState.projections,
      accounts: scopedAccounts,
      seats: scopedSeats,
      pools: appState.pools,
      plan: appState.poolPlan,
      recent: scopedRecent,
      arbitrage: arbitrage,
      listHeight: layout.listHeight,
      rowHeight: layout.rowHeight,
      poolHasError: appState.sectionErrors.contains(.pool),
      accountsHaveError: accountsHaveError,
      recentHasError: appState.sectionErrors.contains(.recent),
      retry: retrySection,
      accountStatus: $accountStatus,
      accountQuery: $accountQuery,
      searchVisible: $searchVisible,
      recentExpanded: $recentExpanded
    )
    .animation(.easeOut(duration: 0.15), value: appState.summary)
    .animation(.easeOut(duration: 0.15), value: appState.accounts)
    .animation(.easeOut(duration: 0.15), value: appState.seatAccounts)
    .animation(.easeOut(duration: 0.15), value: appState.recent)
    .animation(.easeOut(duration: 0.15), value: providerScopeRaw)
    .animation(.easeOut(duration: 0.15), value: privacyMode)
  }

  private func retrySection() {
    Task { await appState.refreshNow() }
  }
}

struct ScopeTabContent: View {
  let scope: ProviderScope
  let summary: UsageSummary?
  var googleUsage: GoogleUsage? = nil
  let projections: ProjectionsResponse?
  let accounts: [Account]
  let seats: [SeatAccount]
  let pools: [PoolEntry]
  let plan: PoolPlan?
  let recent: [RequestLogEntry]
  let arbitrage: ArbitrageStats?
  let listHeight: Double
  let rowHeight: Double
  let poolHasError: Bool
  let accountsHaveError: Bool
  let recentHasError: Bool
  let retry: () -> Void
  @Binding var accountStatus: AccountFilter.Status
  @Binding var accountQuery: String
  @Binding var searchVisible: Bool
  @Binding var recentExpanded: Bool
  var fixedNow: Date? = nil

  var body: some View {
    VStack(spacing: 0) {
      PoolSection(
        summary: summary,
        projections: projections,
        scope: scope,
        scopedAccounts: accounts,
        arbitrage: arbitrage,
        hasError: poolHasError,
        retry: retry,
        menuPools: scope == .all ? pools : [],
        plan: scope == .all ? plan : nil,
        menuNow: fixedNow ?? .now,
        menuTimeZone: Format.eastern,
        vendorPools: scope.isSeatVendor ? pools : [],
        seats: seats,
        pacePools: pools,
        googleUsage: googleUsage
      )
      .padding(.bottom, PanelMetrics.sectionGap)
      AccountsSection(
        accounts: accounts,
        seats: seats,
        isScoped: scope != .all,
        listHeight: listHeight,
        rowHeight: rowHeight,
        status: $accountStatus,
        query: $accountQuery,
        searchVisible: $searchVisible,
        hasError: accountsHaveError,
        retry: retry,
        fixedNow: fixedNow
      )
      .padding(.bottom, PanelMetrics.sectionGap)
      ActivitySection(
        entries: recent,
        hasError: recentHasError,
        retry: retry,
        expanded: $recentExpanded
      )
      .padding(.bottom, PanelMetrics.bottomPad)
    }
    .padding(.horizontal, 14)
  }
}

struct ProviderScopeBar: View {
  @Binding var scopeRaw: String
  let counts: [ProviderScope: Int]

  var body: some View {
    HStack(spacing: 2) {
      ForEach(ProviderScope.allCases, id: \.self) { scope in
        segment(scope)
      }
    }
    .padding(2)
    .panelSurface(cornerRadius: 7)
  }

  private func segment(_ scope: ProviderScope) -> some View {
    let selected = scopeRaw == scope.rawValue
    return Button {
      withAnimation(.easeOut(duration: 0.15)) { scopeRaw = scope.rawValue }
    } label: {
      HStack(spacing: 5) {
        if let logo = ProviderLogo(scope: scope) {
          ProviderLogoView(logo: logo, size: 12)
          Text("\(counts[scope] ?? 0)")
        } else {
          Text("\(scope.label) \(counts[scope] ?? 0)")
        }
      }
      .monospacedDigit()
      .font(.system(size: 11, weight: selected ? .semibold : .regular))
      .foregroundStyle(selected ? AnyShapeStyle(.background) : AnyShapeStyle(.secondary))
      .lineLimit(1)
      .frame(maxWidth: .infinity)
      .padding(.vertical, 4)
      .background {
        if selected {
          RoundedRectangle(cornerRadius: 5).fill(Color.primary)
        }
      }
      .contentShape(.rect)
    }
    .buttonStyle(.plain)
    .help(scope.label)
    .accessibilityLabel("\(scope.label), \(counts[scope] ?? 0) accounts")
    .accessibilityAddTraits(selected ? .isSelected : [])
  }
}

private struct ServiceDownView: View {
  @Environment(AppState.self) private var appState

  var body: some View {
    VStack(spacing: 12) {
      Image(systemName: "bolt.slash")
        .font(.system(size: 28))
        .foregroundStyle(.secondary)
      Text(appState.isRemote
        ? "Can't reach Agent LB at \(appState.remoteHost)"
        : "Agent LB service is not running")
        .font(.system(size: 13))
        .multilineTextAlignment(.center)
      actionButton
      if let error = appState.startupError {
        Text(error)
          .font(.system(size: 11))
          .foregroundStyle(.secondary)
          .multilineTextAlignment(.center)
      }
    }
    .frame(maxWidth: .infinity)
    .padding(.horizontal, 12)

    .frame(height: PanelMetrics.serviceDown)
  }

  @ViewBuilder
  private var actionButton: some View {
    if appState.isRemote {
      Button("Retry") {
        Task { await appState.refreshNow() }
      }
      .buttonStyle(.monochromeProminent)
    } else if appState.serviceStatus == .starting {
      Button {} label: {
        HStack(spacing: 6) {
          ProgressView().controlSize(.mini)
          Text("Starting…")
        }
      }
      .buttonStyle(.monochromeProminent)
      .disabled(true)
    } else {
      Button("Start Service") {
        Task { await appState.startService() }
      }
      .buttonStyle(.monochromeProminent)
    }
  }
}

private struct LoadingPlaceholders: View {
  var body: some View {
    VStack(spacing: 10) {
      ForEach([120.0, 180.0, 90.0], id: \.self) { height in
        RoundedRectangle(cornerRadius: 8)
          .fill(.thinMaterial)
          .frame(height: height)
      }
    }
    .padding(12)
    .redacted(reason: .placeholder)

    .frame(height: PanelMetrics.loading)
  }
}
