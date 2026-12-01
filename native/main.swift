import AppKit
import CoreBluetooth
import Foundation
import IOBluetooth
import IOBluetoothUI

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

final class Radio: NSObject, CBPeripheralManagerDelegate {
  var pm: CBPeripheralManager!
  var name = "Manina Mac", net = Message(), status = Message()
  var chars: [Int: CBMutableCharacteristic] = [:]
  var central: CBCentral?
  var session = 0
  var savedID: String?
  var subscribed: [UUID: Set<CBUUID>] = [:]
  var pending: (CBMutableCharacteristic, Data, Int)?
  var bt = Classic(target: nil)
  var useBT = true
  func peripheralManagerDidUpdateState(_ pm: CBPeripheralManager) {
    emit(["event": "radio", "state": pm.state.rawValue])
    guard pm.state == .poweredOn else {
      disconnected()
      subscribed.removeAll()
      return
    }
    pm.removeAllServices()
    let service = CBMutableService(type: uuid(0), primary: true)
    let defs: [(CBCharacteristicProperties, CBAttributePermissions)] = [
      ([.write, .writeWithoutResponse], [.writeEncryptionRequired]),
      ([.notify], []),
      ([.read, .notify], [.readable]), ([.notify], []),
      ([.read, .write], [.readEncryptionRequired, .writeEncryptionRequired]),
    ]
    for (i, def) in defs.enumerated() {
      chars[i + 1] = CBMutableCharacteristic(
        type: uuid(i + 1), properties: def.0, value: nil, permissions: def.1)
    }
    service.characteristics = (1...5).compactMap { chars[$0] }
    pm.add(service)
  }
  func peripheralManager(_ pm: CBPeripheralManager, didAdd service: CBService, error: Error?) {
    if let error {
      emit(["event": "error", "message": error.localizedDescription])
      return
    }
    pm.startAdvertising([
      CBAdvertisementDataLocalNameKey: name, CBAdvertisementDataServiceUUIDsKey: [uuid(0)],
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
    subscribed[c.identifier, default: []].insert(ch.uuid)
    if central == nil {
      let count = subscribed[c.identifier]?.count ?? 0
      emit(["event": "setup", "stage": "subscribed \(count)/3"])
    }
  }
  func disconnected() {
    if central != nil {
      bt.enable(false)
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
        bt.enable(useBT)
        emit([
          "event": "up", "id": c.identifier.uuidString, "session": session,
          "mtu": c.maximumUpdateValueLength,
        ])
      }
      bytes = encoded(net)
    } else if request.characteristic.uuid == uuid(3) {
      bytes = encoded(status)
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
    guard let (ch, data, ticket) = pending, let c = central else { return }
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
      bt = Classic(target: m["peer"] as? String)
      useBT = m["ble"] as? Bool == true
      pm = CBPeripheralManager(delegate: self, queue: .main)
      return
    }
    if op == "peer" {
      bt.enable(false)
      bt = Classic(target: m["peer"] as? String)
      bt.enable(useBT)
      return
    }
    if op == "connect-hid" {
      bt.enable(useBT)
      bt.connectOnce()
      return
    }
    if op == "state" {
      guard m["session"] as? Int == session else { return }
      if let v = m["net"] as? Message { net = v }
      if let v = m["status"] as? Message { status = v }
      useBT = m["ble"] as? Bool == true
      bt.enable(useBT)
      bt.tick()
      emit([
        "event": "hid", "ready": bt.ready, "detail": bt.detail, "attempts": bt.attempts,
        "listening": bt.listening,
      ])
      if let c = central, let ch = chars[3], pending == nil {
        var compact = status
        let keys = ["name", "fps", "gop", "vage", "h", "w", "ip", "src", "up", "ptr", "tchunk"]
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
    guard let t = m["ticket"] as? Int, let c = central, m["session"] as? Int == session,
      let b64 = m["data"] as? String, let d = Data(base64Encoded: b64)
    else {
      if let t = m["ticket"] as? Int { ack(t, false) }
      return
    }
    if op == "hid" {
      ack(t, bt.send(m["report"] as? Int ?? 0, d))
      return
    }
    guard let ch = chars[m["ch"] as? Int ?? 0], subscribed[c.identifier]?.contains(ch.uuid) == true,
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
if CommandLine.arguments.contains("--check-profile") {
  let profile = Classic(target: nil)
  let ok = profile.publish()
  print(ok ? "Classic HID SDP registered" : "Classic HID SDP registration failed")
  exit(ok ? 0 : 1)
}
if CommandLine.arguments.contains("--pair") {
  let app = NSApplication.shared
  app.setActivationPolicy(.accessory)
  app.activate(ignoringOtherApps: true)
  let profile = Classic(target: nil)
  guard profile.publish() else { exit(2) }
  // Peripheral, keyboard + pointing device. macOS restores its previous class after the picker.
  _ = IOBluetoothHostController.default()?.setClassOfDevice(0x05C0, forTimeInterval: 120)
  let controller = IOBluetoothPairingController()
  withExtendedLifetime(profile) { _ = controller.runModal() }
  guard let peer = (controller.getResults() as? [IOBluetoothDevice])?.first,
    peer.isPaired(), let address = peer.addressString
  else { exit(1) }
  print(address)
  exit(0)
}
if CommandLine.arguments.contains("--list") {
  for d in IOBluetoothDevice.pairedDevices() as? [IOBluetoothDevice] ?? [] {
    print(d.addressString ?? "?", d.name ?? "?")
  }
  exit(0)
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
RunLoop.main.run()
