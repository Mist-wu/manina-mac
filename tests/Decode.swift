// Compile alongside the unmodified files from the original iOS app in test_protocol.py.
import Foundation

// BoardProtocol references OTA metadata. The Mac service does not advertise an OTA target.
typealias FirmwareVersion = String
enum Firmware { static let usbTarget = "usb" }

@main
struct Decode {
  static func main() throws {
    let args = CommandLine.arguments
    let input = [UInt8](try Data(contentsOf: URL(fileURLWithPath: args[1])))
    guard let cipher = LanAuth.Stream(token: args[3], nonce: args[4]) else { exit(1) }
    var offset = 0
    var assembler = VideoAssembler()
    var video = Data()
    var pictures = 0
    var configs = 0
    var audioStart = false
    var audioEnd = false
    while offset < input.count {
      guard offset + 2 <= input.count else { exit(1) }
      let count = Int(input[offset]) + Int(input[offset + 1]) * 256
      offset += 2
      guard offset + count <= input.count else { exit(1) }
      let data = cipher.crypt(Data(input[offset..<offset + count]))
      offset += count
      if AudioRecord.isAudio(data) {
        guard let rec = AudioRecord(data) else { exit(1) }
        if rec.start { audioStart = rec.rtpTs == 480 && rec.frame == Data([1, 2, 3, 4]) }
        if rec.end { audioEnd = true }
      } else if let au = assembler.add(data) {
        if au.config { configs += 1 } else { pictures += 1 }
        video.append(au.data)
      }
    }
    guard configs == 1, pictures == 4, assembler.drops == 0, audioStart, audioEnd else { exit(1) }
    try video.write(to: URL(fileURLWithPath: args[2]))
    print("Original iOS assembler decoded 4 AUs, 1 config, audio start/end, 0 chunk gaps.")
  }
}
