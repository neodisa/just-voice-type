import unittest
import xml.etree.ElementTree as ET

import menubar_glyphs as mg

try:
    import AppKit  # noqa: F401
except ImportError:  # pragma: no cover — без PyObjC
    AppKit = None

NS = "{http://www.w3.org/2000/svg}"


class GlyphSvgTests(unittest.TestCase):
    def test_svg_shape(self):
        self.assertEqual(set(mg.GLYPHS), {"jvt.mic", "jvt.mic.slash"})
        for name, svg in mg.GLYPHS.items():
            with self.subTest(name):
                root = ET.fromstring(svg)
                self.assertEqual(root.get("viewBox"), "0 0 14 17")
                paths = root.findall(f"{NS}path")
                self.assertEqual(len(paths), 1)
                self.assertEqual(paths[0].get("fill"), "#000")

    def test_unknown_name(self):
        self.assertIsNone(mg.image("nope"))


@unittest.skipIf(AppKit is None, "нет PyObjC")
class GlyphImageTests(unittest.TestCase):
    def test_sizes(self):
        img = mg.image("jvt.mic")
        self.assertIsNotNone(img)
        self.assertEqual((img.size().width, img.size().height), (14, 17))
        big = mg.image("jvt.mic", 28)
        self.assertEqual((big.size().width, big.size().height), (28, 34))

    def test_cached(self):
        self.assertIs(mg.image("jvt.mic"), mg.image("jvt.mic"))

    def test_not_blank(self):
        for name in mg.GLYPHS:
            with self.subTest(name):
                img = mg.image(name)
                rep = AppKit.NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(
                    None, 28, 34, 8, 4, True, False, AppKit.NSDeviceRGBColorSpace, 0, 0
                )
                ctx = AppKit.NSGraphicsContext.graphicsContextWithBitmapImageRep_(rep)
                AppKit.NSGraphicsContext.saveGraphicsState()
                AppKit.NSGraphicsContext.setCurrentContext_(ctx)
                img.drawInRect_(AppKit.NSMakeRect(0, 0, 28, 34))
                AppKit.NSGraphicsContext.restoreGraphicsState()
                opaque = sum(
                    1
                    for x in range(28)
                    for y in range(34)
                    if rep.colorAtX_y_(x, y).alphaComponent() > 0.5
                )
                self.assertGreater(opaque, 50)


if __name__ == "__main__":
    unittest.main()
