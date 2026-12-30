"""Regression checks for the image router, using an in-memory synthetic image."""
import base64
import io
import unittest

from PIL import Image, ImageDraw
from models import ImageProcessRequest, WatermarkRequest, BlurRequest
from routers.scan import process_image, add_watermark_route, add_blur_route


class ScanImageRouterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        image = Image.new('RGB', (128, 128), 'white')
        draw = ImageDraw.Draw(image)
        draw.rectangle((12, 12, 110, 110), outline='black', width=3)
        stream = io.BytesIO()
        image.save(stream, format='PNG')
        self.image = base64.b64encode(stream.getvalue()).decode('ascii')

    def assert_image(self, result):
        value = result['image'].split(',')[-1]
        with Image.open(io.BytesIO(base64.b64decode(value))) as decoded:
            self.assertEqual(decoded.size, (128, 128))
            decoded.verify()

    async def test_enhancement(self):
        self.assert_image(await process_image(ImageProcessRequest(image=self.image, operations=['enhance'])))

    async def test_watermark(self):
        self.assert_image(await add_watermark_route(WatermarkRequest(image=self.image, text='TEST ONLY')))

    async def test_blur(self):
        self.assert_image(await add_blur_route(BlurRequest(image=self.image, x=20, y=20, width=40, height=40)))
