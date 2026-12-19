import AppKit
import ApplicationServices
import CoreGraphics
import Foundation
import ImageIO

@_silgen_name("_AXUIElementGetWindow")
func _AXUIElementGetWindow(_ element: AXUIElement, _ windowID: UnsafeMutablePointer<CGWindowID>) -> AXError

struct JSONOut {
  static func printJSON(_ obj: Any) {
    guard let data = try? JSONSerialization.data(withJSONObject: obj, options: [.prettyPrinted, .sortedKeys]),
          let text = String(data: data, encoding: .utf8) else {
      fputs("{\"error\":\"failed to serialize JSON\"}\n", stderr)
      exit(1)
    }
    print(text)
  }

  static func fail(_ message: String) -> Never {
    printJSON(["error": message])
    exit(1)
  }
}

func axString(_ el: AXUIElement, _ attr: String) -> String? {
  var ref: CFTypeRef?
  guard AXUIElementCopyAttributeValue(el, attr as CFString, &ref) == .success, let val = ref else { return nil }
  if let s = val as? String { return s }
  if let n = val as? NSNumber { return n.stringValue }
  return nil
}

func axBool(_ el: AXUIElement, _ attr: String) -> Bool? {
  var ref: CFTypeRef?
  guard AXUIElementCopyAttributeValue(el, attr as CFString, &ref) == .success, let val = ref else { return nil }
  if let b = val as? Bool { return b }
  if let n = val as? NSNumber { return n.boolValue }
  return nil
}

func axFrame(_ el: AXUIElement) -> CGRect? {
  var posRef: CFTypeRef?
  var sizeRef: CFTypeRef?
  guard AXUIElementCopyAttributeValue(el, kAXPositionAttribute as CFString, &posRef) == .success,
        AXUIElementCopyAttributeValue(el, kAXSizeAttribute as CFString, &sizeRef) == .success,
        let pRef = posRef, let sRef = sizeRef,
        CFGetTypeID(pRef) == AXValueGetTypeID(),
        CFGetTypeID(sRef) == AXValueGetTypeID() else { return nil }
  var pt = CGPoint.zero
  var sz = CGSize.zero
  AXValueGetValue(pRef as! AXValue, .cgPoint, &pt)
  AXValueGetValue(sRef as! AXValue, .cgSize, &sz)
  return CGRect(origin: pt, size: sz)
}

func axActions(_ el: AXUIElement) -> [String] {
  var names: CFArray?
  guard AXUIElementCopyActionNames(el, &names) == .success, let list = names as? [String] else { return [] }
  return list
}

func axChildren(_ el: AXUIElement) -> [AXUIElement] {
  var ref: CFTypeRef?
  guard AXUIElementCopyAttributeValue(el, kAXChildrenAttribute as CFString, &ref) == .success,
        let arr = ref as? [AXUIElement] else { return [] }
  return arr
}

func axWindowID(_ el: AXUIElement) -> CGWindowID? {
  var wid: CGWindowID = 0
  if _AXUIElementGetWindow(el, &wid) == .success, wid != 0 {
    return wid
  }
  return nil
}

func resolveRootElement(pid: pid_t, windowID: CGWindowID?) -> (AXUIElement, CGRect, CGWindowID?) {
  let app = AXUIElementCreateApplication(pid)
  var winsRef: CFTypeRef?
  if AXUIElementCopyAttributeValue(app, kAXWindowsAttribute as CFString, &winsRef) == .success,
     let wins = winsRef as? [AXUIElement], !wins.isEmpty {
    if let targetWID = windowID {
      for w in wins {
        if axWindowID(w) == targetWID {
          return (w, axFrame(w) ?? .zero, targetWID)
        }
      }
    }
    var focusedRef: CFTypeRef?
    if AXUIElementCopyAttributeValue(app, kAXFocusedWindowAttribute as CFString, &focusedRef) == .success,
       let fw = focusedRef {
      let el = fw as! AXUIElement
      return (el, axFrame(el) ?? .zero, axWindowID(el))
    }
    let first = wins[0]
    return (first, axFrame(first) ?? .zero, axWindowID(first))
  }
  return (app, .zero, nil)
}

