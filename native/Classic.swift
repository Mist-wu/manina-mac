import Foundation
import IOBluetooth

// Public Classic HID profile. The operator selects the paired target by address.
// The BLE board connection and the Classic HID channels use independent identifiers.
final class Classic: NSObject, IOBluetoothL2CAPChannelDelegate, IOBluetoothDeviceAsyncCallbacks {
  private var record: IOBluetoothSDPServiceRecord?
  private var listeners: [BluetoothL2CAPPSM: IOBluetoothUserNotification] = [:]
  private var control: IOBluetoothL2CAPChannel?
  private var interrupt: IOBluetoothL2CAPChannel?
  private var device: IOBluetoothDevice?
  private(set) var attempts = 0
  private var opening: Date?
  private(set) var detail = "no selected target"
  private var active = false
  private var reports = [
    1: Data(repeating: 0, count: 8), 2: Data(repeating: 0, count: 5),
    3: Data(repeating: 0, count: 2),
  ]
  private let target: String?
  init(target: String?) {
    self.target = target
    if target != nil { detail = "waiting for explicit connect-hid" }
  }
  var ready: Bool { active && opening == nil && interrupt != nil && control != nil }
  var listening: Bool { record != nil && listeners.count == 2 }

  static let descriptor = Data([
    0x05, 1, 0x09, 6, 0xA1, 1, 0x85, 1, 0x05, 7, 0x19, 0xE0, 0x29, 0xE7, 0x15, 0, 0x25, 1,
    0x75, 1, 0x95, 8, 0x81, 2, 0x75, 8, 0x95, 1, 0x81, 1, 0x19, 0, 0x29, 0x65, 0x25, 0x65,
    0x75, 8, 0x95, 6, 0x81, 0, 0xC0,
    0x05, 1, 0x09, 2, 0xA1, 1, 0x85, 2, 0x09, 1, 0xA1, 0, 0x05, 9, 0x19, 1, 0x29, 3,
    0x15, 0, 0x25, 1, 0x75, 1, 0x95, 3, 0x81, 2, 0x75, 5, 0x95, 1, 0x81, 1,
    0x05, 1, 0x09, 0x30, 0x09, 0x31, 0x09, 0x38, 0x15, 0x81, 0x25, 0x7F,
    0x75, 8, 0x95, 3, 0x81, 6, 0x05, 0x0C, 0x0A, 0x38, 2, 0x95, 1, 0x81, 6, 0xC0, 0xC0,
    0x05, 0x0C, 0x09, 1, 0xA1, 1, 0x85, 3, 0x19, 0, 0x2A, 0xFF, 3, 0x15, 0, 0x26, 0xFF, 3,
    0x75, 16, 0x95, 1, 0x81, 0, 0xC0,
  ])
  func publish() -> Bool {
    if record != nil { return true }
    func uuid(_ n: UInt16) -> Data { Data([UInt8(n >> 8), UInt8(truncatingIfNeeded: n)]) }
    func num(_ v: UInt16, _ size: Int = 2) -> [String: Any] {
      ["DataElementType": 1, "DataElementSize": 0, "DataElementValue": Data(uuid(v).suffix(size))]
    }
    func channel(_ psm: UInt16) -> [[Any]] { [[uuid(0x100), num(psm)], [uuid(0x11)]] }
    let attrs: [String: Any] = [
      "0001 - ServiceClassIDList": [uuid(0x1124)], "0004 - ProtocolDescriptorList": channel(17),
      "0005 - BrowseGroupList": [uuid(0x1002)],
      "0006 - LanguageBaseAttributeIDList": [num(0x656E), num(106), num(0x100)],
      "0009 - BluetoothProfileDescriptorList": [[uuid(0x1124), num(0x0101)]],
      "000D - AdditionalProtocolDescriptorLists": [channel(19)],
      "0100 - ServiceName": "Manina Keyboard and Mouse",
      "0201 - HIDParserVersion": num(0x0111), "0202 - HIDDeviceSubclass": num(0xC0, 1),
      "0203 - HIDCountryCode": num(0, 1), "0204 - HIDVirtualCable": true,
      "0205 - HIDReconnectInitiate": true,
      "0206 - HIDDescriptorList": [
        [num(0x22, 1), ["DataElementType": 4, "DataElementValue": Self.descriptor]]
      ],
      "0207 - HIDLANGIDBaseList": [[num(0x0409), num(0x0100)]],
      "020A - HIDRemoteWake": false, "020B - HIDProfileVersion": num(0x0100),
      "020C - HIDSupervisionTimeout": num(0x1F40), "020D - HIDNormallyConnectable": true,
      "020E - HIDBootDevice": false,
    ]
    record = IOBluetoothSDPServiceRecord.publishedServiceRecord(with: attrs)
    return record != nil
  }
  func enable(_ value: Bool) {
    if value == active { return }
    if !value {
      clear()
      close()
      listeners.values.forEach { $0.unregister() }
      listeners.removeAll()
      record?.remove()
      record = nil
      detail = target == nil ? "no selected target" : "waiting for explicit connect-hid"
    }
    active = value
    if value, target != nil { listen() }
  }
  func tick() {
    if let since = opening, Date().timeIntervalSince(since) > 12 {
      detail = "HID connection timed out"
      close()
    }
  }
  private func listen() {
    guard publish() else {
      detail = "SDP publication failed"
      return
    }
    for psm: BluetoothL2CAPPSM in [17, 19] where listeners[psm] == nil {
      listeners[psm] = IOBluetoothL2CAPChannel.register(
        forChannelOpenNotifications: self,
        selector: #selector(incoming(_:channel:)), withPSM: psm,
        direction: kIOBluetoothUserNotificationChannelDirectionIncoming)
    }
    if !listening { detail = "incoming HID channel registration failed" }
  }
  func connectOnce() {
    guard active, let target, !ready, opening == nil else { return }
    attempts += 1
    if !listening { listen() }
    guard record != nil else { return }
    _ = IOBluetoothHostController.default()?.setClassOfDevice(0x05C0, forTimeInterval: 120)
    let canonical = target.uppercased().replacingOccurrences(of: "-", with: ":")
    // pairedDevices refreshes the Classic device cache in a newly launched helper.
    let devices = IOBluetoothDevice.pairedDevices() as? [IOBluetoothDevice] ?? []
    let selected = devices.first {
      $0.addressString?.uppercased().replacingOccurrences(of: "-", with: ":") == canonical
    }
    guard let peer = selected ?? IOBluetoothDevice(addressString: target) else {
      detail = "phone not found in Classic device database"
      return
    }
    guard peer.isPaired() else {
      detail = "phone needs Classic pairing"
      return
    }
    device = peer
    opening = Date()
    if peer.isConnected() {
      openControl(peer)
    } else {
      detail = "opening authenticated Bluetooth link"
      let rc = peer.openConnection(self, withPageTimeout: 0x2000, authenticationRequired: true)
      if rc != kIOReturnSuccess {
        detail = String(format: "Bluetooth link error 0x%08x", rc)
        close()
      }
    }
  }
  @objc private func incoming(_ note: IOBluetoothUserNotification, channel: IOBluetoothL2CAPChannel)
  {
    guard active, let target, let peer = channel.device, peer.isPaired(),
      peer.addressString?.replacingOccurrences(of: "-", with: ":").uppercased()
        == target.uppercased(),
      channel.delegate() == nil
    else { return }
    let psm = channel.psm
    guard (psm == 17 && control == nil) || (psm == 19 && interrupt == nil),
      channel.setDelegate(self) == kIOReturnSuccess
    else { return }
    device = peer
    if psm == 17 { control = channel } else { interrupt = channel }
    if control != nil && interrupt != nil {
      opening = nil
      detail = "host opened both HID channels"
      clear()
    } else {
      opening = Date()
      detail = "waiting for second incoming HID channel"
    }
  }
  func remoteNameRequestComplete(_ peer: IOBluetoothDevice?, status rc: IOReturn) {}
  func sdpQueryComplete(_ peer: IOBluetoothDevice?, status rc: IOReturn) {}
  func connectionComplete(_ peer: IOBluetoothDevice!, status rc: IOReturn) {
    guard active, peer === device else { return }
    guard rc == kIOReturnSuccess else {
      detail = String(format: "Bluetooth link failed 0x%08x", rc)
      close()
      return
    }
    openControl(peer)
  }
  private func openControl(_ peer: IOBluetoothDevice) {
    detail = "opening control channel"
    let rc = peer.openL2CAPChannelAsync(&control, withPSM: 17, delegate: self)
    if rc != kIOReturnSuccess {
      detail = String(format: "control error 0x%08x", rc)
      close()
    }
  }
  private func close() {
    let c = control
    let i = interrupt
    control = nil
    interrupt = nil
    opening = nil
    device = nil
    i?.close()
    c?.close()
  }
  func l2capChannelOpenComplete(_ channel: IOBluetoothL2CAPChannel!, status error: IOReturn) {
    guard channel === control || channel === interrupt else { return }
    guard error == kIOReturnSuccess, active, let device else {
      detail = String(
        format: "%@ failed 0x%08x", channel === control ? "control" : "interrupt", error)
      close()
      return
    }
    if channel === control {
      detail = "opening interrupt channel"
      let rc = device.openL2CAPChannelAsync(&interrupt, withPSM: 19, delegate: self)
      if rc != kIOReturnSuccess {
        detail = String(format: "interrupt error 0x%08x", rc)
        close()
      }
    } else {
      opening = nil
      detail = "control and interrupt open"
      clear()
    }
  }
  func l2capChannelClosed(_ channel: IOBluetoothL2CAPChannel!) {
    if channel === control || channel === interrupt {
      detail = "phone closed the channel"
      close()
    }
  }
  private func write(_ channel: IOBluetoothL2CAPChannel?, _ data: Data) -> Bool {
    guard let channel else { return false }
    return data.withUnsafeBytes { b in
      channel.writeSync(UnsafeMutableRawPointer(mutating: b.baseAddress!), length: UInt16(b.count))
        == kIOReturnSuccess
    }
  }
  func send(_ id: Int, _ data: Data) -> Bool {
    guard ready, reports[id]?.count == data.count, write(interrupt, Data([0xA1, UInt8(id)]) + data)
    else { return false }
    reports[id] = data
    return true
  }
  func clear() {
    for (id, n) in [(1, 8), (2, 5), (3, 2)] { _ = send(id, Data(repeating: 0, count: n)) }
  }
  func l2capChannelData(
    _ channel: IOBluetoothL2CAPChannel!, data dataPointer: UnsafeMutableRawPointer!, length: Int
  ) {
    guard channel === control, length > 0 else { return }
    let b = Data(bytes: dataPointer, count: length)
    switch b[0] >> 4 {
    case 4 where b.count >= 2:
      if let d = reports[Int(b[1])] {
        _ = write(control, Data([0xA1, b[1]]) + d)
      } else {
        _ = write(control, Data([2]))
      }
    case 6: _ = write(control, Data([0xA0, 1]))  // GET_PROTOCOL: report mode
    case 7: _ = write(control, Data([b[0] & 1 == 1 ? 0 : 3]))
    case 5, 9: _ = write(control, Data([0]))
    case 8: _ = write(control, Data([0xA0, 0]))
    case 1 where b[0] & 15 == 5:
      detail = "phone disconnected HID"
      close()
    default: _ = write(control, Data([3]))
    }
  }
}
