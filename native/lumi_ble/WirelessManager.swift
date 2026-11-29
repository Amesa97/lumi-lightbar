/*
 * Lumi Native Multi-Source Wireless Peripheral & Audio Manager
 * Copyright (c) 2026 Lumi Contributors (GPL-3.0-or-later)
 *
 * Clean-room implementation built exclusively on public macOS frameworks:
 * - IOBluetooth & CoreBluetooth (Bluetooth Classic / BLE GATT 0x180F Battery)
 * - CoreAudio (1-click audio output status & default output routing)
 * - GameController (DualSense / Xbox / MFi controller battery)
 * - C USB/HID++/Razer/IORegistry collector (lumi_usb_hid_collect_json, zero Input Monitoring TCC)
 *
 * Privacy invariant: All hardware addresses, UUIDs, and serial numbers are hashed locally
 * into opaque `wdev_<12hex>` IDs and never leave native memory.
 */

import Cocoa
import CoreAudio
import CoreBluetooth
import CryptoKit
import Foundation
import GameController
import IOBluetooth

public typealias LumiWirelessChangeCallback = @convention(c) () -> Void

private let kBLEBatteryServiceUUID = CBUUID(string: "180F")
private let kBLEBatteryLevelCharUUID = CBUUID(string: "2A19")
private let kBLEHidServiceUUID = CBUUID(string: "1812")
private let kBLEDeviceInfoServiceUUID = CBUUID(string: "180A")

private func wirelessOpaqueID(for rawKey: String) -> String {
    let material = "\(NSUserName()):lumi-wireless-v1:\(rawKey.lowercased())"
    let digest = SHA256.hash(data: Data(material.utf8))
    let prefixHex = digest.prefix(6).map { String(format: "%02x", $0) }.joined()
    return "wdev_\(prefixHex)"
}

private func normalizeDeviceKey(_ name: String) -> String {
    let trimmed = name.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    let collapsed = trimmed.replacingOccurrences(
        of: "\\s+",
        with: " ",
        options: .regularExpression
    )
    return collapsed
}

private func canonicalMergeFamily(name: String, category: String) -> String {
    let norm = normalizeDeviceKey(name)
    if norm.contains("bwv4") || (norm.contains("blackwidow") && norm.contains("v4") && norm.contains("75")) {
        return "\(category):razer_bwv4_pro_75"
    }
    if norm.contains("aula") && norm.contains("75") {
        return "\(category):aula_f75"
    }
    if norm.contains("g913") && norm.contains("tkl") {
        return "\(category):logitech_g913_tkl"
    }
    if norm.contains("superlight 2") {
        return "\(category):logitech_gpx2"
    }
    if norm.contains("superlight") {
        return "\(category):logitech_gpx"
    }
    if norm.contains("dualsense edge") {
        return "\(category):sony_dualsense_edge"
    }
    if norm.contains("m-pencil 3") || norm.contains("m-pencil") {
        return "\(category):huawei_mpencil"
    }
    return "\(category):\(norm)"
}

private func btOptionalInt(_ dev: IOBluetoothDevice, _ selectorName: String) -> Int? {
    let sel = NSSelectorFromString(selectorName)
    guard dev.responds(to: sel) else { return nil }
    guard let val = dev.value(forKey: selectorName) else { return nil }
    if let num = val as? NSNumber {
        return num.intValue
    }
    if let flag = val as? Bool {
        return flag ? 1 : 0
    }
    return nil
}

private func btValidPercent(_ raw: Int?) -> Int? {
    guard let v = raw, v > 0, v <= 100 else { return nil }
    return v
}

private struct CoreAudioEndpointInfo {
    let deviceID: AudioDeviceID
    let name: String
    let normalizedName: String
    let transportType: UInt32
    let isBluetooth: Bool
    let isDefaultOutput: Bool
}

private func currentDefaultOutputAudioDeviceID() -> AudioDeviceID {
    var addr = AudioObjectPropertyAddress(
        mSelector: kAudioHardwarePropertyDefaultOutputDevice,
        mScope: kAudioObjectPropertyScopeGlobal,
        mElement: AudioObjectPropertyElement(0)
    )
    var devID: AudioDeviceID = kAudioObjectUnknown
    var size = UInt32(MemoryLayout<AudioDeviceID>.size)
    let status = AudioObjectGetPropertyData(
        AudioObjectID(kAudioObjectSystemObject),
        &addr,
        0,
        nil,
        &size,
        &devID
    )
    return status == noErr ? devID : kAudioObjectUnknown
}

private func setDefaultOutputAudioDeviceID(_ targetID: AudioDeviceID) -> Bool {
    guard targetID != kAudioObjectUnknown else { return false }
    var addr = AudioObjectPropertyAddress(
        mSelector: kAudioHardwarePropertyDefaultOutputDevice,
        mScope: kAudioObjectPropertyScopeGlobal,
        mElement: AudioObjectPropertyElement(0)
    )
    var mutableID = targetID
    let size = UInt32(MemoryLayout<AudioDeviceID>.size)
    let status = AudioObjectSetPropertyData(
        AudioObjectID(kAudioObjectSystemObject),
        &addr,
        0,
        nil,
        size,
        &mutableID
    )
    return status == noErr
}

