/*
 * Adapted from BLEUnlock 1.12.2 (https://github.com/ts1/BLEUnlock)
 * Copyright (c) 2019-2022 Takeshi Sone (MIT License)
 * Modifications Copyright (c) 2026 Lumi Contributors (GPL-3.0-or-later)
 */

import Accelerate
import ApplicationServices
import Cocoa
import CoreBluetooth
import Foundation
import LocalAuthentication
import Security

private let kGenericAccessUUID = CBUUID(string: "1800")
private let kDeviceNameCharUUID = CBUUID(string: "2A00")
private let kDeviceInformationUUID = CBUUID(string: "180A")
private let kManufacturerNameUUID = CBUUID(string: "2A29")
private let kModelNameUUID = CBUUID(string: "2A24")
private let kExposureNotificationUUID = CBUUID(string: "FD6F")

private func sanitizeStoredDeviceName(_ raw: String?) -> String? {
    guard let trimmed = raw?.trimmingCharacters(in: .whitespacesAndNewlines), !trimmed.isEmpty else {
        return nil
    }
    if let mapped = resolveAppleModelName(trimmed) {
        return mapped
    }
    return trimmed
}

private let kLumiKeychainService = "io.github.lumi-lightbar.app"
private let kLumiKeychainLabel = "Lumi Auto Unlock"

public typealias LumiBLEEventCallback = @convention(c) (UnsafePointer<CChar>?) -> Void

private let kBluetoothPlistLock = NSLock()
private var kCachedBluetoothPlist: NSDictionary?
private var kCachedBluetoothPlistLoadedAt: TimeInterval = 0.0

private func loadCachedBluetoothPlist() -> NSDictionary? {
    let now = Date().timeIntervalSince1970
    kBluetoothPlistLock.lock()
    if let cached = kCachedBluetoothPlist, (now - kCachedBluetoothPlistLoadedAt) < 30.0 {
        kBluetoothPlistLock.unlock()
        return cached
    }
    if kCachedBluetoothPlist == nil && (now - kCachedBluetoothPlistLoadedAt) < 10.0 && kCachedBluetoothPlistLoadedAt > 0 {
        kBluetoothPlistLock.unlock()
        return nil
    }
    kBluetoothPlistLock.unlock()

    let loaded = NSDictionary(contentsOfFile: "/Library/Preferences/com.apple.Bluetooth.plist")
    kBluetoothPlistLock.lock()
    kCachedBluetoothPlist = loaded
    kCachedBluetoothPlistLoadedAt = now
    kBluetoothPlistLock.unlock()
    return loaded
}

private func lookupMACFromBluetoothPlist(_ uuid: String) -> String? {
    guard let plist = loadCachedBluetoothPlist(),
          let cbcache = plist["CoreBluetoothCache"] as? NSDictionary,
          let device = cbcache[uuid] as? NSDictionary else {
        return nil
    }
    return device["DeviceAddress"] as? String
}

private func lookupNameFromBluetoothPlist(_ mac: String) -> String? {
    guard let plist = loadCachedBluetoothPlist(),
          let devcache = plist["DeviceCache"] as? NSDictionary,
          let device = devcache[mac] as? NSDictionary,
          let raw = device["Name"] as? String else {
        return nil
    }
    let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    return trimmed.isEmpty ? nil : trimmed
}

final class LumiDiscoveredDevice: NSObject {
    let uuid: UUID
    var peripheral: CBPeripheral?
    var manufacturer: String? { didSet { if manufacturer != oldValue { cachedFriendlyName = nil } } }
    var model: String? { didSet { if model != oldValue { cachedFriendlyName = nil } } }
    var gapDeviceName: String? { didSet { if gapDeviceName != oldValue { cachedFriendlyName = nil } } }
    var advLocalName: String? { didSet { if advLocalName != oldValue { cachedFriendlyName = nil } } }
    var advData: Data? { didSet { if advData != oldValue { cachedFriendlyName = nil } } }
    var rssi: Int = -100
    var scanTimer: Timer?
    var macAddr: String?
    var blName: String?
    var lastSeenAt: TimeInterval = Date().timeIntervalSince1970
    private var lastSystemLookupAt: TimeInterval = 0.0
    private var cachedFriendlyName: String?
    private var cachedPeripheralName: String?

    init(uuid: UUID) {
        self.uuid = uuid
        super.init()
    }

    private static let genericAppleLabels: Set<String> = [
        "iPhone", "iPad", "Apple Watch", "Watch", "Mac", "AirPods", "HomePod"
    ]

    private static func isOpaqueAdvertisementToken(_ raw: String) -> Bool {
        if raw.hasPrefix("BLE ") { return true }
        guard raw.count >= 16, !raw.contains(" "), raw.allSatisfy({ $0.isASCII }) else {
            return false
        }
        let hasUpper = raw.contains(where: { $0.isUppercase })
        let hasLower = raw.contains(where: { $0.isLowercase })
        let hasDigitOrB64 = raw.contains(where: { $0.isNumber || $0 == "+" || $0 == "/" || $0 == "=" })
        return (hasUpper && hasLower && hasDigitOrB64)
    }

    var isBeaconFrame: Bool {
        guard let adv = advData, adv.count >= 25 else { return false }
        let b0 = adv[adv.startIndex]
        let b1 = adv[adv.startIndex + 1]
        let b2 = adv[adv.startIndex + 2]
        let b3 = adv[adv.startIndex + 3]
        return b0 == 0x4C && b1 == 0x00 && b2 == 0x02 && b3 == 0x15
    }

    var friendlyName: String {
        let pName = peripheral?.name?.trimmingCharacters(in: .whitespacesAndNewlines)
        if pName != cachedPeripheralName {
            cachedPeripheralName = pName
            cachedFriendlyName = nil
        }

        let now = Date().timeIntervalSince1970
        let needSystemLookup = (macAddr == nil || blName == nil) && (lastSystemLookupAt == 0.0 || (now - lastSystemLookupAt) >= 20.0)
        if needSystemLookup {
            lastSystemLookupAt = now
            let prevName = blName
            if let info = getLEDeviceInfoFromUUID(uuid.uuidString) {
                if blName == nil { blName = info.name }
                if macAddr == nil { macAddr = info.macAddr }
            }
            if macAddr == nil {
                macAddr = lookupMACFromBluetoothPlist(uuid.uuidString)
            }
            if let mac = macAddr, blName == nil {
                blName = lookupNameFromBluetoothPlist(mac)
            }
            if blName != prevName {
                cachedFriendlyName = nil
            }
        }

        if let cached = cachedFriendlyName, !isBeaconFrame {
            return cached
        }

        let resolved = computeFriendlyName(peripheralName: pName)
        if !isBeaconFrame {
            cachedFriendlyName = resolved
        }
        return resolved
    }

    private func computeFriendlyName(peripheralName: String?) -> String {
        // 1. 优先返回用户自定义的蓝牙设备名称（如“XX 的 Apple Watch”“XX 的 iPhone”），过滤随机广播令牌
        let customCandidates = [
            blName,
            gapDeviceName,
            advLocalName,
            peripheralName
        ]
        for cand in customCandidates {
            if let n = cand?.trimmingCharacters(in: .whitespacesAndNewlines),
               !n.isEmpty,
               !LumiDiscoveredDevice.genericAppleLabels.contains(n),
               !LumiDiscoveredDevice.isOpaqueAdvertisementToken(n),
               resolveAppleModelName(n) == nil {
                return n
            }
        }

        // 2. 将硬件型号代码（如 Watch8,3 / iPhone17,1）翻译为完整产品名（如 Apple Watch Series 12）
        if let mod = model, !mod.isEmpty {
            if let mapped = resolveAppleModelName(mod) {
                return mapped
            }
        }

        // 3. 若广播或外设包含通用可读名称（如 Apple Watch / iPhone）则优先于生硬厂商拼接
        for cand in customCandidates {
            if let n = cand?.trimmingCharacters(in: .whitespacesAndNewlines),
               !n.isEmpty,
               !LumiDiscoveredDevice.isOpaqueAdvertisementToken(n) {
                if let mapped = resolveAppleModelName(n) {
                    return mapped
                }
                return n
            }
        }

        // 4. 非 Apple 蓝牙外设厂商 + 型号组合
        if let manu = manufacturer?.trimmingCharacters(in: .whitespacesAndNewlines), !manu.isEmpty {
            let cleanManu = manu
                .replacingOccurrences(of: " Inc.", with: "")
                .replacingOccurrences(of: ", Inc.", with: "")
                .replacingOccurrences(of: " Corp.", with: "")
                .replacingOccurrences(of: " Co., Ltd.", with: "")
                .trimmingCharacters(in: .whitespacesAndNewlines)
            if let mod = model?.trimmingCharacters(in: .whitespacesAndNewlines), !mod.isEmpty {
                if mod.lowercased().hasPrefix(cleanManu.lowercased()) {
                    return mod
                }
                return "\(cleanManu) \(mod)"
            }
            return cleanManu
        }
        if let mod = model?.trimmingCharacters(in: .whitespacesAndNewlines), !mod.isEmpty {
            return mod
        }
        if let adv = advData, adv.count >= 25 {
            let b0 = adv[adv.startIndex]
            let b1 = adv[adv.startIndex + 1]
            let b2 = adv[adv.startIndex + 2]
            let b3 = adv[adv.startIndex + 3]
            if b0 == 0x4C && b1 == 0x00 && b2 == 0x02 && b3 == 0x15 {
                let major = UInt16(adv[adv.startIndex + 20]) << 8 | UInt16(adv[adv.startIndex + 21])
                let minor = UInt16(adv[adv.startIndex + 22]) << 8 | UInt16(adv[adv.startIndex + 23])
                let tx = Int8(bitPattern: adv[adv.startIndex + 24])
                let distance = pow(10.0, Double(Int(tx) - rssi) / 20.0)
                return String(format: "iBeacon [%u, %u] %.1fm", major, minor, distance)
            }
        }
        let shortId = String(uuid.uuidString.prefix(8))
        return "BLE \(shortId)"
    }
}

private func isScreenCurrentlyLocked() -> Bool {
    guard let dict = CGSessionCopyCurrentDictionary() as? [String: Any] else {
        return false
    }
    if let locked = dict["CGSSessionScreenIsLocked"] as? Int {
        return locked == 1
    }
    if let lockedBool = dict["CGSSessionScreenIsLocked"] as? Bool {
        return lockedBool
    }
    return false
}

private func lumiHasStoredPassword() -> Bool {
    let query: [String: Any] = [
        String(kSecClass): kSecClassGenericPassword,
        String(kSecAttrAccount): NSUserName(),
        String(kSecAttrService): kLumiKeychainService,
        String(kSecReturnAttributes): kCFBooleanTrue!,
        String(kSecMatchLimit): kSecMatchLimitOne
    ]
    var item: CFTypeRef?
    let status = SecItemCopyMatching(query as CFDictionary, &item)
    return status == errSecSuccess
}

private func lumiStorePassword(_ password: String) -> OSStatus {
    let baseQuery: [String: Any] = [
        String(kSecClass): kSecClassGenericPassword,
        String(kSecAttrAccount): NSUserName(),
        String(kSecAttrService): kLumiKeychainService
    ]
    SecItemDelete(baseQuery as CFDictionary)
    guard !password.isEmpty, var pwData = password.data(using: .utf8) else {
        return errSecParam
    }
    defer {
        pwData.resetBytes(in: 0..<pwData.count)
    }
    let addQuery: [String: Any] = [
        String(kSecClass): kSecClassGenericPassword,
        String(kSecAttrAccount): NSUserName(),
        String(kSecAttrService): kLumiKeychainService,
        String(kSecAttrLabel): kLumiKeychainLabel,
        String(kSecAttrAccessible): kSecAttrAccessibleWhenUnlockedThisDeviceOnly,
        String(kSecValueData): pwData
    ]
    return SecItemAdd(addQuery as CFDictionary, nil)
}

private func lumiDeletePassword() -> OSStatus {
    let query: [String: Any] = [
        String(kSecClass): kSecClassGenericPassword,
        String(kSecAttrAccount): NSUserName(),
        String(kSecAttrService): kLumiKeychainService
    ]
    let status = SecItemDelete(query as CFDictionary)
    return (status == errSecItemNotFound) ? errSecSuccess : status
}

/// Return code used when the keychain item exists but this (re-signed) binary
/// is not allowed to read its secret without an interactive confirmation.
private let kLumiKeychainAccessDenied: Int32 = -5

/// Statuses that mean "the item is there but we may not read it silently".
/// errSecInteractionNotAllowed is what the legacy keychain returns when the
/// ACL would require the "wants to use confidential information" dialog and
/// kSecUseAuthenticationUIFail is set.
private func lumiIsKeychainAccessDeniedStatus(_ status: OSStatus) -> Bool {
    switch status {
    case errSecInteractionNotAllowed,
         errSecAuthFailed,
         errSecUserCanceled,
         errSecNoAccessForItem,
         errSecMissingEntitlement:
        return true
    default:
        return false
    }
}

/// Serialises the process-wide "keychain user interaction" toggle below.
private let kLumiKeychainInteractionLock = NSLock()

