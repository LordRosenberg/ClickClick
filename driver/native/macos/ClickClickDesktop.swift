import AppKit
import ApplicationServices
import CoreGraphics
import CoreImage
import CoreMedia
import CoreVideo
import Darwin
import Foundation
import ImageIO
import ScreenCaptureKit
import UniformTypeIdentifiers

private enum HelperError: String, Error {
    case invalidRequest = "invalid_request"
    case capturePermission = "capture_permission"
    case inputPermission = "input_permission"
    case windowChanged = "window_changed"
    case targetObscured = "target_obscured"
    case userInputHeld = "user_input_held"
    case captureUnavailable = "capture_unavailable"
    case unsupportedAction = "unsupported_action"
    case editableFocusRequired = "editable_focus_required"
    case dispatchInterrupted = "dispatch_interrupted"
}

private struct WindowIdentity: Codable {
    let appID: String
    let pid: Int32
    let windowID: String
    let bounds: [Double]
    let title: String
    let processInstance: String
    let ownerWindowID: String?

    enum CodingKeys: String, CodingKey {
        case appID = "app_id"
        case pid, bounds, title
        case windowID = "window_id"
        case processInstance = "process_instance"
        case ownerWindowID = "owner_window_id"
    }

    func matches(_ other: WindowIdentity) -> Bool {
        appID == other.appID && pid == other.pid && windowID == other.windowID
            && bounds == other.bounds && processInstance == other.processInstance
            && ownerWindowID == other.ownerWindowID
    }
}

private struct WindowRecord {
    let id: CGWindowID
    let pid: pid_t
    let rect: CGRect
    let layer: Int
    let title: String
}

private struct Foreground {
    let identity: WindowIdentity
    let window: WindowRecord
    let windows: [WindowRecord]
    let display: DisplayGeometry
}

private struct DesktopAction: Decodable {
    let type: String
    let x: Double?
    let y: Double?
    let x2: Double?
    let y2: Double?
    let waypoints: [[Double]]?
    let direction: String?
    let scrollSteps: Int?
    let durationMS: Int?
    let holdBeforeMove: Bool?
    let text: String?
    let key: String?
    let modifiers: [String]?

    enum CodingKeys: String, CodingKey {
        case type, x, y, x2, y2, direction, text, key, modifiers, waypoints
        case durationMS = "duration_ms"
        case scrollSteps = "scroll_steps"
        case holdBeforeMove = "hold_before_move"
    }
}

private struct Request: Decodable {
    let window: WindowIdentity?
    let action: DesktopAction?
}

private let editableRoles: Set<String> = ["AXTextField", "AXTextArea", "AXSearchField", "AXSecureTextField"]
private let actionRoles: Set<String> = [
    "AXButton", "AXCheckBox", "AXRadioButton", "AXLink", "AXPopUpButton",
    "AXMenuButton", "AXMenuItem", "AXDisclosureTriangle", "AXTab",
]

private func rectArray(_ rect: CGRect) -> [Double] {
    [Double(rect.minX), Double(rect.minY), Double(rect.maxX), Double(rect.maxY)]
}

private func validRect(_ rect: CGRect) -> Bool {
    rectArray(rect).allSatisfy(\.isFinite) && rect.width > 0 && rect.height > 0
}

private func sameRect(_ lhs: CGRect, _ rhs: CGRect) -> Bool {
    zip(rectArray(lhs), rectArray(rhs)).allSatisfy { abs($0.0 - $0.1) <= 1 }
}

