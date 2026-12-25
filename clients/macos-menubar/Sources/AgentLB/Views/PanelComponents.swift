import AppKit
import SwiftUI

@MainActor
enum PanelResizer {
  static func availableHeight() -> Double {
    let mouse = NSEvent.mouseLocation
    let screen = visiblePanel()?.screen
      ?? NSScreen.screens.first { NSMouseInRect(mouse, $0.frame, false) }
      ?? NSScreen.main
    guard let screen else { return PanelMetrics.fallbackMaxHeight }
    return max(PanelMetrics.minMaxHeight, screen.visibleFrame.height - PanelMetrics.screenMargin)
  }

  static func apply(_ height: Double) {
    let target = min(height, availableHeight())
    guard target > 60, let panel = visiblePanel() else { return }
    let current = panel.frame.height
    guard abs(target - current) > 0.5 else { return }
    var frame = panel.frame

    frame.origin.y += current - target
    frame.size.height = target
    panel.setFrame(frame, display: true)
  }

  private static func visiblePanel() -> NSWindow? {
    NSApp.windows.first {
      $0.isVisible && String(describing: type(of: $0)).contains("MenuBarExtraWindow")
    }
  }
}

extension View {
  func panelSurface(cornerRadius: CGFloat = 9) -> some View {
    background(Color.primary.opacity(0.065), in: .rect(cornerRadius: cornerRadius))
  }
}

struct IconButtonLabel: View {
  let systemName: String
  var active = false
  @State private var hovered = false

  var body: some View {
    Image(systemName: systemName)
      .font(.system(size: 12, weight: active ? .bold : .medium))
      .foregroundStyle(active || hovered ? .primary : .secondary)
      .frame(width: 24, height: 24)
      .background(Color.primary.opacity(hovered ? 0.1 : 0), in: .rect(cornerRadius: 6))
      .contentShape(.rect)
      .onHover { hovered = $0 }
  }
}

struct MonochromeProminentButtonStyle: ButtonStyle {
  @Environment(\.isEnabled) private var isEnabled

  func makeBody(configuration: Configuration) -> some View {
    configuration.label
      .font(.system(size: 13, weight: .medium))
      .foregroundStyle(.background)
      .lineLimit(1)
      .padding(.horizontal, 14)
      .padding(.vertical, 5)
      .background(Capsule().fill(.primary))
      .opacity(configuration.isPressed ? 0.85 : (isEnabled ? 1 : 0.5))
  }
}

extension ButtonStyle where Self == MonochromeProminentButtonStyle {
  static var monochromeProminent: MonochromeProminentButtonStyle { .init() }
}

struct SectionLabel: View {
  let text: String

  init(_ text: String) {
    self.text = text
  }

  var body: some View {
    Text(text)
      .font(.system(size: 12, weight: .semibold))
      .foregroundStyle(.secondary)
  }
}

struct MonoMeter: View {
  let percent: Double?

  var body: some View {
    GeometryReader { geometry in
      ZStack(alignment: .leading) {
        Capsule().fill(Color.primary.opacity(0.14))
        if let percent {
          Capsule()
            .fill(.primary)
            .frame(width: geometry.size.width * (min(max(percent, 0), 100) / 100))
        }
      }
    }
    .frame(height: 4)
    .animation(.easeOut(duration: 0.15), value: percent)
  }
}

struct RingGauge: View {
  let percent: Double?
  var lineWidth: CGFloat = 2

  var body: some View {
    ZStack {
      Circle()
        .stroke(Color.primary.opacity(0.14), lineWidth: lineWidth)
      Circle()
        .trim(from: 0, to: fraction)
        .stroke(.primary, style: StrokeStyle(lineWidth: lineWidth, lineCap: .round))
        .rotationEffect(.degrees(-90))
    }

    .padding(lineWidth / 2)
    .animation(.easeOut(duration: 0.15), value: percent)
  }

  private var fraction: CGFloat {
    CGFloat(min(max(percent ?? 0, 0), 100) / 100)
  }
}

struct RetryRow: View {
  let retry: () -> Void

  var body: some View {
    Button(action: retry) {
      Text("couldn't load — retry")
        .font(.system(size: 11))
        .underline()
        .foregroundStyle(.secondary)
    }
    .buttonStyle(.plain)

    .frame(height: PanelMetrics.retryRow)
  }
}

enum StatusIconRenderer {
  enum IconState: Hashable, Sendable {
    case healthy, risk, down, update
  }

  private struct Key: Hashable {
    let state: IconState
    let outerBucket: Int?
    let innerBucket: Int?
  }