/// Runs `body` with legacy-keychain user interaction disabled, then restores
/// the previous setting. LAContext.interactionNotAllowed alone is NOT honoured by
/// the legacy file-based keychain's ACL confirmation ("wants to use
/// confidential information"): SecItemCopyMatching still blocks on the
/// dialog (verified with a temp keychain whose ACL does not trust the
/// caller). With interaction disabled via C wrapper the same read fails
/// immediately with errSecAuthFailed / errSecInteractionNotAllowed.
private func lumiWithKeychainInteractionDisabled<T>(_ body: () -> T) -> T {
    kLumiKeychainInteractionLock.lock()
    defer { kLumiKeychainInteractionLock.unlock() }
    var wasAllowed: Int32 = 1
    let getStatus = lumi_keychain_get_user_interaction_allowed(&wasAllowed)
    _ = lumi_keychain_set_user_interaction_allowed(0)
    defer {
        _ = lumi_keychain_set_user_interaction_allowed(getStatus == 0 ? wasAllowed : 1)
    }
    return body()
}

/// Non-interactive read of the stored unlock password. Never shows a keychain
/// confirmation dialog (it cannot be answered while the screen is locked).
/// Returns (0, data) on success, (-1, nil) not found, (-5, nil) exists but
/// access denied, (-2, nil) any other keychain error.
private func lumiReadStoredPasswordData() -> (Int32, Data?) {
    return lumiWithKeychainInteractionDisabled { lumiReadStoredPasswordDataUnguarded() }
}

private func lumiReadStoredPasswordDataUnguarded() -> (Int32, Data?) {
    let authContext = LAContext()
    authContext.interactionNotAllowed = true
    let query: [String: Any] = [
        String(kSecClass): kSecClassGenericPassword,
        String(kSecAttrAccount): NSUserName(),
        String(kSecAttrService): kLumiKeychainService,
        String(kSecReturnData): kCFBooleanTrue!,
        String(kSecMatchLimit): kSecMatchLimitOne,
        String(kSecUseAuthenticationContext): authContext
    ]
    var item: CFTypeRef?
    let status = SecItemCopyMatching(query as CFDictionary, &item)
    if status == errSecItemNotFound {
        return (-1, nil)
    }
    if lumiIsKeychainAccessDeniedStatus(status) {
        return (kLumiKeychainAccessDenied, nil)
    }
    guard status == errSecSuccess, let data = item as? Data else {
        return (-2, nil)
    }
    return (0, data)
}

private func lumiPasswordReadable() -> Int32 {
    let (rc, maybeData) = lumiReadStoredPasswordData()
    guard rc == 0, var data = maybeData else {
        return rc == -1 ? 0 : rc
    }
    let nonEmpty = !data.isEmpty
    data.resetBytes(in: 0..<data.count)
    return nonEmpty ? 1 : 0
}

private func lumiTypeKeychainPassword(dismissScreensaver: Bool) -> Int32 {
    guard isScreenCurrentlyLocked() else {
        return -4
    }
    guard AXIsProcessTrusted() else {
        return -3
    }
    let (readRc, maybeData) = lumiReadStoredPasswordData()
    guard readRc == 0, var data = maybeData else {
        return readRc
    }
    defer {
        data.resetBytes(in: 0..<data.count)
    }
    guard let password = String(data: data, encoding: .utf8), !password.isEmpty else {
        return -1
    }

    // Keychain access can take time; do not type into an already unlocked desktop.
    guard isScreenCurrentlyLocked() else { return -4 }
    let src = CGEventSource(stateID: .hidSystemState)
    if dismissScreensaver {
        CGEvent(keyboardEventSource: src, virtualKey: 0x35, keyDown: true)?.post(tap: .cghidEventTap)
        CGEvent(keyboardEventSource: src, virtualKey: 0x35, keyDown: false)?.post(tap: .cghidEventTap)
        Thread.sleep(forTimeInterval: 0.08)
    }

    var utf16Chars = Array(password.utf16)
    defer {
        for idx in utf16Chars.indices {
            utf16Chars[idx] = 0
        }
    }

    let chunkSize = 20
    var offset = 0
    while offset < utf16Chars.count {
        guard isScreenCurrentlyLocked() else { return -4 }
        let len = min(chunkSize, utf16Chars.count - offset)
        let buffer = UnsafeMutablePointer<UniChar>.allocate(capacity: len)
        for i in 0..<len {
            buffer[i] = utf16Chars[offset + i]
        }
        if let downEvent = CGEvent(keyboardEventSource: src, virtualKey: 49, keyDown: true) {
            downEvent.keyboardSetUnicodeString(stringLength: len, unicodeString: buffer)
            downEvent.post(tap: .cghidEventTap)
        }
        CGEvent(keyboardEventSource: src, virtualKey: 49, keyDown: false)?.post(tap: .cghidEventTap)
        buffer.initialize(repeating: 0, count: len)
        buffer.deallocate()
        offset += len
    }

    guard isScreenCurrentlyLocked() else { return -4 }
    CGEvent(keyboardEventSource: src, virtualKey: 52, keyDown: true)?.post(tap: .cghidEventTap)
    CGEvent(keyboardEventSource: src, virtualKey: 52, keyDown: false)?.post(tap: .cghidEventTap)
    return 0
}

private func extractAppleContinuity10HeaderHex(_ data: Data?) -> String? {
    guard let data = data, data.count >= 6 else { return nil }
    let start = data.startIndex
    guard data[start] == 0x4C, data[start + 1] == 0x00 else { return nil }
    var i = start + 2
    while i + 1 < data.endIndex {
        let tlvType = data[i]
        let tlvLen = Int(data[i + 1])
        let payloadStart = i + 2
        let end = payloadStart + tlvLen
        guard end <= data.endIndex else { break }
        if tlvType == 0x10 && tlvLen >= 2 {
            // Privacy-safe: only keep 4-byte TLV header [0x10, len, actionFlags, dataFlags], never rolling auth tag.
            return (i..<(i + 4)).map { String(format: "%02x", data[$0]) }.joined()
        }
        i = end
    }
    return nil
}

private func parseAppleWatchLockedFlag(fromContinuity10Hex hex: String?) -> Bool? {
    guard let raw = hex?.trimmingCharacters(in: .whitespacesAndNewlines), raw.count == 8 else {
        return nil
    }
    var bytes: [UInt8] = []
    bytes.reserveCapacity(4)
    var idx = raw.startIndex
    for _ in 0..<4 {
        let next = raw.index(idx, offsetBy: 2)
        guard let b = UInt8(raw[idx..<next], radix: 16) else { return nil }
        bytes.append(b)
        idx = next
    }
    // Standard Apple Watch Nearby Info TLV starts with 0x10 0x05; iPhones typically emit 0x10 0x06.
    guard bytes[0] == 0x10 && bytes[1] == 0x05 else {
        return nil
    }
    let dataFlags = bytes[3]
    // Require AuthTag-present bit (0x10) to filter out malformed/zeroed payloads.
    guard (dataFlags & 0x10) != 0 else {
        return nil
    }
    // Worn & unlocked Watch sets 0x80 (Auto Unlock enabled) and clears 0x20 (locked).
    // Active charging (0x18) clears 0x80 immediately; locked/finished charging (0x38) sets 0x20 and clears 0x80.
    return (dataFlags & 0x80) == 0 || (dataFlags & 0x20) != 0
}

private final class MonitoredSlot {
    let role: String
    var uuid: UUID
    var cachedName: String?
    var peripheral: CBPeripheral?

    var proximityTimer: Timer?
    var proximityDeadline: TimeInterval?
    var approachTimer: Timer?
    var approachDeadline: TimeInterval?
    var approachStartedAt: TimeInterval?
    var approachSampleCount: Int = 0
    var signalTimer: Timer?
    var activeModeTimer: Timer?
    var activePollInterval: TimeInterval = 2.0
    var connectionTimer: Timer?

    var offlineResolvedNameUUID: UUID?
    var offlineResolvedNameValue: String?

    var isNearby: Bool = false
    var latestRSSIs: [Double] = []
    var currentRawRSSI: Int?
    var currentEstimatedRSSI: Int?
    var lastReadAt: TimeInterval = 0.0
    var lastSeenAt: TimeInterval?
    var latestAdvData: Data?
    var latestContinuity10HeaderHex: String?
    var latestContinuity10At: TimeInterval?
    var watchLockedFlag: Bool?
    var watchLockedConfirmCount: Int = 0
    var watchLockedLastConfirmAt: TimeInterval = 0.0
    var watchLockedConfirmed: Bool = false
    var deskSteadySince: TimeInterval?
    var lastDeskPresentAt: TimeInterval?
    var departedFromDeskAt: TimeInterval?
    var lastAwayReason: String?

    init(role: String, uuid: UUID, cachedName: String? = nil) {
        self.role = role
        self.uuid = uuid
        self.cachedName = cachedName
    }
}

final class LumiBLEController: NSObject, CBCentralManagerDelegate, CBPeripheralDelegate {
    private enum SessionDeviceRole: String {
        case none
        case pending
        case primary
        case backup
    }

    static let shared = LumiBLEController()

    private let snapshotLock = NSLock()
    private var snapshotJSON: String = "{}"
    private var eventCallback: LumiBLEEventCallback?

    private var centralMgr: CBCentralManager?
    private var devices: [UUID: LumiDiscoveredDevice] = [:]
    private var monitoringEnabled: Bool = false
    private var scanMode: Bool = false

    private var primarySlot: MonitoredSlot?
    private var backupSlot: MonitoredSlot?

    private var sessionRole: SessionDeviceRole = .none
    private var manualBackupOverride: Bool = false
    private var manualPrimaryOverride: Bool = false
    private var autoBackupReason: String? = nil
    private var primaryGraceTimer: Timer?
    private var primaryGraceDeadline: TimeInterval?
    private let primaryGraceDuration: TimeInterval = 10.0
    private var unlockScanBurstTimer: Timer?
    private var continuityScanTimer: Timer?
    private var continuityBurstTimer: Timer?
    private var continuityVerifyTimer: Timer?

    private var scanEmitTimer: Timer?
    private var lastSnapshotAt: TimeInterval = 0.0
    private var lastRssiEmitAt: TimeInterval = 0.0

    private var presence: Bool = false
    private var hasInitialCloseSignal: Bool = false
    private var lockRSSI: Int = -80
    private var unlockRSSI: Int = -60
    private var proximityTimeout: TimeInterval = 5.0
    private var approachDelay: TimeInterval = 1.0
    private var signalTimeout: TimeInterval = 60.0
    private var passiveMode: Bool = false
    private var thresholdRSSI: Int = -70
    private let latestWindowSize: Int = 5

    private var nowPlayingWasPlaying: Bool = false

    private var configuredSlots: [MonitoredSlot] {
        var out: [MonitoredSlot] = []
        if let p = primarySlot { out.append(p) }
        if let b = backupSlot { out.append(b) }
        return out
    }

    private var isDualDeviceConfigured: Bool {
        return primarySlot != nil && backupSlot != nil
    }

    private func slot(for uuid: UUID) -> MonitoredSlot? {
        if let p = primarySlot, p.uuid == uuid { return p }
        if let b = backupSlot, b.uuid == uuid { return b }
        return nil
    }

    private func slot(for peripheral: CBPeripheral) -> MonitoredSlot? {
        if let p = primarySlot, p.peripheral == peripheral || p.uuid == peripheral.identifier {
            return p
        }
        if let b = backupSlot, b.peripheral == peripheral || b.uuid == peripheral.identifier {
            return b
        }
        return nil
    }

    private func isMonitoredUUID(_ uuid: UUID) -> Bool {
        return slot(for: uuid) != nil
    }

    private func isMonitoredPeripheral(_ p: CBPeripheral) -> Bool {
        if let pri = primarySlot, pri.peripheral == p { return true }
        if let bak = backupSlot, bak.peripheral == p { return true }
        return false
    }

    private func allConfiguredSlotsActive() -> Bool {
        let slots = configuredSlots
        return !slots.isEmpty
            && !passiveMode
            && unlockScanBurstTimer == nil
            && continuityBurstTimer == nil
            && slots.allSatisfy { $0.activeModeTimer != nil }
    }

