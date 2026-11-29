/*
 * Adapted from BLEUnlock 1.12.2 (https://github.com/ts1/BLEUnlock)
 * Copyright (c) 2019-2022 Takeshi Sone (MIT License)
 * Modifications Copyright (c) 2026 Lumi Contributors (GPL-3.0-or-later)
 */

import Foundation
import SQLite3

private let SQLITE_TRANSIENT_DESTRUCTOR = unsafeBitCast(-1, to: sqlite3_destructor_type.self)

private var lastPairedAttempt: TimeInterval = 0
private var lastOtherAttempt: TimeInterval = 0
private var dbPaired: OpaquePointer?
private var dbOther: OpaquePointer?

private func openReadOnlySQLite(_ path: String) -> OpaquePointer? {
    var handle: OpaquePointer?
    if sqlite3_open_v2(path, &handle, SQLITE_OPEN_READONLY, nil) == SQLITE_OK, handle != nil {
        return handle
    }
    if let h = handle {
        sqlite3_close(h)
        handle = nil
    }
    // 当目录或 WAL -shm 无写权限但用户已授予完全磁盘访问权限时，使用 immutable=1 URI 只读打开
    let uri = "file://\(path)?immutable=1"
    if sqlite3_open_v2(uri, &handle, SQLITE_OPEN_READONLY | SQLITE_OPEN_URI, nil) == SQLITE_OK, handle != nil {
        return handle
    }
    if let h = handle {
        sqlite3_close(h)
    }
    return nil
}

private func connectBluetoothDBs() {
    let now = Date().timeIntervalSince1970
    if dbPaired == nil && (now - lastPairedAttempt) >= 3.0 {
        lastPairedAttempt = now
        dbPaired = openReadOnlySQLite("/Library/Bluetooth/com.apple.MobileBluetooth.ledevices.paired.db")
    }
    if dbOther == nil && (now - lastOtherAttempt) >= 3.0 {
        lastOtherAttempt = now
        dbOther = openReadOnlySQLite("/Library/Bluetooth/com.apple.MobileBluetooth.ledevices.other.db")
    }
}

struct LEDeviceInfo {
    var name: String?
    var macAddr: String?
}

private func getStringFromRow(stmt: OpaquePointer?, index: Int32) -> String? {
    guard sqlite3_column_type(stmt, index) == SQLITE_TEXT,
          let raw = sqlite3_column_text(stmt, index) else {
        return nil
    }
    let trimmed = String(cString: raw).trimmingCharacters(in: .whitespacesAndNewlines)
    return trimmed.isEmpty ? nil : trimmed
}

private func extractMAC(_ rawAddr: String?) -> String? {
    guard let addr = rawAddr else { return nil }
    let parts = addr.split(separator: " ")
    if parts.count > 1 {
        return String(parts[1])
    }
    return nil
}

private func queryPairedDeviceFromUUID(_ uuid: String) -> LEDeviceInfo? {
    guard let db = dbPaired else { return nil }
    var stmt: OpaquePointer?
    let sql = "SELECT Name, Address, ResolvedAddress FROM PairedDevices WHERE Uuid = ?1 LIMIT 1"
    guard sqlite3_prepare_v2(db, sql, -1, &stmt, nil) == SQLITE_OK else { return nil }
    defer { sqlite3_finalize(stmt) }
    sqlite3_bind_text(stmt, 1, (uuid as NSString).utf8String, -1, SQLITE_TRANSIENT_DESTRUCTOR)
    guard sqlite3_step(stmt) == SQLITE_ROW else { return nil }
    let name = getStringFromRow(stmt: stmt, index: 0)
    let address = getStringFromRow(stmt: stmt, index: 1)
    let resolvedAddress = getStringFromRow(stmt: stmt, index: 2)
    return LEDeviceInfo(name: name, macAddr: extractMAC(resolvedAddress ?? address))
}

private func queryOtherDeviceFromUUID(_ uuid: String) -> LEDeviceInfo? {
    guard let db = dbOther else { return nil }
    var stmt: OpaquePointer?
    let sql = "SELECT Name, Address FROM OtherDevices WHERE Uuid = ?1 LIMIT 1"
    guard sqlite3_prepare_v2(db, sql, -1, &stmt, nil) == SQLITE_OK else { return nil }
    defer { sqlite3_finalize(stmt) }
    sqlite3_bind_text(stmt, 1, (uuid as NSString).utf8String, -1, SQLITE_TRANSIENT_DESTRUCTOR)
    guard sqlite3_step(stmt) == SQLITE_ROW else { return nil }
    let name = getStringFromRow(stmt: stmt, index: 0)
    let address = getStringFromRow(stmt: stmt, index: 1)
    return LEDeviceInfo(name: name, macAddr: extractMAC(address))
}

func getLEDeviceInfoFromUUID(_ uuid: String) -> LEDeviceInfo? {
    connectBluetoothDBs()
    return queryPairedDeviceFromUUID(uuid) ?? queryOtherDeviceFromUUID(uuid)
}