private func listCoreAudioOutputEndpoints() -> [CoreAudioEndpointInfo] {
    var listAddr = AudioObjectPropertyAddress(
        mSelector: kAudioHardwarePropertyDevices,
        mScope: kAudioObjectPropertyScopeGlobal,
        mElement: AudioObjectPropertyElement(0)
    )
    var dataSize: UInt32 = 0
    guard AudioObjectGetPropertyDataSize(
        AudioObjectID(kAudioObjectSystemObject),
        &listAddr,
        0,
        nil,
        &dataSize
    ) == noErr, dataSize >= UInt32(MemoryLayout<AudioDeviceID>.size) else {
        return []
    }

    let count = Int(dataSize) / MemoryLayout<AudioDeviceID>.size
    var ids = [AudioDeviceID](repeating: kAudioObjectUnknown, count: count)
    guard AudioObjectGetPropertyData(
        AudioObjectID(kAudioObjectSystemObject),
        &listAddr,
        0,
        nil,
        &dataSize,
        &ids
    ) == noErr else {
        return []
    }

    let defaultOutID = currentDefaultOutputAudioDeviceID()
    var results: [CoreAudioEndpointInfo] = []

    for devID in ids where devID != kAudioObjectUnknown {
        // Must have at least one output stream
        var streamAddr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyStreams,
            mScope: kAudioDevicePropertyScopeOutput,
            mElement: AudioObjectPropertyElement(0)
        )
        var streamSize: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(devID, &streamAddr, 0, nil, &streamSize) == noErr,
              streamSize >= UInt32(MemoryLayout<AudioStreamID>.size) else {
            continue
        }

        // Read endpoint name safely (+1 retained CFString from CoreAudio)
        var nameAddr = AudioObjectPropertyAddress(
            mSelector: kAudioObjectPropertyName,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: AudioObjectPropertyElement(0)
        )
        var unmanagedName: Unmanaged<CFString>? = nil
        var nameSize = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
        let nameStatus = withUnsafeMutablePointer(to: &unmanagedName) { ptr -> OSStatus in
            AudioObjectGetPropertyData(devID, &nameAddr, 0, nil, &nameSize, ptr)
        }
        guard nameStatus == noErr, let cfStr = unmanagedName?.takeRetainedValue() else {
            continue
        }
        let name = (cfStr as String).trimmingCharacters(in: .whitespacesAndNewlines)
        guard !name.isEmpty else { continue }

        var trAddr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyTransportType,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: AudioObjectPropertyElement(0)
        )
        var transport: UInt32 = 0
        var trSize = UInt32(MemoryLayout<UInt32>.size)
        _ = AudioObjectGetPropertyData(devID, &trAddr, 0, nil, &trSize, &transport)

        let isBT = (transport == kAudioDeviceTransportTypeBluetooth || transport == kAudioDeviceTransportTypeBluetoothLE)
        results.append(CoreAudioEndpointInfo(
            deviceID: devID,
            name: name,
            normalizedName: normalizeDeviceKey(name),
            transportType: transport,
            isBluetooth: isBT,
            isDefaultOutput: (devID == defaultOutID)
        ))
    }

    return results
}

private func matchCoreAudioEndpoint(for btName: String, endpoints: [CoreAudioEndpointInfo]) -> CoreAudioEndpointInfo? {
    let target = normalizeDeviceKey(btName)
    guard !target.isEmpty else { return nil }

    // 1. Exact Bluetooth match
    if let exactBT = endpoints.first(where: { $0.isBluetooth && $0.normalizedName == target }) {
        return exactBT
    }
    // 2. Exact any-transport match
    if let exactAny = endpoints.first(where: { $0.normalizedName == target }) {
        return exactAny
    }
    // 3. Substring match on Bluetooth endpoints (e.g., "AirPods Pro - Find My" vs "AirPods Pro")
    if target.count >= 4 {
        if let subBT = endpoints.first(where: {
            $0.isBluetooth && ($0.normalizedName.contains(target) || target.contains($0.normalizedName))
        }) {
            return subBT
        }
    }
    return nil
}

// MARK: - Lightweight Connected BLE GATT Battery Reader (0x180F / 0x2A19)

private final class ConnectedBLEBatteryHelper: NSObject, CBCentralManagerDelegate, CBPeripheralDelegate {
    private let queue = DispatchQueue(label: "io.github.lumi.wireless.ble-gatt", qos: .utility)
    private let lock = NSLock()
    private var central: CBCentralManager?
    private var activePeripherals: [UUID: CBPeripheral] = [:]
    private var batteryByNormName: [String: (name: String, percent: Int, updatedAt: TimeInterval)] = [:]
    private var lastRefreshAt: TimeInterval = 0
    var onBatteryUpdated: (() -> Void)?

    func refreshIfAuthorized(force: Bool = false) {
        guard CBManager.authorization == .allowedAlways else { return }
        let now = Date().timeIntervalSince1970
        lock.lock()
        let tooSoon = !force && (now - lastRefreshAt) < 25.0
        if !tooSoon {
            lastRefreshAt = now
        }
        lock.unlock()
        if tooSoon { return }

        queue.async { [weak self] in
            guard let self = self else { return }
            if self.central == nil {
                self.central = CBCentralManager(delegate: self, queue: self.queue)
            } else if self.central?.state == .poweredOn {
                self.pollConnectedPeripherals()
            }
        }
    }

    func lookupBattery(forName name: String) -> Int? {
        let key = normalizeDeviceKey(name)
        let now = Date().timeIntervalSince1970
        lock.lock()
        defer { lock.unlock() }
        if let entry = batteryByNormName[key], (now - entry.updatedAt) <= 1800.0 {
            return entry.percent
        }
        for (k, entry) in batteryByNormName where (now - entry.updatedAt) <= 1800.0 {
            if key.count >= 4 && k.count >= 4 && (key.contains(k) || k.contains(key)) {
                return entry.percent
            }
        }
        return nil
    }

    func allRecentEntries() -> [(name: String, percent: Int)] {
        let now = Date().timeIntervalSince1970
        lock.lock()
        defer { lock.unlock() }
        return batteryByNormName.values
            .filter { (now - $0.updatedAt) <= 1800.0 }
            .map { (name: $0.name, percent: $0.percent) }
    }