    private func isPrimarySlotWatchLockEligible(_ slot: MonitoredSlot) -> Bool {
        guard slot === primarySlot else { return false }
        if let model = devices[slot.uuid]?.model?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
            if model.hasPrefix("iphone") || model.hasPrefix("ipad") {
                return false
            }
        }
        return true
    }

    private func resetWatchLockTracking(for slot: MonitoredSlot, clearManualPrimary: Bool) {
        slot.watchLockedFlag = nil
        slot.watchLockedConfirmCount = 0
        slot.watchLockedLastConfirmAt = 0.0
        slot.watchLockedConfirmed = false
        if slot === primarySlot {
            continuityVerifyTimer?.invalidate()
            continuityVerifyTimer = nil
            if clearManualPrimary {
                manualPrimaryOverride = false
            }
        }
    }

    private func isPrimaryWatchLockedFresh(now: TimeInterval = Date().timeIntervalSince1970) -> Bool {
        guard let p = primarySlot,
              p.watchLockedConfirmed,
              let c10At = p.latestContinuity10At,
              (now - c10At) <= 120.0 else {
            return false
        }
        return true
    }

    private func isSlotPresentAtDesk(_ slot: MonitoredSlot?, now: TimeInterval = Date().timeIntervalSince1970) -> Bool {
        guard let s = slot, let est = s.currentEstimatedRSSI else { return false }
        let seenAge = now - (s.lastSeenAt ?? 0.0)
        if s.isNearby && seenAge <= 15.0 && est >= lockRSSI {
            return true
        }
        return seenAge <= 10.0 && est >= lockRSSI
    }

    private func promoteSlotNearbyForUnlockedSession(_ slot: MonitoredSlot) {
        clearApproachState(for: slot)
        slot.proximityTimer?.invalidate()
        slot.proximityTimer = nil
        slot.proximityDeadline = nil
        slot.isNearby = true
        slot.lastDeskPresentAt = Date().timeIntervalSince1970
        slot.departedFromDeskAt = nil
        slot.lastAwayReason = nil
        if slot.currentEstimatedRSSI == nil, let raw = slot.currentRawRSSI {
            slot.currentEstimatedRSSI = computeEstimatedRSSI(for: slot, rssi: raw)
        }
    }

    private func isPrimaryWatchSuppressedByCharging(now: TimeInterval = Date().timeIntervalSince1970) -> Bool {
        guard isDualDeviceConfigured, !manualPrimaryOverride,
              isPrimaryWatchLockedFresh(now: now),
              let p = primarySlot else {
            return false
        }
        return isSlotPresentAtDesk(p, now: now)
    }

    private func handlePrimaryContinuity10Update(for slot: MonitoredSlot, hex: String, now: TimeInterval) {
        guard isPrimarySlotWatchLockEligible(slot),
              let locked = parseAppleWatchLockedFlag(fromContinuity10Hex: hex) else {
            return
        }
        if !locked {
            resetWatchLockTracking(for: slot, clearManualPrimary: true)
            slot.watchLockedFlag = false
            if autoBackupReason == "primary_watch_locked" {
                autoBackupReason = nil
                if isDualDeviceConfigured && !manualBackupOverride && !isScreenCurrentlyLocked()
                    && sessionRole == .backup && isSlotPresentAtDesk(slot, now: now) {
                    cancelPrimaryGraceTimer()
                    sessionRole = .primary
                    promoteSlotNearbyForUnlockedSession(slot)
                    presence = true
                    hasInitialCloseSignal = true
                    refreshAllActiveModeTimers()
                    emitEvent([
                        "type": "session_role_changed",
                        "session_device_role": "primary",
                        "device_role": "primary",
                        "reason": "primary_watch_unlocked",
                        "continuity_10_hex": hex
                    ])
                } else {
                    refreshSnapshot()
                }
            }
            return
        }

        slot.watchLockedFlag = true
        guard isSlotPresentAtDesk(slot, now: now) else {
            return
        }
        if slot.watchLockedConfirmCount == 0 || (now - slot.watchLockedLastConfirmAt) > 120.0 {
            slot.watchLockedConfirmCount = 1
            slot.watchLockedLastConfirmAt = now
            slot.watchLockedConfirmed = false
            scheduleContinuityVerifyBurst(delay: 5.5)
        } else if (now - slot.watchLockedLastConfirmAt) >= 5.0 {
            slot.watchLockedConfirmCount += 1
            slot.watchLockedLastConfirmAt = now
        }
        if slot.watchLockedConfirmCount >= 2 {
            slot.watchLockedConfirmed = true
            continuityVerifyTimer?.invalidate()
            continuityVerifyTimer = nil
        }
        if slot.watchLockedConfirmed && isDualDeviceConfigured && !manualBackupOverride
            && !manualPrimaryOverride && !isScreenCurrentlyLocked() {
            if sessionRole == .primary, let bak = backupSlot {
                if isSlotPresentAtDesk(bak, now: now) {
                    cancelPrimaryGraceTimer()
                    sessionRole = .backup
                    autoBackupReason = "primary_watch_locked"
                    promoteSlotNearbyForUnlockedSession(bak)
                    presence = true
                    hasInitialCloseSignal = true
                    refreshAllActiveModeTimers()
                    emitEvent([
                        "type": "session_role_changed",
                        "session_device_role": "backup",
                        "device_role": "backup",
                        "reason": "primary_watch_locked",
                        "continuity_10_hex": hex
                    ])
                } else if let departedAt = bak.departedFromDeskAt, (now - departedAt) <= 90.0 {
                    triggerBackupDepartureLockIfWatchCharging(backup: bak, hex: hex, now: now)
                }
            } else if sessionRole == .backup && autoBackupReason == nil {
                autoBackupReason = "primary_watch_locked"
                refreshSnapshot()
            }
        }
    }

    private func controlledSlot() -> MonitoredSlot? {
        if isDualDeviceConfigured {
            if manualBackupOverride {
                return backupSlot
            }
            switch sessionRole {
            case .primary:
                return primarySlot
            case .backup:
                return backupSlot
            case .pending, .none:
                return nil
            }
        }
        if let p = primarySlot { return p }
        if let b = backupSlot { return b }
        return nil
    }

    private func effectiveSessionRoleString() -> String {
        if isDualDeviceConfigured {
            return manualBackupOverride ? SessionDeviceRole.backup.rawValue : sessionRole.rawValue
        }
        if primarySlot != nil { return SessionDeviceRole.primary.rawValue }
        if backupSlot != nil { return SessionDeviceRole.backup.rawValue }
        return SessionDeviceRole.none.rawValue
    }

    private func recomputePresenceFromSlots() -> Bool {
        guard let ctrl = controlledSlot() else { return false }
        return ctrl.isNearby && ctrl.currentEstimatedRSSI != nil
    }

    private func activeSlot(btState: String) -> MonitoredSlot? {
        guard btState == "poweredOn" else { return nil }
        if let ctrl = controlledSlot() {
            return ctrl.currentEstimatedRSSI != nil ? ctrl : nil
        }
        if isDualDeviceConfigured && !manualBackupOverride && sessionRole == .pending {
            if let p = primarySlot, p.isNearby, p.currentEstimatedRSSI != nil { return p }
            if let b = backupSlot, b.isNearby, b.currentEstimatedRSSI != nil { return b }
            if let p = primarySlot, p.currentEstimatedRSSI != nil { return p }
            if let b = backupSlot, b.currentEstimatedRSSI != nil { return b }
        }
        return nil
    }

    private override init() {
        super.init()
        refreshSnapshot()
    }

    func setCallback(_ cb: LumiBLEEventCallback?) {
        snapshotLock.lock()
        eventCallback = cb
        snapshotLock.unlock()
    }

    private func emitEvent(_ payload: [String: Any]) {
        refreshSnapshot()
        snapshotLock.lock()
        let cb = eventCallback
        snapshotLock.unlock()
        guard let callback = cb,
              let data = try? JSONSerialization.data(withJSONObject: payload, options: []),
              let json = String(data: data, encoding: .utf8) else {
            return
        }
        json.withCString { cstr in
            callback(cstr)
        }
    }

    private func ensureCentralManager() {
        if centralMgr == nil {
            centralMgr = CBCentralManager(delegate: self, queue: .main)
        }
    }

    private func bluetoothStateString() -> String {
        guard let mgr = centralMgr else {
            return "uninitialized"
        }
        switch mgr.state {
        case .unknown: return "unknown"
        case .resetting: return "resetting"
        case .unsupported: return "unsupported"
        case .unauthorized: return "unauthorized"
        case .poweredOff: return "poweredOff"
        case .poweredOn: return "poweredOn"
        @unknown default: return "unknown"
        }
    }

    private func bluetoothAuthString() -> String {
        switch CBManager.authorization {
        case .notDetermined: return "notDetermined"
        case .restricted: return "restricted"
        case .denied: return "denied"
        case .allowedAlways: return "allowedAlways"
        @unknown default: return "notDetermined"
        }
    }

    private func resolveSlotName(_ slot: MonitoredSlot) -> String? {
        var resolved = sanitizeStoredDeviceName(slot.cachedName)
        if let dev = devices[slot.uuid] {
            let liveName = dev.friendlyName
            if !liveName.hasPrefix("BLE ") || resolved == nil {
                resolved = liveName
            }
        } else if resolved == nil {
            if slot.offlineResolvedNameUUID == slot.uuid {
                resolved = slot.offlineResolvedNameValue
            } else {
                let tempDev = LumiDiscoveredDevice(uuid: slot.uuid)
                let candidate = tempDev.friendlyName
                slot.offlineResolvedNameUUID = slot.uuid
                slot.offlineResolvedNameValue = candidate.hasPrefix("BLE ") ? nil : candidate
                resolved = slot.offlineResolvedNameValue
            }
        }
        return resolved
    }

    private func slotConnectionMode(_ slot: MonitoredSlot, btState: String) -> String {
        if btState != "poweredOn" || slot.currentEstimatedRSSI == nil {
            return "disconnected"
        }
        if slot.activeModeTimer != nil && !passiveMode {
            return "active"
        }
        return "passive"
    }

    private func slotStatusDict(_ slot: MonitoredSlot, btState: String, now: TimeInterval) -> [String: Any] {
        let sigDetected = (btState == "poweredOn" && slot.currentEstimatedRSSI != nil)
        var d: [String: Any] = [
            "uuid": slot.uuid.uuidString,
            "role": slot.role,
            "signal_detected": sigDetected,
            "nearby": (sigDetected && slot.isNearby),
            "approaching": (slot.approachStartedAt != nil && !slot.isNearby),
            "connection_mode": slotConnectionMode(slot, btState: btState)
        ]
        if let name = resolveSlotName(slot) { d["name"] = name }
        if let raw = slot.currentRawRSSI { d["raw_rssi"] = raw }
        if let est = slot.currentEstimatedRSSI { d["estimated_rssi"] = est }
        if let seen = slot.lastSeenAt { d["last_seen_at"] = seen }
        if let deadline = slot.proximityDeadline, slot.proximityTimer != nil {
            let rem = max(0.0, deadline - now)
            d["leaving_countdown"] = (rem * 10.0).rounded() / 10.0
        }
        if let c10 = slot.latestContinuity10HeaderHex {
            d["continuity_10_hex"] = c10
        }
        if let c10At = slot.latestContinuity10At {
            d["continuity_10_at"] = c10At
        }
        d["watch_locked"] = (slot === primarySlot ? isPrimaryWatchLockedFresh(now: now) : false)
        return d
    }

    func refreshSnapshot() {
        let btState = bluetoothStateString()
        let btAuth = bluetoothAuthString()
        let now = Date().timeIntervalSince1970

        let active = activeSlot(btState: btState)
        let activeName = active.flatMap { resolveSlotName($0) }

        var countdownRemaining: Double? = nil
        if presence,
           let ctrl = controlledSlot(),
           ctrl.isNearby,
           ctrl.currentEstimatedRSSI != nil,
           ctrl.proximityTimer != nil,
           let dl = ctrl.proximityDeadline {
            let rem = max(0.0, dl - now)
            countdownRemaining = (rem * 10.0).rounded() / 10.0
        }

        let connMode: String
        if let act = active {
            connMode = slotConnectionMode(act, btState: btState)
        } else {
            connMode = "disconnected"
        }

        let resolvedPrimaryName = primarySlot.flatMap { resolveSlotName($0) }
        let resolvedBackupName = backupSlot.flatMap { resolveSlotName($0) }

        let primaryUUID = primarySlot?.uuid
        let backupUUID = backupSlot?.uuid
        let visiblePairs: [(dev: LumiDiscoveredDevice, name: String)] = devices.values.compactMap { dev in
            guard isMonitoredUUID(dev.uuid) || dev.rssi >= thresholdRSSI else { return nil }
            return (dev, dev.friendlyName)
        }
        let sortedPairs = visiblePairs.sorted { a, b in
            if a.dev.uuid == primaryUUID { return true }
            if b.dev.uuid == primaryUUID { return false }
            if a.dev.uuid == backupUUID { return true }
            if b.dev.uuid == backupUUID { return false }
            let aUnnamed = a.name.hasPrefix("BLE ")
            let bUnnamed = b.name.hasPrefix("BLE ")
            if aUnnamed != bUnnamed { return !aUnnamed }
            return a.dev.rssi > b.dev.rssi
        }
        let devList: [[String: Any]] = sortedPairs.map { pair in
            let dev = pair.dev
            var item: [String: Any] = [
                "uuid": dev.uuid.uuidString,
                "name": pair.name,
                "rssi": dev.rssi,
                "last_seen": dev.lastSeenAt,
                "selected": (dev.uuid == primaryUUID),
                "backup_selected": (dev.uuid == backupUUID)
            ]
            if let mod = dev.model { item["model"] = mod }
            if let manu = dev.manufacturer { item["manufacturer"] = manu }
            return item
        }

        var dict: [String: Any] = [
            "bluetooth_state": btState,
            "bluetooth_auth": btAuth,
            "bluetooth_authorized": (btAuth == "allowedAlways"),
            "monitoring_enabled": monitoringEnabled,
            "scanning": scanMode,
            "passive_mode": passiveMode,
            "signal_detected": (btState == "poweredOn" && active != nil),
            "connection_mode": connMode,
            "presence": presence,
            "has_initial_signal": hasInitialCloseSignal,
            "active_device_role": active?.role ?? "none",
            "session_device_role": effectiveSessionRoleString(),
            "manual_backup_override": (isDualDeviceConfigured && manualBackupOverride),
            "manual_primary_override": (isDualDeviceConfigured && manualPrimaryOverride),
            "watch_locked_detected": (isDualDeviceConfigured && isPrimaryWatchLockedFresh(now: now)),
            "unlock_rssi": unlockRSSI,
            "lock_rssi": lockRSSI,
            "approach_delay": Int(approachDelay),
            "lock_delay": Int(proximityTimeout),
            "signal_timeout": Int(signalTimeout),
            "scan_min_rssi": thresholdRSSI,
            "discovered_devices": devList,
            "accessibility_trusted": AXIsProcessTrusted(),
            "has_password": lumiHasStoredPassword(),
            "media_remote_available": (lumi_media_remote_available() == 1)
        ]
        if let p = primarySlot {
            dict["monitored_uuid"] = p.uuid.uuidString
            dict["primary_status"] = slotStatusDict(p, btState: btState, now: now)
        }
        if let n = resolvedPrimaryName { dict["monitored_name"] = n }
        if let b = backupSlot {
            dict["backup_uuid"] = b.uuid.uuidString
            dict["backup_status"] = slotStatusDict(b, btState: btState, now: now)
        }
        if isDualDeviceConfigured && !manualBackupOverride && sessionRole == .backup,
           let reason = autoBackupReason {
            dict["auto_backup_reason"] = reason
        }
        if let bn = resolvedBackupName { dict["backup_name"] = bn }
        if let act = active { dict["active_device_uuid"] = act.uuid.uuidString }
        if let an = activeName { dict["active_device_name"] = an }
        if let raw = active?.currentRawRSSI { dict["raw_rssi"] = raw }
        if let est = active?.currentEstimatedRSSI { dict["estimated_rssi"] = est }
        if let rem = countdownRemaining { dict["leaving_countdown"] = rem }
        if let seen = active?.lastSeenAt { dict["last_seen_at"] = seen }

        if let data = try? JSONSerialization.data(withJSONObject: dict, options: []),
           let str = String(data: data, encoding: .utf8) {
            snapshotLock.lock()
            snapshotJSON = str
            lastSnapshotAt = now
            snapshotLock.unlock()
        }
    }

    func refreshSnapshotIfStale(maxAge: TimeInterval = 0.25) {
        snapshotLock.lock()
        let age = Date().timeIntervalSince1970 - lastSnapshotAt
        snapshotLock.unlock()
        if age >= maxAge {
            refreshSnapshot()
        }
    }

    private func scheduleScanUpdateEmit() {
        if scanEmitTimer != nil {
            return
        }
        let timer = Timer(timeInterval: 0.30, repeats: false) { [weak self] _ in
            guard let self = self else { return }
            self.scanEmitTimer = nil
            self.emitEvent(["type": "scan_update"])
        }
        RunLoop.main.add(timer, forMode: .default)
        scanEmitTimer = timer
    }

    func copySnapshotJSON() -> String {
        snapshotLock.lock()
        let out = snapshotJSON
        snapshotLock.unlock()
        return out
    }

    func configure(from jsonString: String) {
        guard let data = jsonString.data(using: .utf8),
              let cfg = try? JSONSerialization.jsonObject(with: data, options: []) as? [String: Any] else {
            return
        }

        let wantEnabled = (cfg["enabled"] as? Bool) ?? monitoringEnabled
        let newPrimaryStr = (cfg["device_uuid"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
        let newPrimaryUUID = (newPrimaryStr != nil && !newPrimaryStr!.isEmpty) ? UUID(uuidString: newPrimaryStr!) : nil
        let customPrimaryName = (cfg["device_name"] as? String).flatMap { sanitizeStoredDeviceName($0) }

        let newBackupStr = (cfg["backup_device_uuid"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
        var newBackupUUID = (newBackupStr != nil && !newBackupStr!.isEmpty) ? UUID(uuidString: newBackupStr!) : nil
        var customBackupName = (cfg["backup_device_name"] as? String).flatMap { sanitizeStoredDeviceName($0) }
        if newBackupUUID != nil && newBackupUUID == newPrimaryUUID {
            newBackupUUID = nil
            customBackupName = nil
        }

        if let uRssi = cfg["unlock_rssi"] as? Int {
            unlockRSSI = max(-95, min(-30, uRssi))
        }
        if let lRssi = cfg["lock_rssi"] as? Int {
            lockRSSI = max(-95, min(unlockRSSI, lRssi))
        }
        if lockRSSI > unlockRSSI {
            lockRSSI = unlockRSSI
        }
        if let appDelay = cfg["approach_delay"] as? Int {
            approachDelay = TimeInterval(max(0, min(30, appDelay)))
        }
        if let delay = cfg["lock_delay"] as? Int, delay >= 1 {
            proximityTimeout = TimeInterval(min(600, delay))
        }
        if let timeout = cfg["signal_timeout"] as? Int, timeout >= 10 {
            signalTimeout = TimeInterval(min(1800, timeout))
        }
        if let scanMin = cfg["scan_min_rssi"] as? Int {
            thresholdRSSI = max(-100, min(-30, scanMin))
        }
        let wantPassive = (cfg["passive_mode"] as? Bool) ?? passiveMode
        let passiveChanged = (wantPassive != passiveMode)
        passiveMode = wantPassive

        let enabledChanged = (wantEnabled != monitoringEnabled)
        monitoringEnabled = wantEnabled

        if wantEnabled || scanMode {
            ensureCentralManager()
        }

        let prevPrimaryUUID = primarySlot?.uuid
        let prevBackupUUID = backupSlot?.uuid

        if !wantEnabled {
            stopMonitoringTimersAndConnections()
            reconcileInactiveSlot(&primarySlot, role: "primary", uuid: newPrimaryUUID, cachedName: customPrimaryName)
            reconcileInactiveSlot(&backupSlot, role: "backup", uuid: newBackupUUID, cachedName: customBackupName)
            syncSingleOrClearedSessionRole()
            if !scanMode {
                centralMgr?.stopScan()
            }
            refreshSnapshot()
            return
        }

        if passiveChanged && passiveMode {
            cancelContinuityScanTimers()
            for slot in configuredSlots {
                slot.activeModeTimer?.invalidate()
                slot.activeModeTimer = nil
                slot.activePollInterval = 2.0
                if let p = slot.peripheral {
                    centralMgr?.cancelPeripheralConnection(p)
                }
            }
        }

        let priReconciled = reconcileActiveSlot(
            existing: primarySlot,
            role: "primary",
            targetUUID: newPrimaryUUID,
            cachedName: customPrimaryName,
            enabledChanged: enabledChanged
        )
        primarySlot = priReconciled.slot

        let bakReconciled = reconcileActiveSlot(
            existing: backupSlot,
            role: "backup",
            targetUUID: newBackupUUID,
            cachedName: customBackupName,
            enabledChanged: enabledChanged
        )
        backupSlot = bakReconciled.slot

        if priReconciled.shouldStart, let p = primarySlot {
            startMonitoring(slot: p)
        }
        if bakReconciled.shouldStart, let b = backupSlot {
            startMonitoring(slot: b)
        }

        let primaryChanged = (primarySlot?.uuid != prevPrimaryUUID)
        let backupChanged = (backupSlot?.uuid != prevBackupUUID)
        if !isDualDeviceConfigured {
            manualBackupOverride = false
            manualPrimaryOverride = false
            autoBackupReason = nil
            cancelPrimaryGraceTimer()
            cancelContinuityScanTimers()
            syncSingleOrClearedSessionRole()
        } else {
            if primaryChanged || backupChanged {
                manualBackupOverride = false
                manualPrimaryOverride = false
                autoBackupReason = nil
                cancelPrimaryGraceTimer()
                cancelContinuityScanTimers()
            }
            if sessionRole == .none || primaryChanged || backupChanged || enabledChanged {
                if isScreenCurrentlyLocked() {
                    if sessionRole == .none || primaryChanged || backupChanged {
                        sessionRole = .pending
                    }
                } else if manualBackupOverride {
                    sessionRole = .backup
                } else {
                    assignUnlockedDualSessionRole()
                }
            }
        }

        // Update aggregate presence silently when slots are removed/replaced so
        // editing settings never fakes an away lock.
        presence = recomputePresenceFromSlots()
        if !presence {
            hasInitialCloseSignal = false
        }

        if configuredSlots.isEmpty {
            if !scanMode {
                centralMgr?.stopScan()
            }
        } else {
            ensureScanningIfNeeded()
        }
        ensureContinuityScanTimerIfNeeded()
        refreshAllActiveModeTimers()
        refreshSnapshot()
    }

    private func syncSingleOrClearedSessionRole() {
        if primarySlot != nil && backupSlot != nil {
            if sessionRole == .none {
                sessionRole = .pending
            }
        } else if primarySlot != nil {
            sessionRole = .primary
        } else if backupSlot != nil {
            sessionRole = .backup
        } else {
            sessionRole = .none
        }
    }

    private func assignUnlockedDualSessionRole() {
        let now = Date().timeIntervalSince1970
        let priSuppressed = isPrimaryWatchSuppressedByCharging(now: now)
        let priPresent = !priSuppressed && isSlotPresentAtDesk(primarySlot, now: now)
        let bakPresent = isSlotPresentAtDesk(backupSlot, now: now)
        if priPresent, let p = primarySlot {
            cancelPrimaryGraceTimer()
            sessionRole = .primary
            autoBackupReason = nil
            promoteSlotNearbyForUnlockedSession(p)
        } else if bakPresent, let b = backupSlot {
            sessionRole = .backup
            autoBackupReason = priSuppressed ? "primary_watch_locked" : nil
            promoteSlotNearbyForUnlockedSession(b)
            if !priSuppressed {
                startPrimaryGraceWindow()
            } else {
                cancelPrimaryGraceTimer()
            }
        } else {
            cancelPrimaryGraceTimer()
            autoBackupReason = nil
            sessionRole = .pending
        }
    }

    private func cancelPrimaryGraceTimer() {
        primaryGraceTimer?.invalidate()
        primaryGraceTimer = nil
        primaryGraceDeadline = nil
    }

    private func startPrimaryGraceWindow() {
        cancelPrimaryGraceTimer()
        guard isDualDeviceConfigured, !manualBackupOverride, !isScreenCurrentlyLocked() else { return }
        primaryGraceDeadline = Date().timeIntervalSince1970 + primaryGraceDuration
        let timer = Timer(timeInterval: primaryGraceDuration, repeats: false) { [weak self] _ in
            guard let self = self else { return }
            self.primaryGraceTimer = nil
            self.primaryGraceDeadline = nil
            self.refreshSnapshot()
        }
        RunLoop.main.add(timer, forMode: .common)
        primaryGraceTimer = timer
    }

    private func cancelUnlockScanBurstTimer() {
        unlockScanBurstTimer?.invalidate()
        unlockScanBurstTimer = nil
    }

    private func startUnlockScanBurst() {
        cancelUnlockScanBurstTimer()
        guard monitoringEnabled, !passiveMode, isDualDeviceConfigured,
              let mgr = centralMgr, mgr.state == .poweredOn else {
            return
        }
        if !mgr.isScanning {
            mgr.scanForPeripherals(
                withServices: nil,
                options: [CBCentralManagerScanOptionAllowDuplicatesKey: true]
            )
        }
        let timer = Timer(timeInterval: 2.5, repeats: false) { [weak self] _ in
            guard let self = self else { return }
            self.unlockScanBurstTimer = nil
            if !self.scanMode && (!self.monitoringEnabled || self.configuredSlots.isEmpty || self.allConfiguredSlotsActive()) {
                self.centralMgr?.stopScan()
            }
        }
        RunLoop.main.add(timer, forMode: .common)
        unlockScanBurstTimer = timer
    }

    private func cancelContinuityScanTimers() {
        continuityScanTimer?.invalidate()
        continuityScanTimer = nil
        continuityBurstTimer?.invalidate()
        continuityBurstTimer = nil
        continuityVerifyTimer?.invalidate()
        continuityVerifyTimer = nil
    }

    private func scheduleContinuityVerifyBurst(delay: TimeInterval = 5.5) {
        guard continuityVerifyTimer == nil,
              monitoringEnabled, !passiveMode,
              isDualDeviceConfigured, !isScreenCurrentlyLocked() else {
            return
        }
        let timer = Timer(timeInterval: delay, repeats: false) { [weak self] _ in
            guard let self = self else { return }
            self.continuityVerifyTimer = nil
            guard self.monitoringEnabled, !self.passiveMode,
                  self.isDualDeviceConfigured, !isScreenCurrentlyLocked(),
                  self.primarySlot?.watchLockedFlag == true,
                  !(self.primarySlot?.watchLockedConfirmed ?? false) else {
                return
            }
            self.startContinuityScanBurst(duration: 1.5)
        }
        RunLoop.main.add(timer, forMode: .common)
        continuityVerifyTimer = timer
    }

    private func triggerBackupDepartureLockIfWatchCharging(backup bak: MonitoredSlot, hex: String?, now: TimeInterval) {
        let awayReason = bak.lastAwayReason ?? "away"
        bak.departedFromDeskAt = nil
        bak.lastAwayReason = nil
        cancelPrimaryGraceTimer()
        sessionRole = .backup
        autoBackupReason = "primary_watch_locked"
        presence = false
        hasInitialCloseSignal = false
        refreshAllActiveModeTimers()
        var rolePayload: [String: Any] = [
            "type": "session_role_changed",
            "session_device_role": "backup",
            "device_role": "backup",
            "reason": "primary_watch_locked"
        ]
        if let hex = hex, !hex.isEmpty {
            rolePayload["continuity_10_hex"] = hex
        }
        emitEvent(rolePayload)
        var presencePayload: [String: Any] = [
            "type": "presence_changed",
            "presence": false,
            "reason": awayReason,
            "device_role": "backup"
        ]
        if let est = bak.currentEstimatedRSSI {
            presencePayload["rssi"] = est
        }
        emitEvent(presencePayload)
    }

    private func handleBackupDepartedWhilePrimaryControlling(slot: MonitoredSlot, reason: String, now: TimeInterval) {
        slot.departedFromDeskAt = now
        slot.lastAwayReason = reason
        guard slot === backupSlot,
              isDualDeviceConfigured,
              !manualBackupOverride,
              !manualPrimaryOverride,
              !isScreenCurrentlyLocked(),
              sessionRole == .primary,
              isSlotPresentAtDesk(primarySlot, now: now) else {
            return
        }
        if isPrimaryWatchSuppressedByCharging(now: now) {
            triggerBackupDepartureLockIfWatchCharging(
                backup: slot,
                hex: primarySlot?.latestContinuity10HeaderHex,
                now: now
            )
        } else {
            startContinuityScanBurst(duration: 1.5)
        }
    }

    private func startContinuityScanBurst(duration: TimeInterval = 1.5) {
        continuityBurstTimer?.invalidate()
        continuityBurstTimer = nil
        guard monitoringEnabled, !passiveMode, isDualDeviceConfigured, !isScreenCurrentlyLocked(),
              let mgr = centralMgr, mgr.state == .poweredOn else {
            return
        }
        if !mgr.isScanning {
            mgr.scanForPeripherals(
                withServices: nil,
                options: [CBCentralManagerScanOptionAllowDuplicatesKey: true]
            )
        }
        let timer = Timer(timeInterval: duration, repeats: false) { [weak self] _ in
            guard let self = self else { return }
            self.continuityBurstTimer = nil
            if !self.scanMode && (!self.monitoringEnabled || self.configuredSlots.isEmpty || self.allConfiguredSlotsActive()) {
                self.centralMgr?.stopScan()
            }
        }
        RunLoop.main.add(timer, forMode: .common)
        continuityBurstTimer = timer
    }

    private func ensureContinuityScanTimerIfNeeded() {
        guard monitoringEnabled, !passiveMode, isDualDeviceConfigured, !isScreenCurrentlyLocked() else {
            cancelContinuityScanTimers()
            return
        }
        guard continuityScanTimer == nil else { return }
        let timer = Timer(timeInterval: 15.0, repeats: true) { [weak self] _ in
            guard let self = self else { return }
            guard self.monitoringEnabled, !self.passiveMode,
                  self.isDualDeviceConfigured, !isScreenCurrentlyLocked() else {
                self.cancelContinuityScanTimers()
                return
            }
            if self.allConfiguredSlotsActive() && !self.scanMode {
                self.startContinuityScanBurst(duration: 1.5)
            }
        }
        RunLoop.main.add(timer, forMode: .common)
        continuityScanTimer = timer
    }

    func handleScreenUnlocked(source: String, triggeredRole: String) {
        cancelPrimaryGraceTimer()
        startUnlockScanBurst()
        ensureContinuityScanTimerIfNeeded()
        backupSlot?.departedFromDeskAt = nil
        backupSlot?.lastAwayReason = nil
        if let b = backupSlot, isSlotPresentAtDesk(b) {
            b.lastDeskPresentAt = Date().timeIntervalSince1970
        }

        if !isDualDeviceConfigured {
            manualBackupOverride = false
            manualPrimaryOverride = false
            autoBackupReason = nil
            syncSingleOrClearedSessionRole()
            if let ctrl = controlledSlot(), isSlotPresentAtDesk(ctrl) {
                promoteSlotNearbyForUnlockedSession(ctrl)
            }
            presence = recomputePresenceFromSlots()
            hasInitialCloseSignal = presence
            refreshAllActiveModeTimers()
            refreshSnapshot()
            return
        }

        if manualBackupOverride {
            sessionRole = .backup
            autoBackupReason = nil
            if let b = backupSlot, isSlotPresentAtDesk(b) {
                promoteSlotNearbyForUnlockedSession(b)
            }
            presence = recomputePresenceFromSlots()
            hasInitialCloseSignal = presence
            refreshAllActiveModeTimers()
            refreshSnapshot()
            return
        }

        let now = Date().timeIntervalSince1970
        if source == "ble_auto" && triggeredRole == "primary" {
            // Never downgrade a primary-triggered BLE auto-unlock to a desk backup device.
            if let p = primarySlot {
                resetWatchLockTracking(for: p, clearManualPrimary: true)
                promoteSlotNearbyForUnlockedSession(p)
            }
            autoBackupReason = nil
            sessionRole = .primary
        } else if source == "ble_auto" && triggeredRole == "backup" {
            let priSuppressed = isPrimaryWatchSuppressedByCharging(now: now)
            if !priSuppressed && isSlotPresentAtDesk(primarySlot, now: now), let p = primarySlot {
                sessionRole = .primary
                autoBackupReason = nil
                promoteSlotNearbyForUnlockedSession(p)
            } else {
                sessionRole = .backup
                autoBackupReason = priSuppressed ? "primary_watch_locked" : nil
                if let b = backupSlot {
                    promoteSlotNearbyForUnlockedSession(b)
                }
                if !priSuppressed {
                    startPrimaryGraceWindow()
                }
            }
        } else {
            assignUnlockedDualSessionRole()
        }

        presence = recomputePresenceFromSlots()
        hasInitialCloseSignal = presence
        refreshAllActiveModeTimers()
        refreshSnapshot()
    }

    func handleScreenLocked() {
        backupSlot?.departedFromDeskAt = nil
        backupSlot?.lastAwayReason = nil
        cancelPrimaryGraceTimer()
        cancelUnlockScanBurstTimer()
        cancelContinuityScanTimers()
        refreshAllActiveModeTimers()
        refreshSnapshot()
    }

    func setSessionRoleOverride(_ rawRole: String) {
        let role = rawRole.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if !isDualDeviceConfigured {
            manualBackupOverride = false
            manualPrimaryOverride = false
            autoBackupReason = nil
            cancelPrimaryGraceTimer()
            syncSingleOrClearedSessionRole()
            presence = recomputePresenceFromSlots()
            hasInitialCloseSignal = presence
            refreshAllActiveModeTimers()
            refreshSnapshot()
            return
        }

        if role == "auto_backup" {
            cancelPrimaryGraceTimer()
            manualBackupOverride = false
            manualPrimaryOverride = false
            autoBackupReason = "primary_lost"
            sessionRole = .backup
            if let b = backupSlot, isSlotPresentAtDesk(b) {
                promoteSlotNearbyForUnlockedSession(b)
            }
            presence = recomputePresenceFromSlots()
            hasInitialCloseSignal = presence
            refreshAllActiveModeTimers()
            emitEvent([
                "type": "session_role_changed",
                "session_device_role": effectiveSessionRoleString(),
                "device_role": controlledSlot()?.role ?? "none",
                "reason": "primary_lost"
            ])
        } else if role == "backup" {
            cancelPrimaryGraceTimer()
            manualBackupOverride = true
            manualPrimaryOverride = false
            autoBackupReason = nil
            sessionRole = .backup
            if let b = backupSlot, isSlotPresentAtDesk(b) {
                promoteSlotNearbyForUnlockedSession(b)
            }
            presence = recomputePresenceFromSlots()
            hasInitialCloseSignal = presence
            refreshAllActiveModeTimers()
            emitEvent([
                "type": "session_role_changed",
                "session_device_role": effectiveSessionRoleString(),
                "device_role": controlledSlot()?.role ?? "none",
                "reason": "manual_override"
            ])
        } else {
            let now = Date().timeIntervalSince1970
            manualBackupOverride = false
            autoBackupReason = nil
            if isPrimaryWatchLockedFresh(now: now)
                || (primarySlot?.watchLockedFlag == true && (now - (primarySlot?.latestContinuity10At ?? 0.0)) <= 120.0) {
                manualPrimaryOverride = true
            } else {
                manualPrimaryOverride = false
            }
            if let p = primarySlot, isSlotPresentAtDesk(p, now: now) {
                cancelPrimaryGraceTimer()
                sessionRole = .primary
                promoteSlotNearbyForUnlockedSession(p)
                presence = true
                hasInitialCloseSignal = true
                refreshAllActiveModeTimers()
                emitEvent([
                    "type": "session_role_changed",
                    "session_device_role": effectiveSessionRoleString(),
                    "device_role": controlledSlot()?.role ?? "none",
                    "reason": "manual_override"
                ])
            } else {
                handleScreenUnlocked(source: "manual", triggeredRole: "")
                emitEvent([
                    "type": "session_role_changed",
                    "session_device_role": effectiveSessionRoleString(),
                    "device_role": controlledSlot()?.role ?? "none",
                    "reason": "manual_override"
                ])
            }
        }
    }

    private func clearApproachState(for slot: MonitoredSlot) {
        slot.approachTimer?.invalidate()
        slot.approachTimer = nil
        slot.approachDeadline = nil
        slot.approachStartedAt = nil
        slot.approachSampleCount = 0
    }

    private func reconcileInactiveSlot(
        _ slotRef: inout MonitoredSlot?,
        role: String,
        uuid: UUID?,
        cachedName: String?
    ) {
        guard let targetUUID = uuid else {
            slotRef = nil
            return
        }
        if let existing = slotRef, existing.uuid == targetUUID {
            if let cname = cachedName { existing.cachedName = cname }
        } else {
            slotRef = MonitoredSlot(role: role, uuid: targetUUID, cachedName: cachedName)
        }
    }

    private func reconcileActiveSlot(
        existing: MonitoredSlot?,
        role: String,
        targetUUID: UUID?,
        cachedName: String?,
        enabledChanged: Bool
    ) -> (slot: MonitoredSlot?, shouldStart: Bool) {
        guard let uuid = targetUUID else {
            if let old = existing {
                stopSlotMonitoring(old)
            }
            return (nil, false)
        }
        if let current = existing, current.uuid == uuid {
            if let cname = cachedName { current.cachedName = cname }
            return (current, enabledChanged)
        }
        if let old = existing {
            stopSlotMonitoring(old)
        }
        let newSlot = MonitoredSlot(role: role, uuid: uuid, cachedName: cachedName)
        return (newSlot, true)
    }

    private func stopSlotMonitoring(_ slot: MonitoredSlot) {
        clearApproachState(for: slot)
        slot.proximityTimer?.invalidate()
        slot.proximityTimer = nil
        slot.proximityDeadline = nil
        slot.signalTimer?.invalidate()
        slot.signalTimer = nil
        slot.activeModeTimer?.invalidate()
        slot.activeModeTimer = nil
        slot.activePollInterval = 2.0
        slot.connectionTimer?.invalidate()
        slot.connectionTimer = nil
        if let p = slot.peripheral {
            centralMgr?.cancelPeripheralConnection(p)
        }
        slot.peripheral = nil
        slot.currentRawRSSI = nil
        slot.currentEstimatedRSSI = nil
        slot.latestRSSIs.removeAll()
        slot.isNearby = false
        slot.deskSteadySince = nil
        slot.lastDeskPresentAt = nil
        slot.departedFromDeskAt = nil
        slot.lastAwayReason = nil
        slot.watchLockedFlag = nil
        slot.watchLockedConfirmCount = 0
        slot.watchLockedLastConfirmAt = 0.0
        slot.watchLockedConfirmed = false
    }

    private func stopMonitoringTimersAndConnections() {
        cancelPrimaryGraceTimer()
        cancelUnlockScanBurstTimer()
        cancelContinuityScanTimers()
        for slot in configuredSlots {
            stopSlotMonitoring(slot)
        }
        presence = false
        hasInitialCloseSignal = false
    }

    private func stopMonitoringInternal() {
        stopMonitoringTimersAndConnections()
        primarySlot = nil
        backupSlot = nil
        manualBackupOverride = false
        manualPrimaryOverride = false
        autoBackupReason = nil
        sessionRole = .none
    }

    private func ensureScanningIfNeeded() {
        guard let mgr = centralMgr, mgr.state == .poweredOn else { return }
        if scanMode || (monitoringEnabled && !configuredSlots.isEmpty && !allConfiguredSlotsActive()) {
            if !mgr.isScanning {
                mgr.scanForPeripherals(
                    withServices: nil,
                    options: [CBCentralManagerScanOptionAllowDuplicatesKey: true]
                )
            }
        }
    }

    func startScanningDevices() {
        scanMode = true
        ensureCentralManager()
        ensureScanningIfNeeded()
        emitEvent(["type": "scan_state", "scanning": true])
    }

    func stopScanningDevices() {
        scanMode = false
        scanEmitTimer?.invalidate()
        scanEmitTimer = nil
        for (_, dev) in devices {
            dev.scanTimer?.invalidate()
            dev.scanTimer = nil
            if let p = dev.peripheral, !isMonitoredPeripheral(p) {
                centralMgr?.cancelPeripheralConnection(p)
            }
        }
        if (!monitoringEnabled || configuredSlots.isEmpty || allConfiguredSlotsActive()),
           let mgr = centralMgr, mgr.isScanning {
            mgr.stopScan()
        }
        emitEvent(["type": "scan_state", "scanning": false])
    }

    private func startMonitoring(slot: MonitoredSlot) {
        stopSlotMonitoring(slot)
        resetSignalTimer(for: slot)
        ensureScanningIfNeeded()
    }

    private func resetSignalTimer(for slot: MonitoredSlot) {
        slot.signalTimer?.invalidate()
        slot.signalTimer = nil
        guard monitoringEnabled else { return }
        let timer = Timer.scheduledTimer(withTimeInterval: signalTimeout, repeats: false) { [weak self, weak slot] _ in
            guard let self = self, let slot = slot else { return }
            guard self.monitoringEnabled,
                  self.configuredSlots.contains(where: { $0 === slot }) else { return }

            let wasControlling = (slot === self.controlledSlot())
            let nowTimeout = Date().timeIntervalSince1970
            let wasDeskPresent = slot.isNearby
                || (slot.lastDeskPresentAt != nil && (nowTimeout - slot.lastDeskPresentAt!) <= (self.signalTimeout + 30.0))
            self.clearApproachState(for: slot)
            slot.currentRawRSSI = nil
            slot.currentEstimatedRSSI = nil
            slot.latestRSSIs.removeAll()
            slot.isNearby = false
            slot.deskSteadySince = nil
            slot.lastDeskPresentAt = nil
            if slot === self.primarySlot {
                self.resetWatchLockTracking(for: slot, clearManualPrimary: true)
            }
            slot.activeModeTimer?.invalidate()
            slot.activeModeTimer = nil
            slot.activePollInterval = 2.0
            slot.connectionTimer?.invalidate()
            slot.connectionTimer = nil
            if let peripheral = slot.peripheral {
                self.centralMgr?.cancelPeripheralConnection(peripheral)
            }
            // Active polling stops discovery when all slots connect. Resume scanning now.
            self.ensureScanningIfNeeded()
            slot.proximityTimer?.invalidate()
            slot.proximityTimer = nil
            slot.proximityDeadline = nil

            let active = self.activeSlot(btState: self.bluetoothStateString())
            if wasControlling || active == nil {
                var rssiPayload: [String: Any] = [
                    "type": "rssi_update",
                    "signal_detected": (active != nil),
                    "device_role": active?.role ?? "none"
                ]
                if let raw = active?.currentRawRSSI { rssiPayload["raw_rssi"] = raw }
                if let est = active?.currentEstimatedRSSI { rssiPayload["estimated_rssi"] = est }
                self.emitEvent(rssiPayload)
            }

            let stillPresent = self.recomputePresenceFromSlots()
            if wasControlling && !stillPresent && self.presence {
                self.presence = false
                self.hasInitialCloseSignal = false
                self.emitEvent([
                    "type": "presence_changed",
                    "presence": false,
                    "reason": "lost",
                    "device_role": slot.role
                ])
            } else {
                if !wasControlling && slot === self.backupSlot && wasDeskPresent {
                    self.handleBackupDepartedWhilePrimaryControlling(
                        slot: slot,
                        reason: "lost",
                        now: Date().timeIntervalSince1970
                    )
                }
                self.refreshSnapshot()
            }
        }
        RunLoop.main.add(timer, forMode: .common)
        slot.signalTimer = timer
    }

    private func computeEstimatedRSSI(for slot: MonitoredSlot, rssi: Int) -> Int {
        if slot.latestRSSIs.count >= latestWindowSize {
            slot.latestRSSIs.removeFirst()
        }
        slot.latestRSSIs.append(Double(rssi))
        var mean: Double = 0.0
        vDSP_meanvD(slot.latestRSSIs, 1, &mean, vDSP_Length(slot.latestRSSIs.count))
        return Int(mean)
    }

    private func confirmSlotArrival(_ slot: MonitoredSlot, rssi: Int) {
        clearApproachState(for: slot)
        let now = Date().timeIntervalSince1970
        let slotWasNearby = slot.isNearby
        let wasPresent = presence
        slot.isNearby = true
        slot.lastDeskPresentAt = now
        if slot === backupSlot {
            slot.departedFromDeskAt = nil
            slot.lastAwayReason = nil
        }
        let primaryHasFreshLockedFlag = (
            slot === primarySlot
            && slot.watchLockedFlag == true
            && (now - (slot.latestContinuity10At ?? 0.0)) <= 120.0
        )
        if !slotWasNearby {
            slot.latestRSSIs.removeAll()
            if slot === primarySlot && !primaryHasFreshLockedFlag {
                resetWatchLockTracking(for: slot, clearManualPrimary: true)
            }
        }
        if !slotWasNearby || slot.currentEstimatedRSSI == nil {
            slot.currentEstimatedRSSI = computeEstimatedRSSI(for: slot, rssi: rssi)
        }

        let lockedNow = isScreenCurrentlyLocked()
        let primarySuppressed = isPrimaryWatchSuppressedByCharging(now: now) || primaryHasFreshLockedFlag
        if isDualDeviceConfigured && lockedNow && sessionRole == .backup
            && slot === primarySlot && !slotWasNearby && !primarySuppressed {
            cancelPrimaryGraceTimer()
            manualBackupOverride = false
            autoBackupReason = nil
            sessionRole = .primary
        }

        if isDualDeviceConfigured && !manualBackupOverride {
            if sessionRole == .pending {
                if slot === primarySlot {
                    if lockedNow && primarySuppressed {
                        slot.isNearby = false
                        refreshAllActiveModeTimers()
                        refreshSnapshot()
                        return
                    }
                    sessionRole = .primary
                    autoBackupReason = nil
                } else if slot === backupSlot {
                    sessionRole = .backup
                    autoBackupReason = nil
                    if !lockedNow && !isPrimaryWatchSuppressedByCharging(now: now) {
                        startPrimaryGraceWindow()
                    }
                }
            } else if sessionRole == .backup && slot === primarySlot && !lockedNow
                        && !primarySuppressed {
                let inGraceWindow = (primaryGraceDeadline != nil && now <= primaryGraceDeadline!)
                if inGraceWindow || !slotWasNearby {
                    cancelPrimaryGraceTimer()
                    sessionRole = .primary
                    autoBackupReason = nil
                    presence = true
                    hasInitialCloseSignal = true
                    refreshAllActiveModeTimers()
                    emitEvent([
                        "type": "session_role_changed",
                        "session_device_role": "primary",
                        "device_role": "primary",
                        "reason": inGraceWindow ? "primary_grace_confirmed" : "primary_returned"
                    ])
                    if wasPresent {
                        return
                    }
                }
            }
        }

        refreshAllActiveModeTimers()

        guard slot === controlledSlot() else {
            refreshSnapshot()
            return
        }

        if !wasPresent || !presence {
            presence = true
            hasInitialCloseSignal = true
            emitEvent([
                "type": "presence_changed",
                "presence": true,
                "reason": "close",
                "rssi": rssi,
                "device_role": slot.role
            ])
        } else if !hasInitialCloseSignal {
            hasInitialCloseSignal = true
            emitEvent([
                "type": "presence_changed",
                "presence": true,
                "reason": "close_initial",
                "rssi": rssi,
                "device_role": slot.role
            ])
        } else {
            refreshSnapshot()
        }
    }

    private func scheduleApproachCheck(for slot: MonitoredSlot, interval: TimeInterval) {
        slot.approachTimer?.invalidate()
        slot.approachTimer = nil
        slot.approachDeadline = Date().timeIntervalSince1970 + interval
        let timer = Timer.scheduledTimer(withTimeInterval: interval, repeats: false) { [weak self, weak slot] _ in
            guard let self = self, let slot = slot else { return }
            slot.approachTimer = nil
            slot.approachDeadline = nil
            guard self.monitoringEnabled,
                  self.configuredSlots.contains(where: { $0 === slot }),
                  !slot.isNearby,
                  let started = slot.approachStartedAt else {
                return
            }
            let nowCb = Date().timeIntervalSince1970
            let curRaw = slot.currentRawRSSI ?? -120
            let curEst = slot.currentEstimatedRSSI ?? -120
            let seenAge = nowCb - (slot.lastSeenAt ?? 0.0)
            let keepThreshold = max(self.lockRSSI, self.unlockRSSI - 8)
            if (curRaw >= self.unlockRSSI || curEst >= self.unlockRSSI) && slot.approachSampleCount >= 2 && seenAge <= 2.5 {
                self.confirmSlotArrival(slot, rssi: max(curRaw, curEst))
            } else if curRaw >= keepThreshold && seenAge <= 2.5 && (nowCb - started) < (self.approachDelay + 1.2) {
                self.scheduleApproachCheck(for: slot, interval: 0.5)
            } else {
                self.clearApproachState(for: slot)
                self.refreshAllActiveModeTimers()
                self.refreshSnapshot()
            }
        }
        RunLoop.main.add(timer, forMode: .common)
        slot.approachTimer = timer
    }

    private func updateMonitoredSlot(_ slot: MonitoredSlot, rssi: Int) {
        guard monitoringEnabled else { return }
        let now = Date().timeIntervalSince1970
        let prevSeenAt = slot.lastSeenAt
        if let prev = prevSeenAt, (now - prev) > 8.0 {
            slot.latestRSSIs.removeAll()
        }
        slot.currentRawRSSI = rssi
        slot.lastSeenAt = now

        if slot.isNearby {
            let estimated = computeEstimatedRSSI(for: slot, rssi: rssi)
            slot.currentEstimatedRSSI = estimated
            if slot === controlledSlot() && !presence && rssi >= unlockRSSI {
                confirmSlotArrival(slot, rssi: rssi)
            }
        } else {
            let estimated = computeEstimatedRSSI(for: slot, rssi: rssi)
            slot.currentEstimatedRSSI = estimated
            if rssi >= unlockRSSI {
                if approachDelay <= 0 {
                    confirmSlotArrival(slot, rssi: rssi)
                } else if slot.approachStartedAt == nil {
                    slot.approachStartedAt = now
                    slot.approachSampleCount = 1
                    scheduleApproachCheck(for: slot, interval: approachDelay)
                    if slot.activeModeTimer != nil {
                        ensureActiveModeTimer(for: slot)
                    }
                } else {
                    slot.approachSampleCount += 1
                    if (now - slot.approachStartedAt!) >= max(0.0, approachDelay - 0.05) && slot.approachSampleCount >= 2 {
                        confirmSlotArrival(slot, rssi: rssi)
                    }
                }
            } else if rssi < max(lockRSSI, unlockRSSI - 8) {
                if slot.approachStartedAt != nil {
                    clearApproachState(for: slot)
                    refreshAllActiveModeTimers()
                } else {
                    clearApproachState(for: slot)
                }
            }
        }

        let estimated = slot.currentEstimatedRSSI ?? rssi
        if estimated >= max(lockRSSI, unlockRSSI - 8) {
            if slot.deskSteadySince == nil {
                slot.deskSteadySince = now
            }
        } else {
            slot.deskSteadySince = nil
        }

        if isDualDeviceConfigured && !manualBackupOverride && !isScreenCurrentlyLocked()
            && sessionRole == .backup && slot === primarySlot
            && !isPrimaryWatchSuppressedByCharging(now: now)
            && !(slot.watchLockedFlag == true && (now - (slot.latestContinuity10At ?? 0.0)) <= 120.0) {
            let inGrace = (primaryGraceDeadline != nil && now <= primaryGraceDeadline!)
            let steadyAtDesk = (
                (slot.isNearby && estimated >= lockRSSI)
                || (estimated >= max(lockRSSI, unlockRSSI - 8)
                    && slot.deskSteadySince != nil
                    && (now - slot.deskSteadySince!) >= 3.0)
            )
            if (inGrace && estimated >= lockRSSI) || steadyAtDesk {
                cancelPrimaryGraceTimer()
                sessionRole = .primary
                autoBackupReason = nil
                promoteSlotNearbyForUnlockedSession(slot)
                presence = true
                hasInitialCloseSignal = true
                refreshAllActiveModeTimers()
                emitEvent([
                    "type": "session_role_changed",
                    "session_device_role": "primary",
                    "device_role": "primary",
                    "reason": inGrace ? "primary_grace_confirmed" : "primary_desk_reclaimed"
                ])
            }
        }

        if estimated >= lockRSSI {
            slot.lastDeskPresentAt = now
            slot.departedFromDeskAt = nil
            slot.lastAwayReason = nil
            if let timer = slot.proximityTimer {
                timer.invalidate()
                slot.proximityTimer = nil
                slot.proximityDeadline = nil
            }
            if slot === backupSlot && isDualDeviceConfigured && !manualBackupOverride
                && !manualPrimaryOverride && !isScreenCurrentlyLocked()
                && sessionRole == .primary && isPrimaryWatchSuppressedByCharging(now: now) {
                cancelPrimaryGraceTimer()
                sessionRole = .backup
                autoBackupReason = "primary_watch_locked"
                promoteSlotNearbyForUnlockedSession(slot)
                presence = true
                hasInitialCloseSignal = true
                refreshAllActiveModeTimers()
                var roleEv: [String: Any] = [
                    "type": "session_role_changed",
                    "session_device_role": "backup",
                    "device_role": "backup",
                    "reason": "primary_watch_locked"
                ]
                if let c10 = primarySlot?.latestContinuity10HeaderHex, !c10.isEmpty {
                    roleEv["continuity_10_hex"] = c10
                }
                emitEvent(roleEv)
            }
        } else if slot.isNearby && slot.proximityTimer == nil {
            let deadline = Date().timeIntervalSince1970 + proximityTimeout
            slot.proximityDeadline = deadline
            let timer = Timer.scheduledTimer(withTimeInterval: proximityTimeout, repeats: false) { [weak self, weak slot] _ in
                guard let self = self, let slot = slot else { return }
                slot.proximityTimer = nil
                slot.proximityDeadline = nil
                guard self.configuredSlots.contains(where: { $0 === slot }) else { return }
                if slot.isNearby {
                    slot.isNearby = false
                    slot.latestRSSIs.removeAll()
                    slot.deskSteadySince = nil
                    if slot === self.primarySlot {
                        self.resetWatchLockTracking(for: slot, clearManualPrimary: true)
                    }
                    self.refreshAllActiveModeTimers()
                    let wasControlling = (slot === self.controlledSlot())
                    let stillPresent = self.recomputePresenceFromSlots()
                    if wasControlling && !stillPresent && self.presence {
                        self.presence = false
                        self.hasInitialCloseSignal = false
                        var ev: [String: Any] = [
                            "type": "presence_changed",
                            "presence": false,
                            "reason": "away",
                            "device_role": slot.role
                        ]
                        if let est = slot.currentEstimatedRSSI {
                            ev["rssi"] = est
                        }
                        self.emitEvent(ev)
                    } else {
                        if !wasControlling && slot === self.backupSlot {
                            self.handleBackupDepartedWhilePrimaryControlling(
                                slot: slot,
                                reason: "away",
                                now: Date().timeIntervalSince1970
                            )
                        }
                        self.refreshSnapshot()
                    }
                }
            }
            RunLoop.main.add(timer, forMode: .common)
            slot.proximityTimer = timer
        } else if slot === backupSlot && !slot.isNearby && slot.proximityTimer == nil
                    && slot.departedFromDeskAt == nil && slot.lastDeskPresentAt != nil
                    && (now - slot.lastDeskPresentAt!) <= 30.0
                    && isDualDeviceConfigured && !isScreenCurrentlyLocked()
                    && sessionRole == .primary {
            let deadline = Date().timeIntervalSince1970 + proximityTimeout
            slot.proximityDeadline = deadline
            let timer = Timer.scheduledTimer(withTimeInterval: proximityTimeout, repeats: false) { [weak self, weak slot] _ in
                guard let self = self, let slot = slot else { return }
                slot.proximityTimer = nil
                slot.proximityDeadline = nil
                guard self.configuredSlots.contains(where: { $0 === slot }) else { return }
                if (slot.currentEstimatedRSSI ?? -120) < self.lockRSSI {
                    self.handleBackupDepartedWhilePrimaryControlling(
                        slot: slot,
                        reason: "away",
                        now: Date().timeIntervalSince1970
                    )
                    self.refreshSnapshot()
                }
            }
            RunLoop.main.add(timer, forMode: .common)
            slot.proximityTimer = timer
        }

        let suppressWeakPassiveSignalReset = (
            slot.isNearby
            && slot.activeModeTimer == nil
            && rssi < lockRSSI
            && slot.signalTimer != nil
        )
        if !suppressWeakPassiveSignalReset {
            resetSignalTimer(for: slot)
        }
        let nowTs = Date().timeIntervalSince1970
        if (nowTs - lastRssiEmitAt) >= 0.25 {
            lastRssiEmitAt = nowTs
            if let active = activeSlot(btState: bluetoothStateString()) {
                emitEvent([
                    "type": "rssi_update",
                    "signal_detected": true,
                    "raw_rssi": active.currentRawRSSI ?? rssi,
                    "estimated_rssi": active.currentEstimatedRSSI ?? estimated,
                    "device_role": active.role,
                    "active": (active.activeModeTimer != nil && !passiveMode)
                ])
            } else {
                refreshSnapshotIfStale(maxAge: 0.25)
            }
        } else {
            refreshSnapshotIfStale(maxAge: 0.25)
        }
    }

    private func resetDeviceScanTimer(_ device: LumiDiscoveredDevice) {
        device.scanTimer?.invalidate()
        let timeout = max(30.0, signalTimeout)
        let timer = Timer(timeInterval: timeout, repeats: false) { [weak self] _ in
            guard let self = self else { return }
            if let p = device.peripheral, !self.isMonitoredPeripheral(p) {
                self.centralMgr?.cancelPeripheralConnection(p)
            }
            self.devices.removeValue(forKey: device.uuid)
            self.scheduleScanUpdateEmit()
        }
        RunLoop.main.add(timer, forMode: .default)
        device.scanTimer = timer
    }

    private func connectMonitoredSlot(_ slot: MonitoredSlot) {
        guard let mgr = centralMgr, let p = slot.peripheral, !passiveMode else { return }
        p.readRSSI()
        guard p.state == .disconnected else { return }
        mgr.connect(p, options: nil)
        slot.connectionTimer?.invalidate()
        let timer = Timer.scheduledTimer(withTimeInterval: 60.0, repeats: false) { [weak self, weak slot] _ in
            guard let self = self else { return }
            let target = slot?.peripheral ?? p
            if target.state == .connecting {
                self.centralMgr?.cancelPeripheralConnection(target)
            }
        }
        RunLoop.main.add(timer, forMode: .common)
        slot.connectionTimer = timer
    }

    // MARK: - CBCentralManagerDelegate

    func centralManagerDidUpdateState(_ central: CBCentralManager) {
        let st = bluetoothStateString()
        if central.state == .poweredOn {
            ensureScanningIfNeeded()
        } else if central.state == .poweredOff || central.state == .unauthorized {
            stopMonitoringTimersAndConnections()
        }
        emitEvent([
            "type": "bluetooth_state",
            "state": st,
            "auth": bluetoothAuthString()
        ])
    }

    func centralManager(
        _ central: CBCentralManager,
        didDiscover peripheral: CBPeripheral,
        advertisementData: [String: Any],
        rssi RSSI: NSNumber
    ) {
        let rawVal = RSSI.intValue
        guard rawVal < 0 && rawVal >= -115 else {
            return
        }

        let mfgData = advertisementData[CBAdvertisementDataManufacturerDataKey] as? Data

        if monitoringEnabled, let targetSlot = slot(for: peripheral.identifier) {
            if targetSlot.peripheral == nil {
                targetSlot.peripheral = peripheral
            }
            var parsedContinuityHex: String? = nil
            var parsedContinuityChanged = false
            let nowTs = Date().timeIntervalSince1970
            if let mfg = mfgData {
                targetSlot.latestAdvData = mfg
                if let hex = extractAppleContinuity10HeaderHex(mfg) {
                    parsedContinuityHex = hex
                    parsedContinuityChanged = (targetSlot.latestContinuity10HeaderHex != hex)
                    targetSlot.latestContinuity10HeaderHex = hex
                    targetSlot.latestContinuity10At = nowTs
                    if isPrimarySlotWatchLockEligible(targetSlot),
                       let locked = parseAppleWatchLockedFlag(fromContinuity10Hex: hex) {
                        targetSlot.watchLockedFlag = locked
                    }
                }
            }
            if targetSlot.activeModeTimer == nil {
                updateMonitoredSlot(targetSlot, rssi: rawVal)
                if !passiveMode {
                    connectMonitoredSlot(targetSlot)
                }
            }
            if let hex = parsedContinuityHex {
                handlePrimaryContinuity10Update(for: targetSlot, hex: hex, now: nowTs)
                if parsedContinuityChanged {
                    refreshSnapshot()
                }
            }
        }

        let isTarget = isMonitoredUUID(peripheral.identifier)
        if scanMode || (monitoringEnabled && isTarget) {
            if let uuids = advertisementData[CBAdvertisementDataServiceUUIDsKey] as? [CBUUID] {
                if uuids.contains(kExposureNotificationUUID) && !isTarget {
                    return
                }
            }
            if let existing = devices[peripheral.identifier] {
                existing.rssi = rawVal
                existing.lastSeenAt = Date().timeIntervalSince1970
                if existing.peripheral == nil {
                    existing.peripheral = peripheral
                }
                if let mfg = mfgData {
                    existing.advData = mfg
                }
                if let localName = advertisementData[CBAdvertisementDataLocalNameKey] as? String,
                   !localName.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                    existing.advLocalName = localName.trimmingCharacters(in: .whitespacesAndNewlines)
                }
                resetDeviceScanTimer(existing)
                if scanMode {
                    scheduleScanUpdateEmit()
                } else {
                    refreshSnapshotIfStale(maxAge: 0.25)
                }
            } else if rawVal >= thresholdRSSI || isTarget {
                let dev = LumiDiscoveredDevice(uuid: peripheral.identifier)
                dev.peripheral = peripheral
                dev.rssi = rawVal
                dev.lastSeenAt = Date().timeIntervalSince1970
                dev.advData = mfgData
                if let localName = advertisementData[CBAdvertisementDataLocalNameKey] as? String,
                   !localName.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                    dev.advLocalName = localName.trimmingCharacters(in: .whitespacesAndNewlines)
                }
                devices[peripheral.identifier] = dev
                if scanMode {
                    central.connect(peripheral, options: nil)
                }
                resetDeviceScanTimer(dev)
                scheduleScanUpdateEmit()
            }
        }
    }

    func centralManager(_ central: CBCentralManager, didConnect peripheral: CBPeripheral) {
        peripheral.delegate = self
        if scanMode || devices[peripheral.identifier]?.model == nil || devices[peripheral.identifier]?.gapDeviceName == nil {
            peripheral.discoverServices([kGenericAccessUUID, kDeviceInformationUUID])
        }
        if monitoringEnabled, let targetSlot = slot(for: peripheral), !passiveMode {
            targetSlot.connectionTimer?.invalidate()
            targetSlot.connectionTimer = nil
            peripheral.readRSSI()
        }
    }

    func centralManager(_ central: CBCentralManager, didDisconnectPeripheral peripheral: CBPeripheral, error: Error?) {
        guard monitoringEnabled, let targetSlot = slot(for: peripheral) else { return }
        targetSlot.connectionTimer?.invalidate()
        targetSlot.connectionTimer = nil
        targetSlot.activeModeTimer?.invalidate()
        targetSlot.activeModeTimer = nil
        targetSlot.activePollInterval = 2.0
        targetSlot.latestRSSIs.removeAll()
        ensureScanningIfNeeded()
        refreshSnapshot()
    }

    func centralManager(_ central: CBCentralManager, didFailToConnect peripheral: CBPeripheral, error: Error?) {
        guard monitoringEnabled, let targetSlot = slot(for: peripheral) else { return }
        targetSlot.connectionTimer?.invalidate()
        targetSlot.connectionTimer = nil
        targetSlot.activeModeTimer?.invalidate()
        targetSlot.activeModeTimer = nil
        targetSlot.activePollInterval = 2.0
        ensureScanningIfNeeded()
        refreshSnapshot()
    }

    // MARK: - CBPeripheralDelegate

    private func desiredActivePollInterval(for slot: MonitoredSlot) -> TimeInterval {
        if !slot.isNearby || slot.approachStartedAt != nil || isScreenCurrentlyLocked() {
            return 0.5
        }
        return 2.0
    }

    private func ensureActiveModeTimer(for slot: MonitoredSlot) {
        guard monitoringEnabled, !passiveMode,
              configuredSlots.contains(where: { $0 === slot }),
              slot.peripheral != nil else {
            slot.activeModeTimer?.invalidate()
            slot.activeModeTimer = nil
            slot.activePollInterval = 2.0
            return
        }
        let desired = desiredActivePollInterval(for: slot)
        if slot.activeModeTimer != nil && abs(slot.activePollInterval - desired) <= 0.05 {
            return
        }
        slot.activeModeTimer?.invalidate()
        slot.activePollInterval = desired
        let timer = Timer(timeInterval: desired, repeats: true) { [weak self, weak slot] _ in
            guard let self = self, let slot = slot else { return }
            guard self.monitoringEnabled, !self.passiveMode,
                  self.configuredSlots.contains(where: { $0 === slot }),
                  let p = slot.peripheral else {
                slot.activeModeTimer?.invalidate()
                slot.activeModeTimer = nil
                slot.activePollInterval = 2.0
                return
            }
            if Date().timeIntervalSince1970 > slot.lastReadAt + 10.0 {
                self.centralMgr?.cancelPeripheralConnection(p)
                slot.activeModeTimer?.invalidate()
                slot.activeModeTimer = nil
                slot.activePollInterval = 2.0
                slot.latestRSSIs.removeAll()
                self.ensureScanningIfNeeded()
                self.refreshSnapshot()
            } else if p.state == .connected {
                p.readRSSI()
            } else {
                self.connectMonitoredSlot(slot)
            }
        }
        RunLoop.main.add(timer, forMode: .common)
        slot.activeModeTimer = timer
    }

    private func refreshAllActiveModeTimers() {
        for slot in configuredSlots where slot.activeModeTimer != nil && !passiveMode {
            ensureActiveModeTimer(for: slot)
        }
    }

    func peripheral(_ peripheral: CBPeripheral, didReadRSSI RSSI: NSNumber, error: Error?) {
        guard monitoringEnabled,
              let targetSlot = slot(for: peripheral),
              targetSlot.peripheral == peripheral else {
            return
        }
        if error != nil {
            if !passiveMode {
                if peripheral.state == .connected {
                    ensureActiveModeTimer(for: targetSlot)
                } else {
                    targetSlot.activeModeTimer?.invalidate()
                    targetSlot.activeModeTimer = nil
                    targetSlot.activePollInterval = 2.0
                    targetSlot.latestRSSIs.removeAll()
                    ensureScanningIfNeeded()
                }
                refreshSnapshot()
            }
            return
        }
        let rawVal = RSSI.intValue
        guard rawVal < 0 && rawVal >= -115 else { return }

        targetSlot.lastReadAt = Date().timeIntervalSince1970
        updateMonitoredSlot(targetSlot, rssi: rawVal)

        if !passiveMode {
            let wasNil = (targetSlot.activeModeTimer == nil)
            ensureActiveModeTimer(for: targetSlot)
            ensureContinuityScanTimerIfNeeded()
            if !scanMode && allConfiguredSlotsActive() {
                centralMgr?.stopScan()
            }
            if wasNil {
                refreshSnapshot()
            }
        }
    }

    func peripheral(_ peripheral: CBPeripheral, didDiscoverServices error: Error?) {
        guard let services = peripheral.services else { return }
        for service in services {
            if service.uuid == kDeviceInformationUUID {
                peripheral.discoverCharacteristics([kManufacturerNameUUID, kModelNameUUID], for: service)
            } else if service.uuid == kGenericAccessUUID {
                peripheral.discoverCharacteristics([kDeviceNameCharUUID], for: service)
            }
        }
    }

    func peripheral(
        _ peripheral: CBPeripheral,
        didDiscoverCharacteristicsFor service: CBService,
        error: Error?
    ) {
        guard let chars = service.characteristics else { return }
        for ch in chars where ch.uuid == kManufacturerNameUUID || ch.uuid == kModelNameUUID || ch.uuid == kDeviceNameCharUUID {
            peripheral.readValue(for: ch)
        }
    }

    func peripheral(
        _ peripheral: CBPeripheral,
        didUpdateValueFor characteristic: CBCharacteristic,
        error: Error?
    ) {
        guard let data = characteristic.value,
              let text = String(data: data, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines),
              !text.isEmpty,
              let dev = devices[peripheral.identifier] else {
            return
        }
        if characteristic.uuid == kManufacturerNameUUID {
            dev.manufacturer = text
        } else if characteristic.uuid == kModelNameUUID {
            dev.model = text
        } else if characteristic.uuid == kDeviceNameCharUUID {
            dev.gapDeviceName = text
        }
        if let targetSlot = slot(for: peripheral.identifier), targetSlot.peripheral == peripheral {
            targetSlot.cachedName = dev.friendlyName
        }
        if dev.manufacturer != nil && dev.model != nil && !isMonitoredPeripheral(peripheral) {
            centralMgr?.cancelPeripheralConnection(peripheral)
        }
        scheduleScanUpdateEmit()
    }

    func peripheral(_ peripheral: CBPeripheral, didModifyServices invalidatedServices: [CBService]) {
        peripheral.discoverServices([kGenericAccessUUID, kDeviceInformationUUID])
    }

    // MARK: - Media & Password Modal

    func pauseMediaIfPlaying() {
        lumi_media_remote_get_playing(DispatchQueue.main) { [weak self] supported, playing in
            guard let self = self, supported == 1 else { return }
            self.nowPlayingWasPlaying = (playing == 1)
            if self.nowPlayingWasPlaying {
                _ = lumi_media_remote_send_command(1) // kMRPause = 1
            }
        }
    }

    func resumeMediaIfPaused() {
        guard nowPlayingWasPlaying else { return }
        nowPlayingWasPlaying = false
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) {
            _ = lumi_media_remote_send_command(0) // kMRPlay = 0
        }
    }

    func showPasswordPromptModal(lang: String) {
        let isEn = (lang.lowercased() == "en")
        let alert = NSAlert()
        alert.alertStyle = .informational
        alert.messageText = isEn ? "Set macOS Login Password for Lumi" : "设置 Lumi 自动解锁密码"
        alert.informativeText = isEn
            ? "Stored exclusively in your local macOS Keychain (Lumi Auto Unlock) and never saved to config files or logs. After a reboot or logout, macOS still requires entering your password manually once."
            : "密码仅加密保存在本机 macOS 系统钥匙串（Lumi Auto Unlock）中，绝不写入配置文件、日志或网页。重启或注销后的首次登录仍受 macOS 系统限制需手动输入。"
        alert.addButton(withTitle: isEn ? "Save to Keychain" : "保存到钥匙串")
        alert.addButton(withTitle: isEn ? "Cancel" : "取消")

        let field = NSSecureTextField(frame: NSRect(x: 0, y: 0, width: 280, height: 24))
        field.placeholderString = isEn ? "macOS account password" : "当前 macOS 登录密码"
        alert.accessoryView = field
        alert.window.initialFirstResponder = field

        NSApp.activate(ignoringOtherApps: true)
        let response = alert.runModal()
        if response == .alertFirstButtonReturn {
            let pw = field.stringValue
            field.stringValue = ""
            if pw.isEmpty {
                emitEvent([
                    "type": "password_updated",
                    "saved": false,
                    "has_password": lumiHasStoredPassword(),
                    "reason": "empty"
                ])
                return
            }
            let status = lumiStorePassword(pw)
            emitEvent([
                "type": "password_updated",
                "saved": (status == errSecSuccess),
                "status": Int(status),
                "has_password": lumiHasStoredPassword()
            ])
        } else {
            field.stringValue = ""
            emitEvent([
                "type": "password_updated",
                "saved": false,
                "cancelled": true,
                "has_password": lumiHasStoredPassword()
            ])
        }
    }

    func shutdown() {
        stopScanningDevices()
        stopMonitoringInternal()
        centralMgr?.stopScan()
        refreshSnapshot()
    }
}

