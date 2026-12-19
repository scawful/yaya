import AppKit
import ApplicationServices
import CoreGraphics
import CoreText
import Darwin
import Foundation
import ImageIO
import ObjectiveC
import ScreenCaptureKit
import UniformTypeIdentifiers
import Vision

func dynamicSymbol<T>(_ name: String, _ kind: T.Type) -> T? {
  guard let address = dlsym(UnsafeMutableRawPointer(bitPattern: -2), name) else { return nil }
  return unsafeBitCast(address, to: kind)
}

func _AXUIElementGetWindow(_ element: AXUIElement, _ windowID: UnsafeMutablePointer<CGWindowID>) -> AXError {
  typealias GetWindowFn = @convention(c) (AXUIElement, UnsafeMutablePointer<CGWindowID>) -> AXError
  return dynamicSymbol("_AXUIElementGetWindow", GetWindowFn.self)?(element, windowID) ?? .notImplemented
}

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

func axWritable(_ el: AXUIElement, _ attr: String) -> Bool {
  var settable = DarwinBoolean(false)
  return AXUIElementIsAttributeSettable(el, attr as CFString, &settable) == .success && settable.boolValue
}

func resolveRootElement(pid: pid_t, windowID: CGWindowID?, strict: Bool = false) -> (AXUIElement, CGRect, CGWindowID?)? {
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
      if strict {
        return nil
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
  if strict && windowID != nil {
    return nil
  }
  return (app, .zero, nil)
}

func withAXPrime<T>(pid: pid_t, enabled: Bool, log: inout [String: Int32], _ body: () throws -> T) rethrows -> T {
  guard enabled && AXIsProcessTrusted() else {
    return try body()
  }
  AXUIElementSetMessagingTimeout(AXUIElementCreateSystemWide(), 0.5)
  let app = AXUIElementCreateApplication(pid)
  var changed: [String] = []
  defer {
    for key in changed.reversed() where axBool(app, key) == true {
      log["restore:" + key] = AXUIElementSetAttributeValue(app, key as CFString, kCFBooleanFalse).rawValue
    }
  }
  for key in ["AXManualAccessibility", "AXEnhancedUserInterface"]
    where axBool(app, key) == false && axWritable(app, key) {
    let st = AXUIElementSetAttributeValue(app, key as CFString, kCFBooleanTrue)
    log[key] = st.rawValue
    if st == .success {
      changed.append(key)
    }
  }
  _ = axString(app, kAXRoleAttribute)
  return try body()
}

func writePNG(_ image: CGImage, to path: String) throws {
  guard let dest = CGImageDestinationCreateWithURL(
    URL(fileURLWithPath: path) as CFURL,
    UTType.png.identifier as CFString,
    1,
    nil
  ) else {
    throw CocoaError(.fileWriteUnknown)
  }
  CGImageDestinationAddImage(dest, image, nil)
  guard CGImageDestinationFinalize(dest) else {
    throw CocoaError(.fileWriteUnknown)
  }
}

func loadCGImage(path: String) -> CGImage? {
  guard let src = CGImageSourceCreateWithURL(URL(fileURLWithPath: path) as CFURL, nil) else { return nil }
  return CGImageSourceCreateImageAtIndex(src, 0, nil)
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
      "x": Double(rect.origin.x),
      "y": Double(rect.origin.y),
      "w": Double(rect.size.width),
      "h": Double(rect.size.height),
      "rel_x": Double(rect.origin.x - winOrigin.x),
      "rel_y": Double(rect.origin.y - winOrigin.y),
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
) -> (nodes: [[String: Any]], truncated: Bool, visited: Int) {
  var results: [[String: Any]] = []
  var queue: [(AXUIElement, Int, String)] = [(root, 0, "0")]
  var visited = 0
  let visitCap = maxNodes * 6

  while !queue.isEmpty && results.count < maxNodes && visited < visitCap {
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
      desc["interactive"] = isInteractive
      results.append(desc)
    }

    if depth < maxDepth {
      let children = axChildren(el)
      for (idx, child) in children.enumerated() {
        queue.append((child, depth + 1, "\(path).\(idx)"))
      }
    }
  }
  return (results, !queue.isEmpty, visited)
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

func sampleRGBA64(image: CGImage, cropRect: CGRect?) -> [UInt8]? {
  let bounds = CGRect(x: 0, y: 0, width: image.width, height: image.height)
  let targetImg: CGImage
  if let rect = cropRect {
    let integral = rect.integral
    guard !integral.isEmpty, bounds.contains(integral), let cropped = image.cropping(to: integral) else {
      return nil
    }
    targetImg = cropped
  } else {
    targetImg = image
  }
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
  ctx.draw(targetImg, in: CGRect(x: 0, y: 0, width: w, height: h))
  return buf
}

func computeRGBDelta(_ b1: [UInt8], _ b2: [UInt8]) -> (deltaPct: Double, meanDiff: Double, maxDiff: Int) {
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
  return (round(deltaPct * 100.0) / 100.0, round(meanDiff * 100.0) / 100.0, maxDiff)
}

func parseROI(_ raw: String) -> (rect: CGRect, normalized: Bool)? {
  var body = raw.trimmingCharacters(in: .whitespacesAndNewlines)
  var explicitNorm: Bool? = nil
  if body.hasPrefix("norm:") {
    explicitNorm = true
    body = String(body.dropFirst(5))
  } else if body.hasPrefix("px:") {
    explicitNorm = false
    body = String(body.dropFirst(3))
  }
  let parts = body.split(separator: ",").compactMap { Double($0.trimmingCharacters(in: .whitespaces)) }
  guard parts.count == 4, parts.allSatisfy({ $0.isFinite }), parts[2] > 0, parts[3] > 0 else {
    return nil
  }
  let norm: Bool
  if let en = explicitNorm {
    norm = en
  } else {
    norm = parts.allSatisfy { $0 >= 0.0 && $0 <= 1.0 }
  }
  if norm && (parts[0] < 0 || parts[1] < 0 || parts[0] + parts[2] > 1.0001 || parts[1] + parts[3] > 1.0001) {
    return nil
  }
  return (CGRect(x: parts[0], y: parts[1], width: parts[2], height: parts[3]), norm)
}

func runDiffImages(beforePath: String, afterPath: String, minDeltaPct: Double, roiRaw: String?) {
  guard let img1 = loadCGImage(path: beforePath) else {
    JSONOut.fail("failed to load before image: \(beforePath)")
  }
  guard let img2 = loadCGImage(path: afterPath) else {
    JSONOut.fail("failed to load after image: \(afterPath)")
  }
  guard let full1 = sampleRGBA64(image: img1, cropRect: nil),
        let full2 = sampleRGBA64(image: img2, cropRect: nil) else {
    JSONOut.fail("failed to downsample images")
  }
  let full = computeRGBDelta(full1, full2)
  let sizeChanged = (img1.width != img2.width || img1.height != img2.height)
  let fullChanged = sizeChanged || full.deltaPct >= minDeltaPct

  var out: [String: Any] = [
    "changed": fullChanged,
    "full_changed": fullChanged,
    "delta_pct": full.deltaPct,
    "mean_abs_diff": full.meanDiff,
    "max_channel_diff": full.maxDiff,
    "size_before": ["w": img1.width, "h": img1.height],
    "size_after": ["w": img2.width, "h": img2.height],
    "size_changed": sizeChanged,
    "decision_basis": "full",
  ]

  if let roiStr = roiRaw, !roiStr.isEmpty {
    guard let parsed = parseROI(roiStr) else {
      JSONOut.fail("invalid --roi specification: \(roiStr)")
    }
    func toPx(_ r: CGRect, _ img: CGImage) -> CGRect {
      if parsed.normalized {
        return CGRect(
          x: r.origin.x * CGFloat(img.width),
          y: r.origin.y * CGFloat(img.height),
          width: r.size.width * CGFloat(img.width),
          height: r.size.height * CGFloat(img.height)
        )
      }
      return r
    }
    let crop1 = toPx(parsed.rect, img1)
    let crop2 = toPx(parsed.rect, img2)
    guard let r1 = sampleRGBA64(image: img1, cropRect: crop1),
          let r2 = sampleRGBA64(image: img2, cropRect: crop2) else {
      JSONOut.fail("roi out of image bounds: \(roiStr)")
    }
    let roi = computeRGBDelta(r1, r2)
    let roiChanged = sizeChanged || roi.deltaPct >= minDeltaPct
    out["roi"] = roiStr
    out["roi_delta_pct"] = roi.deltaPct
    out["roi_mean_abs_diff"] = roi.meanDiff
    out["roi_max_channel_diff"] = roi.maxDiff
    out["roi_changed"] = roiChanged
    out["changed"] = roiChanged
    out["decision_basis"] = "roi"
  }
  JSONOut.printJSON(out)
}

// ---- Track 1: Hybrid Grounding (Vision OCR + AX Set-of-Mark) ----

struct SoMMark {
  let src: String
  let role: String
  let text: String
  let box: CGRect
}

func collectAXMarks(root: AXUIElement, frame: CGRect) -> [SoMMark] {
  let collected = collectNodes(root: root, winOrigin: frame.origin, maxDepth: 10, maxNodes: 400, interactiveOnly: true)
  let winBounds = CGRect(origin: .zero, size: frame.size)
  var marks: [SoMMark] = []
  for node in collected.nodes {
    guard let role = node["role"] as? String,
          (node["path"] as? String) != "0",
          role != "AXToolbar",
          (node["enabled"] as? Bool) != false,
          let f = node["frame"] as? [String: Double],
          let rx = f["rel_x"], let ry = f["rel_y"], let w = f["w"], let h = f["h"] else {
      continue
    }
    let box = CGRect(x: rx, y: ry, width: w, height: h).intersection(winBounds)
    guard !box.isEmpty, box.width >= 4, box.height >= 4 else { continue }
    let label = (node["title"] as? String)
      ?? (node["description"] as? String)
      ?? (node["value"] as? String)
      ?? (node["identifier"] as? String)
      ?? ""
    // Deduplicate nested AX nodes with same role and near-identical bounding box (IoU >= 0.85)
    let boxArea = box.width * box.height
    let dupAX = marks.contains { m in
      guard m.role == role else { return false }
      let hit = box.intersection(m.box)
      if hit.isEmpty { return false }
      let inter = hit.width * hit.height
      let unionArea = boxArea + m.box.width * m.box.height - inter
      return (inter / max(1.0, unionArea)) >= 0.85
    }
    if !dupAX {
      marks.append(SoMMark(src: "ax", role: role, text: label, box: box))
    }
  }
  return marks
}

func runSoM(
  pid: pid_t,
  wid: CGWindowID?,
  imagePath: String,
  outPath: String,
  widthPt: Double?,
  heightPt: Double?,
  accurate: Bool,
  primeAX: Bool,
  noAX: Bool,
  queryPattern: String?
) {
  guard let image = loadCGImage(path: imagePath) else {
    JSONOut.fail("failed to load image for som: \(imagePath)")
  }
  var queryRegex: NSRegularExpression? = nil
  if let qp = queryPattern, !qp.isEmpty {
    do {
      queryRegex = try NSRegularExpression(pattern: qp, options: [.caseInsensitive])
    } catch {
      JSONOut.fail("invalid --query regex: \(error.localizedDescription)")
    }
  }

  var axMarks: [SoMMark] = []
  var axAvailable = false
  var primeLog: [String: Int32] = [:]
  var logicalSize = CGSize(
    width: widthPt ?? Double(image.width),
    height: heightPt ?? Double(image.height)
  )

  if !noAX && AXIsProcessTrusted() {
    withAXPrime(pid: pid, enabled: primeAX, log: &primeLog) {
      if let (root, frame, _) = resolveRootElement(pid: pid, windowID: wid, strict: wid != nil) {
        if frame.width > 0 && frame.height > 0 {
          logicalSize = frame.size
          axMarks = collectAXMarks(root: root, frame: frame)
          axAvailable = true
        }
      }
    }
  }

  let bounds = CGRect(origin: .zero, size: logicalSize)
  let pxW = CGFloat(image.width)
  let pxH = CGFloat(image.height)
  let sx = pxW / max(1.0, logicalSize.width)
  let sy = pxH / max(1.0, logicalSize.height)

  let request = VNRecognizeTextRequest()
  request.recognitionLevel = accurate ? .accurate : .fast
  request.usesLanguageCorrection = accurate

  do {
    try VNImageRequestHandler(cgImage: image, orientation: .up, options: [:]).perform([request])
  } catch {
    JSONOut.fail("Vision OCR failed: \(error.localizedDescription)")
  }

  var marks = axMarks
  for obs in request.results ?? [] {
    guard let top = obs.topCandidates(1).first, top.confidence >= 0.45 else { continue }
    let n = obs.boundingBox
    let rect = CGRect(
      x: n.minX * logicalSize.width,
      y: (1.0 - n.maxY) * logicalSize.height,
      width: n.width * logicalSize.width,
      height: n.height * logicalSize.height
    ).intersection(bounds)
    guard !rect.isEmpty, rect.width >= 3, rect.height >= 3 else { continue }
    let area = rect.width * rect.height
    let duplicate = marks.contains { m in
      let hit = rect.intersection(m.box)
      if hit.isEmpty { return false }
      let common = hit.width * hit.height
      let other = m.box.width * m.box.height
      return (common / max(1.0, area + other - common)) >= 0.5
        || ((common / max(1.0, area)) >= 0.85 && other <= 8.0 * area)
    }
    if !duplicate {
      marks.append(SoMMark(src: "ocr", role: "text", text: top.string, box: rect))
    }
  }

  if let rx = queryRegex {
    marks = marks.filter { m in
      let hay = "\(m.role) \(m.text)"
      return [m.text, m.role, hay].contains { value in
        rx.firstMatch(in: value, options: [], range: NSRange(value.startIndex..<value.endIndex, in: value)) != nil
      }
    }
  }

  marks.sort {
    if abs($0.box.minY - $1.box.minY) > 4.0 { return $0.box.minY < $1.box.minY }
    if abs($0.box.minX - $1.box.minX) > 1.0 { return $0.box.minX < $1.box.minX }
    return $0.src < $1.src
  }

  guard let ctx = CGContext(
    data: nil,
    width: image.width,
    height: image.height,
    bitsPerComponent: 8,
    bytesPerRow: 0,
    space: CGColorSpaceCreateDeviceRGB(),
    bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
  ) else {
    JSONOut.fail("failed to create SoM drawing context")
  }
  ctx.draw(image, in: CGRect(x: 0, y: 0, width: pxW, height: pxH))

  let font = CTFontCreateWithName("Menlo-Bold" as CFString, max(11.0, 12.0 * sy), nil)
  let attrs: [NSAttributedString.Key: Any] = [
    .font: font,
    .foregroundColor: CGColor(gray: 1.0, alpha: 1.0),
  ]

  var placedBadges: [CGRect] = []
  var elements: [[String: Any]] = []
  for (idx, mark) in marks.enumerated() {
    let id = idx + 1
    let r = mark.box

    let boxRectPx = CGRect(
      x: r.minX * sx,
      y: pxH - r.maxY * sy,
      width: r.width * sx,
      height: r.height * sy
    )
    let accent = mark.src == "ax"
      ? CGColor(red: 0.98, green: 0.70, blue: 0.53, alpha: 0.9)
      : CGColor(red: 0.54, green: 0.71, blue: 0.98, alpha: 0.85)
    ctx.setStrokeColor(accent)
    ctx.setLineWidth(max(1.5, 1.5 * sy))
    ctx.stroke(boxRectPx)

    let line = CTLineCreateWithAttributedString(NSAttributedString(string: "[\(id)]", attributes: attrs))
    let tagW = ceil(CGFloat(CTLineGetTypographicBounds(line, nil, nil, nil))) + 6.0
    let tagH = ceil(CTFontGetAscent(font) + CTFontGetDescent(font)) + 4.0

    // Candidate badge corners (CoreGraphics bottom-left) to avoid overlapping prior badges
    let candidates: [CGPoint] = [
      CGPoint(x: r.minX * sx, y: pxH - r.minY * sy - tagH),
      CGPoint(x: r.maxX * sx - tagW, y: pxH - r.minY * sy - tagH),
      CGPoint(x: r.minX * sx, y: pxH - r.maxY * sy),
      CGPoint(x: r.maxX * sx - tagW, y: pxH - r.maxY * sy),
      CGPoint(x: r.minX * sx, y: pxH - r.minY * sy + 2.0),
      CGPoint(x: r.minX * sx, y: pxH - r.maxY * sy - tagH - 2.0),
    ]
    var chosen = CGRect(
      x: max(0, min(pxW - tagW, round(candidates[0].x))),
      y: max(0, min(pxH - tagH, round(candidates[0].y))),
      width: tagW,
      height: tagH
    )
    for pt in candidates {
      let cand = CGRect(
        x: max(0, min(pxW - tagW, round(pt.x))),
        y: max(0, min(pxH - tagH, round(pt.y))),
        width: tagW,
        height: tagH
      )
      if !placedBadges.contains(where: { $0.intersects(cand) }) {
        chosen = cand
        break
      }
    }
    placedBadges.append(chosen)

    ctx.setFillColor(CGColor(gray: 0.08, alpha: 0.92))
    ctx.fill(chosen)
    ctx.textPosition = CGPoint(x: chosen.minX + 3.0, y: chosen.minY + 2.0 + ceil(CTFontGetDescent(font)))
    CTLineDraw(line, ctx)

    elements.append([
      "id": id,
      "src": mark.src,
      "role": mark.role,
      "text": mark.text,
      "bbox": [round(r.minX * 10) / 10, round(r.minY * 10) / 10, round(r.width * 10) / 10, round(r.height * 10) / 10],
      "center_rel": [round(r.midX * 10) / 10, round(r.midY * 10) / 10],
    ])
  }

  guard let rendered = ctx.makeImage() else {
    JSONOut.fail("failed to render annotated SoM image")
  }
  do {
    try writePNG(rendered, to: outPath)
  } catch {
    JSONOut.fail("failed to write SoM PNG: \(error.localizedDescription)")
  }

  JSONOut.printJSON([
    "path": outPath,
    "pid": pid,
    "window_id": wid as Any,
    "ax_available": axAvailable,
    "prime_requested": primeAX,
    "prime_status": primeLog,
    "ocr_level": accurate ? "accurate" : "fast",
    "width_pt": round(logicalSize.width * 10) / 10,
    "height_pt": round(logicalSize.height * 10) / 10,
    "width_px": image.width,
    "height_px": image.height,
    "count": elements.count,
    "elements": elements,
  ])
}

// ---- Track 2: Toolkit Detection & Tiered Background Input ----

func classifyToolkit(pid: pid_t) -> [String: Any] {
  guard let app = NSRunningApplication(processIdentifier: pid) else {
    return [
      "pid": pid,
      "toolkit": "unknown",
      "bundle_id": "",
      "app_name": "",
      "supported_tiers": ["ax"],
      "window_location_symbol": dynamicSymbol("CGEventSetWindowLocation", UnsafeRawPointer.self) != nil,
    ]
  }
  let bundleID = app.bundleIdentifier ?? ""
  let appName = app.localizedName ?? ""
  let execPath = app.executableURL?.path ?? ""
  var frameworks: [String] = []
  var principal = ""
  var hasAsar = false

  if let url = app.bundleURL, let bundle = Bundle(url: url) {
    frameworks = (try? FileManager.default.contentsOfDirectory(
      atPath: url.appendingPathComponent("Contents/Frameworks").path
    )) ?? []
    principal = (bundle.infoDictionary?["NSPrincipalClass"] as? String) ?? ""
    hasAsar = FileManager.default.fileExists(atPath: url.appendingPathComponent("Contents/Resources/app.asar").path)
  }

  // Zero-subprocess Mach-O header sniff for unbundled binaries (e.g. dev SDL2/ImGui or standalone AppKit tools)
  var headerClues = ""
  if frameworks.isEmpty && !execPath.isEmpty,
     let fh = FileHandle(forReadingAtPath: execPath) {
    defer { try? fh.close() }
    if let head = try? fh.read(upToCount: 65536), !head.isEmpty {
      headerClues = String(decoding: head, as: UTF8.self)
    }
  }

  let clue = (frameworks + [execPath, bundleID, principal, headerClues]).joined(separator: " ").lowercased()
  let toolkit: String
  if hasAsar || clue.contains("electron framework") || clue.contains("electronapplication") {
    toolkit = "electron"
  } else if clue.contains("chromium framework") || clue.contains("chrome framework")
    || bundleID.lowercased().hasPrefix("com.google.chrome")
    || bundleID.lowercased().hasPrefix("org.chromium.")
    || bundleID.lowercased().contains("brave")
    || bundleID.lowercased().contains("arc") {
    toolkit = "chromium"
  } else if clue.contains("libsdl") || clue.contains("sdl2.framework") || clue.contains("sdl3.framework") || clue.contains("imgui") {
    toolkit = "sdl_imgui"
  } else if clue.contains("qtcore") || clue.contains("qtwidgets") || clue.contains("qtgui") {
    toolkit = "qt"
  } else if clue.contains("libjvm") || clue.contains("javaapplauncher") || execPath.lowercased().hasSuffix("/java") {
    toolkit = "java"
  } else if clue.contains("nsapplication") || clue.contains("swiftui") || clue.contains("appkit.framework") || bundleID.hasPrefix("com.apple.") {
    toolkit = "native"
  } else {
    toolkit = "unknown"
  }

  let hasWinLoc = dynamicSymbol("CGEventSetWindowLocation", UnsafeRawPointer.self) != nil
  let tiers: [String]
  switch toolkit {
  case "native":
    tiers = hasWinLoc ? ["ax", "window", "focusAssisted"] : ["ax", "focusAssisted"]
  case "electron", "chromium":
    tiers = ["ax", "focusAssisted"]
  case "qt", "java":
    tiers = hasWinLoc ? ["ax", "focusAssisted", "window"] : ["ax", "focusAssisted"]
  case "sdl_imgui":
    tiers = hasWinLoc ? ["window", "focusAssisted"] : ["focusAssisted"]
  default:
    tiers = hasWinLoc ? ["ax", "window", "focusAssisted"] : ["ax", "focusAssisted"]
  }

  return [
    "pid": pid,
    "toolkit": toolkit,
    "bundle_id": bundleID,
    "app_name": appName,
    "executable": execPath,
    "supported_tiers": tiers,
    "window_location_symbol": hasWinLoc,
  ]
}

func parseEventFlags(_ raw: String?) -> CGEventFlags {
  guard let raw = raw, !raw.isEmpty else { return [] }
  var flags: CGEventFlags = []
  for part in raw.lowercased().split(separator: ",") {
    switch part.trimmingCharacters(in: .whitespaces) {
    case "cmd", "command": flags.insert(.maskCommand)
    case "shift": flags.insert(.maskShift)
    case "opt", "option", "alt": flags.insert(.maskAlternate)
    case "ctrl", "control": flags.insert(.maskControl)
    default: break
    }
  }
  return flags
}

let namedKeycodes: [String: Int] = [
  "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9,
  "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19,
  "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "9": 25, "7": 26, "-": 27, "8": 28,
  "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35, "return": 36, "enter": 36,
  "l": 37, "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42, ",": 43, "/": 44, "n": 45,
  "m": 46, ".": 47, "tab": 48, "space": 49, "`": 50, "delete": 51, "backspace": 51,
  "escape": 53, "esc": 53, "f5": 96, "f6": 97, "f7": 98, "f3": 99, "f8": 100,
  "f9": 101, "f11": 103, "f10": 109, "f12": 111, "home": 115, "pageup": 116,
  "forwarddelete": 117, "f4": 118, "end": 119, "f2": 120, "pagedown": 121, "f1": 122,
  "left": 123, "right": 124, "down": 125, "up": 126,
]

func runInput(
  pid: pid_t,
  wid: CGWindowID,
  op: String,
  tierReq: String,
  xOpt: Double?,
  yOpt: Double?,
  toXOpt: Double?,
  toYOpt: Double?,
  stepsOpt: Int?,
  keycodeOpt: Int?,
  keyNameOpt: String?,
  textOpt: String?,
  dxOpt: Int32?,
  dyOpt: Int32?,
  flagsRaw: String?,
  foreground: Bool,
  winX: Double?,
  winY: Double?,
  winW: Double?,
  winH: Double?
) {
  let info = classifyToolkit(pid: pid)
  let toolkit = (info["toolkit"] as? String) ?? "unknown"
  typealias SetWinLoc = @convention(c) (CGEvent, CGPoint) -> Void
  let setWinLoc = dynamicSymbol("CGEventSetWindowLocation", SetWinLoc.self)

  // Determine effective tier (capability-based, never silently escalates to global!)
  let tier: String
  if tierReq == "auto" {
    if toolkit == "electron" || toolkit == "chromium" {
      tier = "focusAssisted"
    } else if setWinLoc != nil || op == "key" || op == "type" {
      tier = "window"
    } else {
      tier = "focusAssisted"
    }
  } else {
    tier = tierReq
  }

  if tier == "global" && !foreground {
    JSONOut.printJSON([
      "ok": false,
      "attempted": false,
      "toolkit": toolkit,
      "delivery_method": NSNull(),
      "dispatch_status": "rejected",
      "verified": false,
      "reason": "foreground_flag_required_for_global_tier",
    ])
    return
  }

  guard CGPreflightPostEventAccess() else {
    JSONOut.printJSON([
      "ok": false,
      "attempted": false,
      "toolkit": toolkit,
      "delivery_method": NSNull(),
      "dispatch_status": "rejected",
      "verified": false,
      "reason": "post_event_permission_denied",
    ])
    return
  }

  if tier == "focusAssisted" {
    if AXIsProcessTrusted() {
      let app = AXUIElementCreateApplication(pid)
      var fwRef: CFTypeRef?
      if AXUIElementCopyAttributeValue(app, kAXFocusedWindowAttribute as CFString, &fwRef) == .success,
         let fw = fwRef {
        let focusedWID = axWindowID(fw as! AXUIElement)
        if focusedWID != nil && focusedWID != wid {
          JSONOut.printJSON([
            "ok": false,
            "attempted": false,
            "toolkit": toolkit,
            "delivery_method": NSNull(),
            "dispatch_status": "unsupported",
            "verified": false,
            "reason": "requires_foreground",
            "suggestion": "Target window is not the app's focused window; use an AX operation or explicit --foreground.",
          ])
          return
        }
      }
    }
    if (toolkit == "electron" || toolkit == "chromium") && op != "key" && op != "type" {
      JSONOut.printJSON([
        "ok": false,
        "attempted": false,
        "toolkit": toolkit,
        "delivery_method": NSNull(),
        "dispatch_status": "unsupported",
        "verified": false,
        "reason": "requires_foreground",
        "suggestion": "Chromium/Electron drop non-key background clicks; use AX actions or explicit --foreground.",
      ])
      return
    }
  }

  guard let field51 = CGEventField(rawValue: 51) else {
    JSONOut.fail("CGEventField(51) unavailable")
  }
  let flags = parseEventFlags(flagsRaw)
  let useGlobal = (tier == "global" && foreground)
  var events: [CGEvent] = []

  if op == "key" {
    let resolvedKC = keycodeOpt ?? keyNameOpt.flatMap { namedKeycodes[$0.lowercased()] }
    guard let kc = resolvedKC, kc >= 0, kc <= 255 else {
      JSONOut.fail("valid --keycode (0..255) or --key name required for op=key")
    }
    for down in [true, false] {
      guard let ev = CGEvent(keyboardEventSource: nil, virtualKey: CGKeyCode(kc), keyDown: down) else {
        JSONOut.fail("failed to create keyboard CGEvent")
      }
      if !useGlobal {
        ev.setIntegerValueField(field51, value: Int64(wid))
      }
      ev.flags = flags
      events.append(ev)
    }
  } else if op == "type" {
    guard let text = textOpt, !text.isEmpty else {
      JSONOut.fail("--text required for op=type")
    }
    // AppKit can discard multi-character key events posted to a background PID.
    for scalar in text.unicodeScalars {
      var chunk = Array(String(scalar).utf16)
      for down in [true, false] {
        guard let ev = CGEvent(keyboardEventSource: nil, virtualKey: 0, keyDown: down) else {
          JSONOut.fail("failed to create unicode keyboard CGEvent")
        }
        ev.keyboardSetUnicodeString(stringLength: chunk.count, unicodeString: &chunk)
        if !useGlobal {
          ev.setIntegerValueField(field51, value: Int64(wid))
        }
        events.append(ev)
      }
    }
  } else if op == "scroll" {
    let dy = dyOpt ?? -120
    let dx = dxOpt ?? 0
    guard let ev = CGEvent(scrollWheelEvent2Source: nil, units: .pixel, wheelCount: 2, wheel1: dy, wheel2: dx, wheel3: 0) else {
      JSONOut.fail("failed to create scroll CGEvent")
    }
    if let lx = xOpt, let ly = yOpt, lx.isFinite, ly.isFinite {
      ev.location = CGPoint(x: (winX ?? 0.0) + lx, y: (winY ?? 0.0) + ly)
      if !useGlobal { setWinLoc?(ev, CGPoint(x: lx, y: ly)) }
    }
    if !useGlobal {
      ev.setIntegerValueField(field51, value: Int64(wid))
    }
    ev.flags = flags
    events.append(ev)
  } else if op == "click" || op == "doubleClick" || op == "rightClick" {
    guard let lx = xOpt, let ly = yOpt, lx.isFinite, ly.isFinite else {
      JSONOut.fail("finite --x and --y required for op=\(op)")
    }
    if let ww = winW, let wh = winH, (lx < 0 || ly < 0 || lx > ww || ly > wh) {
      JSONOut.printJSON([
        "ok": false,
        "attempted": false,
        "toolkit": toolkit,
        "delivery_method": NSNull(),
        "dispatch_status": "rejected",
        "verified": false,
        "reason": "coordinates_outside_window_bounds",
      ])
      return
    }
    if !useGlobal && setWinLoc == nil {
      JSONOut.printJSON([
        "ok": false,
        "attempted": false,
        "toolkit": toolkit,
        "delivery_method": NSNull(),
        "dispatch_status": "unsupported",
        "verified": false,
        "reason": "window_location_unavailable",
      ])
      return
    }
    let screenPt = CGPoint(x: (winX ?? 0.0) + lx, y: (winY ?? 0.0) + ly)
    let localPt = CGPoint(x: lx, y: ly)
    let clicks = (op == "doubleClick") ? 2 : 1
    let isRight = (op == "rightClick")
    for clickState in 1...clicks {
      for down in [true, false] {
        let mType: CGEventType = isRight
          ? (down ? .rightMouseDown : .rightMouseUp)
          : (down ? .leftMouseDown : .leftMouseUp)
        guard let ev = CGEvent(
          mouseEventSource: nil,
          mouseType: mType,
          mouseCursorPosition: screenPt,
          mouseButton: isRight ? .right : .left
        ) else {
          JSONOut.fail("failed to create mouse CGEvent")
        }
        ev.setIntegerValueField(.mouseEventClickState, value: Int64(clickState))
        if !useGlobal {
          setWinLoc?(ev, localPt)
          ev.setIntegerValueField(field51, value: Int64(wid))
        }
        ev.flags = flags
        events.append(ev)
      }
    }
  } else if op == "drag" {
    guard let lx0 = xOpt, let ly0 = yOpt, let lx1 = toXOpt, let ly1 = toYOpt,
          lx0.isFinite, ly0.isFinite, lx1.isFinite, ly1.isFinite else {
      JSONOut.fail("finite --x, --y, --to-x, and --to-y required for op=drag")
    }
    if let ww = winW, let wh = winH,
       (lx0 < 0 || ly0 < 0 || lx0 > ww || ly0 > wh || lx1 < 0 || ly1 < 0 || lx1 > ww || ly1 > wh) {
      JSONOut.printJSON([
        "ok": false,
        "attempted": false,
        "toolkit": toolkit,
        "delivery_method": NSNull(),
        "dispatch_status": "rejected",
        "verified": false,
        "reason": "coordinates_outside_window_bounds",
      ])
      return
    }
    if !useGlobal && setWinLoc == nil {
      JSONOut.printJSON([
        "ok": false,
        "attempted": false,
        "toolkit": toolkit,
        "delivery_method": NSNull(),
        "dispatch_status": "unsupported",
        "verified": false,
        "reason": "window_location_unavailable",
      ])
      return
    }
    let steps = max(2, min(40, stepsOpt ?? 8))
    let wx = winX ?? 0.0
    let wy = winY ?? 0.0
    func makeDragEvent(_ mType: CGEventType, _ lx: Double, _ ly: Double) -> CGEvent {
      guard let ev = CGEvent(
        mouseEventSource: nil,
        mouseType: mType,
        mouseCursorPosition: CGPoint(x: wx + lx, y: wy + ly),
        mouseButton: .left
      ) else {
        JSONOut.fail("failed to create drag CGEvent")
      }
      if !useGlobal {
        setWinLoc?(ev, CGPoint(x: lx, y: ly))
        ev.setIntegerValueField(field51, value: Int64(wid))
      }
      ev.flags = flags
      return ev
    }
    events.append(makeDragEvent(.leftMouseDown, lx0, ly0))
    for i in 1...steps {
      let t = Double(i) / Double(steps)
      events.append(makeDragEvent(.leftMouseDragged, lx0 + (lx1 - lx0) * t, ly0 + (ly1 - ly0) * t))
    }
    events.append(makeDragEvent(.leftMouseUp, lx1, ly1))
  } else {
    JSONOut.fail("unsupported native input op: \(op)")
  }

  for (idx, ev) in events.enumerated() {
    if op == "doubleClick" && idx == 2 { usleep(60_000) }
    if op == "type" && idx > 0 && idx % 2 == 0 { usleep(8_000) }
    if op == "drag" && idx > 0 { usleep(8_000) }
    ev.timestamp = DispatchTime.now().uptimeNanoseconds
    if useGlobal {
      ev.post(tap: .cghidEventTap)
    } else {
      ev.postToPid(pid)
    }
  }

  JSONOut.printJSON([
    "ok": true,
    "attempted": true,
    "toolkit": toolkit,
    "delivery_method": tier,
    "dispatch_status": "posted",
    "verified": false,
    "window_id": wid,
    "pid": pid,
  ])
}

// ---- Track 3: ScreenCaptureKit Window Capture & Experimental CGVirtualDisplay ----

@available(macOS 14.0, *)
func runSCKCapture(pid: pid_t, wid: CGWindowID, outPath: String) async throws -> [String: Any] {
  // Initialize CoreGraphics/WindowServer connection in CLI context before calling ScreenCaptureKit
  _ = CGMainDisplayID()
  _ = await MainActor.run { NSApplication.shared }
  guard CGPreflightScreenCaptureAccess() else {
    throw NSError(domain: "yaya.sck", code: 403, userInfo: [NSLocalizedDescriptionKey: "screen_recording_permission_denied"])
  }
  let content = try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: false)
  guard let win = content.windows.first(where: { $0.windowID == wid && $0.owningApplication?.processID == pid }) else {
    throw CocoaError(.fileNoSuchFile)
  }
  let filter = SCContentFilter(desktopIndependentWindow: win)
  let scale = CGFloat(filter.pointPixelScale)
  let size = filter.contentRect.size
  guard scale.isFinite, scale > 0, size.width > 0, size.height > 0,
        size.width * scale <= 16384, size.height * scale <= 16384 else {
    throw CocoaError(.fileReadCorruptFile)
  }
  let cfg = SCStreamConfiguration()
  cfg.showsCursor = false
  cfg.ignoreShadowsSingleWindow = true
  cfg.ignoreGlobalClipSingleWindow = true
  cfg.width = Int((size.width * scale).rounded())
  cfg.height = Int((size.height * scale).rounded())

  let image = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: cfg)
  try writePNG(image, to: outPath)
  return [
    "ok": true,
    "backend": "sck",
    "path": outPath,
    "width_px": image.width,
    "height_px": image.height,
    "width_pt": round(Double(size.width) * 10) / 10,
    "height_pt": round(Double(size.height) * 10) / 10,
    "scale": Double(scale),
  ]
}

