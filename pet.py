"""MollyPaw desktop pet window with v2 atlas support and legacy fallback."""
import io
import json
import math
import os
import random
import time
import tkinter as tk
import urllib.request
from collections import deque
import sys

from PIL import Image, ImageTk

PET_SERVER = "http://127.0.0.1:18765"
WIN_W, WIN_H = 220, 250
IMG_SIZE = 150
CELL_W, CELL_H = 192, 208
ATLAS_PATH = os.path.join(os.path.dirname(__file__), "assets", "pet", "molly-v2", "spritesheet.png")
V2_ROWS = {"idle": (0, 6), "running-right": (1, 8), "running-left": (2, 8), "waving": (3, 4), "jumping": (4, 5), "failed": (5, 8), "waiting": (6, 6), "running": (7, 6), "review": (8, 6)}
LEGACY_STATES = ("idle", "work", "cry", "sleep")


def split_v2_atlas(atlas):
    """Return the sprite rows from a correctly sized v2 RGBA atlas."""
    atlas = atlas.convert("RGBA")
    if atlas.size != (CELL_W * 8, CELL_H * 11):
        raise ValueError(f"expected v2 atlas {(CELL_W * 8, CELL_H * 11)}, got {atlas.size}")
    return {
        state: [atlas.crop((i * CELL_W, row * CELL_H, (i + 1) * CELL_W, (row + 1) * CELL_H)) for i in range(count)]
        for state, (row, count) in V2_ROWS.items()
    }


def _legacy_make_background_transparent(image):
    """Remove a connected flat background only from fully opaque legacy files."""
    has_alpha = "A" in image.getbands() or "transparency" in image.info
    if has_alpha:
        return image.convert("RGBA")
    image = image.convert("RGBA")
    pixels = image.load()
    w, h = image.size
    bg = pixels[0, 0][:3]
    queue = deque([(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)])
    visited = set()
    while queue:
        x, y = queue.popleft()
        if (x, y) in visited or not (0 <= x < w and 0 <= y < h):
            continue
        rgb = pixels[x, y][:3]
        if max(abs(rgb[i] - bg[i]) for i in range(3)) > 14:
            continue
        visited.add((x, y))
        queue.extend(((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)))
    for x, y in visited:
        pixels[x, y] = (255, 0, 255, 255)
    return image