private func runOnMainAsync(_ block: @escaping () -> Void) {
    if Thread.isMainThread {
        block()
    } else {
        DispatchQueue.main.async(execute: block)
    }
}

// MARK: - C ABI Exports

@_cdecl("lumi_ble_register_callback")
public func lumi_ble_register_callback(_ cb: LumiBLEEventCallback?) {
    LumiBLEController.shared.setCallback(cb)
}

@_cdecl("lumi_ble_configure")
public func lumi_ble_configure(_ jsonPtr: UnsafePointer<CChar>?) {
    guard let ptr = jsonPtr else { return }
    let json = String(cString: ptr)
    runOnMainAsync {
        LumiBLEController.shared.configure(from: json)
    }
}

@_cdecl("lumi_ble_start_scan")
public func lumi_ble_start_scan() {
    runOnMainAsync {
        LumiBLEController.shared.startScanningDevices()
    }
}

@_cdecl("lumi_ble_stop_scan")
public func lumi_ble_stop_scan() {
    runOnMainAsync {
        LumiBLEController.shared.stopScanningDevices()
    }
}

@_cdecl("lumi_ble_copy_state_json")
public func lumi_ble_copy_state_json() -> UnsafeMutablePointer<CChar>? {
    if Thread.isMainThread {
        LumiBLEController.shared.refreshSnapshotIfStale(maxAge: 0.25)
    } else {
        DispatchQueue.main.async {
            LumiBLEController.shared.refreshSnapshotIfStale(maxAge: 0.25)
        }
    }
    let json = LumiBLEController.shared.copySnapshotJSON()
    return strdup(json)
}