func probeVirtualDisplayABI() -> [String: Any] {
  let names = [
    "CGVirtualDisplayDescriptor",
    "CGVirtualDisplaySettings",
    "CGVirtualDisplayMode",
    "CGVirtualDisplay",
  ]
  var classes: [String: Bool] = [:]
  for n in names {
    classes[n] = (NSClassFromString(n) != nil)
  }
  let allPresent = classes.values.allSatisfy { $0 }
  return [
    "available": allPresent,
    "classes": classes,
    "note": "Experimental: macOS closes gaps between displays on CGConfigureDisplayOrigin; verify topology after creation.",
  ]
}

func createVirtualDisplay(serial: UInt32, width: UInt32, height: UInt32) throws -> (AnyObject, CGDirectDisplayID) {
  typealias Ref = Unmanaged<AnyObject>
  typealias MakeFn = @convention(c) (AnyClass, Selector) -> Ref?
  typealias InitModeFn = @convention(c) (Ref, Selector, UInt32, UInt32, Double) -> Ref?
  typealias InitDisplayFn = @convention(c) (Ref, Selector, AnyObject) -> Ref?
  typealias ApplyFn = @convention(c) (AnyObject, Selector, AnyObject) -> Bool
  typealias ReadIDFn = @convention(c) (AnyObject, Selector) -> UInt32

  let fail = CocoaError(.featureUnsupported)
  guard let descCls = NSClassFromString("CGVirtualDisplayDescriptor"),
        let settingsCls = NSClassFromString("CGVirtualDisplaySettings"),
        let modeCls = NSClassFromString("CGVirtualDisplayMode"),
        let screenCls = NSClassFromString("CGVirtualDisplay") else { throw fail }

  func getMethod<T>(_ cls: AnyClass, _ name: String, _ abi: String, _ type: T.Type) throws -> (T, Selector) {
    let sel = NSSelectorFromString(name)
    guard let m = class_getInstanceMethod(cls, sel),
          let enc = method_getTypeEncoding(m),
          String(cString: enc) == abi else { throw fail }
    return (unsafeBitCast(method_getImplementation(m), to: type), sel)
  }

  func makeObj(_ cls: AnyClass, _ name: String) throws -> Ref {
    guard let meta = object_getClass(cls) else { throw fail }
    let (fn, sel) = try getMethod(meta, name, "@16@0:8", MakeFn.self)
    guard let obj = fn(cls, sel) else { throw fail }
    return obj
  }

  func setProp(_ obj: AnyObject, _ name: String, _ value: Any, _ abi: String) throws {
    guard let cls = object_getClass(obj),
          let target = obj as? NSObject,
          let m = class_getInstanceMethod(cls, NSSelectorFromString("set" + name + ":")),
          let enc = method_getTypeEncoding(m),
          String(cString: enc) == abi else { throw fail }
    let key = name.prefix(1).lowercased() + String(name.dropFirst())
    target.setValue(value, forKey: key)
  }

  let descriptor = try makeObj(descCls, "new").takeRetainedValue()
  try setProp(descriptor, "Name", "yaya-sandbox", "v24@0:8@16")
  try setProp(descriptor, "Queue", DispatchQueue.main, "v24@0:8@16")
  for (k, v) in [("VendorID", UInt32(0x7961)), ("ProductID", UInt32(1)), ("SerialNum", serial), ("MaxPixelsWide", width), ("MaxPixelsHigh", height)] {
    try setProp(descriptor, k, v, "v20@0:8I16")
  }
  try setProp(descriptor, "SizeInMillimeters", NSValue(size: NSSize(width: 320, height: 180)), "v32@0:8{CGSize=dd}16")

  let (initMode, modeSel) = try getMethod(modeCls, "initWithWidth:height:refreshRate:", "@32@0:8I16I20d24", InitModeFn.self)
  guard let modeObj = initMode(try makeObj(modeCls, "alloc"), modeSel, width, height, 60.0)?.takeRetainedValue() else {
    throw fail
  }

  let settings = try makeObj(settingsCls, "new").takeRetainedValue()
  try setProp(settings, "HiDPI", UInt32(0), "v20@0:8I16")
  try setProp(settings, "Modes", [modeObj], "v24@0:8@16")

  let (initDisp, dispSel) = try getMethod(screenCls, "initWithDescriptor:", "@24@0:8@16", InitDisplayFn.self)
  let (applyFn, applySel) = try getMethod(screenCls, "applySettings:", "B24@0:8@16", ApplyFn.self)
  let (readID, idSel) = try getMethod(screenCls, "displayID", "I16@0:8", ReadIDFn.self)

  guard let live = initDisp(try makeObj(screenCls, "alloc"), dispSel, descriptor)?.takeRetainedValue(),
        applyFn(live, applySel, settings) else { throw fail }
  let dispID = readID(live, idSel)
  guard dispID != 0 else { throw fail }
  return (live, dispID)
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

  let front = NSWorkspace.shared.frontmostApplication
  let frontApp = front?.localizedName ?? ""
  var focusedID: CGWindowID = 0
  if CommandLine.arguments.contains("--check-focus"), AXIsProcessTrusted(), let front = front {
    let app = AXUIElementCreateApplication(front.processIdentifier)
    AXUIElementSetMessagingTimeout(app, 0.3)
    var ref: CFTypeRef?
    if AXUIElementCopyAttributeValue(app, kAXFocusedWindowAttribute as CFString, &ref) == .success,
       let window = ref {
      focusedID = axWindowID(window as! AXUIElement) ?? 0
    }
  }
  let blockers: [String] = [
    screenLocked ? "screen_locked" : nil,
    launchpadActive ? "launchpad_active" : nil,
    missionControlActive ? "mission_control_active" : nil,
    spotlightActive ? "spotlight_active" : nil,
  ].compactMap { $0 }

  JSONOut.printJSON([
    "ax_trusted": AXIsProcessTrusted(),
    "screen_capture_trusted": CGPreflightScreenCaptureAccess(),
    "post_event_trusted": CGPreflightPostEventAccess(),
    "screen_locked": screenLocked,
    "launchpad_active": launchpadActive,
    "mission_control_active": missionControlActive,
    "spotlight_active": spotlightActive,
    "quick_launcher": quickLauncherActive as Any,
    "frontmost_app": frontApp,
    "frontmost_pid": front?.processIdentifier ?? -1,
    "focused_window_id": focusedID,
    "cursor": [NSEvent.mouseLocation.x, NSEvent.mouseLocation.y],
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
  JSONOut.fail("usage: yaya-ax <tree|action|som|toolkit|input|capture|diff-images|os-state|hud|vdisplay> [options]")
}

switch cmd {
case "os-state":
  runOSState()

case "toolkit":
  guard let pidStr = argValue(args, "--pid"), let pid = pid_t(pidStr) else {
    JSONOut.fail("missing --pid")
  }
  JSONOut.printJSON(classifyToolkit(pid: pid))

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
  let primeAX = args.contains("--prime-ax")
  let strict = args.contains("--strict")
  let trusted = AXIsProcessTrusted()

  var primeLog: [String: Int32] = [:]
  var resolved: (AXUIElement, CGRect, CGWindowID?)? = nil
  var collected: (nodes: [[String: Any]], truncated: Bool, visited: Int) = ([], false, 0)

  withAXPrime(pid: pid, enabled: primeAX, log: &primeLog) {
    if let res = resolveRootElement(pid: pid, windowID: wid, strict: strict) {
      resolved = res
      collected = collectNodes(
        root: res.0,
        winOrigin: res.1.origin,
        maxDepth: maxDepth,
        maxNodes: maxNodes,
        interactiveOnly: interactiveOnly
      )
      // Async Chromium tree build retry if primed and initially sparse
      if primeAX && collected.nodes.count <= 2 {
        for waitUs in [UInt32(50_000), UInt32(100_000)] {
          usleep(waitUs)
          collected = collectNodes(
            root: res.0,
            winOrigin: res.1.origin,
            maxDepth: maxDepth,
            maxNodes: maxNodes,
            interactiveOnly: interactiveOnly
          )
          if collected.nodes.count > 2 { break }
        }
      }
    }
  }

  guard let (_, winRect, resolvedWID) = resolved else {
    JSONOut.fail("window_not_found_strict: requested window_id \(wid ?? 0) for pid \(pid)")
  }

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
    "prime_requested": primeAX,
    "prime_status": primeLog,
    "truncated": collected.truncated,
    "visited_count": collected.visited,
    "node_count": collected.nodes.count,
    "interactive_only": interactiveOnly,
    "nodes": collected.nodes,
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
  let maxDepth = argValue(args, "--max-depth").flatMap { Int($0) } ?? 16
  let primeAX = args.contains("--prime-ax")
  let strict = args.contains("--strict")

  var regex: NSRegularExpression?
  if let pat = titlePattern, !pat.isEmpty {
    do {
      regex = try NSRegularExpression(pattern: pat, options: [.caseInsensitive])
    } catch {
      JSONOut.fail("invalid --title regex: \(error.localizedDescription)")
    }
  }

  var primeLog: [String: Int32] = [:]
  var resultPayload: [String: Any]? = nil
  var errMsg: String? = nil

  withAXPrime(pid: pid, enabled: primeAX, log: &primeLog) {
    guard let (root, winRect, resolvedWID) = resolveRootElement(pid: pid, windowID: wid, strict: strict) else {
      errMsg = "window_not_found_strict: requested window_id \(wid ?? 0) for pid \(pid)"
      return
    }
    let matches = findElements(
      root: root,
      roleFilter: roleFilter,
      titleRegex: regex,
      identifierFilter: identFilter,
      maxDepth: maxDepth
    )
    guard matchIndex >= 0 && matchIndex < matches.count else {
      errMsg = "no matching AX element (found \(matches.count))"
      return
    }
    let target = matches[matchIndex]
    let elemDesc = describeElement(target, winOrigin: winRect.origin)
    if (elemDesc["subrole"] as? String) == "AXSecureTextField" {
      errMsg = "policy_secure_field"
      return
    }
    var status: AXError = .success
    if actionName == "focus" {
      status = AXUIElementSetAttributeValue(target, kAXFocusedAttribute as CFString, kCFBooleanTrue)
    } else if actionName == "set-value" || actionName == "setValue" {
      guard let val = setValue else { errMsg = "--value required for set-value"; return }
      status = AXUIElementSetAttributeValue(target, kAXValueAttribute as CFString, val as CFTypeRef)
    } else if actionName == "replaceSelection" {
      guard let val = setValue else { errMsg = "--value required for replaceSelection"; return }
      status = AXUIElementSetAttributeValue(target, kAXSelectedTextAttribute as CFString, val as CFTypeRef)
    } else {
      let axAct = actionName == "press" ? "AXPress" : (actionName == "showMenu" ? "AXShowMenu" : actionName)
      status = AXUIElementPerformAction(target, axAct as CFString)
    }
    resultPayload = [
      "ok": status == .success,
      "ax_error": status.rawValue,
      "delivery_method": "ax",
      "dispatch_status": status == .success ? "accepted" : "rejected",
      "matched_count": matches.count,
      "performed": actionName,
      "window_id": resolvedWID as Any,
      "element": elemDesc,
    ]
  }
  if let err = errMsg { JSONOut.fail(err) }
  if var payload = resultPayload {
    payload["prime_status"] = primeLog
    JSONOut.printJSON(payload)
  }

case "som":
  guard let pidStr = argValue(args, "--pid"), let pid = pid_t(pidStr),
        let imgPath = argValue(args, "--image"),
        let outPath = argValue(args, "--out") else {
    JSONOut.fail("usage: yaya-ax som --pid <pid> [--window-id <wid>] --image <in.png> --out <out.png> [--width-pt W --height-pt H] [--ocr fast|accurate] [--prime-ax] [--no-ax] [--query regex]")
  }
  let wid = argValue(args, "--window-id").flatMap { UInt32($0) }
  let wPt = argValue(args, "--width-pt").flatMap { Double($0) }
  let hPt = argValue(args, "--height-pt").flatMap { Double($0) }
  let accurate = (argValue(args, "--ocr") ?? "fast") == "accurate"
  let primeAX = args.contains("--prime-ax")
  let noAX = args.contains("--no-ax")
  let queryPat = argValue(args, "--query")
  runSoM(pid: pid, wid: wid, imagePath: imgPath, outPath: outPath, widthPt: wPt, heightPt: hPt, accurate: accurate, primeAX: primeAX, noAX: noAX, queryPattern: queryPat)

case "input":
  guard let pidStr = argValue(args, "--pid"), let pid = pid_t(pidStr),
        let widStr = argValue(args, "--window-id"), let wid = UInt32(widStr),
        let op = argValue(args, "--op") else {
    JSONOut.fail("usage: yaya-ax input --pid <pid> --window-id <wid> --op <click|doubleClick|rightClick|drag|scroll|key|type> [--tier auto|window|focusAssisted|global] [--x X --y Y] [--to-x X2 --to-y Y2 --steps N] [--dx DX --dy DY] [--keycode K|--key name] [--text str] [--flags cmd,shift] [--foreground]")
  }
  let tier = argValue(args, "--tier") ?? "auto"
  let xOpt = argValue(args, "--x").flatMap { Double($0) }
  let yOpt = argValue(args, "--y").flatMap { Double($0) }
  let toXOpt = argValue(args, "--to-x").flatMap { Double($0) }
  let toYOpt = argValue(args, "--to-y").flatMap { Double($0) }
  let stepsOpt = argValue(args, "--steps").flatMap { Int($0) }
  let kcOpt = argValue(args, "--keycode").flatMap { Int($0) }
  let keyNameOpt = argValue(args, "--key")
  let textOpt = argValue(args, "--text")
  let dxOpt = argValue(args, "--dx").flatMap { Int32($0) }
  let dyOpt = argValue(args, "--dy").flatMap { Int32($0) }
  let flagsRaw = argValue(args, "--flags")
  let fg = args.contains("--foreground")
  let winX = argValue(args, "--win-x").flatMap { Double($0) }
  let winY = argValue(args, "--win-y").flatMap { Double($0) }
  let winW = argValue(args, "--win-w").flatMap { Double($0) }
  let winH = argValue(args, "--win-h").flatMap { Double($0) }
  runInput(pid: pid, wid: wid, op: op, tierReq: tier, xOpt: xOpt, yOpt: yOpt, toXOpt: toXOpt, toYOpt: toYOpt, stepsOpt: stepsOpt, keycodeOpt: kcOpt, keyNameOpt: keyNameOpt, textOpt: textOpt, dxOpt: dxOpt, dyOpt: dyOpt, flagsRaw: flagsRaw, foreground: fg, winX: winX, winY: winY, winW: winW, winH: winH)

case "capture":
  guard let pidStr = argValue(args, "--pid"), let pid = pid_t(pidStr),
        let widStr = argValue(args, "--window-id"), let wid = UInt32(widStr),
        let outPath = argValue(args, "--out") else {
    JSONOut.fail("usage: yaya-ax capture --pid <pid> --window-id <wid> --out <out.png>")
  }
  if #available(macOS 14.0, *) {
    do {
      let res = try await runSCKCapture(pid: pid, wid: wid, outPath: outPath)
      JSONOut.printJSON(res)
    } catch {
      let nsErr = error as NSError
      JSONOut.printJSON([
        "ok": false,
        "backend": "sck",
        "domain": nsErr.domain,
        "code": nsErr.code,
        "error": nsErr.localizedDescription,
      ])
      exit(70)
    }
  } else {
    JSONOut.printJSON(["ok": false, "fallback": "legacy", "reason": "sck_unavailable"])
    exit(69)
  }

case "diff-images":
  guard args.count >= 3 else {
    JSONOut.fail("usage: yaya-ax diff-images <before.png> <after.png> [--min-delta-pct 0.5] [--roi norm:x,y,w,h|px:x,y,w,h]")
  }
  let minDelta = argValue(args, "--min-delta-pct").flatMap { Double($0) } ?? 0.5
  let roiRaw = argValue(args, "--roi")
  runDiffImages(beforePath: args[1], afterPath: args[2], minDeltaPct: minDelta, roiRaw: roiRaw)

case "vdisplay":
  if args.contains("--probe") {
    JSONOut.printJSON(probeVirtualDisplayABI())
  } else {
    let serial = argValue(args, "--serial").flatMap { UInt32($0) } ?? 1001
    let width = argValue(args, "--width").flatMap { UInt32($0) } ?? 1280
    let height = argValue(args, "--height").flatMap { UInt32($0) } ?? 720
    let readyFile = argValue(args, "--ready-file")
    do {
      let (holder, dispID) = try createVirtualDisplay(serial: serial, width: width, height: height)
      let payload: [String: Any] = [
        "ok": true,
        "pid": getpid(),
        "display_id": dispID,
        "serial": serial,
        "width": width,
        "height": height,
      ]
      if let rf = readyFile, let data = try? JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys]) {
        try? data.write(to: URL(fileURLWithPath: rf))
      } else {
        JSONOut.printJSON(payload)
        fflush(stdout)
      }
      // Keep strong reference to `holder` alive until SIGTERM/SIGINT
      withExtendedLifetime(holder) {
        RunLoop.main.run()
      }
    } catch {
      JSONOut.printJSON([
        "ok": false,
        "supported": false,
        "reason": "vdisplay_creation_failed",
        "error": error.localizedDescription,
      ])
      exit(71)
    }
  }

default:
  JSONOut.fail("unknown command: \(cmd)")
}
