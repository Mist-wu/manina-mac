import AppKit
import CoreBluetooth
import Foundation

func emit(_ value: [String: Any]) {
  guard var data = try? JSONSerialization.data(withJSONObject: value) else { return }
  data.append(10)
  FileHandle.standardOutput.write(data)
}
typealias Message = [String: Any]
func encoded(_ value: Message) -> Data {
  (try? JSONSerialization.data(withJSONObject: value)) ?? Data()
}
func uuid(_ n: Int) -> CBUUID {
  CBUUID(string: String(format: "6e400001-a9e8-4b1b-9c39-6d6f8a3c%04x", n))
}

// CoreBluetooth rejects the 16-bit form of Bluetooth SIG UUIDs for local services. The full form is accepted.
func sig(_ n: Int) -> CBUUID {
  CBUUID(string: String(format: "0000%04X-0000-1000-8000-00805F9B34FB", n))
}
func hex(_ s: String) -> Data { Data(s.split(separator: " ").map { UInt8($0, radix: 16)! }) }
// The firmware's report map: mouse is report 1, keyboard 2, consumer 3.
let mouseMap = hex(
  "05 01 09 02 a1 01 85 01 09 01 a1 00 05 09 19 01 29 05 15 00 25 01 75 01 95 05 81 02 75 03 95 01 81 01 05 01 09 30 09 31 09 38 15 81 25 7f 75 08 95 03 81 06 05 0c 0a 38 02 95 01 81 06 c0 c0"
)
let absMouseMap = hex(
  "05 01 09 02 a1 01 85 01 09 01 a1 00 05 09 19 01 29 03 15 00 25 01 75 01 95 03 81 02 95 05 81 03 05 01 09 30 09 31 15 00 26 ff 7f 35 00 46 ff 7f 75 10 95 02 81 02 09 38 15 81 25 7f 35 00 45 00 75 08 95 01 81 06 c0 c0"
)
let keyboardMap = hex(
  "05 01 09 06 a1 01 85 02 05 07 19 e0 29 e7 15 00 25 01 75 01 95 08 81 02 95 01 75 08 81 01 95 05 75 01 05 08 19 01 29 05 91 02 95 01 75 03 91 01 95 06 75 08 15 00 26 ff 00 05 07 19 00 2a ff 00 81 00 c0"
)
let consumerMap = hex("05 0c 09 01 a1 01 85 03 15 00 26 ff 03 19 00 2a ff 03 75 10 95 01 81 00 c0")

final class Radio: NSObject, CBPeripheralManagerDelegate, CBCentralManagerDelegate {
  // bluetoothd looks for a session attached to the phone before it lets a pairing request through. The phone
  // can be known under a second identifier (its private address), so this session attaches to every identity
  // of the connected phone as a central too.
  var cm: CBCentralManager?
  var held: [UUID: CBPeripheral] = [:]
  var identities: Set<UUID> = []
  var lastCentral: CBCentral?
  func centralManagerDidUpdateState(_ c: CBCentralManager) {
    if c.state == .poweredOn, centralAgent == nil { centralAgent = pairingAgent(of: c) }
  }
  func attachPhone() {
    guard let cm, cm.state == .poweredOn else { return }
    for p in cm.retrievePeripherals(withIdentifiers: Array(identities)) where held[p.identifier] == nil {
      held[p.identifier] = p
      cm.connect(p)
    }
    let known = ["180A", "1805", "180F", "7905F431-B5CE-4E99-A40F-4B1E122D00D0", "D0611E78-BBB4-4591-A5F8-487910AE4366", "9FA480E0-4967-4542-9390-D343DC5D04AE"]
    for p in cm.retrieveConnectedPeripherals(withServices: known.map { CBUUID(string: $0) })
    where held[p.identifier] == nil {
      held[p.identifier] = p
      cm.connect(p)
      emit(["event": "setup", "stage": "attached to phone identity \(p.identifier.uuidString.prefix(8))"])
    }
  }

