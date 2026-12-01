// Text on a picture, for the Mac agent: one JSON array of {text, left, top, right, bottom} (0..1, top-left
// origin), one entry per run of characters between spaces, so each candidate of a keyboard's bar has its own box.
import Foundation
import Vision

guard CommandLine.arguments.count == 2,
  let source = CGImageSourceCreateWithURL(URL(fileURLWithPath: CommandLine.arguments[1]) as CFURL, nil),
  let image = CGImageSourceCreateImageAtIndex(source, 0, nil)
else {
  FileHandle.standardError.write("usage: ocr picture\n".data(using: .utf8)!)
  exit(2)
}
let request = VNRecognizeTextRequest()
request.recognitionLevel = .accurate
request.recognitionLanguages = ["zh-Hans", "en-US"]
request.usesLanguageCorrection = false
try VNImageRequestHandler(cgImage: image).perform([request])
var out: [[String: Any]] = []
for line in request.results ?? [] {
  guard let best = line.topCandidates(1).first else { continue }
  let text = best.string
  var start = text.startIndex
  while start < text.endIndex {
    while start < text.endIndex, text[start] == " " { start = text.index(after: start) }
    var end = start
    while end < text.endIndex, text[end] != " " { end = text.index(after: end) }
    if start < end, let box = try? best.boundingBox(for: start..<end)?.boundingBox {
      out.append([
        "text": String(text[start..<end]),
        "left": box.minX, "top": 1 - box.maxY, "right": box.maxX, "bottom": 1 - box.minY,
      ])
    }
    start = end
  }
}
print(String(data: try JSONSerialization.data(withJSONObject: out), encoding: .utf8)!)