private func visibleWindows() -> [WindowRecord] {
    guard let rows = CGWindowListCopyWindowInfo(
        [.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID
    ) as? [[String: Any]] else { return [] }
    return rows.compactMap { row in
        guard let id = row[kCGWindowNumber as String] as? NSNumber,
              let pid = row[kCGWindowOwnerPID as String] as? NSNumber,
              let layer = row[kCGWindowLayer as String] as? NSNumber,
              let bounds = row[kCGWindowBounds as String] as? [String: Any],
              let rect = CGRect(dictionaryRepresentation: bounds as CFDictionary),
              validRect(rect), (row[kCGWindowAlpha as String] as? NSNumber)?.doubleValue != 0 else {
            return nil
        }
        return WindowRecord(
            id: id.uint32Value, pid: pid.int32Value, rect: rect, layer: layer.intValue,
            title: String((row[kCGWindowName as String] as? String ?? "").prefix(256))
        )
    }
}

private struct DisplayGeometry: Equatable {
    let id: CGDirectDisplayID
    let bounds: CGRect
    let pixelWidth: Int
    let pixelHeight: Int
    let rotation: Double
}

private func containingDisplay(_ rect: CGRect) -> DisplayGeometry? {
    var count: UInt32 = 0
    guard CGGetActiveDisplayList(0, nil, &count) == .success, count > 0 else { return nil }
    var displays = [CGDirectDisplayID](repeating: 0, count: Int(count))
    guard CGGetActiveDisplayList(count, &displays, &count) == .success,
          let display = displays.prefix(Int(count)).first(where: { CGDisplayBounds($0).contains(rect) })
    else { return nil }
    return DisplayGeometry(
        id: display, bounds: CGDisplayBounds(display), pixelWidth: CGDisplayPixelsWide(display),
        pixelHeight: CGDisplayPixelsHigh(display), rotation: CGDisplayRotation(display)
    )
}

private final class AXReader {
    private let deadline: TimeInterval
    private var remainingNodes = 160
    private var truncated = false

    init(seconds: TimeInterval = 0.60) {
        deadline = ProcessInfo.processInfo.systemUptime + seconds
        AXUIElementSetMessagingTimeout(AXUIElementCreateSystemWide(), 0.08)
    }

    private var expired: Bool { ProcessInfo.processInfo.systemUptime >= deadline }
    var complete: Bool { !truncated && !expired }

    func attribute(_ element: AXUIElement, _ key: String) -> CFTypeRef? {
        guard !expired else { return nil }
        var value: CFTypeRef?
        let status = AXUIElementCopyAttributeValue(element, key as CFString, &value)
        if status == .cannotComplete || status == .invalidUIElement { truncated = true }
        return status == .success ? value : nil
    }

    func element(_ owner: AXUIElement, _ key: String) -> AXUIElement? {
        guard let value = attribute(owner, key), CFGetTypeID(value) == AXUIElementGetTypeID() else {
            return nil
        }
        return value as! AXUIElement
    }

    func rect(_ element: AXUIElement) -> CGRect? {
        guard let position = attribute(element, kAXPositionAttribute),
              let size = attribute(element, kAXSizeAttribute),
              CFGetTypeID(position) == AXValueGetTypeID(), CFGetTypeID(size) == AXValueGetTypeID()
        else { return nil }
        var origin = CGPoint.zero
        var dimensions = CGSize.zero
        guard AXValueGetValue(position as! AXValue, .cgPoint, &origin),
              AXValueGetValue(size as! AXValue, .cgSize, &dimensions)
        else { return nil }
        let rect = CGRect(origin: origin, size: dimensions)
        return validRect(rect) ? rect : nil
    }

    private func children(_ element: AXUIElement) -> [AXUIElement] {
        guard !expired else { return [] }
        let attribute = kAXChildrenAttribute as CFString
        var count: CFIndex = 0
        let status = AXUIElementGetAttributeValueCount(element, attribute, &count)
        if status == .attributeUnsupported || status == .noValue { return [] }
        guard status == .success, count >= 0, count <= remainingNodes else {
            truncated = true
            return []
        }
        if count == 0 || expired { return [] }
        var values: CFArray?
        guard AXUIElementCopyAttributeValues(element, attribute, 0, count, &values) == .success,
              let children = values as? [AXUIElement], children.count == count else {
            truncated = true
            return []
        }
        return children
    }

    func nodes(_ element: AXUIElement, inside window: CGRect, depth: Int = 0) -> [[String: Any]] {
        guard !truncated, !expired, remainingNodes > 0, depth < 13 else {
            truncated = true
            return []
        }
        remainingNodes -= 1
        let frame = rect(element)
        if let frame, !window.intersects(frame) { return [] }
        let role = attribute(element, kAXRoleAttribute) as? String ?? "AXUnknown"
        let subrole = attribute(element, kAXSubroleAttribute) as? String ?? ""
        let password = role == "AXSecureTextField" || subrole == "AXSecureTextField"
        // Values from editable controls stay out of the tree, including secure fields.
        let title = password ? "" : (attribute(element, kAXTitleAttribute) as? String ?? "")
        let text = role == "AXStaticText" && !password
            ? (attribute(element, kAXValueAttribute) as? String ?? title) : title
        let desc = password ? "" : (attribute(element, kAXDescriptionAttribute) as? String ?? "")
        let enabled = attribute(element, kAXEnabledAttribute) as? Bool
        let focused = attribute(element, kAXFocusedAttribute) as? Bool
        let nested = children(element).flatMap { nodes($0, inside: window, depth: depth + 1) }
        guard let frame else { return nested }
        let visibleFrame = frame.intersection(window)
        guard validRect(visibleFrame) else { return nested }
        var node: [String: Any] = [
            "class": role, "bounds": rectArray(visibleFrame), "visible": true,
            "text": String(text.prefix(320)), "contentDescription": String(desc.prefix(320)),
            "password": password, "editable": editableRoles.contains(role) || password,
            "clickable": actionRoles.contains(role), "children": nested,
        ]
        if let enabled { node["enabled"] = enabled }
        if let focused { node["focused"] = focused }
        return [node]
    }
}

@MainActor private func foreground() -> Foreground? {
    guard let app = NSWorkspace.shared.frontmostApplication, let launched = app.launchDate,
          app.processIdentifier > 0, !app.isTerminated,
          app.bundleIdentifier != "com.apple.loginwindow",
          app.bundleIdentifier != "com.apple.ScreenSaver.Engine" else { return nil }
    let windows = visibleWindows()
    let candidates = windows.filter {
        $0.pid == app.processIdentifier && $0.layer == 0 && $0.rect.width >= 24 && $0.rect.height >= 24
    }
    let reader = AXReader(seconds: 0.24)
    let focused = AXIsProcessTrusted()
        ? reader.element(AXUIElementCreateApplication(app.processIdentifier), kAXFocusedWindowAttribute)
        : nil
    let geometry = focused.flatMap(reader.rect)
    let matching = geometry.map { target in candidates.filter { sameRect($0.rect, target) } } ?? candidates
    guard matching.count == 1, let window = matching.first,
          let display = containingDisplay(window.rect) else { return nil }
    var ownerWindowID: String?
    var ancestor = focused
    for _ in 0..<8 {
        guard let current = ancestor,
              let parent = reader.element(current, kAXParentAttribute) else { break }
        ancestor = parent
        guard reader.attribute(parent, kAXRoleAttribute) as? String == "AXWindow",
              let rect = reader.rect(parent) else { continue }
        let owners = candidates.filter { $0.id != window.id && sameRect($0.rect, rect) }
        if owners.count == 1, let owner = owners.first { ownerWindowID = String(owner.id) }
    }
    let identity = WindowIdentity(
        appID: app.bundleIdentifier ?? "pid:\(app.processIdentifier)", pid: app.processIdentifier,
        windowID: String(window.id), bounds: rectArray(window.rect), title: window.title,
        processInstance: String(launched.timeIntervalSinceReferenceDate),
        ownerWindowID: ownerWindowID
    )
    return Foreground(identity: identity, window: window, windows: windows, display: display)
}

@MainActor private func checkedForeground(
    _ expected: WindowIdentity, onDisplay expectedDisplay: DisplayGeometry? = nil
) throws -> Foreground {
    guard let current = foreground(), expected.matches(current.identity),
          expectedDisplay == nil || expectedDisplay == current.display else {
        throw HelperError.windowChanged
    }
    return current
}

@MainActor private func captureTarget(
    _ expected: WindowIdentity, nativeResolution: Bool = false
) async throws -> (SCContentFilter, SCStreamConfiguration, DisplayGeometry) {
    guard CGPreflightScreenCaptureAccess() else { throw HelperError.capturePermission }
    let current = try checkedForeground(expected)
    let window = current.window
    do {
        let content = try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true)
        guard let selected = content.windows.first(where: {
            $0.windowID == window.id && $0.owningApplication?.processID == window.pid
        }), sameRect(selected.frame, window.rect) else { throw HelperError.windowChanged }
        let filter = SCContentFilter(desktopIndependentWindow: selected)
        let size = filter.contentRect.size
        guard abs(size.width - window.rect.width) <= 1, abs(size.height - window.rect.height) <= 1,
              filter.pointPixelScale.isFinite, filter.pointPixelScale > 0
        else { throw HelperError.captureUnavailable }
        let area = Double(size.width * size.height)
        let nativeScale = Double(filter.pointPixelScale)
        guard !nativeResolution || area * nativeScale * nativeScale <= 16_777_216 else {
            throw HelperError.captureUnavailable
        }
        let scale = nativeResolution ? nativeScale : min(nativeScale, sqrt(4_000_000 / area))
        let configuration = SCStreamConfiguration()
        configuration.width = max(1, Int((Double(size.width) * scale).rounded(.down)))
        configuration.height = max(1, Int((Double(size.height) * scale).rounded(.down)))
        configuration.showsCursor = false
        configuration.scalesToFit = true
        configuration.ignoreShadowsSingleWindow = true
        return (filter, configuration, current.display)
    } catch let error as HelperError {
        throw error
    } catch {
        throw HelperError.captureUnavailable
    }
}