class PetWindow:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("MollyPaw Pet")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        if sys.platform == "win32":
            self.root.attributes("-transparentcolor", "#FF00FF")
        self.root.configure(bg="#FF00FF")
        sx, sy = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        self.root.geometry(f"{WIN_W}x{WIN_H}+{sx - WIN_W - 30}+{sy - WIN_H - 60}")
        self.canvas = tk.Canvas(self.root, width=WIN_W, height=WIN_H, bg="#FF00FF", highlightthickness=0)
        self.canvas.pack()
        self.images = {}
        self.atlas_mode = False
        self.current_state = None
        self.current_frame = 0
        self.backend_state = "idle"
        self.action_state = None
        self.action_until = 0.0
        self._animation_job = None
        self._poll_job = None
        self._look_frame = None
        self._closed = False
        self._drag_x = self._drag_y = 0
        self._load_images()
        self.canvas.bind("<Button-1>", self._on_press)
        self.canvas.bind("<Double-Button-1>", self._on_double_click)
        self.canvas.bind("<Motion>", self._on_mouse_move)
        self.canvas.bind("<Leave>", lambda _event: setattr(self, "_look_frame", None))
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<Button-3>", self._on_right_click)
        self.menu = tk.Menu(self.root, tearoff=0)
        self.menu.add_command(label="Close", command=self._close_window)
        self._poll()
        self.root.mainloop()

    def _photo(self, frame):
        frame = frame.convert("RGBA")
        frame.thumbnail((IMG_SIZE, IMG_SIZE), Image.Resampling.NEAREST)
        # Windows transparentcolor keys do not handle partial alpha reliably.
        # Composite only atlas pixels against the key so edge antialiasing is clean.
        if sys.platform == "win32" and self.atlas_mode:
            bg = Image.new("RGBA", frame.size, (255, 0, 255, 255))
            frame = Image.alpha_composite(bg, frame)
        return ImageTk.PhotoImage(frame)

    def _load_images(self):
        """Prefer the transparent v2 atlas; use old server PNGs if absent/unreadable."""
        self.images.clear()
        if os.path.isfile(ATLAS_PATH):
            try:
                atlas = Image.open(ATLAS_PATH).convert("RGBA")
                self.atlas_mode = True
                for state, frames in split_v2_atlas(atlas).items():
                    self.images[state] = [self._photo(frame) for frame in frames]
                for row in (9, 10):
                    self.images[f"look-{row}"] = [self._photo(atlas.crop((i * CELL_W, row * CELL_H, (i + 1) * CELL_W, (row + 1) * CELL_H))) for i in range(8)]
                # This v2 sheet has no sleep row; use one closed-eye idle still.
                self.images["sleep"] = [self.images["idle"][2]]
            except Exception as exc:
                print(f"[Pet] v2 atlas load failed: {exc}")

        if not self.images:
            self.atlas_mode = False
            self._load_legacy_images()
        if not self.images:
            self.root.after(2000, self._load_images)

    def _load_legacy_images(self):
        for state in LEGACY_STATES:
            try:
                data = urllib.request.urlopen(f"{PET_SERVER}/pet_{state}.png", timeout=3).read()
                frame = _legacy_make_background_transparent(Image.open(io.BytesIO(data)))
                self.images[state] = [self._photo(frame)]
            except Exception as exc:
                print(f"[Pet] Load failed {state}: {exc}")

    def _normalize_state(self, state):
        if self.atlas_mode:
            state = {"work": "running", "cry": "failed"}.get(state, state)
            if state == "sleep" and state not in self.images:
                return "idle"
        return state if state in self.images else ("idle" if "idle" in self.images else None)

    def _set_state(self, state):
        # Polling updates the desired state only; one render loop owns all frames.
        self.backend_state = state
        if self._animation_job is None:
            self._animation_job = self.root.after(0, self._render_tick)

    def _render_tick(self):
        self._animation_job = None
        state = self.action_state if time.monotonic() < self.action_until and self.action_state else self._normalize_state(self.backend_state)
        if not state:
            return
        state = self._normalize_state(state)
        if not state:
            return
        if state != self.current_state:
            self.current_state = state
            self.current_frame = 0
        frames = self.images[state]
        self.canvas.delete("all")
        frame = frames[self.current_frame % len(frames)]
        if self._look_frame is not None and state == "idle":
            frame = self._look_frame
        self.canvas.create_image(WIN_W // 2, WIN_H // 2 + 15, image=frame, anchor="center")
        if state in ("sleep", "failed", "cry", "work"):
            labels = {"sleep": "zzZ...", "failed": "API连不上了...呜呜", "cry": "API连不上了...呜呜", "work": "认真翻书中~"}
            self._show_bubble(labels[state])
        self.current_frame = (self.current_frame + 1) % len(frames)
        delay = (900, 180, 110, 120, 600, 250)[self.current_frame - 1] if state == "idle" else (160 if len(frames) > 1 else 500)
        self._animation_job = self.root.after(delay, self._render_tick)
        if state in ("sleep", "cry"):
            self._draw_legacy_effect(state)

    def _show_bubble(self, text):
        x, y = WIN_W // 2, 18
        w = max(len(text) * 10 + 24, 80)
        self.canvas.create_rectangle(x-w//2, y-14, x+w//2, y+14, fill="#FFFFFF", outline="#D2B48C", width=2)
        self.canvas.create_text(x, y, text=text, font=("Microsoft YaHei", 9), fill="#6B4226")

    def _draw_legacy_effect(self, state):
        """Keep legacy sleep/cry feedback without creating a second timer loop."""
        tick = int(time.monotonic() * 2)
        if state == "sleep":
            for i, (char, size) in enumerate((("z", 12), ("z", 16), ("Z", 20))):
                offset = ((tick + i) % 4) * 4
                self.canvas.create_text(160 + i * 16, 40 - offset, text=char,
                                        font=("Courier", size, "bold"), fill="#7BA4C8")
        elif state == "cry":
            random.seed(tick)
            for x in (75, 145):
                y = random.randint(80, 115)
                self.canvas.create_oval(x - 3, y, x + 3, y + 8, fill="#5BADE5", outline="")

    def _poll(self):
        try:
            data = urllib.request.urlopen(f"{PET_SERVER}/state", timeout=2).read()
            data = json.loads(data)
            state = data.get("animation_state", data.get("state", "idle"))
            if self.backend_state == "work" and state == "idle" and "review" in self.images:
                self.action_state = "review"
                self.action_until = time.monotonic() + 0.96
            self.backend_state = state
        except Exception:
            pass
        if self._animation_job is None:
            self._animation_job = self.root.after(0, self._render_tick)
        if not self._closed:
            self._poll_job = self.root.after(1000, self._poll)

    def _on_press(self, event):
        self._drag_x, self._drag_y = event.x_root, event.y_root
        if "waving" in self.images:
            self.action_until = time.monotonic() + 1.2
            self.action_state = "waving"

    def _on_drag(self, event):
        dx, dy = event.x_root - self._drag_x, event.y_root - self._drag_y
        self._drag_x, self._drag_y = event.x_root, event.y_root
        direction = "running-right" if dx >= 0 else "running-left"
        if direction in self.images:
            self.action_until = time.monotonic() + 0.3
            self.action_state = direction
        self.root.geometry(f"+{self.root.winfo_x()+dx}+{self.root.winfo_y()+dy}")

    def _on_double_click(self, _event):
        if "jumping" in self.images:
            self.action_until = time.monotonic() + 1.0
            self.action_state = "jumping"

    def _on_mouse_move(self, event):
        if not self.atlas_mode:
            return
        dx, dy = event.x - WIN_W // 2, event.y - (WIN_H // 2 + 15)
        if abs(dx) + abs(dy) < 8:
            self._look_frame = None
        else:
            # clockwise from up; rows 9 and 10 each contain eight 22.5 degree steps.
            angle = int(round((math.degrees(math.atan2(dx, -dy)) % 360) / 22.5)) % 16
            row, index = (9, angle) if angle < 8 else (10, angle - 8)
            self._look_frame = self.images[f"look-{row}"][index]

    def _on_right_click(self, event):
        self.menu.post(event.x_root, event.y_root)

    def _close_window(self):
        self._closed = True
        for job in (self._animation_job, self._poll_job):
            if job is not None:
                try:
                    self.root.after_cancel(job)
                except Exception:
                    pass
        self._animation_job = self._poll_job = None
        self.root.destroy()


if __name__ == "__main__":
    time.sleep(1)
    PetWindow()
