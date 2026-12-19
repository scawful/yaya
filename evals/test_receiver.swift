import AppKit
import CoreGraphics
import Foundation

class ProbeView: NSView {
  override var isFlipped: Bool { true }
  var events: [[String: Any]] = []

  func record(_ kind: String, event: NSEvent) {
    let pt = convert(event.locationInWindow, from: nil)
    events.append([
      "kind": kind,
      "window_number": event.windowNumber,
      "win_loc_x": round(Double(event.locationInWindow.x) * 10) / 10,
      "win_loc_y": round(Double(event.locationInWindow.y) * 10) / 10,
      "flipped_x": round(Double(pt.x) * 10) / 10,
      "flipped_y": round(Double(pt.y) * 10) / 10,
      "click_count": event.type == .leftMouseDown ? event.clickCount : 0,
      "shift": event.modifierFlags.contains(.shift),
      "chars": event.type == .keyDown ? (event.characters ?? "") : "",
      "key_code": event.type == .keyDown ? Int(event.keyCode) : -1,
      "delta_x": event.type == .scrollWheel ? round(Double(event.scrollingDeltaX) * 10) / 10 : 0.0,
      "delta_y": event.type == .scrollWheel ? round(Double(event.scrollingDeltaY) * 10) / 10 : 0.0,
    ])
    if let data = try? JSONSerialization.data(withJSONObject: ["events": events]) {
      try? data.write(to: URL(fileURLWithPath: outPath), options: .atomic)
    }
  }

  override var acceptsFirstResponder: Bool { true }
  override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
  override func mouseDragged(with event: NSEvent) { record("mouseDragged", event: event) }
  override func mouseDown(with event: NSEvent) { record("mouseDown", event: event) }
  override func mouseUp(with event: NSEvent) { record("mouseUp", event: event) }
  override func rightMouseDown(with event: NSEvent) { record("rightMouseDown", event: event) }
  override func keyDown(with event: NSEvent) { record("keyDown", event: event) }
  override func scrollWheel(with event: NSEvent) { record("scrollWheel", event: event) }

  override func draw(_ dirtyRect: NSRect) {
    NSColor(calibratedRed: 0.12, green: 0.13, blue: 0.18, alpha: 1.0).setFill()
    dirtyRect.fill()
    // Known OCR landmarks at deterministic top-left coordinates
    let attrs: [NSAttributedString.Key: Any] = [
      .font: NSFont.monospacedSystemFont(ofSize: 20, weight: .bold),
      .foregroundColor: NSColor.white,
    ]
    NSString(string: "ALPHA_BTN").draw(at: NSPoint(x: 40, y: 40), withAttributes: attrs)
    NSString(string: "BETA_TARGET").draw(at: NSPoint(x: 240, y: 220), withAttributes: attrs)
  }
}

let args = Array(CommandLine.arguments.dropFirst())
func argVal(_ flag: String) -> String? {
  guard let i = args.firstIndex(of: flag), i + 1 < args.count else { return nil }
  return args[i + 1]
}
let readyPath = argVal("--ready") ?? "/tmp/yaya_receiver_ready.json"
let outPath = argVal("--out") ?? "/tmp/yaya_receiver_events.json"
let duration = argVal("--duration").flatMap { Double($0) } ?? 3.5

let app = NSApplication.shared
app.setActivationPolicy(.prohibited)

let winRect = NSRect(x: 80, y: 80, width: 480, height: 320)
class ProbePanel: NSPanel {
  override var canBecomeKey: Bool { false }
}
let panel = ProbePanel(
  contentRect: winRect,
  styleMask: [.borderless, .nonactivatingPanel],
  backing: .buffered,
  defer: false
)
panel.isOpaque = true
panel.level = .normal
panel.collectionBehavior = [.transient, .ignoresCycle]
let view = ProbeView(frame: NSRect(origin: .zero, size: winRect.size))
panel.contentView = view
panel.makeFirstResponder(view)
// A non-key panel has no normal key responder chain. Observe incoming
// process-local key events before AppKit discards them, keeping the actual
// event window number so the evaluator can reject misdirected input.
let keyMonitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { event in
  view.record("keyDown", event: event)
  return nil
}
panel.orderBack(nil)

let screenH = NSScreen.screens.first?.frame.height ?? 950.0
let topLeftY = screenH - winRect.origin.y - winRect.size.height
let ready: [String: Any] = [
  "pid": getpid(),
  "window_id": panel.windowNumber,
  "frame": ["x": winRect.origin.x, "y": topLeftY, "w": winRect.size.width, "h": winRect.size.height],
]
if let data = try? JSONSerialization.data(withJSONObject: ready, options: [.sortedKeys]) {
  try? data.write(to: URL(fileURLWithPath: readyPath), options: .atomic)
}

DispatchQueue.main.asyncAfter(deadline: .now() + duration) {
  if let data = try? JSONSerialization.data(withJSONObject: ["events": view.events], options: [.prettyPrinted, .sortedKeys]) {
    try? data.write(to: URL(fileURLWithPath: outPath))
  }
  app.terminate(nil)
}

app.run()