    private func pollConnectedPeripherals() {
        guard let mgr = central, mgr.state == .poweredOn else { return }
        let connected = mgr.retrieveConnectedPeripherals(withServices: [
            kBLEBatteryServiceUUID,
            kBLEHidServiceUUID,
            kBLEDeviceInfoServiceUUID
        ])
        for p in connected {
            activePeripherals[p.identifier] = p
            p.delegate = self
            if p.state == .connected {
                p.discoverServices([kBLEBatteryServiceUUID])
            } else if p.state == .disconnected {
                mgr.connect(p, options: nil)
            }
        }
    }

    func centralManagerDidUpdateState(_ central: CBCentralManager) {
        if central.state == .poweredOn {
            pollConnectedPeripherals()
        }
    }

    func centralManager(_ central: CBCentralManager, didConnect peripheral: CBPeripheral) {
        peripheral.delegate = self
        peripheral.discoverServices([kBLEBatteryServiceUUID])
    }

    func peripheral(_ peripheral: CBPeripheral, didDiscoverServices error: Error?) {
        guard error == nil, let services = peripheral.services else { return }
        for svc in services where svc.uuid == kBLEBatteryServiceUUID {
            peripheral.discoverCharacteristics([kBLEBatteryLevelCharUUID], for: svc)
        }
    }

    func peripheral(_ peripheral: CBPeripheral, didDiscoverCharacteristicsFor service: CBService, error: Error?) {
        guard error == nil, let chars = service.characteristics else { return }
        for ch in chars where ch.uuid == kBLEBatteryLevelCharUUID {
            peripheral.readValue(for: ch)
        }
    }

    func peripheral(_ peripheral: CBPeripheral, didUpdateValueFor characteristic: CBCharacteristic, error: Error?) {
        guard error == nil,
              characteristic.uuid == kBLEBatteryLevelCharUUID,
              let data = characteristic.value,
              !data.isEmpty else {
            return
        }
        let pct = Int(data[data.startIndex])
        guard pct >= 0 && pct <= 100 else { return }

        var resolvedName = peripheral.name?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        if resolvedName.isEmpty, let info = getLEDeviceInfoFromUUID(peripheral.identifier.uuidString), let n = info.name {
            resolvedName = n.trimmingCharacters(in: .whitespacesAndNewlines)
        }
        guard !resolvedName.isEmpty else { return }

        let key = normalizeDeviceKey(resolvedName)
        var changed = false
        lock.lock()
        let prev = batteryByNormName[key]?.percent
        batteryByNormName[key] = (name: resolvedName, percent: pct, updatedAt: Date().timeIntervalSince1970)
        changed = (prev != pct)
        lock.unlock()

        if changed {
            onBatteryUpdated?()
        }
    }
}

// MARK: - Unified Wireless Manager

private let kUsbHotplugCThunk: @convention(c) () -> Void = {
    WirelessManager.shared.notifyExternalHardwareChange()
}

final class WirelessManager: NSObject {
    static let shared = WirelessManager()

    private let lock = NSLock()
    private let workerQueue = DispatchQueue(label: "io.github.lumi.wireless.collector", qos: .utility)
    private let bleBatteryHelper = ConnectedBLEBatteryHelper()

    private var started: Bool = false
    private var changeCallback: LumiWirelessChangeCallback?
    private var btConnectNotification: IOBluetoothUserNotification?
    private var disconnectObservers: [IOBluetoothUserNotification] = []
    private var debouncePending: Bool = false

    private var cachedSnapshotJSON: String = "{\"devices\":[],\"default_output_name\":null,\"collected_at\":0}"
    private var lastCollectedAt: TimeInterval = 0
    private var idToBTDevice: [String: IOBluetoothDevice] = [:]
    private var idToDisplayName: [String: String] = [:]

    private override init() {
        super.init()
        bleBatteryHelper.onBatteryUpdated = { [weak self] in
            self?.notifyExternalHardwareChange()
        }
    }

    func setChangeCallback(_ cb: LumiWirelessChangeCallback?) {
        lock.lock()
        changeCallback = cb
        lock.unlock()
    }

    func start() {
        lock.lock()
        let already = started
        started = true
        lock.unlock()
        if already { return }

        runOnMain { [weak self] in
            guard let self = self else { return }
            lumi_usb_hotplug_start(kUsbHotplugCThunk)
            self.btConnectNotification = IOBluetoothDevice.register(
                forConnectNotifications: self,
                selector: #selector(self.handleBTDeviceConnected(_:device:))
            )
            NotificationCenter.default.addObserver(
                self,
                selector: #selector(self.handleGameControllerChanged(_:)),
                name: .GCControllerDidConnect,
                object: nil
            )
            NotificationCenter.default.addObserver(
                self,
                selector: #selector(self.handleGameControllerChanged(_:)),
                name: .GCControllerDidDisconnect,
                object: nil
            )
        }

        bleBatteryHelper.refreshIfAuthorized(force: true)
        workerQueue.async { [weak self] in
            _ = self?.collectSnapshotNow()
        }
    }

    func stop() {
        lock.lock()
        started = false
        lock.unlock()

        runOnMain { [weak self] in
            guard let self = self else { return }
            lumi_usb_hotplug_stop()
            self.btConnectNotification?.unregister()
            self.btConnectNotification = nil
            for obs in self.disconnectObservers {
                obs.unregister()
            }
            self.disconnectObservers.removeAll()
            NotificationCenter.default.removeObserver(self)
        }
    }