let interactiveRoles: Set<String> = [
  "AXButton", "AXTextField", "AXTextArea", "AXPopUpButton", "AXMenuButton",
  "AXCheckBox", "AXRadioButton", "AXTab", "AXLink", "AXMenuItem",
  "AXSlider", "AXComboBox", "AXSearchField", "AXDisclosureTriangle",
  "AXSegmentedControl", "AXIncrementor", "AXToolbar",
]

func describeElement(_ el: AXUIElement, winOrigin: CGPoint) -> [String: Any] {
  var info: [String: Any] = [:]
  let role = axString(el, kAXRoleAttribute) ?? ""
  info["role"] = role
  if let subrole = axString(el, kAXSubroleAttribute), !subrole.isEmpty { info["subrole"] = subrole }
  if let title = axString(el, kAXTitleAttribute), !title.isEmpty { info["title"] = title }
  if let desc = axString(el, kAXDescriptionAttribute), !desc.isEmpty { info["description"] = desc }
  if let ident = axString(el, kAXIdentifierAttribute), !ident.isEmpty { info["identifier"] = ident }
  if let val = axString(el, kAXValueAttribute), !val.isEmpty {
    info["value"] = val.count > 120 ? String(val.prefix(120)) + "…" : val
  }
  if let enabled = axBool(el, kAXEnabledAttribute) { info["enabled"] = enabled }
  if let focused = axBool(el, kAXFocusedAttribute) { info["focused"] = focused }
  let actions = axActions(el)
  if !actions.isEmpty { info["actions"] = actions }
  if let rect = axFrame(el) {
    info["frame"] = [
      "x": round(rect.origin.x),
      "y": round(rect.origin.y),
      "w": round(rect.size.width),
      "h": round(rect.size.height),
      "rel_x": round(rect.origin.x - winOrigin.x),
      "rel_y": round(rect.origin.y - winOrigin.y),
    ]
  }
  return info
}

func collectNodes(
  root: AXUIElement,
  winOrigin: CGPoint,
  maxDepth: Int,
  maxNodes: Int,
  interactiveOnly: Bool
) -> [[String: Any]] {
  var results: [[String: Any]] = []
  var queue: [(AXUIElement, Int, String)] = [(root, 0, "0")]
  var visited = 0

  while !queue.isEmpty && results.count < maxNodes && visited < maxNodes * 6 {
    let (el, depth, path) = queue.removeFirst()
    visited += 1
    let role = axString(el, kAXRoleAttribute) ?? ""
    let actions = axActions(el)
    let isInteractive = interactiveRoles.contains(role)
      || actions.contains("AXPress")
      || actions.contains("AXConfirm")
      || actions.contains("AXShowMenu")

    if !interactiveOnly || isInteractive || depth == 0 {
      var desc = describeElement(el, winOrigin: winOrigin)
      desc["depth"] = depth
      desc["path"] = path
      results.append(desc)
    }

    if depth < maxDepth {
      let children = axChildren(el)
      for (idx, child) in children.enumerated() {
        queue.append((child, depth + 1, "\(path).\(idx)"))
      }
    }
  }
  return results
}

func findElements(
  root: AXUIElement,
  roleFilter: String?,
  titleRegex: NSRegularExpression?,
  identifierFilter: String?,
  maxDepth: Int
) -> [AXUIElement] {
  var matches: [AXUIElement] = []
  var queue: [(AXUIElement, Int)] = [(root, 0)]
  var visited = 0

  while !queue.isEmpty && visited < 3000 {
    let (el, depth) = queue.removeFirst()
    visited += 1
    let role = axString(el, kAXRoleAttribute) ?? ""
    let title = axString(el, kAXTitleAttribute) ?? ""
    let desc = axString(el, kAXDescriptionAttribute) ?? ""
    let val = axString(el, kAXValueAttribute) ?? ""
    let ident = axString(el, kAXIdentifierAttribute) ?? ""

    var ok = true
    if let rf = roleFilter, !rf.isEmpty, role != rf { ok = false }
    if let idf = identifierFilter, !idf.isEmpty, ident != idf { ok = false }
    if let rx = titleRegex {
      let candidates = [title, desc, val]
      let matchedAny = candidates.contains { text in
        let range = NSRange(text.startIndex..<text.endIndex, in: text)
        return rx.firstMatch(in: text, options: [], range: range) != nil
      }
      if !matchedAny { ok = false }
    }
    if ok && (roleFilter != nil || titleRegex != nil || identifierFilter != nil) {
      matches.append(el)
    }

    if depth < maxDepth {
      for child in axChildren(el) {
        queue.append((child, depth + 1))
      }
    }
  }
  return matches
}

