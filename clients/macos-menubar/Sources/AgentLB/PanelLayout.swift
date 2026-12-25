import Foundation

enum PanelMetrics {
  static let width: Double = 520
  static let fallbackMaxHeight: Double = 720
  static let minMaxHeight: Double = 420
  static let screenMargin: Double = 10

  static let headerTop: Double = 10
  static let headerLine: Double = 24
  static let headerBottom: Double = 8
  static let header: Double = headerTop + headerLine + headerBottom

  static let scopeControl: Double = 26
  static let scopeGap: Double = 8
  static let scopeBar: Double = scopeControl + scopeGap

  static let sectionGap: Double = 8
  static let bottomPad: Double = 10
  static let degradedBanner: Double = 24

  static let poolSpacing: Double = 6
  static let poolPadding: Double = 10
  static let gaugeRow: Double = 38
  static let tileRow: Double = 62
  static let paceRow: Double = 16
  static let paceGap: Double = 8
  static let metricsLine: Double = 14
  static let metricsSpacing: Double = 3

  static func poolCard(tiles: Bool, paceRows: Int) -> Double {
    2 * poolPadding + (tiles ? tileRow : gaugeRow) + Double(paceRows) * (paceRow + paceGap)
  }

  static let retryRow: Double = 16

  static let accountsHeader: Double = 24
  static let accountsSpacing: Double = 4
  static let searchField: Double = 24
  static let accountRow: Double = 28
  static let accountRowMin: Double = 22
  static let listPadding: Double = 8
  static let minListRows: Double = 3
  static let emptyState: Double = 110
  static let noMatches: Double = 76

  static let recentHeader: Double = 18
  static let recentRow: Double = 18
  static let recentCardPadding: Double = 8
  static let recentEmptyLine: Double = 16

  static let serviceDown: Double = 252
  static let loading: Double = 434
}

struct PanelLayout: Equatable {
  let panelHeight: Double

  let listHeight: Double
  let rowHeight: Double

  struct Inputs: Equatable {
    enum Mode: Equatable {
      case content, loading, serviceDown
    }

    var mode: Mode = .content
    var maxHeight = PanelMetrics.fallbackMaxHeight
    var degraded = false
    var showsScopeBar = true

    var metricsLines = 1
    var paceRows = 0
    var showsPoolTiles = false
    var poolHasError = false

    var poolHasData = true
    var scopedAccountCount = 0
    var filteredAccountRows = 0
    var searchVisible = false
    var accountsHaveError = false
    var recentExpanded = true
    var recentRows = 0
    var recentHasError = false
  }

  static func compute(_ input: Inputs) -> PanelLayout {
    switch input.mode {
    case .serviceDown:
      return fixed(PanelMetrics.header + PanelMetrics.serviceDown, input)
    case .loading:
      return fixed(
        PanelMetrics.header + PanelMetrics.loading
          + (input.degraded ? PanelMetrics.degradedBanner : 0),
        input
      )
    case .content:
      return contentLayout(input)
    }
  }

  private static func fixed(_ height: Double, _ input: Inputs) -> PanelLayout {
    PanelLayout(panelHeight: min(height, input.maxHeight), listHeight: 0, rowHeight: PanelMetrics.accountRow)
  }

  private static func contentLayout(_ input: Inputs) -> PanelLayout {
    var base = PanelMetrics.header
    if input.showsScopeBar { base += PanelMetrics.scopeBar }
    if input.degraded { base += PanelMetrics.degradedBanner }
    base += poolHeight(input) + PanelMetrics.sectionGap
    base += accountsFixedHeight(input) + PanelMetrics.sectionGap
    base += recentHeight(input) + PanelMetrics.bottomPad

    guard input.filteredAccountRows > 0 else {
      return fixed(base + emptyBlockHeight(input), input)
    }

    let count = Double(input.filteredAccountRows)
    let budget = max(
      PanelMetrics.minListRows * PanelMetrics.accountRow, input.maxHeight - base
    )
    let fitted = ((budget - PanelMetrics.listPadding) / count * 2).rounded(.down) / 2
    let rowHeight = fitted < PanelMetrics.accountRowMin
      ? PanelMetrics.accountRowMin : min(fitted, PanelMetrics.accountRow)
    let listHeight = min(count * rowHeight + PanelMetrics.listPadding, budget)
    return PanelLayout(
      panelHeight: min(base + listHeight, input.maxHeight), listHeight: listHeight, rowHeight: rowHeight
    )
  }

  private static func poolHeight(_ input: Inputs) -> Double {
    guard input.poolHasData else { return PanelMetrics.retryRow }
    var height = PanelMetrics.poolCard(tiles: input.showsPoolTiles, paceRows: input.paceRows)
      + PanelMetrics.poolSpacing
    height += Double(input.metricsLines) * PanelMetrics.metricsLine
      + Double(input.metricsLines - 1) * PanelMetrics.metricsSpacing
    if input.poolHasError {
      height += PanelMetrics.poolSpacing + PanelMetrics.retryRow
    }
    return height
  }

  private static func accountsFixedHeight(_ input: Inputs) -> Double {
    var height = PanelMetrics.accountsHeader + PanelMetrics.accountsSpacing
    if input.searchVisible {
      height += PanelMetrics.searchField + PanelMetrics.accountsSpacing
    }
    if input.accountsHaveError && input.filteredAccountRows > 0 {
      height += PanelMetrics.accountsSpacing + PanelMetrics.retryRow
    }
    return height
  }

  private static func emptyBlockHeight(_ input: Inputs) -> Double {
    if input.scopedAccountCount == 0 {
      return input.accountsHaveError ? PanelMetrics.retryRow : PanelMetrics.emptyState
    }
    return PanelMetrics.noMatches
  }

  private static func recentHeight(_ input: Inputs) -> Double {
    var height = PanelMetrics.recentHeader
    guard input.recentExpanded else { return height }
    height += PanelMetrics.accountsSpacing
    if input.recentRows == 0 {
      height += input.recentHasError ? PanelMetrics.retryRow : PanelMetrics.recentEmptyLine
    } else {
      height += Double(min(input.recentRows, 5)) * PanelMetrics.recentRow
        + PanelMetrics.recentCardPadding
      if input.recentHasError {
        height += PanelMetrics.accountsSpacing + PanelMetrics.retryRow
      }
    }
    return height
  }
}