@MainActor private func capture(_ expected: WindowIdentity, nativeResolution: Bool) async throws -> String {
    let (filter, configuration, display) = try await captureTarget(expected, nativeResolution: nativeResolution)
    let image: CGImage
    do {
        image = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: configuration)
        guard image.width == configuration.width, image.height == configuration.height else {
            throw HelperError.captureUnavailable
        }
    } catch let error as HelperError {
        throw error
    } catch {
        throw HelperError.captureUnavailable
    }
    _ = try checkedForeground(expected, onDisplay: display)
    return try encodePNG(image).base64EncodedString()
}

private func encodePNG(_ image: CGImage) throws -> Data {
    let data = NSMutableData()
    guard let png = CGImageDestinationCreateWithData(data as CFMutableData, UTType.png.identifier as CFString, 1, nil)
    else { throw HelperError.captureUnavailable }
    CGImageDestinationAddImage(png, image, nil)
    guard CGImageDestinationFinalize(png), data.length <= 16 * 1024 * 1024 else {
        throw HelperError.captureUnavailable
    }
    return data as Data
}

// The capture queue retains at most the current surface and one pending surface.
// A slow encoder can drop a frame without admitting stale or unrelated pixels.
private struct WindowStreamFrame: @unchecked Sendable {
    let pixels: CVPixelBuffer
    let contentRect: CGRect
    let contentScale: CGFloat
    let scaleFactor: CGFloat
    let displayedAt: UInt64
}