func loadRGBA64(path: String) -> ([UInt8], Int, Int)? {
  let url = URL(fileURLWithPath: path)
  guard let src = CGImageSourceCreateWithURL(url as CFURL, nil),
        let img = CGImageSourceCreateImageAtIndex(src, 0, nil) else { return nil }
  let w = 64
  let h = 64
  var buf = [UInt8](repeating: 0, count: w * h * 4)
  let cs = CGColorSpaceCreateDeviceRGB()
  guard let ctx = CGContext(
    data: &buf,
    width: w,
    height: h,
    bitsPerComponent: 8,
    bytesPerRow: w * 4,
    space: cs,
    bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
  ) else { return nil }
  ctx.interpolationQuality = .low
  ctx.draw(img, in: CGRect(x: 0, y: 0, width: w, height: h))
  return (buf, img.width, img.height)
}

func runDiffImages(beforePath: String, afterPath: String, minDeltaPct: Double) {
  guard let (b1, w1, h1) = loadRGBA64(path: beforePath) else {
    JSONOut.fail("failed to load before image: \(beforePath)")
  }
  guard let (b2, w2, h2) = loadRGBA64(path: afterPath) else {
    JSONOut.fail("failed to load after image: \(afterPath)")
  }
  let pixels = 64 * 64
  var changedPixels = 0
  var totalDiff = 0.0
  var maxDiff = 0

  for i in 0..<pixels {
    let off = i * 4
    let dr = abs(Int(b1[off]) - Int(b2[off]))
    let dg = abs(Int(b1[off + 1]) - Int(b2[off + 1]))
    let db = abs(Int(b1[off + 2]) - Int(b2[off + 2]))
    let m = max(dr, max(dg, db))
    if m > maxDiff { maxDiff = m }
    totalDiff += Double(dr + dg + db) / 3.0
    if m > 8 { changedPixels += 1 }
  }
  let deltaPct = (Double(changedPixels) / Double(pixels)) * 100.0
  let meanDiff = totalDiff / Double(pixels)
  let sizeChanged = (w1 != w2 || h1 != h2)
  JSONOut.printJSON([
    "changed": sizeChanged || deltaPct >= minDeltaPct,
    "delta_pct": round(deltaPct * 100.0) / 100.0,
    "mean_abs_diff": round(meanDiff * 100.0) / 100.0,
    "max_channel_diff": maxDiff,
    "size_before": ["w": w1, "h": h1],
    "size_after": ["w": w2, "h": h2],
    "size_changed": sizeChanged,
  ])
}

// ---- OS / Human Activity & Shell Overlay Probe (Launchpad, Mission Control, Spotlight, Lock) ----