    @objc private func handleBTDeviceConnected(_ notification: IOBluetoothUserNotification?, device: IOBluetoothDevice?) {
        if let dev = device {
            if let discNote = dev.register(forDisconnectNotification: self, selector: #selector(handleBTDeviceDisconnected(_:device:))) {
                disconnectObservers.append(discNote)
            }
        }
        notifyExternalHardwareChange()
    }

    @objc private func handleBTDeviceDisconnected(_ notification: IOBluetoothUserNotification?, device: IOBluetoothDevice?) {
        notification?.unregister()
        notifyExternalHardwareChange()
    }

    @objc private func handleGameControllerChanged(_ note: Notification) {
        notifyExternalHardwareChange()
    }

    func notifyExternalHardwareChange() {
        lock.lock()
        if debouncePending {
            lock.unlock()
            return
        }
        debouncePending = true
        lock.unlock()

        workerQueue.asyncAfter(deadline: .now() + 0.65) { [weak self] in
            guard let self = self else { return }
            self.lock.lock()
            self.debouncePending = false
            let cb = self.changeCallback
            self.lock.unlock()

            self.bleBatteryHelper.refreshIfAuthorized(force: false)
            _ = self.collectSnapshotNow()
            cb?()
        }
    }

    func copySnapshotJSON(forceRefresh: Bool) -> String {
        let now = Date().timeIntervalSince1970
        lock.lock()
        let age = now - lastCollectedAt
        let current = cachedSnapshotJSON
        lock.unlock()

        if forceRefresh || lastCollectedAt == 0 || age >= 45.0 {
            if Thread.isMainThread && !forceRefresh && lastCollectedAt > 0 {
                // Never stall UI main thread if we already have a snapshot; refresh async
                workerQueue.async { [weak self] in
                    self?.bleBatteryHelper.refreshIfAuthorized(force: false)
                    _ = self?.collectSnapshotNow()
                }
                return current
            }
            bleBatteryHelper.refreshIfAuthorized(force: forceRefresh)
            return collectSnapshotNow()
        }
        return current
    }

    // MARK: - Multi-Source Collection & Deduplication

    private struct CandidateDevice {
        var id: String
        var name: String
        var normalizedKey: String
        var category: String        // audio | mouse | keyboard | gamepad | stylus | watch | accessory
        var transport: String       // bt | ble | 2.4g | usb
        var state: String           // connected | nearby | asleep | unsupported_24g | disconnected
        var proto: String           // apple_bt | bt_classic | ble_gatt | game_controller | hidpp_1004 | hidpp_1000 | hidpp_1001 | razer_usb | ioreg_hid | proprietary_24g_readonly
        var vendorID: Int
        var productID: Int
        var battery: Int?           // 0..100
        var charging: Bool
        var voltageMV: Int?
        var isAirPods: Bool
        var leftBattery: Int?
        var rightBattery: Int?
        var caseBattery: Int?
        var leftCharging: Bool
        var rightCharging: Bool
        var caseCharging: Bool
        var audioRoutable: Bool
        var audioConnected: Bool
        var isDefaultOutput: Bool
        var audioState: String?     // active_output | connected_idle | disconnected
        var priorityScore: Int
    }

    private func computePriority(
        state: String,
        transport: String,
        hasBattery: Bool,
        isDefaultOutput: Bool
    ) -> Int {
        var score = 0
        switch state {
        case "connected": score += 500
        case "nearby": score += 380
        case "asleep": score += 260
        case "unsupported_24g": score += 180
        default: score += 60
        }
        if hasBattery { score += 120 }
        if isDefaultOutput { score += 80 }
        if transport == "2.4g" || transport == "usb" { score += 35 }
        return score
    }

    private func loadLegacyBluetoothPlistBatteryMap() -> [String: NSDictionary] {
        guard let plist = NSDictionary(contentsOfFile: "/Library/Preferences/com.apple.Bluetooth.plist"),
              let cache = plist["DeviceCache"] as? NSDictionary else {
            return [:]
        }
        var byName: [String: NSDictionary] = [:]
        for (_, val) in cache {
            guard let dict = val as? NSDictionary else { continue }
            let rawName = (dict["Name"] as? String) ?? (dict["Product"] as? String) ?? ""
            let norm = normalizeDeviceKey(rawName)
            if !norm.isEmpty {
                byName[norm] = dict
            }
        }
        return byName
    }