private final class WindowStreamOutput: NSObject, SCStreamOutput, SCStreamDelegate {
    let continuation: AsyncThrowingStream<WindowStreamFrame, Error>.Continuation

    init(_ continuation: AsyncThrowingStream<WindowStreamFrame, Error>.Continuation) {
        self.continuation = continuation
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        continuation.finish(throwing: HelperError.captureUnavailable)
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sample: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .screen, CMSampleBufferIsValid(sample),
              let attachments = CMSampleBufferGetSampleAttachmentsArray(sample, createIfNecessary: false)
                as? [[SCStreamFrameInfo: Any]],
              let metadata = attachments.first,
              let status = metadata[.status] as? Int, SCFrameStatus(rawValue: status) == .complete,
              let pixels = sample.imageBuffer,
              let contentRectData = metadata[.contentRect] as? [String: Any],
              let contentRect = CGRect(dictionaryRepresentation: contentRectData as CFDictionary),
              validRect(contentRect),
              let contentScale = metadata[.contentScale] as? CGFloat, contentScale.isFinite, contentScale > 0,
              let scaleFactor = metadata[.scaleFactor] as? CGFloat, scaleFactor.isFinite, scaleFactor > 0,
              let displayedAt = metadata[.displayTime] as? UInt64, displayedAt > 0
        else { return }
        continuation.yield(WindowStreamFrame(
            pixels: pixels, contentRect: contentRect, contentScale: contentScale,
            scaleFactor: scaleFactor, displayedAt: displayedAt
        ))
    }
}

private func streamImage(
    _ frame: WindowStreamFrame, size: CGSize, target: CGRect, context: CIContext
) throws -> CGImage {
    // ScreenCaptureKit reports the content rect in surface points. Convert
    // to surface pixels, then verify the frame contains the full window.
    // Core Image uses a lower-left Y origin.
    let pointToPixel = frame.contentScale * frame.scaleFactor
    let rect = frame.contentRect.applying(CGAffineTransform(scaleX: frame.scaleFactor, y: frame.scaleFactor))
    guard abs(rect.width - target.width * pointToPixel) <= 2,
          abs(rect.height - target.height * pointToPixel) <= 2 else {
        throw HelperError.windowChanged
    }
    let image = CIImage(cvPixelBuffer: frame.pixels)
    let crop = CGRect(x: rect.minX, y: image.extent.height - rect.maxY, width: rect.width, height: rect.height)
    guard image.extent.contains(crop) else { throw HelperError.captureUnavailable }
    let translated = image.cropped(to: crop).transformed(by: CGAffineTransform(
        translationX: -crop.minX, y: -crop.minY
    ))
    let fitted = translated.transformed(by: CGAffineTransform(scaleX: size.width / crop.width,
                                                               y: size.height / crop.height))
    guard let result = context.createCGImage(fitted, from: CGRect(origin: .zero, size: size))
    else { throw HelperError.captureUnavailable }
    return result
}

@MainActor private func streamFrames(_ expected: WindowIdentity) async throws {
    let (filter, configuration, display) = try await captureTarget(expected)
    configuration.minimumFrameInterval = CMTime(value: 1, timescale: 6)
    configuration.queueDepth = 3
    configuration.pixelFormat = kCVPixelFormatType_32BGRA
    configuration.capturesAudio = false
    let (frames, continuation) = AsyncThrowingStream<WindowStreamFrame, Error>.makeStream(
        bufferingPolicy: .bufferingNewest(1)
    )
    let output = WindowStreamOutput(continuation)
    let stream = SCStream(filter: filter, configuration: configuration, delegate: output)
    defer { try? stream.removeStreamOutput(output, type: .screen) }
    let queue = DispatchQueue(label: "com.clickclick.desktop.capture")
    let context = CIContext(options: [.cacheIntermediates: false])
    let size = CGSize(width: CGFloat(configuration.width), height: CGFloat(configuration.height))
    var timebase = mach_timebase_info_data_t()
    guard mach_timebase_info(&timebase) == KERN_SUCCESS, timebase.denom > 0
    else { throw HelperError.captureUnavailable }
    let secondsPerTick = Double(timebase.numer) / Double(timebase.denom) / 1_000_000_000
    _ = try checkedForeground(expected, onDisplay: display)
    var lastTicks = mach_absolute_time()
    do {
        try stream.addStreamOutput(output, type: .screen, sampleHandlerQueue: queue)
        try await stream.startCapture()
    } catch {
        throw HelperError.captureUnavailable
    }
    do {
        for try await frame in frames {
            guard frame.displayedAt > lastTicks, frame.displayedAt <= mach_absolute_time() else { continue }
            let current = try checkedForeground(expected, onDisplay: display)
            let png = try encodePNG(streamImage(frame, size: size, target: current.window.rect, context: context))
            _ = try checkedForeground(expected, onDisplay: display)
            lastTicks = frame.displayedAt
            let timestamp = Double(lastTicks) * secondsPerTick
            // Length framing avoids a base64 copy and keeps pipe parsing bounded.
            let pipe = FileHandle.standardOutput
            pipe.write(Data("F \(png.count) \(timestamp)\n".utf8))
            pipe.write(png)
        }
    } catch {
        try? await stream.stopCapture()
        throw error
    }
    try? await stream.stopCapture()
}

