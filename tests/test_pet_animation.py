import unittest
import sys
import io
import json
from unittest.mock import patch
from types import SimpleNamespace
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pet import CELL_H, CELL_W, PetWindow, _legacy_make_background_transparent, split_v2_atlas


class FakeRoot:
    def __init__(self):
        self.calls = []

    def after(self, delay, callback):
        self.calls.append((delay, callback))
        return f"job-{len(self.calls)}"


class PetAtlasTests(unittest.TestCase):
    def test_v2_atlas_rows_have_expected_frame_counts_and_size(self):
        atlas = Image.new("RGBA", (CELL_W * 8, CELL_H * 11), (0, 0, 0, 0))
        frames = split_v2_atlas(atlas)
        self.assertEqual(len(frames["idle"]), 6)
        self.assertEqual(len(frames["running-right"]), 8)
        self.assertEqual(len(frames["failed"]), 8)
        self.assertEqual(frames["idle"][0].size, (CELL_W, CELL_H))
        with self.assertRaises(ValueError):
            split_v2_atlas(Image.new("RGBA", (20, 20)))

    def test_alpha_bearing_legacy_image_is_never_corner_flood_filled(self):
        image = Image.new("RGBA", (3, 3), (255, 255, 255, 0))
        image.putpixel((1, 1), (248, 240, 220, 255))
        cleaned = _legacy_make_background_transparent(image)
        self.assertEqual(cleaned.getpixel((1, 1)), (248, 240, 220, 255))
        self.assertEqual(cleaned.getpixel((0, 0)), (255, 255, 255, 0))

    def test_opaque_legacy_background_is_removed_without_touching_island(self):
        image = Image.new("RGB", (5, 5), (240, 240, 240))
        image.putpixel((2, 2), (250, 245, 225))
        cleaned = _legacy_make_background_transparent(image)
        self.assertEqual(cleaned.getpixel((0, 0)), (255, 0, 255, 255))
        self.assertEqual(cleaned.getpixel((2, 2)), (250, 245, 225, 255))

    def test_poll_state_updates_schedule_only_one_animation_chain(self):
        pet = PetWindow.__new__(PetWindow)
        pet.root = FakeRoot()
        pet._animation_job = None
        pet.backend_state = "idle"
        pet._set_state("work")
        pet._set_state("cry")
        self.assertEqual(len(pet.root.calls), 1)
        self.assertEqual(pet.backend_state, "cry")

    def test_work_and_cry_mapping_is_v2_only(self):
        pet = PetWindow.__new__(PetWindow)
        pet.images = {"idle": [object()], "work": [object()], "cry": [object()], "running": [object()], "failed": [object()]}
        pet.atlas_mode = False
        self.assertEqual(pet._normalize_state("work"), "work")
        self.assertEqual(pet._normalize_state("cry"), "cry")
        pet.atlas_mode = True
        self.assertEqual(pet._normalize_state("work"), "running")
        self.assertEqual(pet._normalize_state("cry"), "failed")

    def test_pointer_motion_selects_directional_look_frame(self):
        pet = PetWindow.__new__(PetWindow)
        sentinel = object()
        pet.atlas_mode = True
        pet._look_frame = None
        pet.images = {"look-9": [object() for _ in range(8)], "look-10": [object() for _ in range(8)]}
        pet.images["look-9"][4] = sentinel
        pet._on_mouse_move(SimpleNamespace(x=190, y=140))
        self.assertIs(pet._look_frame, sentinel)

    def test_poll_uses_approval_animation_and_reviews_finished_work(self):
        pet = PetWindow.__new__(PetWindow)
        pet.root = FakeRoot()
        pet.images = {"review": [object()]}
        pet.backend_state = "work"
        pet._animation_job = "existing-loop"
        pet._closed = True
        pet.action_state = None
        pet.action_until = 0
        with patch("pet.urllib.request.urlopen", return_value=io.BytesIO(json.dumps({"state": "work", "animation_state": "waiting"}).encode())):
            pet._poll()
        self.assertEqual(pet.backend_state, "waiting")
        self.assertIsNone(pet.action_state)
        pet.backend_state = "work"
        with patch("pet.urllib.request.urlopen", return_value=io.BytesIO(b'{"state":"idle"}')):
            pet._poll()
        self.assertEqual(pet.backend_state, "idle")
        self.assertEqual(pet.action_state, "review")
        self.assertGreater(pet.action_until, 0)
        self.assertEqual(pet.root.calls, [])


if __name__ == "__main__":
    unittest.main()
