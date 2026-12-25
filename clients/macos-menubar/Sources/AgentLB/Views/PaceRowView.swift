import SwiftUI

struct PaceRowView: View {
  let row: WeeklyPaceRow
  let showsName: Bool
  let now: Date

  var body: some View {
    HStack(spacing: 10) {
      if showsName {
        HStack(spacing: 5) {
          if let logo = ProviderLogo(poolID: row.id) {
            ProviderLogoView(logo: logo, size: 11)
          }
          Text(row.name)
            .font(.system(size: 11))
        }
        .foregroundStyle(.secondary)
        .frame(width: 62, alignment: .leading)
      } else {
        Text("Pace")
          .font(.system(size: 11))
          .foregroundStyle(.secondary)
      }
      PaceTrack(multiple: row.multiple, over: row.isOver)
      Text(row.multipleText)
        .font(.system(size: 12, weight: row.isOver ? .bold : .semibold, design: .monospaced))
        .frame(width: 42, alignment: .trailing)
      Text(row.outlook(now: now))
        .font(.system(size: 10, weight: row.dryAt == nil ? .regular : .semibold, design: .monospaced))
        .foregroundStyle(row.dryAt == nil ? AnyShapeStyle(.secondary) : AnyShapeStyle(.primary))
        .frame(width: 72, alignment: .trailing)
    }
    .monospacedDigit()
    .lineLimit(1)
    .help(row.help)
    .accessibilityElement(children: .combine)
  }
}

private struct PaceTrack: View {
  let multiple: Double?
  let over: Bool

  var body: some View {
    GeometryReader { geo in
      let width = geo.size.width
      let mid = geo.size.height / 2
      ZStack(alignment: .leading) {
        Capsule()
          .fill(Color.primary.opacity(0.14))
          .frame(height: 3)
        Rectangle()
          .fill(.secondary)
          .frame(width: 1, height: 9)
          .offset(x: width / 2 - 0.5)
        if let multiple, multiple >= 0.05 {
          let x = WeeklyPaceRow.position(multiple) * width
          Capsule()
            .fill(over ? AnyShapeStyle(.primary) : AnyShapeStyle(.secondary))
            .frame(width: abs(x - width / 2), height: 3)
            .offset(x: min(x, width / 2))
          Circle()
            .fill(over ? AnyShapeStyle(.primary) : AnyShapeStyle(.secondary))
            .frame(width: 7, height: 7)
            .offset(x: min(max(x - 3.5, 0), width - 7))
        }
      }
      .frame(width: width, height: geo.size.height)
      .position(x: width / 2, y: mid)
    }
    .animation(.easeOut(duration: 0.2), value: multiple)
  }
}