@MainActor private func tree(_ expected: WindowIdentity) throws -> [[String: Any]]? {
    let window = try checkedForeground(expected).window
    guard AXIsProcessTrusted() else { return nil }
    let reader = AXReader()
    guard let focused = reader.element(AXUIElementCreateApplication(window.pid), kAXFocusedWindowAttribute),
          let rect = reader.rect(focused), sameRect(rect, window.rect) else { return nil }
    let nodes = reader.nodes(focused, inside: window.rect)
    guard reader.complete else { return nil }
    _ = try checkedForeground(expected)
    return nodes.isEmpty ? nil : nodes
}

private func inputPoint(_ x: Double?, _ y: Double?, in window: Foreground) throws -> CGPoint {
    guard let x, let y, x.isFinite, y.isFinite else { throw HelperError.invalidRequest }
    let point = CGPoint(x: CGFloat(x), y: CGFloat(y))
    let rect = window.window.rect
    guard point.x >= rect.minX, point.x < rect.maxX, point.y >= rect.minY, point.y < rect.maxY else {
        throw HelperError.invalidRequest
    }
    guard let front = window.windows.first(where: { $0.rect.contains(point) }),
          front.id == window.window.id
    else { throw HelperError.targetObscured }
    return point
}

private func mouse(
    _ kind: CGEventType, _ point: CGPoint, count: Int64 = 1, button: CGMouseButton = .left
) throws -> CGEvent {
    guard let event = CGEvent(mouseEventSource: nil, mouseType: kind, mouseCursorPosition: point, mouseButton: button)
    else { throw HelperError.unsupportedAction }
    event.setIntegerValueField(.mouseEventClickState, value: count)
    event.flags = []
    return event
}

private func key(_ code: CGKeyCode, down: Bool) throws -> CGEvent {
    guard let event = CGEvent(keyboardEventSource: nil, virtualKey: code, keyDown: down) else {
        throw HelperError.unsupportedAction
    }
    event.flags = []
    return event
}

private func focusedField(_ window: WindowRecord) throws -> AXUIElement {
    let reader = AXReader(seconds: 0.26)
    guard let field = reader.element(AXUIElementCreateApplication(window.pid), kAXFocusedUIElementAttribute),
          let role = reader.attribute(field, kAXRoleAttribute) as? String, editableRoles.contains(role)
    else { throw HelperError.unsupportedAction }
    var focusPID: pid_t = 0
    guard AXUIElementGetPid(field, &focusPID) == .success, focusPID == window.pid
    else { throw HelperError.windowChanged }
    if let owner = reader.element(field, kAXWindowAttribute), let rect = reader.rect(owner),
       !sameRect(rect, window.rect) { throw HelperError.windowChanged }
    return field
}

private func isLiteralText(_ text: String, allowLineBreaksAndTabs: Bool) -> Bool {
    guard !text.isEmpty, text.utf16.count <= 4096 else { return false }
    let checked = allowLineBreaksAndTabs ? text.replacingOccurrences(of: "\r\n", with: "\n") : text
    return !checked.unicodeScalars.contains {
        if allowLineBreaksAndTabs && ($0.value == 9 || $0.value == 10) { return false }
        return $0.value < 32 || (127...159).contains($0.value)
    }
}

private func typeEvents(_ text: String) throws -> [CGEvent] {
    guard isLiteralText(text, allowLineBreaksAndTabs: false) else { throw HelperError.invalidRequest }
    return try text.flatMap { character -> [CGEvent] in
        let units = Array(String(character).utf16)
        guard units.count <= 20 else { throw HelperError.unsupportedAction }
        let down = try key(0, down: true)
        let up = try key(0, down: false)
        units.withUnsafeBufferPointer { buffer in
            down.keyboardSetUnicodeString(stringLength: buffer.count, unicodeString: buffer.baseAddress!)
        }
        return [down, up]
    }
}