    private func classifyBTPeripheral(
        name: String,
        vendorID: Int,
        productID: Int,
        majorClass: UInt32,
        minorClass: UInt32,
        isAdvancedAppleAudio: Bool,
        inCoreAudio: Bool,
        hasMultiPodBattery: Bool,
        hasAnyBattery: Bool
    ) -> (include: Bool, category: String, isAirPods: Bool, audioRoutable: Bool) {
        let lower = name.lowercased()

        // 1. Apple AirPods / Beats multi-pod or advanced audio
        let looksLikeAirPodsOrBeats = isAdvancedAppleAudio || hasMultiPodBattery ||
            lower.contains("airpods") || lower.contains("beats") || lower.contains("powerbeats") || lower.contains("studio buds")
        if looksLikeAirPodsOrBeats {
            return (true, "audio", true, true)
        }

        // 2. Audio major class (0x04): distinguish personal headphones/speakers from TVs/set-top boxes
        if majorClass == UInt32(kBluetoothDeviceClassMajorAudio) || inCoreAudio {
            // Minor classes: 1=Wearable Headset, 2=Hands-free, 4=Microphone, 5=Loudspeaker, 6=Headphones, 7=Portable Audio
            let personalAudioMinors: Set<UInt32> = [1, 2, 4, 5, 6, 7]
            let looksLikeHeadset = lower.contains("headphone") || lower.contains("earbud") ||
                lower.contains("buds") || lower.contains("xm4") || lower.contains("xm5") ||
                lower.contains("bose") || lower.contains("sennheiser") || lower.contains("speaker")
            if inCoreAudio || personalAudioMinors.contains(minorClass) || looksLikeHeadset {
                return (true, "audio", false, true)
            }
            // Excluded non-headphone AV receivers / TVs (e.g., Apple TV "Game Room" minorClass=15/9) unless reporting battery
            if hasAnyBattery {
                return (true, "audio", false, false)
            }
            return (false, "accessory", false, false)
        }

        // 3. Stylus / Pencil
        if lower.contains("pencil") || lower.contains("stylus") {
            return (true, "stylus", false, false)
        }

        // 4. Gamepad / Controller
        if lower.contains("controller") || lower.contains("dualsense") || lower.contains("dualshock") ||
            lower.contains("xbox") || lower.contains("joy-con") || lower.contains("pro controller") ||
            (vendorID == 0x054C) {
            return (true, "gamepad", false, false)
        }

        // 5. Keyboard / Mouse / Trackpad (Major class 0x05 Peripheral or name match)
        if lower.contains("keyboard") || lower.contains("bwv4") || lower.contains("blackwidow") ||
            lower.contains("aula") || lower.contains("f75") || lower.contains("g913") ||
            lower.contains("g915") || lower.contains("mx keys") || lower.contains("keychron") ||
            lower.contains("hhkb") || lower.contains("nuphy") {
            return (true, "keyboard", false, false)
        }
        if lower.contains("mouse") || lower.contains("superlight") || lower.contains("g pro") ||
            lower.contains("mx master") || lower.contains("mx anywhere") || lower.contains("trackpad") ||
            lower.contains("deathadder") || lower.contains("viper") || lower.contains("basilisk") {
            return (true, "mouse", false, false)
        }

        if majorClass == UInt32(kBluetoothDeviceClassMajorPeripheral) {
            // Peripheral minor bits: 0x10 = keyboard, 0x20 = pointing/mouse, 0x01/0x02 = joystick/gamepad
            let subType = minorClass & 0x30
            let lowBits = minorClass & 0x0F
            if lowBits == 1 || lowBits == 2 {
                return (true, "gamepad", false, false)
            }
            if subType == 0x10 {
                return (true, "keyboard", false, false)
            }
            if subType == 0x20 {
                return (true, "mouse", false, false)
            }
            if lowBits == 5 {
                return (true, "stylus", false, false)
            }
            return (true, "accessory", false, false)
        }

        // 6. Wearable / Watch (Major class 0x07): include only if reporting battery
        if majorClass == UInt32(kBluetoothDeviceClassMajorWearable) || lower.contains("watch") {
            return (hasAnyBattery, "watch", false, false)
        }

        // 7. Phones (0x02) & Computers/Tablets (0x01): exclude unless explicitly reporting battery
        if majorClass == UInt32(kBluetoothDeviceClassMajorPhone) ||
            majorClass == UInt32(kBluetoothDeviceClassMajorComputer) ||
            lower.contains("iphone") || lower.contains("ipad") ||
            lower.contains("pura") || lower.contains("matepad") || lower.contains("mate ") {
            return (false, "accessory", false, false)
        }

        return (hasAnyBattery, "accessory", false, false)
    }