  @MainActor private static var cache: [Key: NSImage] = [:]

  private static let cellSize: CGFloat = 18

  @MainActor
  static func icon(
    for state: IconState,
    primaryPercent: Double? = nil,
    longWindowPercent: Double? = nil
  ) -> NSImage {
    let outerBucket = primaryPercent.map { Int(min(max($0, 0), 100) / 4) }
    let innerBucket = longWindowPercent.map { Int(min(max($0, 0), 100) / 4) }
    let key = Key(state: state, outerBucket: outerBucket, innerBucket: innerBucket)
    if let cached = cache[key] { return cached }
    let image = render(state: state, outerBucket: outerBucket, innerBucket: innerBucket)
    cache[key] = image
    return image
  }

  private static func render(
    state: IconState,
    outerBucket: Int?,
    innerBucket: Int?
  ) -> NSImage {
    let image = NSImage(size: NSSize(width: cellSize, height: cellSize), flipped: false) { _ in

      let rect = NSRect(x: 0, y: 0, width: cellSize, height: cellSize)
      let stroke: CGFloat = 2.0
      let ringAlpha: CGFloat = state == .down ? 0.35 : 1
      let center = NSPoint(x: rect.midX, y: rect.midY)

      let outerRadius = rect.width / 2 - 1.0 - 0.5
      let innerRadius = outerRadius - 3.0

      drawRing(center: center, radius: outerRadius, stroke: stroke, bucket: outerBucket, ringAlpha: ringAlpha)

      if state != .risk {
        drawRing(center: center, radius: innerRadius, stroke: stroke, bucket: innerBucket, ringAlpha: ringAlpha)
      }

      switch state {
      case .healthy:
        break
      case .risk:

        drawSymbol("exclamationmark", pointSize: 7, weight: .bold, centeredIn: rect)
      case .down:

        let slash = NSBezierPath()
        slash.move(to: NSPoint(x: rect.minX + 3.5, y: rect.minY + 3.5))
        slash.line(to: NSPoint(x: rect.maxX - 3.5, y: rect.maxY - 3.5))
        slash.lineWidth = 1.5
        slash.lineCapStyle = .round
        NSColor.black.setStroke()
        slash.stroke()
      case .update:

        let dot = NSRect(x: rect.maxX - 4, y: rect.maxY - 4, width: 3, height: 3)
        punchHole(dot.insetBy(dx: -1, dy: -1))
        NSColor.black.setFill()
        NSBezierPath(ovalIn: dot).fill()
      }

      return true
    }

    image.isTemplate = true
    return image
  }

  private static func drawRing(
    center: NSPoint,
    radius: CGFloat,
    stroke: CGFloat,
    bucket: Int?,
    ringAlpha: CGFloat
  ) {
    let track = NSBezierPath()
    track.appendArc(withCenter: center, radius: radius, startAngle: 0, endAngle: 360)
    track.lineWidth = stroke
    NSColor.black.withAlphaComponent(0.22 * ringAlpha).setStroke()
    track.stroke()

    guard let bucket, bucket > 0 else { return }
    let fraction = min(Double(bucket) * 4 / 100, 1)
    let arc = NSBezierPath()
    arc.appendArc(
      withCenter: center,
      radius: radius,
      startAngle: 90,
      endAngle: 90 - 360 * fraction,
      clockwise: true
    )
    arc.lineWidth = stroke
    arc.lineCapStyle = .round
    NSColor.black.withAlphaComponent(ringAlpha).setStroke()
    arc.stroke()
  }

  private static func drawSymbol(
    _ name: String,
    pointSize: CGFloat,
    weight: NSFont.Weight,
    centeredIn rect: NSRect,
    alpha: CGFloat = 1
  ) {
    let configuration = NSImage.SymbolConfiguration(pointSize: pointSize, weight: weight)
    guard
      let image = NSImage(systemSymbolName: name, accessibilityDescription: nil)?
        .withSymbolConfiguration(configuration)
    else { return }
    let origin = NSPoint(
      x: rect.midX - image.size.width / 2,
      y: rect.midY - image.size.height / 2
    )
    image.draw(
      in: NSRect(origin: origin, size: image.size),
      from: .zero,
      operation: .sourceOver,
      fraction: alpha
    )
  }

  private static func punchHole(_ rect: NSRect) {
    guard let context = NSGraphicsContext.current else { return }
    let previous = context.compositingOperation
    context.compositingOperation = .destinationOut
    NSColor.black.setFill()
    NSBezierPath(ovalIn: rect).fill()
    context.compositingOperation = previous
  }
}