private func verifiedEditableField(_ window: Foreground, reader: AXReader) throws -> AXUIElement {
    guard let field = try? focusedField(window.window),
          let role = reader.attribute(field, kAXRoleAttribute) as? String, role != "AXSecureTextField",
          reader.attribute(field, kAXSubroleAttribute) as? String != "AXSecureTextField",
          reader.attribute(field, kAXEnabledAttribute) as? Bool == true,
          let owner = reader.element(field, kAXWindowAttribute), let rect = reader.rect(owner),
          let focusedWindow = reader.element(AXUIElementCreateApplication(window.window.pid), kAXFocusedWindowAttribute),
          CFEqual(owner, focusedWindow), sameRect(rect, window.window.rect)
    else { throw HelperError.editableFocusRequired }
    return field
}

private func settableAttribute(_ attribute: String, in field: AXUIElement) -> Bool {
    var settable: DarwinBoolean = false
    return AXUIElementIsAttributeSettable(field, attribute as CFString, &settable) == .success && settable.boolValue
}

@MainActor private func replaceText(_ text: String, in window: Foreground) throws {
    guard isLiteralText(text, allowLineBreaksAndTabs: true) else { throw HelperError.invalidRequest }
    let reader = AXReader(seconds: 0.30)
    let field = try verifiedEditableField(window, reader: reader)
    guard settableAttribute(kAXValueAttribute, in: field), reader.attribute(field, kAXValueAttribute) is String
    else { throw HelperError.editableFocusRequired }
    let current = try checkedForeground(window.identity)
    guard try CFEqual(field, focusedField(current.window)) else { throw HelperError.windowChanged }
    try checkUserInput()
    do {
        guard AXUIElementSetAttributeValue(field, kAXValueAttribute as CFString, text as CFString) == .success
        else { throw HelperError.dispatchInterrupted }
        let updated = try checkedForeground(window.identity)
        guard try CFEqual(field, focusedField(updated.window)),
              let actual = AXReader(seconds: 0.26).attribute(field, kAXValueAttribute) as? String,
              actual.utf16.elementsEqual(text.utf16)
        else { throw HelperError.dispatchInterrupted }
    } catch {
        throw HelperError.dispatchInterrupted
    }
}

private func selectedTextRange(_ field: AXUIElement, reader: AXReader, textLength: Int) -> Range<Int>? {
    guard let selected = reader.attribute(field, kAXSelectedTextRangeAttribute),
          CFGetTypeID(selected) == AXValueGetTypeID() else { return nil }
    var range = CFRange(location: 0, length: 0)
    guard AXValueGetValue(selected as! AXValue, .cfRange, &range),
          range.location >= 0, range.location <= textLength,
          range.length >= 0, range.length <= textLength - range.location
    else { return nil }
    return range.location..<(range.location + range.length)
}

@MainActor private func insertLiteralText(_ text: String, in window: Foreground) throws {
    guard isLiteralText(text, allowLineBreaksAndTabs: true) else { throw HelperError.invalidRequest }
    let reader = AXReader(seconds: 0.30)
    let field = try verifiedEditableField(window, reader: reader)
    guard settableAttribute(kAXSelectedTextAttribute, in: field),
          let oldText = reader.attribute(field, kAXValueAttribute) as? String,
          oldText.utf16.count <= 32_768,
          let range = selectedTextRange(field, reader: reader, textLength: oldText.utf16.count)
    else { throw HelperError.editableFocusRequired }
    let current = try checkedForeground(window.identity)
    let beforeDispatch = AXReader(seconds: 0.22)
    guard try CFEqual(field, focusedField(current.window)),
          let unchanged = beforeDispatch.attribute(field, kAXValueAttribute) as? String,
          unchanged.utf16.elementsEqual(oldText.utf16),
          selectedTextRange(field, reader: beforeDispatch, textLength: oldText.utf16.count) == range
    else { throw HelperError.windowChanged }
    var expected = Array(oldText.utf16)
    expected.replaceSubrange(range, with: text.utf16)
    try checkUserInput()
    do {
        guard AXUIElementSetAttributeValue(field, kAXSelectedTextAttribute as CFString, text as CFString) == .success
        else { throw HelperError.dispatchInterrupted }
        let updated = try checkedForeground(window.identity)
        guard try CFEqual(field, focusedField(updated.window)),
              let actual = AXReader(seconds: 0.22).attribute(field, kAXValueAttribute) as? String,
              actual.utf16.elementsEqual(expected)
        else { throw HelperError.dispatchInterrupted }
    } catch {
        throw HelperError.dispatchInterrupted
    }
}