@_cdecl("lumi_ble_free_string")
public func lumi_ble_free_string(_ ptr: UnsafeMutablePointer<CChar>?) {
    if let p = ptr {
        free(p)
    }
}

@_cdecl("lumi_ble_wake_display")
public func lumi_ble_wake_display() {
    lumi_wake_display()
}

@_cdecl("lumi_ble_sleep_display")
public func lumi_ble_sleep_display() {
    lumi_sleep_display()
}

@_cdecl("lumi_ble_lock_screen")
public func lumi_ble_lock_screen(_ useScreensaver: Int32, _ sleepDisp: Int32) -> Int32 {
    if useScreensaver != 0 {
        runOnMainAsync {
            let ssURL = URL(fileURLWithPath: "/System/Library/CoreServices/ScreenSaverEngine.app")
            NSWorkspace.shared.openApplication(at: ssURL, configuration: NSWorkspace.OpenConfiguration(), completionHandler: nil)
        }
        return 0
    }
    let rc = lumi_sac_lock_screen()
    if sleepDisp != 0 {
        lumi_sleep_display()
    }
    return Int32(rc)
}

@_cdecl("lumi_ble_is_screen_locked")
public func lumi_ble_is_screen_locked() -> Int32 {
    return isScreenCurrentlyLocked() ? 1 : 0
}