  var pm: CBPeripheralManager!
  var name = "Manina Mac", net = Message(), status = Message()
  var chars: [Int: CBMutableCharacteristic] = [:]
  var central: CBCentral?
  var session = 0
  var savedID: String?
  var subscribed: [UUID: Set<CBUUID>] = [:]
  var pending: (CBMutableCharacteristic, Data, Int)?
  var useBT = true
  // HID over GATT on the same link as the app service, as on the board.
  var hog = false, absolute = false, suspended = false, open = false
  var reports: [Int: CBMutableCharacteristic] = [:]  // service report id -> input report
  var dynamic: [ObjectIdentifier: Data] = [:]  // values served by read requests
  var writable: Set<ObjectIdentifier> = []
  var hidSubs: [UUID: Set<Int>] = [:]
  var adding: [CBMutableService] = []
  var mouseID: Int { absolute ? 4 : 2 }
  // The phone's system HID host subscribes on its bonded link, with or without the app.
  var hidCentral: CBCentral?
  var hidReady: Bool {
    guard hog, !suspended, let c = central ?? hidCentral else { return false }
    return hidSubs[c.identifier]?.contains(mouseID) == true
  }
  // bluetoothd denies an incoming LE pairing request unless the process that owns the peripheral has a pairing
  // agent. A background helper gets none by default, so it registers CoreBluetooth's own agent (a private class).
  var agent: NSObject?
  var centralAgent: NSObject?
  let started = Date()
  func pairingAgent(of manager: CBManager?) -> NSObject? {
    let sel = NSSelectorFromString("sharedPairingAgent")
    guard let manager, manager.responds(to: sel),
      let a = manager.perform(sel)?.takeUnretainedValue() as? NSObject
    else { return nil }
    a.perform(NSSelectorFromString("setDelegate:"), with: self)
    return a
  }
  func registerPairingAgent() {
    if agent == nil { agent = pairingAgent(of: pm) }
  }
  func isPaired(_ c: CBCentral) -> Bool {
    let peers = agent?.perform(NSSelectorFromString("retrievePairedPeers"))?.takeUnretainedValue() as? [CBPeer]
    return peers?.contains { $0.identifier == c.identifier } == true
  }
  // The HID service needs a bonded link. Ask for it from this side, and again while the phone is not bonded:
  // iOS ignores a request that follows a failed pairing too closely.
  var asked: [UUID: (Int, Date)] = [:]
  func requestPairing(_ c: CBCentral) {
    guard hog, let a = agent, subscribed[c.identifier] != nil, !isPaired(c) else { return }
    let (count, last) = asked[c.identifier] ?? (0, .distantPast)
    guard count < 10, Date().timeIntervalSince(last) > 12 else { return }
    asked[c.identifier] = (count + 1, Date())
    emit(["event": "setup", "stage": "requesting BLE pairing"])
    a.perform(NSSelectorFromString("pairPeer:"), with: c)
  }
  @objc(pairingAgent:peerDidRequestPairing:type:passkey:)
  func pairingAgent(_ a: NSObject, peerDidRequestPairing peer: CBPeer, type: Int, passkey: NSNumber?) {
    // One phone owns the board. A new phone is accepted for three minutes after start, as on the board.
    let id = peer.identifier.uuidString
    let accept = savedID == nil ? Date().timeIntervalSince(started) < 180 : savedID == id
    emit(["event": "setup", "stage": accept ? "accepting BLE pairing" : "BLE pairing denied: not the owner"])
    let sel = NSSelectorFromString("respondToPairingRequest:type:accept:data:")
    guard a.responds(to: sel) else { return }
    typealias Fn = @convention(c) (AnyObject, Selector, AnyObject, Int, Bool, AnyObject?) -> Void
    unsafeBitCast(a.method(for: sel), to: Fn.self)(a, sel, peer, type, accept, nil)
  }
  @objc(pairingAgent:peerDidCompletePairing:)
  func pairingAgent(_ a: NSObject, peerDidCompletePairing peer: CBPeer) {
    emit(["event": "setup", "stage": "BLE pairing complete"])
  }
  @objc(pairingAgent:peerDidFailToCompletePairing:error:)
  func pairingAgent(_ a: NSObject, peerDidFailToCompletePairing peer: CBPeer, error: NSError?) {
    emit(["event": "setup", "stage": "BLE pairing failed: \(error?.localizedDescription ?? "unknown")"])
  }
  @objc(pairingAgent:peerDidUnpair:)
  func pairingAgent(_ a: NSObject, peerDidUnpair peer: CBPeer) {}
  func hidServices() -> [CBMutableService] {
    let read: CBAttributePermissions = [.readEncryptionRequired]
    let both: CBAttributePermissions = [.readEncryptionRequired, .writeEncryptionRequired]
    func ch(_ id: Int, _ p: CBCharacteristicProperties, _ v: Data?, _ perm: CBAttributePermissions)
      -> CBMutableCharacteristic
    { CBMutableCharacteristic(type: sig(id), properties: p, value: v, permissions: perm) }
    let control = ch(0x2A4C, .writeWithoutResponse, nil, [.writeEncryptionRequired])
    let mode = ch(0x2A4E, [.read, .writeWithoutResponse], nil, both)
    dynamic[ObjectIdentifier(mode)] = Data([1])
    writable = [ObjectIdentifier(control), ObjectIdentifier(mode)]
    var list = [
      ch(0x2A4A, .read, Data([0x11, 1, 0, 3]), read),
      ch(0x2A4B, .read, (absolute ? absMouseMap : mouseMap) + keyboardMap + consumerMap, read),
      control, mode,
    ]
    reports.removeAll()
    for (id, wire, n) in [(mouseID, 1, absolute ? 6 : 5), (1, 2, 8), (3, 3, 2)] {
      let r = ch(0x2A4D, [.read, .notifyEncryptionRequired], nil, read)
      r.descriptors = [CBMutableDescriptor(type: sig(0x2908), value: Data([UInt8(wire), 1]) as NSData)]
      dynamic[ObjectIdentifier(r)] = Data(count: n)
      reports[id] = r
      list.append(r)
    }
    let led = ch(0x2A4D, [.read, .write, .writeWithoutResponse], nil, both)
    led.descriptors = [CBMutableDescriptor(type: sig(0x2908), value: Data([2, 2]) as NSData)]
    dynamic[ObjectIdentifier(led)] = Data([0])
    writable.insert(ObjectIdentifier(led))
    list.append(led)
    let hid = CBMutableService(type: sig(0x1812), primary: true)
    hid.characteristics = list
    let battery = CBMutableService(type: sig(0x180F), primary: true)
    battery.characteristics = [ch(0x2A19, .read, Data([100]), [.readable])]
    let info = CBMutableService(type: sig(0x180A), primary: true)
    info.characteristics = [
      ch(0x2A29, .read, Data("ESP32 iPhone Agent".utf8), [.readable]),
      ch(0x2A50, .read, Data([2, 0x3A, 0x30, 0x1F, 0x84, 0x01, 0x01]), [.readable]),
    ]
    return [hid, battery, info]
  }
  func peripheralManagerDidUpdateState(_ pm: CBPeripheralManager) {
    emit(["event": "radio", "state": pm.state.rawValue])
    guard pm.state == .poweredOn else {
      disconnected()
      subscribed.removeAll()
      return
    }
    registerPairingAgent()
    pm.removeAllServices()
    let service = CBMutableService(type: uuid(0), primary: true)
    // iOS never starts user pairing with a Mac on its own Apple Account: that link is encrypted only by the
    // account's cloud keys. `open` serves the app without link encryption for when those keys are unavailable.
    let n: CBCharacteristicProperties = open ? [.notify] : [.notify, .notifyEncryptionRequired]
    let defs: [(CBCharacteristicProperties, CBAttributePermissions)] = [
      ([.write, .writeWithoutResponse], open ? [.writeable] : [.writeEncryptionRequired]),
      (n, []),
      (n.union(.read), [.readable]),
      (n, []),
      (
        [.read, .write],
        open ? [.readable, .writeable] : [.readEncryptionRequired, .writeEncryptionRequired]
      ),
    ]
    for (i, def) in defs.enumerated() {
      chars[i + 1] = CBMutableCharacteristic(
        type: uuid(i + 1), properties: def.0, value: nil, permissions: def.1)
    }
    service.characteristics = (1...5).compactMap { chars[$0] }
    dynamic.removeAll()
    hidSubs.removeAll()
    adding = [service] + (hog ? hidServices() : [])
    pm.add(adding.removeFirst())
  }
  func peripheralManager(_ pm: CBPeripheralManager, didAdd service: CBService, error: Error?) {
    if let error {
      emit(["event": "error", "message": error.localizedDescription])
      return
    }
    guard adding.isEmpty else {
      pm.add(adding.removeFirst())
      return
    }
    pm.startAdvertising([
      CBAdvertisementDataLocalNameKey: name,
      CBAdvertisementDataServiceUUIDsKey: hog ? [uuid(0), CBUUID(string: "1812")] : [uuid(0)],
    ])
  }
  func peripheralManagerDidStartAdvertising(_ pm: CBPeripheralManager, error: Error?) {
    emit([
      "event": error == nil ? "advertising" : "error",
      "message": error?.localizedDescription ?? name,
    ])
  }
  func peripheralManager(
    _ pm: CBPeripheralManager, central c: CBCentral, didSubscribeTo ch: CBCharacteristic
  ) {
    if let id = reports.first(where: { $0.value === ch })?.key {
      hidSubs[c.identifier, default: []].insert(id)
      hidCentral = c
      emit(["event": "setup", "stage": "HID report \(id) subscribed"])
      return
    }
    subscribed[c.identifier, default: []].insert(ch.uuid)
    lastCentral = c
    attachPhone()
    requestPairing(c)
    if central == nil {
      let count = subscribed[c.identifier]?.count ?? 0
      emit(["event": "setup", "stage": "subscribed \(count)/3"])
    }
  }
  func disconnected() {
    if central != nil {
      central = nil
      net.removeAll()
      session += 1
      emit(["event": "down", "session": session])
    }
    if let (_, _, ticket) = pending {
      ack(ticket, false)
      pending = nil
    }
  }
  func peripheralManager(
    _ pm: CBPeripheralManager, central c: CBCentral, didUnsubscribeFrom ch: CBCharacteristic
  ) {
    if let id = reports.first(where: { $0.value === ch })?.key {
      hidSubs[c.identifier]?.remove(id)
      if hidSubs[c.identifier]?.isEmpty == true, hidCentral?.identifier == c.identifier { hidCentral = nil }
      return
    }
    subscribed[c.identifier]?.remove(ch.uuid)
    if subscribed[c.identifier]?.isEmpty == true { subscribed.removeValue(forKey: c.identifier) }
    if c.identifier == central?.identifier {
      disconnected()
    } else if central == nil && subscribed[c.identifier] == nil {
      emit(["event": "setup", "stage": "disconnected before encrypted configuration"])
    }
  }
  func peripheralManager(_ pm: CBPeripheralManager, didReceiveRead request: CBATTRequest) {
    let c = request.central
    var bytes = Data()
    if request.characteristic.uuid == uuid(5) {
      guard !net.isEmpty, savedID == nil || savedID == c.identifier.uuidString,
        central == nil || central?.identifier == c.identifier,
        subscribed[c.identifier]?.isSuperset(of: [uuid(2), uuid(3), uuid(4)]) == true
      else {
        let reason =
          savedID != nil && savedID != c.identifier.uuidString
          ? "configuration denied: different saved owner" : "configuration denied: setup incomplete"
        emit(["event": "setup", "stage": reason])
        pm.respond(to: request, withResult: .insufficientAuthorization)
        return
      }
      if central == nil {
        savedID = c.identifier.uuidString
        central = c
        session += 1
        emit([
          "event": "up", "id": c.identifier.uuidString, "session": session,
          "mtu": c.maximumUpdateValueLength,
        ])
      }
      bytes = encoded(net)
    } else if request.characteristic.uuid == uuid(3) {
      bytes = encoded(status)
    } else if let v = dynamic[ObjectIdentifier(request.characteristic)] {
      bytes = v
    } else {
      pm.respond(to: request, withResult: .readNotPermitted)
      return
    }
    guard request.offset <= bytes.count else {
      pm.respond(to: request, withResult: .invalidOffset)
      return
    }
    request.value = bytes.subdata(in: request.offset..<bytes.count)
    pm.respond(to: request, withResult: .success)
  }
  func peripheralManager(_ pm: CBPeripheralManager, didReceiveWrite requests: [CBATTRequest]) {
    guard let first = requests.first else { return }
    if requests.allSatisfy({ writable.contains(ObjectIdentifier($0.characteristic)) }) {
      for req in requests {
        guard let d = req.value, d.count == 1 else { continue }
        if req.characteristic.uuid == sig(0x2A4C) {
          suspended = d[0] == 0
        } else if req.characteristic.uuid == sig(0x2A4D) {
          dynamic[ObjectIdentifier(req.characteristic)] = d
        }
      }
      pm.respond(to: first, withResult: .success)
      return
    }
    guard requests.allSatisfy({ $0.central.identifier == central?.identifier }) else {
      pm.respond(to: first, withResult: .insufficientAuthorization)
      return
    }
    var lines: [String] = []
    for req in requests {
      guard req.offset == 0, let d = req.value, d.count <= 512 else {
        pm.respond(to: first, withResult: .invalidAttributeValueLength)
        return
      }
      if req.characteristic.uuid == uuid(1), let line = String(data: d, encoding: .utf8) {
        lines.append(line)
      } else if req.characteristic.uuid == uuid(5),
        let v = (try? JSONSerialization.jsonObject(with: d)) as? Message,
        v["mode"] as? String == "sta", let ssid = net["ssid"] as? String, !ssid.isEmpty,
        v["ssid"] as? String == ssid
      {
        continue
      } else {
        pm.respond(to: first, withResult: .writeNotPermitted)
        return
      }
    }
    pm.respond(to: first, withResult: .success)
    for line in lines { emit(["event": "cmd", "line": line, "session": session]) }
  }
  func ack(_ ticket: Int, _ ok: Bool) { emit(["event": "ack", "ticket": ticket, "ok": ok]) }
  func peripheralManagerIsReady(toUpdateSubscribers pm: CBPeripheralManager) {
    guard let (ch, data, ticket) = pending, let c = central ?? hidCentral else { return }
    if pm.updateValue(data, for: ch, onSubscribedCentrals: [c]) {
      pending = nil
      ack(ticket, true)
    }
  }
  func input(_ m: Message) {
    let op = m["op"] as? String
    if op == "init" {
      name = m["name"] as! String
      net = m["net"] as! Message
      status = m["status"] as! Message
      savedID = m["owner"] as? String
      useBT = m["ble"] as? Bool == true
      hog = useBT
      open = m["open"] as? Bool == true
      absolute = status["ptr"] as? String == "abs"
      pm = CBPeripheralManager(delegate: self, queue: .main)
      if hog { cm = CBCentralManager(delegate: self, queue: .main) }
      return
    }
    if op == "identity" {
      // The id bluetoothd used for a pairing request it denied: the phone under its private address.
      guard let id = (m["id"] as? String).flatMap(UUID.init(uuidString:)) else { return }
      identities.insert(id)
      attachPhone()
      return
    }
    if op == "state" {
      guard m["session"] as? Int == session else { return }
      if let v = m["net"] as? Message { net = v }
      if let v = m["status"] as? Message { status = v }
      useBT = m["ble"] as? Bool == true
      if let c = lastCentral { requestPairing(c) }
      emit([
        "event": "hid", "ready": hidReady,
        "detail": hidReady
          ? "HID over GATT ready"
          : hog ? "waiting for encrypted HID subscription" : "Bluetooth HID is off in USB mode",
        "listening": hog,
      ])
      if let c = central, let ch = chars[3], pending == nil {
        var compact = status
        let keys = ["name", "udp", "kbps", "fps", "idr", "ovf", "gop", "vage", "h", "w", "ip", "src", "up", "ptr", "tchunk"]
        var d = encoded(compact)
        for key in keys where d.count > c.maximumUpdateValueLength {
          compact.removeValue(forKey: key)
          d = encoded(compact)
        }
        if d.count <= c.maximumUpdateValueLength {
          _ = pm.updateValue(d, for: ch, onSubscribedCentrals: [c])
        }
      }
      return
    }
    if op == "stop" {
      disconnected()
      pm?.stopAdvertising()
      exit(0)
    }
    guard let t = m["ticket"] as? Int, let c = central ?? hidCentral, m["session"] as? Int == session,
      let b64 = m["data"] as? String, let d = Data(base64Encoded: b64)
    else {
      if let t = m["ticket"] as? Int { ack(t, false) }
      return
    }
    if op == "hid" {
      guard hidReady, pending == nil, let ch = reports[m["report"] as? Int ?? 0],
        dynamic[ObjectIdentifier(ch)]?.count == d.count
      else {
        ack(t, false)
        return
      }
      dynamic[ObjectIdentifier(ch)] = d
      if pm.updateValue(d, for: ch, onSubscribedCentrals: [c]) {
        ack(t, true)
      } else {
        pending = (ch, d, t)
      }
      return
    }
    guard central != nil, let ch = chars[m["ch"] as? Int ?? 0],
      subscribed[c.identifier]?.contains(ch.uuid) == true,
      d.count <= c.maximumUpdateValueLength, pending == nil
    else {
      ack(t, false)
      return
    }
    if pm.updateValue(d, for: ch, onSubscribedCentrals: [c]) {
      ack(t, true)
    } else {
      pending = (ch, d, t)
    }
  }
}
let radio = Radio()
DispatchQueue.global().async {
  while let line = readLine(), let data = line.data(using: .utf8),
    let m = (try? JSONSerialization.jsonObject(with: data)) as? Message
  {
    DispatchQueue.main.async { radio.input(m) }
  }
  DispatchQueue.main.async {
    radio.disconnected()
    exit(0)
  }
}
let app = NSApplication.shared
app.setActivationPolicy(.accessory)
app.run()