private func keyEvents(_ action: DesktopAction) throws -> (CGEvent, CGEvent) {
    let codes: [String: CGKeyCode] = [
        "enter": 36, "delete": 51, "escape": 53, "tab": 48, "left": 123, "right": 124,
        "up": 126, "down": 125, "home": 115, "end": 119, "page_up": 116, "page_down": 121,
    ]
    let edit: [String: CGKeyCode] = ["a": 0, "c": 8, "d": 2, "f": 3, "s": 1, "v": 9, "x": 7, "z": 6]
    let shifted: Set<String> = ["tab", "left", "right", "up", "down", "home", "end"]
    guard let name = action.key else { throw HelperError.unsupportedAction }
    let modifiers = action.modifiers ?? []
    let ordered = ["ctrl", "shift", "alt", "meta"].filter { modifiers.contains($0) }
    guard ordered.count == modifiers.count else { throw HelperError.unsupportedAction }
    let chord = ordered.joined(separator: "+")
    let flags: CGEventFlags
    let code: CGKeyCode?
    switch chord {
    case "": flags = []; code = codes[name]
    case "meta": flags = .maskCommand; code = edit[name]
    case "shift" where shifted.contains(name): flags = .maskShift; code = codes[name]
    case "shift+meta" where name == "z": flags = [.maskCommand, .maskShift]; code = edit[name]
    default: throw HelperError.unsupportedAction
    }
    guard let code else { throw HelperError.unsupportedAction }
    let down = try key(code, down: true)
    let up = try key(code, down: false)
    down.flags = flags
    up.flags = flags
    return (down, up)
}

@MainActor private func perform(_ action: DesktopAction, expected: WindowIdentity) throws {
    guard AXIsProcessTrusted() else { throw HelperError.inputPermission }
    let window = try checkedForeground(expected)
    switch action.type {
    case "tap", "tap_xy", "double_tap", "right_click", "hover":
        let point = try inputPoint(action.x, action.y, in: window)
        let count: Int64 = action.type == "double_tap" ? 2 : 1
        let right = action.type == "right_click"
        let button: CGMouseButton = right ? .right : .left
        let events: [CGEvent]
        if action.type == "hover" {
            events = [try mouse(.mouseMoved, point)]
        } else {
            events = try (1...count).flatMap { index in
                [try mouse(right ? .rightMouseDown : .leftMouseDown, point, count: index, button: button),
                 try mouse(right ? .rightMouseUp : .leftMouseUp, point, count: index, button: button)]
            }
        }
        if let modifiers = action.modifiers {
            guard action.type == "tap_xy", modifiers == ["shift"] || modifiers == ["meta"] else {
                throw HelperError.unsupportedAction
            }
            let flags: CGEventFlags = modifiers == ["shift"] ? .maskShift : .maskCommand
            events.forEach { $0.flags = flags }
        }
        _ = try inputPoint(action.x, action.y, in: checkedForeground(expected))
        try checkUserInput()
        events.forEach { $0.post(tap: .cghidEventTap) }
    case "scroll":
        let point = try inputPoint(action.x, action.y, in: window)
        let steps = action.scrollSteps ?? 1
        guard (1...12).contains(steps) else { throw HelperError.invalidRequest }
        let direction: (Int32, Int32)
        switch action.direction {
        case "up": direction = (320, 0)
        case "down": direction = (-320, 0)
        case "left": direction = (0, 320)
        case "right": direction = (0, -320)
        default: throw HelperError.invalidRequest
        }
        guard let event = CGEvent(
            scrollWheelEvent2Source: nil, units: .pixel, wheelCount: 2,
            wheel1: direction.0 * Int32(steps), wheel2: direction.1 * Int32(steps), wheel3: 0
        ) else { throw HelperError.unsupportedAction }
        event.location = point
        event.flags = []
        let move = try mouse(.mouseMoved, point)
        _ = try inputPoint(action.x, action.y, in: checkedForeground(expected))
        try checkUserInput()
        move.post(tap: .cghidEventTap)
        event.post(tap: .cghidEventTap)
    case "drag":
        let start = try inputPoint(action.x, action.y, in: window)
        let end = try inputPoint(action.x2, action.y2, in: window)
        let duration = action.durationMS ?? 350
        guard (0...1500).contains(duration), action.holdBeforeMove != true else {
            throw HelperError.unsupportedAction
        }
        let points: [CGPoint]
        if let waypoints = action.waypoints {
            guard (1...14).contains(waypoints.count) else { throw HelperError.unsupportedAction }
            points = try waypoints.map { pair in
                guard pair.count == 2 else { throw HelperError.unsupportedAction }
                return try inputPoint(pair[0], pair[1], in: window)
            } + [end]
        } else {
            points = try (1...10).map { index in
                let fraction = CGFloat(index) / 10
                return try inputPoint(
                    Double(start.x + (end.x - start.x) * fraction),
                    Double(start.y + (end.y - start.y) * fraction), in: window
                )
            }
        }
        let down = try mouse(.leftMouseDown, start)
        let moves = try points.map { try mouse(.leftMouseDragged, $0) }
        let release = try mouse(.leftMouseUp, end)
        _ = try inputPoint(action.x, action.y, in: checkedForeground(expected))
        try checkUserInput()
        down.post(tap: .cghidEventTap)
        var last = start
        do {
            for (point, event) in zip(points, moves) {
                Thread.sleep(forTimeInterval: Double(duration) / (1_000 * Double(points.count)))
                _ = try inputPoint(Double(point.x), Double(point.y), in: checkedForeground(expected))
                try checkUserInput(duringDrag: true)
                event.post(tap: .cghidEventTap)
                last = point
            }
        } catch {
            release.location = last
            release.post(tap: .cghidEventTap)
            throw HelperError.dispatchInterrupted
        }
        release.post(tap: .cghidEventTap)
    case "type":
        let text = action.text ?? ""
        if text.unicodeScalars.contains(where: { $0.value == 9 || $0.value == 10 }) {
            try insertLiteralText(text, in: window)
            return
        }
        let field = try focusedField(window.window)
        let events = try typeEvents(text)
        let current = try checkedForeground(expected)
        guard try CFEqual(field, focusedField(current.window)) else { throw HelperError.windowChanged }
        try checkUserInput()
        events.forEach { $0.post(tap: .cghidEventTap) }
    case "replace_text":
        try replaceText(action.text ?? "", in: window)
    case "key":
        let (down, up) = try keyEvents(action)
        _ = try checkedForeground(expected)
        try checkUserInput()
        down.post(tap: .cghidEventTap)
        up.post(tap: .cghidEventTap)
    default:
        throw HelperError.unsupportedAction
    }
}