@_cdecl("lumi_ble_check_accessibility")
public func lumi_ble_check_accessibility(_ prompt: Int32) -> Int32 {
    if prompt != 0 {
        let key = kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String
        let trusted = AXIsProcessTrustedWithOptions([key: true] as CFDictionary)
        return trusted ? 1 : 0
    }
    return AXIsProcessTrusted() ? 1 : 0
}

@_cdecl("lumi_ble_has_password")
public func lumi_ble_has_password() -> Int32 {
    return lumiHasStoredPassword() ? 1 : 0
}

/// 1 = password readable without UI, 0 = not stored, -5 = stored but this
/// binary cannot read it silently (ACL / re-signed app), -2 = other error.
@_cdecl("lumi_ble_password_readable")
public func lumi_ble_password_readable() -> Int32 {
    return lumiPasswordReadable()
}

@_cdecl("lumi_ble_clear_password")
public func lumi_ble_clear_password() -> Int32 {
    let st = lumiDeletePassword()
    runOnMainAsync {
        LumiBLEController.shared.refreshSnapshot()
    }
    return Int32(st)
}

@_cdecl("lumi_ble_prompt_password")
public func lumi_ble_prompt_password(_ langPtr: UnsafePointer<CChar>?) {
    let lang = langPtr != nil ? String(cString: langPtr!) : "zh"
    runOnMainAsync {
        LumiBLEController.shared.showPasswordPromptModal(lang: lang)
    }
}

