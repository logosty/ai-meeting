import AppKit
import Foundation

guard CommandLine.arguments.count == 2 else {
    fputs("Usage: generate_icon.swift <output_png_path>\n", stderr)
    exit(1)
}
let outPath = CommandLine.arguments[1]
let size: CGFloat = 1024

let img = NSImage(size: NSSize(width: size, height: size))
img.lockFocus()
guard let ctx = NSGraphicsContext.current?.cgContext else {
    exit(1)
}

// 圆角矩形蓝色渐变底色
let bgRect = CGRect(x: 64, y: 64, width: size - 128, height: size - 128)
let bgPath = CGPath(roundedRect: bgRect, cornerWidth: 200, cornerHeight: 200, transform: nil)
ctx.saveGState()
ctx.addPath(bgPath)
ctx.clip()

let colorSpace = CGColorSpaceCreateDeviceRGB()
let colors = [
    CGColor(red: 0.14, green: 0.39, blue: 0.92, alpha: 1.0),
    CGColor(red: 0.23, green: 0.51, blue: 0.96, alpha: 1.0),
] as CFArray
if let grad = CGGradient(colorsSpace: colorSpace, colors: colors, locations: [0.0, 1.0]) {
    ctx.drawLinearGradient(
        grad,
        start: CGPoint(x: 0, y: size),
        end: CGPoint(x: size, y: 0),
        options: []
    )
}
ctx.restoreGState()

// 白色聊天气泡
let bubbleRect = CGRect(x: 210, y: 310, width: 604, height: 420)
let bubblePath = CGPath(roundedRect: bubbleRect, cornerWidth: 110, cornerHeight: 110, transform: nil)
ctx.setFillColor(CGColor(red: 1, green: 1, blue: 1, alpha: 0.96))
ctx.addPath(bubblePath)
ctx.fillPath()

// 气泡小尾巴
let tail = CGMutablePath()
tail.move(to: CGPoint(x: 330, y: 325))
tail.addLine(to: CGPoint(x: 270, y: 215))
tail.addLine(to: CGPoint(x: 430, y: 315))
tail.closeSubpath()
ctx.addPath(tail)
ctx.fillPath()

// 三个代表多 AI 席位协作的彩色圆点
let dotColors = [
    CGColor(red: 0.14, green: 0.39, blue: 0.92, alpha: 1.0),
    CGColor(red: 0.09, green: 0.64, blue: 0.29, alpha: 1.0),
    CGColor(red: 0.85, green: 0.47, blue: 0.02, alpha: 1.0),
]
let xs: [CGFloat] = [365, 512, 659]
for i in 0..<3 {
    let r: CGFloat = 52
    let dotRect = CGRect(x: xs[i] - r, y: 520 - r, width: r * 2, height: r * 2)
    ctx.setFillColor(dotColors[i])
    ctx.fillEllipse(in: dotRect)
}

img.unlockFocus()

guard let tiff = img.tiffRepresentation,
      let rep = NSBitmapImageRep(data: tiff),
      let png = rep.representation(using: .png, properties: [:]) else {
    exit(1)
}
try png.write(to: URL(fileURLWithPath: outPath))