private func checkUserInput(duringDrag: Bool = false) throws {
    let shortcutModifiers: CGEventFlags = [.maskCommand, .maskShift, .maskControl, .maskAlternate, .maskSecondaryFn]
    let modifiers = CGEventSource.flagsState(.hidSystemState)
    let buttons: [CGMouseButton] = duringDrag ? [.right, .center] : [.left, .right, .center]
    guard modifiers.intersection(shortcutModifiers).isEmpty,
          !buttons.contains(where: {
              CGEventSource.buttonState(.hidSystemState, button: $0)
          })
    else { throw HelperError.userInputHeld }
}

private func permissions() -> [String: Bool] {
    ["screen_recording": CGPreflightScreenCaptureAccess(), "accessibility": AXIsProcessTrusted()]
}

@main struct ClickClickDesktop {
    @MainActor static func main() async {
        let streaming = CommandLine.arguments.count == 2 && CommandLine.arguments[1] == "stream"
        do {
            guard CommandLine.arguments.count == 2 else { throw HelperError.invalidRequest }
            let input = FileHandle.standardInput.readDataToEndOfFile()
            guard input.count <= 64 * 1024 else { throw HelperError.invalidRequest }
            let request: Request
            do {
                request = try JSONDecoder().decode(Request.self, from: input)
            } catch {
                throw HelperError.invalidRequest
            }
            let result: Any
            switch CommandLine.arguments[1] {
            case "readiness":
                result = permissions()
            case "request-access":
                if !AXIsProcessTrusted() {
                    let options = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true]
                    _ = AXIsProcessTrustedWithOptions(options as CFDictionary)
                }
                if !CGPreflightScreenCaptureAccess() { _ = CGRequestScreenCaptureAccess() }
                result = permissions()
            case "foreground":
                if let current = foreground() {
                    result = try JSONSerialization.jsonObject(with: JSONEncoder().encode(current.identity))
                } else {
                    result = NSNull()
                }
            case "screenshot", "screenshot-native":
                guard let window = request.window else { throw HelperError.invalidRequest }
                result = try await capture(window, nativeResolution: CommandLine.arguments[1] == "screenshot-native")
            case "stream":
                guard let window = request.window else { throw HelperError.invalidRequest }
                try await streamFrames(window)
                return
            case "tree":
                guard let window = request.window else { throw HelperError.invalidRequest }
                if let nodes = try tree(window) {
                    result = nodes
                } else {
                    result = NSNull()
                }
            case "perform":
                guard let window = request.window, let action = request.action else {
                    throw HelperError.invalidRequest
                }
                try perform(action, expected: window)
                result = true
            default:
                throw HelperError.invalidRequest
            }
            write(["ok": true, "result": result])
        } catch let error as HelperError {
            writeFailure(error.rawValue, streaming: streaming)
        } catch {
            writeFailure("helper_failed", streaming: streaming)
        }
    }

    private static func writeFailure(_ code: String, streaming: Bool) {
        if streaming {
            FileHandle.standardOutput.write(Data("E \(code)\n".utf8))
        } else {
            write(["ok": false, "error": code])
        }
    }

    private static func write(_ response: [String: Any]) {
        if let data = try? JSONSerialization.data(withJSONObject: response) {
            FileHandle.standardOutput.write(data)
        }
    }
}