@_cdecl("lumi_ble_submit_unlock_keystrokes")
public func lumi_ble_submit_unlock_keystrokes(_ dismissScreensaver: Int32) -> Int32 {
    return lumiTypeKeychainPassword(dismissScreensaver: dismissScreensaver != 0)
}

@_cdecl("lumi_ble_pause_media_if_playing")
public func lumi_ble_pause_media_if_playing() {
    runOnMainAsync {
        LumiBLEController.shared.pauseMediaIfPlaying()
    }
}

@_cdecl("lumi_ble_resume_media_if_paused")
public func lumi_ble_resume_media_if_paused() {
    runOnMainAsync {
        LumiBLEController.shared.resumeMediaIfPaused()
    }
}

@_cdecl("lumi_ble_media_remote_supported")
public func lumi_ble_media_remote_supported() -> Int32 {
    return Int32(lumi_media_remote_available())
}

@_cdecl("lumi_ble_notify_screen_unlocked")
public func lumi_ble_notify_screen_unlocked(
    _ sourcePtr: UnsafePointer<CChar>?,
    _ triggeredRolePtr: UnsafePointer<CChar>?
) {
    let source = sourcePtr != nil ? String(cString: sourcePtr!) : "manual"
    let triggeredRole = triggeredRolePtr != nil ? String(cString: triggeredRolePtr!) : ""
    runOnMainAsync {
        LumiBLEController.shared.handleScreenUnlocked(source: source, triggeredRole: triggeredRole)
    }
}

