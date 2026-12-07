import Foundation
import CoreText
import CoreGraphics

struct Request: Decodable { let id: String; let text: String; let font: String; let style: Int }
struct Outline: Encodable {
    let d: String; let x: CGFloat; let y: CGFloat; let width: CGFloat; let height: CGFloat
    let ascent: CGFloat; let font: String; let style: Int; let text: String
}
func fail(_ message: String) -> Never {
    FileHandle.standardError.write(Data((message + "\n").utf8))
    exit(1)
}
guard CommandLine.arguments.count == 3 else { fail("Expected input and output paths") }
let args = CommandLine.arguments
let requests = try JSONDecoder().decode([Request].self, from: Data(contentsOf: URL(fileURLWithPath: args[1])))
let fontsDir = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Fonts/MiSans")
func load(_ name: String) -> CTFont {
    let url = fontsDir.appendingPathComponent("MiSans-\(name).ttf")
    guard let provider = CGDataProvider(url: url as CFURL), let font = CGFont(provider) else {
        fail("Missing official MiSans font: \(url.path)")
    }
    return CTFontCreateWithGraphicsFont(font, 100, nil, nil)
}
let regular = load("Regular"), bold = load("Bold")
func coord(_ v: CGFloat) -> String {
    String(format: "%.3f", locale: Locale(identifier: "en_US_POSIX"), Double(v))
}
var result: [String: Outline] = [:]
for request in requests {
    guard request.font == "MiSans" else { fail("Regenerate the layout before rendering with MiSans.") }
    let font = request.style == 1 ? bold : regular
    let ascent = CTFontGetAscent(font)
    let line = CTLineCreateWithAttributedString(NSAttributedString(string: request.text, attributes: [
        NSAttributedString.Key(kCTFontAttributeName as String): font
    ]))
    let path = CGMutablePath()
    for run in CTLineGetGlyphRuns(line) as! [CTRun] {
        let runFont = (CTRunGetAttributes(run) as NSDictionary)[kCTFontAttributeName as String] as! CTFont
        guard CTFontCopyPostScriptName(runFont) == CTFontCopyPostScriptName(font) else {
            fail("MiSans does not cover all characters for text ID \(request.id).")
        }
        let count = CTRunGetGlyphCount(run)
        var glyphs = [CGGlyph](repeating: 0, count: count)
        var positions = [CGPoint](repeating: .zero, count: count)
        CTRunGetGlyphs(run, CFRange(location: 0, length: 0), &glyphs)
        CTRunGetPositions(run, CFRange(location: 0, length: 0), &positions)
        for (glyph, pos) in zip(glyphs, positions) {
            if let outline = CTFontCreatePathForGlyph(runFont, glyph, nil) {
                path.addPath(outline, transform: CGAffineTransform(a: 1, b: 0, c: 0, d: -1, tx: pos.x, ty: ascent - pos.y))
            }
        }
    }
    guard !path.isEmpty else { fail("Could not outline text ID \(request.id).") }
    let b = path.boundingBoxOfPath
    var d = ""
    path.applyWithBlock { element in
        let e = element.pointee
        func point(_ i: Int) -> String { coord(e.points[i].x) + " " + coord(e.points[i].y) }
        switch e.type {
        case .moveToPoint: d += "M" + point(0)
        case .addLineToPoint: d += "L" + point(0)
        case .addQuadCurveToPoint: d += "Q" + point(0) + " " + point(1)
        case .addCurveToPoint: d += "C" + point(0) + " " + point(1) + " " + point(2)
        case .closeSubpath: d += "Z"
        @unknown default: break
        }
    }
    result[request.id] = Outline(d: d, x: b.minX, y: b.minY, width: b.width, height: b.height, ascent: ascent, font: request.font, style: request.style, text: request.text)
}
try JSONEncoder().encode(result).write(to: URL(fileURLWithPath: args[2]))