func runOSState() {
  var screenLocked = false
  if let session = CGSessionCopyCurrentDictionary() as? [String: Any] {
    if let locked = session["CGSSessionScreenIsLocked"] as? Bool {
      screenLocked = locked
    } else if let lockedNum = session["CGSSessionScreenIsLocked"] as? NSNumber {
      screenLocked = lockedNum.boolValue
    }
  }

  // Seconds since any human keyboard/mouse/scroll HID event
  let idleSec = CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: CGEventType(rawValue: ~0)!)

  let mainBounds = CGDisplayBounds(CGMainDisplayID())
  let mainArea = max(1.0, mainBounds.width * mainBounds.height)

  var launchpadActive = false
  var missionControlActive = false
  var spotlightActive = false
  var quickLauncherActive: String? = nil

  let listOpts: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements]
  if let rawList = CGWindowListCopyWindowInfo(listOpts, kCGNullWindowID) as? [[String: Any]] {
    for win in rawList {
      let owner = (win[kCGWindowOwnerName as String] as? String) ?? ""
      let name = (win[kCGWindowName as String] as? String) ?? ""
      let layer = (win[kCGWindowLayer as String] as? Int) ?? 0
      let boundsDict = win[kCGWindowBounds as String] as? [String: Any] ?? [:]
      let w = (boundsDict["Width"] as? Double) ?? 0.0
      let h = (boundsDict["Height"] as? Double) ?? 0.0
      let areaRatio = (w * h) / mainArea

      if owner == "Dock" {
        let lowerName = name.lowercased()
        if lowerName.contains("launchpad") || (layer >= 20 && layer <= 25 && areaRatio > 0.85 && lowerName != "dock") {
          // Dock fullscreen overlay at layer 20-25 when Launchpad or App Library is open
          if lowerName.contains("launchpad") {
            launchpadActive = true
          } else if layer == 18 || layer == 20 {
            missionControlActive = true
          }
        }
        if layer == 18 && areaRatio > 0.5 {
          missionControlActive = true
        }
      } else if owner == "Spotlight" && layer >= 20 && w > 200 && h > 40 {
        spotlightActive = true
        quickLauncherActive = "Spotlight"
      } else if (owner == "Raycast" || owner == "Alfred") && w > 200 && h > 40 {
        quickLauncherActive = owner
      } else if owner == "Launchpad" && areaRatio > 0.5 {
        launchpadActive = true
      }
    }
  }

  let frontApp = NSWorkspace.shared.frontmostApplication?.localizedName ?? ""
  let blockers: [String] = [
    screenLocked ? "screen_locked" : nil,
    launchpadActive ? "launchpad_active" : nil,
    missionControlActive ? "mission_control_active" : nil,
    spotlightActive ? "spotlight_active" : nil,
  ].compactMap { $0 }

  JSONOut.printJSON([
    "ax_trusted": AXIsProcessTrusted(),
    "screen_locked": screenLocked,
    "launchpad_active": launchpadActive,
    "mission_control_active": missionControlActive,
    "spotlight_active": spotlightActive,
    "quick_launcher": quickLauncherActive as Any,
    "frontmost_app": frontApp,
    "human_idle_sec": round(idleSec * 100.0) / 100.0,
    "human_actively_interacting": idleSec < 0.75,
    "safe_to_mutate_spaces": blockers.isEmpty,
    "blockers": blockers,
  ])
}

// ---- Non-Activating Click-Through Visual Indicator Overlay (HUD / Target Border) ----

func colorForName(_ name: String) -> NSColor {
  switch name.lowercased() {
  case "green": return NSColor(calibratedRed: 0.65, green: 0.89, blue: 0.63, alpha: 1.0)
  case "blue": return NSColor(calibratedRed: 0.54, green: 0.71, blue: 0.98, alpha: 1.0)
  case "red": return NSColor(calibratedRed: 0.95, green: 0.55, blue: 0.66, alpha: 1.0)
  default: return NSColor(calibratedRed: 0.98, green: 0.70, blue: 0.53, alpha: 1.0) // Catppuccin Peach
  }
}

final class BorderOverlayView: NSView {
  let accent: NSColor
  let labelText: String

  init(frame: NSRect, accent: NSColor, labelText: String) {
    self.accent = accent
    self.labelText = labelText
    super.init(frame: frame)
  }

  required init?(coder: NSCoder) { fatalError() }

  override func draw(_ dirtyRect: NSRect) {
    let inset = bounds.insetBy(dx: 3, dy: 3)
    let path = NSBezierPath(roundedRect: inset, xRadius: 10, yRadius: 10)
    accent.withAlphaComponent(0.08).setFill()
    path.fill()
    accent.withAlphaComponent(0.92).setStroke()
    path.lineWidth = 4.0
    path.stroke()

    if !labelText.isEmpty {
      let attrs: [NSAttributedString.Key: Any] = [
        .font: NSFont.monospacedSystemFont(ofSize: 12, weight: .semibold),
        .foregroundColor: NSColor(calibratedRed: 0.08, green: 0.09, blue: 0.13, alpha: 1.0),
      ]
      let str = NSAttributedString(string: labelText, attributes: attrs)
      let sz = str.size()
      let badgeRect = NSRect(
        x: 12,
        y: bounds.height - sz.height - 16,
        width: sz.width + 18,
        height: sz.height + 8
      )
      let badgePath = NSBezierPath(roundedRect: badgeRect, xRadius: 6, yRadius: 6)
      accent.withAlphaComponent(0.95).setFill()
      badgePath.fill()
      str.draw(at: NSPoint(x: badgeRect.minX + 9, y: badgeRect.minY + 4))
    }
  }
}

