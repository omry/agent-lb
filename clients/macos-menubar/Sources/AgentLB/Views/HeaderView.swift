import AppKit
import SwiftUI

struct HeaderView: View {
  @Environment(AppState.self) private var appState
  @Environment(\.privacyMask) private var privacyMask
  @Environment(\.dismiss) private var dismiss
  @AppStorage("privacyMode") private var privacyMode = false
  @State private var showStopConfirm = false

  private var serviceDown: Bool {
    switch appState.serviceStatus {
    case .stopped, .unreachable, .starting: true
    case .running, .degraded: false
    }
  }

  var body: some View {
    HStack(alignment: .center, spacing: 8) {
      headerStatus
      Text("Agent LB")
        .font(.system(size: 14, weight: .semibold))
        .lineLimit(1)
        .fixedSize()
      hostChip
      syncLabel
      Spacer(minLength: 8)
      HStack(spacing: 2) {
        updateButton
        dashboardButton
        privacyButton
        refreshButton
        overflowMenu
      }
    }
    .frame(height: PanelMetrics.headerLine)
    .padding(.horizontal, 14)
    .padding(.top, PanelMetrics.headerTop)
    .padding(.bottom, PanelMetrics.headerBottom)
    .confirmationDialog("Stop Agent LB?", isPresented: $showStopConfirm) {
      Button("Stop Anyway", role: .destructive) {
        Task { await appState.stopService() }
      }
    } message: {
      Text("The watchdog may restart the service. Stop anyway?")
    }
  }

  private var dashboardButton: some View {
    Button {
      NSWorkspace.shared.open(appState.dashboardURL)
      dismiss()
    } label: {
      IconButtonLabel(systemName: "macwindow")
    }
    .buttonStyle(.plain)
    .disabled(serviceDown)
    .help("Open dashboard")
    .accessibilityLabel("Open dashboard")
  }

  @ViewBuilder
  private var updateButton: some View {
    if appState.version?.updateAvailable == true,
       let url = appState.version?.releaseUrl.flatMap({ URL(string: $0) }) {
      Button {
        NSWorkspace.shared.open(url)
      } label: {
        IconButtonLabel(systemName: "arrow.up.circle.fill", active: true)
      }
      .buttonStyle(.plain)
      .help("Update available")
      .accessibilityLabel("Update available")
    }
  }

  @ViewBuilder
  private var headerStatus: some View {
    switch appState.serviceStatus {
    case .running:
      RingGauge(
        percent: appState.summary?.primaryWindow?.remainingPercent
          ?? appState.summary?.secondaryWindow?.remainingPercent
          ?? appState.summary?.monthlyWindow?.remainingPercent,
        lineWidth: 2
      )
      .frame(width: 16, height: 16)
    case .degraded, .starting:
      Image(systemName: "circle.lefthalf.filled")
        .font(.system(size: 12))
        .foregroundStyle(.secondary)
        .frame(width: 16, height: 16)
    case .stopped, .unreachable:
      Image(systemName: "circle.slash")
        .font(.system(size: 12))
        .foregroundStyle(.secondary)
        .frame(width: 16, height: 16)
    }
  }

  private var hostChip: some View {
    Text(hostLabel)
      .font(.system(size: 10, design: .monospaced))
      .foregroundStyle(.secondary)
      .lineLimit(1)
      .padding(.horizontal, 5)
      .padding(.vertical, 1.5)
      .panelSurface(cornerRadius: 4)
  }

  private var hostLabel: String {
    guard appState.isRemote else { return "local" }

    let host = appState.remoteHost
    let short = host.split(separator: ".").first.map(String.init) ?? host
    return privacyMask.host(short)
  }

  private var privacyButton: some View {
    Button {
      privacyMode.toggle()
    } label: {
      IconButtonLabel(systemName: privacyMode ? "eye.slash" : "eye", active: privacyMode)
    }
    .buttonStyle(.plain)
    .help(privacyMode ? "Show account identities" : "Hide account identities for sharing")
    .accessibilityLabel(privacyMode ? "Show account identities" : "Hide account identities")
  }

  private var syncLabel: some View {
    TimelineView(.periodic(from: .now, by: 1)) { context in
      syncText(now: context.date)
        .font(.system(size: 11, design: .monospaced))
        .monospacedDigit()
        .foregroundStyle(.secondary)
        .lineLimit(1)
    }
  }

  private func syncText(now: Date) -> Text {
    switch appState.serviceStatus {
    case .running, .degraded:
      let lead: Text? = appState.serviceStatus == .degraded
        ? Text("starting / draining") : nil
      guard let syncedAt = appState.lastSyncAt else {
        return lead ?? Text("syncing…")
      }
      let synced = Text("\(Format.shortAge(syncedAt, relativeTo: now)) ago")
      let stale = now.timeIntervalSince(syncedAt) > 120
      let core = stale ? synced.bold() : synced
      return lead.map { Text("\($0) · \(core)") } ?? core
    case .starting:
      return Text("starting…")
    case .stopped:
      return Text("stopped")
    case .unreachable:
      return Text("unreachable")
    }
  }

  private var refreshButton: some View {
    Button {
      Task { await appState.refreshNow() }
    } label: {
      Group {
        if appState.isRefreshing {
          ProgressView()
            .controlSize(.mini)
            .frame(width: 24, height: 24)
        } else {
          IconButtonLabel(systemName: "arrow.clockwise")
        }
      }
    }
    .buttonStyle(.plain)
    .disabled(appState.isRefreshing)
    .help("Refresh")
    .accessibilityLabel("Refresh")
  }

  private var overflowMenu: some View {
    Menu {
      Button("Copy URL") {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(appState.baseURL.absoluteString, forType: .string)
      }
      Button("Manage Resets…") { ResetCreditsWindow.show(appState: appState) }
      Toggle("Hide Sensitive Info", isOn: $privacyMode)
      launchAtLoginItem
      if !appState.isRemote {
        Divider()
        switch appState.serviceStatus {
        case .stopped, .unreachable:
          Button("Start Service") { Task { await appState.startService() } }
        case .running, .degraded:
          Button("Restart Service") { Task { await appState.restartService() } }
            .disabled(appState.isRestarting)
          Button("Stop Service") { showStopConfirm = true }
        case .starting:
          EmptyView()
        }
      }
      Divider()
      if let current = appState.version?.currentVersion {
        Text("Version \(current)")
      }
      Button("Quit Agent LB") { NSApplication.shared.terminate(nil) }
    } label: {
      IconButtonLabel(systemName: "ellipsis")
    }
    .menuStyle(.button)
    .menuIndicator(.hidden)
    .buttonStyle(.plain)
    .accessibilityLabel("More options")
  }

  @ViewBuilder
  private var launchAtLoginItem: some View {
    if LaunchAtLogin.requiresApproval {
      Button("Approve in System Settings…") { LaunchAtLogin.openSettings() }
    } else {
      Toggle("Launch at Login", isOn: Binding(
        get: { LaunchAtLogin.isEnabled },
        set: { try? LaunchAtLogin.set($0) }
      ))
    }
  }
}