@_cdecl("lumi_ble_notify_screen_locked")
public func lumi_ble_notify_screen_locked() {
    runOnMainAsync {
        LumiBLEController.shared.handleScreenLocked()
    }
}

@_cdecl("lumi_ble_set_session_role")
public func lumi_ble_set_session_role(_ rolePtr: UnsafePointer<CChar>?) {
    let role = rolePtr != nil ? String(cString: rolePtr!) : "auto"
    runOnMainAsync {
        LumiBLEController.shared.setSessionRoleOverride(role)
    }
}

@_cdecl("lumi_ble_parse_watch_locked_hex")
public func lumi_ble_parse_watch_locked_hex(_ hexPtr: UnsafePointer<CChar>?) -> Int32 {
    guard let ptr = hexPtr else { return -1 }
    let hex = String(cString: ptr)
    guard let locked = parseAppleWatchLockedFlag(fromContinuity10Hex: hex) else {
        return -1
    }
    return locked ? 1 : 0
}

@_cdecl("lumi_ble_shutdown")
public func lumi_ble_shutdown() {
    runOnMainAsync {
        LumiBLEController.shared.shutdown()
    }
    WirelessManager.shared.stop()
}

// MARK: - Wireless Peripheral & Audio C ABI Exports

@_cdecl("lumi_wireless_register_callback")
public func lumi_wireless_register_callback(_ cb: LumiWirelessChangeCallback?) {
    WirelessManager.shared.setChangeCallback(cb)
}

@_cdecl("lumi_wireless_start")
public func lumi_wireless_start() {
    WirelessManager.shared.start()
}

@_cdecl("lumi_wireless_stop")
public func lumi_wireless_stop() {
    WirelessManager.shared.stop()
}

@_cdecl("lumi_wireless_copy_snapshot_json")
public func lumi_wireless_copy_snapshot_json(_ forceRefresh: Int32) -> UnsafeMutablePointer<CChar>? {
    let json = WirelessManager.shared.copySnapshotJSON(forceRefresh: forceRefresh != 0)
    return strdup(json)
}

@_cdecl("lumi_wireless_audio_action_json")
public func lumi_wireless_audio_action_json(
    _ deviceIDPtr: UnsafePointer<CChar>?,
    _ actionPtr: UnsafePointer<CChar>?
) -> UnsafeMutablePointer<CChar>? {
    let devID = deviceIDPtr != nil ? String(cString: deviceIDPtr!) : ""
    let action = actionPtr != nil ? String(cString: actionPtr!) : ""
    let json = WirelessManager.shared.performAudioActionJSON(deviceID: devID, action: action)
    return strdup(json)
}
