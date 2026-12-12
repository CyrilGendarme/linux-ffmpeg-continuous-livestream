"""The overlay's fast rendering paths give the same bytes as the straightforward ones."""

import unittest

from PIL import Image

from .overlay import (
    BACKDROP_GREY, TITLE_H, TITLE_W, _LIMITED_Y, _TITLE_CHROMA, OverlayRenderer, title_yuva420p,
)


def reference_title(title, backdrop_alpha: int) -> bytes:
    """White text over the backdrop with two full-canvas RGBA images (the original path)."""
    text = Image.new("RGBA", (TITLE_W, TITLE_H), (255, 255, 255, 0))
    text.putalpha(title.render_mask())
    backdrop = Image.new("RGBA", (TITLE_W, TITLE_H), (BACKDROP_GREY,) * 3 + (backdrop_alpha,))
    image = Image.alpha_composite(backdrop, text)
    return image.getchannel("R").point(_LIMITED_Y).tobytes() + _TITLE_CHROMA + image.getchannel("A").tobytes()


class TitleRenderTest(unittest.TestCase):
    def test_lookup_tables_match_compositing(self) -> None:
        renderer = OverlayRenderer(15)
        for text in ("", "BENCH ARTIST - A LONG TITLE THAT WRAPS ONTO A SECOND LINE", "A_B _C"):
            renderer.title.element.text = text
            for alpha in (1, 60, 128, 200, 235, 255):
                self.assertEqual(title_yuva420p(renderer.title, alpha), reference_title(renderer.title, alpha),
                                 f"{text!r} at alpha {alpha}")

    def test_cached_mask_follows_the_text(self) -> None:
        renderer = OverlayRenderer(15)
        renderer.title.element.text = "FIRST"
        first = renderer.title.mask()
        renderer.title.element.text = "SECOND"
        self.assertNotEqual(first.tobytes(), renderer.title.mask().tobytes())


class PanelRenderTest(unittest.TestCase):
    def test_menu_change_redraws_the_cached_top(self) -> None:
        renderer = OverlayRenderer(15)
        before = renderer.panel.render().tobytes()
        renderer.panel.menu = ("another menu",)
        self.assertNotEqual(before, renderer.panel.render().tobytes())
        renderer.panel.menu = ("45 to 33 rpm", "popuri music")
        self.assertEqual(before, renderer.panel.render().tobytes())


if __name__ == "__main__":
    unittest.main()