final class BannerOverlayView: NSView {
  let accent: NSColor
  let labelText: String

  init(frame: NSRect, accent: NSColor, labelText: String) {
    self.accent = accent
    self.labelText = labelText
    super.init(frame: frame)
  }

  required init?(coder: NSCoder) { fatalError() }

  override func draw(_ dirtyRect: NSRect) {
    let bg = NSBezierPath(roundedRect: bounds.insetBy(dx: 1, dy: 1), xRadius: 10, yRadius: 10)
    NSColor(calibratedRed: 0.10, green: 0.11, blue: 0.15, alpha: 0.92).setFill()
    bg.fill()
    accent.withAlphaComponent(0.9).setStroke()
    bg.lineWidth = 2.0
    bg.stroke()

    // Glowing indicator dot
    let dot = NSBezierPath(ovalIn: NSRect(x: 12, y: (bounds.height - 9) / 2.0, width: 9, height: 9))
    accent.setFill()
    dot.fill()

    let attrs: [NSAttributedString.Key: Any] = [
      .font: NSFont.monospacedSystemFont(ofSize: 12, weight: .semibold),
      .foregroundColor: NSColor(calibratedRed: 0.93, green: 0.95, blue: 0.99, alpha: 1.0),
    ]
    let str = NSAttributedString(string: labelText, attributes: attrs)
    let sz = str.size()
    str.draw(at: NSPoint(x: 28, y: (bounds.height - sz.height) / 2.0))
  }
}

func runHUD(mode: String, frameStr: String?, label: String, colorName: String, duration: Double) {
  let app = NSApplication.shared
  app.setActivationPolicy(.prohibited) // Never steals focus, never shows in Dock or Cmd+Tab

  let accent = colorForName(colorName)
  let primaryScreen = NSScreen.screens.first
  let screenH = primaryScreen?.frame.height ?? 982.0
  let screenW = primaryScreen?.frame.width ?? 1512.0

  let rect: NSRect
  if mode == "border", let fs = frameStr {
    let parts = fs.split(separator: ",").compactMap { Double($0) }
    guard parts.count == 4 else { JSONOut.fail("--frame must be x,y,w,h") }
    // Convert yabai top-left coordinates to AppKit bottom-left coordinates
    let appKitY = screenH - parts[1] - parts[3]
    rect = NSRect(x: parts[0], y: appKitY, width: max(40, parts[2]), height: max(40, parts[3]))
  } else {
    let textW = max(180.0, min(520.0, Double(label.count) * 7.8 + 46.0))
    let h = 34.0
    // Top-right below SketchyBar (28px + 10px margin)
    rect = NSRect(x: screenW - textW - 14.0, y: screenH - 38.0 - h, width: textW, height: h)
  }

  let panel = NSPanel(
    contentRect: rect,
    styleMask: [.borderless, .nonactivatingPanel],
    backing: .buffered,
    defer: false
  )
  panel.isOpaque = false
  panel.backgroundColor = .clear
  panel.hasShadow = true
  panel.ignoresMouseEvents = true
  panel.level = .statusBar
  panel.collectionBehavior = [.canJoinAllSpaces, .transient, .ignoresCycle, .fullScreenAuxiliary]
  panel.isReleasedWhenClosed = false

  if mode == "border" {
    panel.contentView = BorderOverlayView(frame: NSRect(origin: .zero, size: rect.size), accent: accent, labelText: label)
  } else {
    panel.contentView = BannerOverlayView(frame: NSRect(origin: .zero, size: rect.size), accent: accent, labelText: label)
  }

  panel.orderFrontRegardless()

  DispatchQueue.main.asyncAfter(deadline: .now() + max(0.15, duration)) {
    panel.orderOut(nil)
    app.terminate(nil)
  }
  app.run()
}

func argValue(_ args: [String], _ flag: String) -> String? {
  guard let idx = args.firstIndex(of: flag), idx + 1 < args.count else { return nil }
  return args[idx + 1]
}

let args = Array(CommandLine.arguments.dropFirst())
guard let cmd = args.first else {
  JSONOut.fail("usage: yaya-ax <tree|action|diff-images|os-state|hud> [options]")
}