    private func collectSnapshotNow() -> String {
        let now = Date().timeIntervalSince1970
        let audioEndpoints = listCoreAudioOutputEndpoints()
        let defaultOutEndpoint = audioEndpoints.first(where: { $0.isDefaultOutput })
        let legacyPlistByName = loadLegacyBluetoothPlistBatteryMap()

        var candidatesByNormKey: [String: CandidateDevice] = [:]
        var nextBTMap: [String: IOBluetoothDevice] = [:]
        var nextNameMap: [String: String] = [:]

        func upsertCandidate(_ cand: CandidateDevice, btDev: IOBluetoothDevice? = nil) {
            let mergeKey = canonicalMergeFamily(name: cand.name, category: cand.category)
            if let existing = candidatesByNormKey[mergeKey] {
                if cand.priorityScore > existing.priorityScore {
                    var merged = cand
                    // Preserve audio routability & BT reference when merging e.g. GameController/BLE GATT over IOBluetooth
                    if existing.audioRoutable && !merged.audioRoutable {
                        merged.audioRoutable = existing.audioRoutable
                        merged.audioConnected = existing.audioConnected
                        merged.isDefaultOutput = existing.isDefaultOutput
                        merged.audioState = existing.audioState
                    }
                    candidatesByNormKey[mergeKey] = merged
                    if let d = btDev {
                        nextBTMap[merged.id] = d
                    } else if let prevBT = nextBTMap[existing.id] {
                        nextBTMap[merged.id] = prevBT
                    }
                    nextNameMap[merged.id] = merged.name
                } else {
                    // Enrich existing candidate if new source has live battery while existing lacked it
                    var updated = existing
                    if updated.battery == nil, let b = cand.battery {
                        updated.battery = b
                        updated.charging = cand.charging
                        updated.proto = cand.proto
                    }
                    if let d = btDev, nextBTMap[updated.id] == nil {
                        nextBTMap[updated.id] = d
                    }
                    candidatesByNormKey[mergeKey] = updated
                }
            } else {
                candidatesByNormKey[mergeKey] = cand
                if let d = btDev {
                    nextBTMap[cand.id] = d
                }
                nextNameMap[cand.id] = cand.name
            }
        }

        // Source 1: IOBluetoothDevice.pairedDevices() + CoreAudio + Legacy Bluetooth.plist + BLE GATT
        if let paired = IOBluetoothDevice.pairedDevices() as? [IOBluetoothDevice] {
            for dev in paired {
                let rawName = (dev.name ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                guard !rawName.isEmpty else { continue }
                let normKey = normalizeDeviceKey(rawName)

                let vendorID = btOptionalInt(dev, "vendorID") ?? 0
                let productID = btOptionalInt(dev, "productID") ?? 0
                let isAdvApple = (btOptionalInt(dev, "isAdvancedAppleAudioDevice") ?? 0) == 1
                let btConnected = dev.isConnected()

                var leftBatt = btValidPercent(btOptionalInt(dev, "batteryPercentLeft"))
                var rightBatt = btValidPercent(btOptionalInt(dev, "batteryPercentRight"))
                var caseBatt = btValidPercent(btOptionalInt(dev, "batteryPercentCase"))
                var singleBatt = btValidPercent(btOptionalInt(dev, "batteryPercentSingle"))
                    ?? btValidPercent(btOptionalInt(dev, "batteryPercentCombined"))

                // Legacy plist fallback if KVC reported nothing
                if leftBatt == nil && rightBatt == nil && singleBatt == nil, let pdict = legacyPlistByName[normKey] {
                    leftBatt = btValidPercent((pdict["BatteryPercentLeft"] as? NSNumber)?.intValue)
                    rightBatt = btValidPercent((pdict["BatteryPercentRight"] as? NSNumber)?.intValue)
                    caseBatt = caseBatt ?? btValidPercent((pdict["BatteryPercentCase"] as? NSNumber)?.intValue)
                    singleBatt = btValidPercent((pdict["BatteryPercentSingle"] as? NSNumber)?.intValue)
                        ?? btValidPercent((pdict["BatteryPercent"] as? NSNumber)?.intValue)
                }

                // Connected BLE GATT 0x180F fallback (e.g., HUAWEI M-Pencil 3, BLE keyboards/mice)
                var usedBLEGatt = false
                if leftBatt == nil && rightBatt == nil && singleBatt == nil {
                    if let gattPct = bleBatteryHelper.lookupBattery(forName: rawName) {
                        singleBatt = gattPct
                        usedBLEGatt = true
                    }
                }

                let leftChg = (btOptionalInt(dev, "batteryChargingLeft") ?? 0) == 1
                let rightChg = (btOptionalInt(dev, "batteryChargingRight") ?? 0) == 1
                let caseChg = (btOptionalInt(dev, "batteryChargingCase") ?? 0) == 1

                let matchedAudio = matchCoreAudioEndpoint(for: rawName, endpoints: audioEndpoints)
                let inCoreAudio = (matchedAudio != nil)
                let isDefOut = matchedAudio?.isDefaultOutput ?? false

                let hasMultiPod = (leftBatt != nil || rightBatt != nil || caseBatt != nil)
                let hasAnyBatt = hasMultiPod || (singleBatt != nil)

                let cls = classifyBTPeripheral(
                    name: rawName,
                    vendorID: vendorID,
                    productID: productID,
                    majorClass: UInt32(dev.deviceClassMajor),
                    minorClass: UInt32(dev.deviceClassMinor),
                    isAdvancedAppleAudio: isAdvApple,
                    inCoreAudio: inCoreAudio,
                    hasMultiPodBattery: hasMultiPod,
                    hasAnyBattery: hasAnyBatt
                )
                guard cls.include else { continue }

                var primaryBatt: Int? = singleBatt
                if primaryBatt == nil {
                    let podVals = [leftBatt, rightBatt].compactMap { $0 }
                    if !podVals.isEmpty {
                        primaryBatt = podVals.min()
                    } else if let c = caseBatt {
                        primaryBatt = c
                    }
                }

                let devState: String
                if btConnected || inCoreAudio || usedBLEGatt {
                    devState = "connected"
                } else if hasAnyBatt {
                    devState = "nearby"
                } else {
                    devState = "disconnected"
                }

                let audioState: String?
                if cls.audioRoutable {
                    if isDefOut {
                        audioState = "active_output"
                    } else if inCoreAudio {
                        audioState = "connected_idle"
                    } else {
                        audioState = "disconnected"
                    }
                } else {
                    audioState = nil
                }

                let devID = wirelessOpaqueID(for: "bt:\(cls.category):\(normKey)")
                let transport = usedBLEGatt ? "ble" : "bt"
                let proto = cls.isAirPods ? "apple_bt" : (usedBLEGatt ? "ble_gatt" : "bt_classic")
                let anyCharging = leftChg || rightChg

                let cand = CandidateDevice(
                    id: devID,
                    name: rawName,
                    normalizedKey: normKey,
                    category: cls.category,
                    transport: transport,
                    state: devState,
                    proto: proto,
                    vendorID: vendorID,
                    productID: productID,
                    battery: primaryBatt,
                    charging: anyCharging,
                    voltageMV: nil,
                    isAirPods: cls.isAirPods,
                    leftBattery: leftBatt,
                    rightBattery: rightBatt,
                    caseBattery: caseBatt,
                    leftCharging: leftChg,
                    rightCharging: rightChg,
                    caseCharging: caseChg,
                    audioRoutable: cls.audioRoutable,
                    audioConnected: inCoreAudio,
                    isDefaultOutput: isDefOut,
                    audioState: audioState,
                    priorityScore: computePriority(
                        state: devState,
                        transport: transport,
                        hasBattery: primaryBatt != nil,
                        isDefaultOutput: isDefOut
                    )
                )
                upsertCandidate(cand, btDev: dev)
            }
        }

        // Source 1B: Standalone Pure-BLE Connected Peripherals (GATT 0x180F Battery Service)
        for bleItem in bleBatteryHelper.allRecentEntries() {
            let rawName = bleItem.name.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !rawName.isEmpty else { continue }
            let cls = classifyBTPeripheral(
                name: rawName,
                vendorID: 0,
                productID: 0,
                majorClass: 0,
                minorClass: 0,
                isAdvancedAppleAudio: false,
                inCoreAudio: false,
                hasMultiPodBattery: false,
                hasAnyBattery: true
            )
            guard cls.include else { continue }
            let normKey = normalizeDeviceKey(rawName)
            let devID = wirelessOpaqueID(for: "ble:\(cls.category):\(normKey)")
            let cand = CandidateDevice(
                id: devID,
                name: rawName,
                normalizedKey: normKey,
                category: cls.category,
                transport: "ble",
                state: "connected",
                proto: "ble_gatt",
                vendorID: 0,
                productID: 0,
                battery: bleItem.percent,
                charging: false,
                voltageMV: nil,
                isAirPods: false,
                leftBattery: nil,
                rightBattery: nil,
                caseBattery: nil,
                leftCharging: false,
                rightCharging: false,
                caseCharging: false,
                audioRoutable: false,
                audioConnected: false,
                isDefaultOutput: false,
                audioState: nil,
                priorityScore: computePriority(state: "connected", transport: "ble", hasBattery: true, isDefaultOutput: false)
            )
            upsertCandidate(cand)
        }

        // Source 2: GameController.framework (Sony DualSense Edge, Xbox, MFi)
        for gc in GCController.controllers() {
            let rawName = (gc.vendorName ?? gc.productCategory).trimmingCharacters(in: .whitespacesAndNewlines)
            guard !rawName.isEmpty, let gcBatt = gc.battery else { continue }
            let pct = max(0, min(100, Int((Double(gcBatt.batteryLevel) * 100.0).rounded())))
            let chg = (gcBatt.batteryState == .charging || gcBatt.batteryState == .full)
            let normKey = normalizeDeviceKey(rawName)
            let devID = wirelessOpaqueID(for: "bt:gamepad:\(normKey)")
            let cand = CandidateDevice(
                id: devID,
                name: rawName,
                normalizedKey: normKey,
                category: "gamepad",
                transport: "bt",
                state: "connected",
                proto: "game_controller",
                vendorID: rawName.lowercased().contains("dualsense") ? 0x054C : 0,
                productID: 0,
                battery: pct,
                charging: chg,
                voltageMV: nil,
                isAirPods: false,
                leftBattery: nil,
                rightBattery: nil,
                caseBattery: nil,
                leftCharging: false,
                rightCharging: false,
                caseCharging: false,
                audioRoutable: false,
                audioConnected: false,
                isDefaultOutput: false,
                audioState: nil,
                priorityScore: computePriority(state: "connected", transport: "bt", hasBattery: true, isDefaultOutput: false) + 20
            )
            upsertCandidate(cand)
        }

        // Source 3: C USB / 2.4G / HID++ / Razer / IORegistry collector (zero Input Monitoring TCC)
        if let cPtr = lumi_usb_hid_collect_json() {
            let cJson = String(cString: cPtr)
            free(cPtr)
            if let data = cJson.data(using: .utf8),
               let arr = try? JSONSerialization.jsonObject(with: data, options: []) as? [[String: Any]] {
                for item in arr {
                    let rawName = ((item["name"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                    guard !rawName.isEmpty else { continue }
                    let rawKey = (item["raw_key"] as? String) ?? rawName
                    let category = (item["category"] as? String) ?? "accessory"
                    let transport = (item["transport"] as? String) ?? "2.4g"
                    let state = (item["state"] as? String) ?? "connected"
                    let proto = (item["protocol"] as? String) ?? "unknown"
                    let vid = (item["vendor_id"] as? Int) ?? 0
                    let pid = (item["product_id"] as? Int) ?? 0
                    let rawBatt = (item["battery"] as? Int) ?? -1
                    let pct: Int? = (rawBatt >= 0 && rawBatt <= 100) ? rawBatt : nil
                    let chg = (item["charging"] as? Bool) ?? false
                    let mvRaw = (item["voltage_mv"] as? Int) ?? 0
                    let mv: Int? = mvRaw > 0 ? mvRaw : nil

                    let normKey = normalizeDeviceKey(rawName)
                    let devID = wirelessOpaqueID(for: rawKey)
                    let cand = CandidateDevice(
                        id: devID,
                        name: rawName,
                        normalizedKey: normKey,
                        category: category,
                        transport: transport,
                        state: state,
                        proto: proto,
                        vendorID: vid,
                        productID: pid,
                        battery: pct,
                        charging: chg,
                        voltageMV: mv,
                        isAirPods: false,
                        leftBattery: nil,
                        rightBattery: nil,
                        caseBattery: nil,
                        leftCharging: false,
                        rightCharging: false,
                        caseCharging: false,
                        audioRoutable: false,
                        audioConnected: false,
                        isDefaultOutput: false,
                        audioState: nil,
                        priorityScore: computePriority(
                            state: state,
                            transport: transport,
                            hasBattery: pct != nil,
                            isDefaultOutput: false
                        )
                    )
                    upsertCandidate(cand)
                }
            }
        }

        let sortedCandidates = candidatesByNormKey.values.sorted { a, b in
            if a.isAirPods != b.isAirPods {
                // Keep connected/nearby AirPods at top, but don't pin completely disconnected AirPods above active mice/keyboards
                let aActive = (a.state == "connected" || a.state == "nearby")
                let bActive = (b.state == "connected" || b.state == "nearby")
                if aActive && a.isAirPods { return true }
                if bActive && b.isAirPods { return false }
            }
            if a.priorityScore != b.priorityScore {
                return a.priorityScore > b.priorityScore
            }
            return a.name.localizedCaseInsensitiveCompare(b.name) == .orderedAscending
        }

        let serializedDevices: [[String: Any]] = sortedCandidates.map { c in
            var dict: [String: Any] = [
                "id": c.id,
                "name": c.name,
                "category": c.category,
                "transport": c.transport,
                "state": c.state,
                "protocol": c.proto,
                "charging": c.charging,
                "is_airpods": c.isAirPods,
                "audio_routable": c.audioRoutable,
                "audio_connected": c.audioConnected,
                "is_default_output": c.isDefaultOutput
            ]
            if let b = c.battery { dict["battery"] = b }
            if let mv = c.voltageMV { dict["voltage_mv"] = mv }
            if let lb = c.leftBattery { dict["left_battery"] = lb }
            if let rb = c.rightBattery { dict["right_battery"] = rb }
            if let cb = c.caseBattery { dict["case_battery"] = cb }
            if c.isAirPods {
                dict["left_charging"] = c.leftCharging
                dict["right_charging"] = c.rightCharging
                dict["case_charging"] = c.caseCharging
            }
            if let ast = c.audioState {
                dict["audio_state"] = ast
            }
            return dict
        }

        var payload: [String: Any] = [
            "devices": serializedDevices,
            "collected_at": now
        ]
        if let defOut = defaultOutEndpoint {
            payload["default_output_name"] = defOut.name
        }

        let jsonStr: String
        if let jsonData = try? JSONSerialization.data(withJSONObject: payload, options: []),
           let encoded = String(data: jsonData, encoding: .utf8) {
            jsonStr = encoded
        } else {
            jsonStr = "{\"devices\":[],\"collected_at\":\(Int(now))}"
        }

        lock.lock()
        cachedSnapshotJSON = jsonStr
        lastCollectedAt = now
        idToBTDevice = nextBTMap
        idToDisplayName = nextNameMap
        lock.unlock()

        return jsonStr
    }

    // MARK: - 1-Click Audio Connect / Route / Disconnect

    func performAudioActionJSON(deviceID: String, action: String) -> String {
        lock.lock()
        var btDev = idToBTDevice[deviceID]
        var targetName = idToDisplayName[deviceID]
        lock.unlock()

        if btDev == nil {
            _ = collectSnapshotNow()
            lock.lock()
            btDev = idToBTDevice[deviceID]
            targetName = idToDisplayName[deviceID]
            lock.unlock()
        }

        guard let dev = btDev, let name = targetName else {
            return encodeAudioResult(ok: false, action: action, reason: "device_not_found")
        }

        switch action {
        case "disconnect":
            let kr = dev.closeConnection()
            let deadline = Date().timeIntervalSince1970 + 1.5
            while dev.isConnected() && Date().timeIntervalSince1970 < deadline {
                Thread.sleep(forTimeInterval: 0.12)
            }
            _ = collectSnapshotNow()
            let stillConnected = dev.isConnected()
            return encodeAudioResult(
                ok: !stillConnected || kr == kIOReturnSuccess,
                action: action,
                reason: stillConnected ? "still_connected" : "disconnected"
            )

        case "set_output", "connect":
            // Check if already in CoreAudio
            if let existingEP = matchCoreAudioEndpoint(for: name, endpoints: listCoreAudioOutputEndpoints()) {
                let routed = setDefaultOutputAudioDeviceID(existingEP.deviceID)
                Thread.sleep(forTimeInterval: 0.12)
                _ = collectSnapshotNow()
                return encodeAudioResult(
                    ok: routed,
                    action: action,
                    reason: routed ? "routed" : "route_failed"
                )
            }

            // Open Bluetooth connection first, then poll CoreAudio up to 4.5s
            var openResult: IOReturn = kIOReturnSuccess
            if !dev.isConnected() {
                openResult = dev.openConnection()
            }

            let deadline = Date().timeIntervalSince1970 + 4.5
            var matchedEP: CoreAudioEndpointInfo? = nil
            while Date().timeIntervalSince1970 < deadline {
                if let ep = matchCoreAudioEndpoint(for: name, endpoints: listCoreAudioOutputEndpoints()) {
                    matchedEP = ep
                    break
                }
                Thread.sleep(forTimeInterval: 0.22)
            }

            if let ep = matchedEP {
                let routed = setDefaultOutputAudioDeviceID(ep.deviceID)
                Thread.sleep(forTimeInterval: 0.12)
                _ = collectSnapshotNow()
                return encodeAudioResult(
                    ok: routed,
                    action: action,
                    reason: routed ? "connected_and_routed" : "connected_route_failed"
                )
            }

            _ = collectSnapshotNow()
            if dev.isConnected() {
                return encodeAudioResult(
                    ok: true,
                    action: action,
                    reason: "connected_awaiting_audio_profile"
                )
            }
            return encodeAudioResult(
                ok: false,
                action: action,
                reason: openResult == kIOReturnSuccess ? "audio_endpoint_timeout" : "bt_connect_failed"
            )

        default:
            return encodeAudioResult(ok: false, action: action, reason: "invalid_action")
        }
    }

    private func encodeAudioResult(ok: Bool, action: String, reason: String) -> String {
        let obj: [String: Any] = [
            "ok": ok,
            "action": action,
            "reason": reason
        ]
        if let data = try? JSONSerialization.data(withJSONObject: obj, options: []),
           let str = String(data: data, encoding: .utf8) {
            return str
        }
        return "{\"ok\":false,\"reason\":\"encode_error\"}"
    }

    private func runOnMain(_ block: @escaping () -> Void) {
        if Thread.isMainThread {
            block()
        } else {
            DispatchQueue.main.async(execute: block)
        }
    }
}
