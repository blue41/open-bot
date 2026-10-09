// Renders the Open Bot mark ("2c Lead Dog", design/logo/openbot-mark.svg) into the app's asset
// catalog: the AppIcon set (iOS full-bleed 1024, macOS squircle tiles 16-1024) and the menu bar
// template glyph (vector PDF). Run from the repo root:
//
//     swift apple/Scripts/render_icons.swift
//
// Geometry is the design's 100x100 viewBox; keep it in sync with the SVG.
import AppKit
import CoreGraphics

let bg = CGColor(srgbRed: 0x0e / 255, green: 0x0f / 255, blue: 0x13 / 255, alpha: 1)      // oklch(0.17 0.008 270)
let fg = CGColor(srgbRed: 0xf4 / 255, green: 0xf5 / 255, blue: 0xf8 / 255, alpha: 1)      // oklch(0.97 0.004 270)
let accent = CGColor(srgbRed: 0xff / 255, green: 0x58 / 255, blue: 0x2d / 255, alpha: 1)  // oklch(0.68 0.21 35)

let assets = URL(fileURLWithPath: "apple/OpenBot/Assets.xcassets")

/// Draws the mark in viewBox units (y down). `lead`/`team` are the shepherd and the two agents.
func drawMark(_ c: CGContext, lead: CGColor, team: CGColor) {
    c.setFillColor(lead)
    for tri in [[(37, 36), (39, 13), (52, 28)], [(48, 28), (61, 13), (63, 36)]] {
        c.move(to: CGPoint(x: tri[0].0, y: tri[0].1))
        for p in tri.dropFirst() { c.addLine(to: CGPoint(x: p.0, y: p.1)) }
        c.closePath()
    }
    c.fillPath()
    c.fillEllipse(in: CGRect(x: 35, y: 25, width: 30, height: 30))
    c.setFillColor(team)
    c.fillEllipse(in: CGRect(x: 19, y: 57, width: 24, height: 24))
    c.fillEllipse(in: CGRect(x: 57, y: 57, width: 24, height: 24))
}

/// A bitmap context whose user space is the 100x100 viewBox (y down) mapped onto `tile`.
func png(_ px: Int, to url: URL, _ body: (CGContext) -> Void) {
    let c = CGContext(data: nil, width: px, height: px, bitsPerComponent: 8, bytesPerRow: 0,
                      space: CGColorSpace(name: CGColorSpace.sRGB)!,
                      bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
    c.translateBy(x: 0, y: CGFloat(px))
    c.scaleBy(x: CGFloat(px) / 100, y: -CGFloat(px) / 100)
    body(c)
    let rep = NSBitmapImageRep(cgImage: c.makeImage()!)
    try! rep.representation(using: .png, properties: [:])!.write(to: url)
}

func writeJSON(_ obj: Any, _ url: URL) {
    let data = try! JSONSerialization.data(withJSONObject: obj, options: [.prettyPrinted, .sortedKeys])
    try! data.write(to: url)
}

let fm = FileManager.default
let iconSet = assets.appendingPathComponent("AppIcon.appiconset")
let glyphSet = assets.appendingPathComponent("MenuBarMark.imageset")
for d in [iconSet, glyphSet] { try? fm.removeItem(at: d); try! fm.createDirectory(at: d, withIntermediateDirectories: true) }
writeJSON(["info": ["author": "xcode", "version": 1]], assets.appendingPathComponent("Contents.json"))

// iOS: full-bleed square, the system applies the mask.
png(1024, to: iconSet.appendingPathComponent("ios-1024.png")) { c in
    c.setFillColor(bg); c.fill(CGRect(x: 0, y: 0, width: 100, height: 100))
    drawMark(c, lead: accent, team: fg)
}
var images: [[String: String]] = [["filename": "ios-1024.png", "idiom": "universal", "platform": "ios", "size": "1024x1024"]]

// macOS: Apple's grid puts an 824/1024 squircle on a transparent canvas; the design's radius is 22.5%.
for pt in [16, 32, 128, 256, 512] {
    for scale in [1, 2] {
        let name = "mac-\(pt)@\(scale)x.png"
        png(pt * scale, to: iconSet.appendingPathComponent(name)) { c in
            let inset = 100.0 * 100 / 1024, side = 100 - 2 * inset
            c.translateBy(x: inset, y: inset)
            c.scaleBy(x: side / 100, y: side / 100)
            c.addPath(CGPath(roundedRect: CGRect(x: 0, y: 0, width: 100, height: 100),
                             cornerWidth: 22.5, cornerHeight: 22.5, transform: nil))
            c.setFillColor(bg); c.fillPath()
            drawMark(c, lead: accent, team: fg)
        }
        images.append(["filename": name, "idiom": "mac", "scale": "\(scale)x", "size": "\(pt)x\(pt)"])
    }
}
writeJSON(["images": images, "info": ["author": "xcode", "version": 1]], iconSet.appendingPathComponent("Contents.json"))

// Menu bar: a template glyph, cropped to the mark's bounds (x 19-81, y 13-81), 18pt tall.
let crop = CGRect(x: 19, y: 13, width: 62, height: 68)
let h: CGFloat = 18, w = h * crop.width / crop.height
var box = CGRect(x: 0, y: 0, width: w, height: h)
let pdfURL = glyphSet.appendingPathComponent("menubar-mark.pdf")
let pdf = CGContext(pdfURL as CFURL, mediaBox: &box, nil)!
pdf.beginPDFPage(nil)
pdf.translateBy(x: 0, y: h)
pdf.scaleBy(x: h / crop.height, y: -h / crop.height)
pdf.translateBy(x: -crop.minX, y: -crop.minY)
let black = CGColor(gray: 0, alpha: 1)
drawMark(pdf, lead: black, team: black)
pdf.endPDFPage()
pdf.closePDF()
writeJSON([
    "images": [["filename": "menubar-mark.pdf", "idiom": "universal"]],
    "info": ["author": "xcode", "version": 1],
    "properties": ["preserves-vector-representation": true, "template-rendering-intent": "template"],
], glyphSet.appendingPathComponent("Contents.json"))

print("wrote \(assets.path)")