switch cmd {
case "os-state":
  runOSState()

case "hud":
  let mode = argValue(args, "--mode") ?? "banner"
  let frameStr = argValue(args, "--frame")
  let label = argValue(args, "--label") ?? "Agent active"
  let color = argValue(args, "--color") ?? "peach"
  let duration = argValue(args, "--duration").flatMap { Double($0) } ?? 1.4
  runHUD(mode: mode, frameStr: frameStr, label: label, colorName: color, duration: duration)

case "tree":
  guard let pidStr = argValue(args, "--pid"), let pid = pid_t(pidStr) else {
    JSONOut.fail("missing --pid")
  }
  let wid = argValue(args, "--window-id").flatMap { UInt32($0) }
  let maxDepth = argValue(args, "--max-depth").flatMap { Int($0) } ?? 6
  let maxNodes = argValue(args, "--max-nodes").flatMap { Int($0) } ?? 300
  let interactiveOnly = args.contains("--interactive-only")
  let trusted = AXIsProcessTrusted()
  let (root, winRect, resolvedWID) = resolveRootElement(pid: pid, windowID: wid)
  let nodes = collectNodes(
    root: root,
    winOrigin: winRect.origin,
    maxDepth: maxDepth,
    maxNodes: maxNodes,
    interactiveOnly: interactiveOnly
  )
  JSONOut.printJSON([
    "ax_trusted": trusted,
    "pid": pid,
    "window_id": resolvedWID as Any,
    "window_frame": [
      "x": round(winRect.origin.x),
      "y": round(winRect.origin.y),
      "w": round(winRect.size.width),
      "h": round(winRect.size.height),
    ],
    "node_count": nodes.count,
    "interactive_only": interactiveOnly,
    "nodes": nodes,
  ])

case "action":
  guard let pidStr = argValue(args, "--pid"), let pid = pid_t(pidStr) else {
    JSONOut.fail("missing --pid")
  }
  let wid = argValue(args, "--window-id").flatMap { UInt32($0) }
  let roleFilter = argValue(args, "--role")
  let titlePattern = argValue(args, "--title")
  let identFilter = argValue(args, "--identifier")
  let actionName = argValue(args, "--action") ?? "AXPress"
  let setValue = argValue(args, "--value")
  let matchIndex = argValue(args, "--index").flatMap { Int($0) } ?? 0
  let maxDepth = argValue(args, "--max-depth").flatMap { Int($0) } ?? 8

  var regex: NSRegularExpression?
  if let pat = titlePattern, !pat.isEmpty {
    do {
      regex = try NSRegularExpression(pattern: pat, options: [.caseInsensitive])
    } catch {
      JSONOut.fail("invalid --title regex: \(error.localizedDescription)")
    }
  }

  let (root, winRect, resolvedWID) = resolveRootElement(pid: pid, windowID: wid)
  let matches = findElements(
    root: root,
    roleFilter: roleFilter,
    titleRegex: regex,
    identifierFilter: identFilter,
    maxDepth: maxDepth
  )
  guard matchIndex >= 0 && matchIndex < matches.count else {
    JSONOut.fail("no matching AX element (found \(matches.count))")
  }
  let target = matches[matchIndex]
  var status: AXError = .success
  if actionName == "focus" {
    status = AXUIElementSetAttributeValue(target, kAXFocusedAttribute as CFString, kCFBooleanTrue)
  } else if actionName == "set-value" {
    guard let val = setValue else { JSONOut.fail("--value required for set-value") }
    status = AXUIElementSetAttributeValue(target, kAXValueAttribute as CFString, val as CFTypeRef)
  } else {
    status = AXUIElementPerformAction(target, actionName as CFString)
  }
  JSONOut.printJSON([
    "ok": status == .success,
    "ax_error": status.rawValue,
    "matched_count": matches.count,
    "performed": actionName,
    "window_id": resolvedWID as Any,
    "element": describeElement(target, winOrigin: winRect.origin),
  ])

case "diff-images":
  guard args.count >= 3 else {
    JSONOut.fail("usage: yabai-ax diff-images <before.png> <after.png> [--min-delta-pct 0.5]")
  }
  let minDelta = argValue(args, "--min-delta-pct").flatMap { Double($0) } ?? 0.5
  runDiffImages(beforePath: args[1], afterPath: args[2], minDeltaPct: minDelta)

default:
  JSONOut.fail("unknown command: \(cmd)")
}
