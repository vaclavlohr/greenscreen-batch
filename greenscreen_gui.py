"""Grafické zpracování fotografií se zeleným pozadím."""

from dataclasses import dataclass, field, replace
from pathlib import Path
from queue import Empty, Queue
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
import sys
import os
import subprocess
import numpy as np
import cv2
import tkinter as tk
from tkinter import colorchooser, filedialog, messagebox, ttk

from PIL import Image, ImageCms, ImageDraw, ImageOps, ImageTk

from greenscreen import (
    FORMATS, ColorSelection, apply_regions, background_extent, composite, fit_layer, load_photo,
    reduce_green_fringe, remove_green, save_png, select_by_color,
)


IMAGE_ERROR = (OSError, ValueError, ImageCms.PyCMSError, Image.DecompressionBombError)
FILE_TYPES = [("Fotografie", " ".join(f"*{extension}" for extension in sorted(FORMATS))),
              ("Všechny soubory", "*")]
SHIFT_MASK = 0x0001
PREVIEW_MARGIN = 18
MAX_FEATHER = 25


def refine_alpha(mask, close, feather):
    a = np.array(mask.convert("L"))
    if close:
        radius = max(1, round(min(mask.size) * close / 100))
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2*radius+1, 2*radius+1))
        a = cv2.morphologyEx(a, cv2.MORPH_CLOSE, kernel)
    if feather:
        sigma = max(.1, min(mask.size) * feather / 100)
        a = cv2.GaussianBlur(a, (0, 0), sigma)
    return Image.fromarray(a)


def apply_alpha_numpy(photo, mask):
    pixels = np.array(photo.convert("RGBA"))
    a = np.asarray(mask.convert("L"), dtype=np.uint16)
    pixels[..., 3] = ((pixels[..., 3].astype(np.uint16) * a + 127) // 255).astype(np.uint8)
    return Image.fromarray(pixels)


def tone_numpy(photo, brightness, warmth, contrast, gamma, saturation):
    pixels = np.array(photo.convert("RGBA"))
    # Lookup table retains the previous transfer function exactly.
    x = np.arange(256, dtype=np.float64) / 255
    gain = 1 + brightness / 100 + np.array([warmth/200, 0, -warmth/200])
    lut = np.rint(255 * np.clip((x[:, None]*gain - .5)*(1+contrast/100)+.5, 0, 1)**(1/gamma)).astype(np.uint8)
    for channel in range(3):
        pixels[..., channel] = lut[pixels[..., channel], channel]
    if saturation:
        rgb = pixels[..., :3].astype(np.float32)
        gray = rgb @ np.array([.299, .587, .114], dtype=np.float32)
        pixels[..., :3] = np.rint(np.clip(gray[..., None]+(rgb-gray[..., None])*(1+saturation/100),0,255)).astype(np.uint8)
    return Image.fromarray(pixels)


def guided_alpha(photo, mask, radius):
    # Local linear guided matting: estimate opacity from RGB and the initial mask.
    # Known foreground/background outside the uncertainty band remain unchanged.
    if not radius:
        return mask
    rgb = np.asarray(photo.convert("RGB"), dtype=np.float32)/255
    a = np.asarray(mask, dtype=np.float32)/255
    r = max(1, round(min(photo.size)*radius/100))
    k = (2*r+1, 2*r+1)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, k)
    fg = cv2.erode((a >= .98).astype(np.uint8), kernel).astype(bool)
    bg = cv2.erode((a <= .02).astype(np.uint8), kernel).astype(bool)
    # Three channel guided regression, averaged to avoid large per-pixel matrices.
    mean = lambda x: cv2.boxFilter(x, -1, k, normalize=True)
    ma = mean(a)
    out = np.zeros_like(a)
    for i in range(3):
        c = rgb[..., i]
        mc = mean(c)
        slope = (mean(c*a)-mc*ma)/(np.maximum(mean(c*c)-mc*mc, 0)+.001)
        out += mean(slope)*c + mean(ma-slope*mc)
    out = np.clip(out/3,0,1)
    out[fg] = 1
    out[bg] = 0
    return Image.fromarray(np.rint(out*255).astype(np.uint8))


# Executed by a separate, user-selected Python environment containing SAM 2.
SAM_WORKER = r"""
import sys
import numpy as np
from PIL import Image
import torch
from sam2.build_sam import build_sam2
from sam2.automatic_mask_generator import SAM2AutomaticMaskGenerator
source, checkpoint, output = sys.argv[1:]
im = Image.open(source).convert('RGB')
rgb = np.asarray(im)
device = 'cuda' if torch.cuda.is_available() else 'cpu'
model = build_sam2('configs/sam2.1/sam2.1_hiera_t.yaml', checkpoint, device=device)
with torch.inference_mode():
    masks = SAM2AutomaticMaskGenerator(model, points_per_side=24, points_per_batch=16).generate(rgb)
# Greenscreen-specific proposal: retain segments dominated by non-green pixels.
# SAM itself is class-agnostic, so the resulting union requires visual review.
f = rgb.astype(np.int16)
green = (f[...,1]-np.maximum(f[...,0],f[...,2])>8) & (f[...,1]>1.15*np.maximum(f[...,0],f[...,2]))
union = np.zeros(rgb.shape[:2], dtype=bool)
for m in masks:
    seg = m['segmentation']
    if seg.mean() > .001 and seg.mean() < .75 and green[seg].mean() < .25:
        union |= seg
if not union.any():
    raise RuntimeError('No foreground candidate found')
Image.fromarray(union.astype(np.uint8)*255).save(output)
"""


def estimate_color(rgb, brightness, gamma):
    corrected = np.clip(rgb * (1 + brightness/100), 0, 1) ** (1/gamma)
    lum = corrected @ np.array([.2126, .7152, .0722])
    lo, hi = np.percentile(lum, [10, 90])
    contrast = round(float(np.clip((.65/max(hi-lo,.05)-1)*100, -15, 20)))
    spread = np.ptp(corrected, axis=1)
    neutral = corrected[(spread < .12) & (lum > .25) & (lum < .85)]
    warmth = 0
    if len(neutral) >= max(32, len(rgb)*.03):
        warmth = round(float(np.clip(np.median(neutral[:,2]-neutral[:,0])*100, -12, 12)))
    vivid = np.percentile(spread, 75)
    saturation = round(float(np.clip((.35-vivid)*35, -12, 12)))
    return contrast, warmth, saturation


@dataclass(frozen=True)
class Settings:
    green_key: str = "Automaticky"
    dark_green: bool = False
    soft_green: int = 8
    strong_green: int = 45
    spill: int = 85
    fringe_width: float = 0
    match_edge_colors: bool = False
    clear_top: float = 0
    brightness: int = 0
    warmth: int = 0
    contrast: int = 0
    gamma: float = 1.0
    saturation: int = 0
    mask_path: str = ""
    mask_close: float = 0
    mask_feather: float = 0
    matting_radius: float = 0

    def resolved(self, photo):
        if self.green_key != "Automaticky":
            return self
        green_key = "Zapnuto" if photo.getchannel("A").getextrema()[0] == 255 else "Vypnuto"
        return replace(self, green_key=green_key)

    def render(self, photo, regions):
        keyed = photo
        if self.mask_path:
            with Image.open(self.mask_path) as mask:
                alpha = mask.convert('L').resize(photo.size, Image.Resampling.LANCZOS)
            keyed = photo.copy()
            alpha = refine_alpha(alpha, self.mask_close, self.mask_feather)
            alpha = guided_alpha(photo, alpha, self.matting_radius)
            keyed = apply_alpha_numpy(photo, alpha)
        elif self.resolved(photo).green_key == "Zapnuto":
            keyed = remove_green(photo, self.soft_green, self.strong_green, self.spill / 100, 0, self.dark_green)
        if not self.mask_path:
            keyed = reduce_green_fringe(keyed, self.fringe_width, self.spill / 100, self.match_edge_colors)
        keyed = apply_regions(keyed, photo, [r for r in regions if not isinstance(r, BrushStroke)])
        if self.clear_top:
            keyed = keyed.copy()
            top = round(photo.height * self.clear_top / 100)
            keyed.paste((0, 0, 0, 0), (0, 0, photo.width, top))
        keyed = apply_brushes(keyed, photo, [r for r in regions if isinstance(r, BrushStroke)])
        if self.brightness or self.warmth or self.contrast or self.gamma != 1 or self.saturation:
            keyed = tone_numpy(keyed, self.brightness, self.warmth, self.contrast, self.gamma, self.saturation)
        return keyed


@dataclass(frozen=True)
class BrushStroke:
    points: tuple
    diameter: float
    restore: bool = False
    strength: int = 100
    protect: bool = False
    keep: bool = False
    feather: float = 0
    selection: object = None


def apply_brushes(photo, original, strokes):
    if not strokes:
        return photo
    from PIL import ImageChops
    result = photo.copy()
    w, h = photo.size
    for stroke in strokes:
        d = max(1, round(stroke.diameter * min(w,h)))
        rad = d/2
        pts = [(round(x*(w-1)), round(y*(h-1))) for x,y in stroke.points]
        if not pts:
            continue
        left = max(0, int(min(x for x,y in pts)-rad-1))
        top = max(0, int(min(y for x,y in pts)-rad-1))
        right = min(w, int(max(x for x,y in pts)+rad+2))
        bottom = min(h, int(max(y for x,y in pts)+rad+2))
        if right <= left or bottom <= top:
            continue
        box = (left,top,right,bottom)
        mask = Image.new("L",(right-left,bottom-top))
        draw = ImageDraw.Draw(mask)
        local = [(x-left,y-top) for x,y in pts]
        if len(local)>1:
            draw.line(local, fill=255, width=d)
        for x,y in local:
            draw.ellipse((x-rad,y-rad,x+rad,y+rad), fill=255)
        if stroke.strength < 100:
            mask = mask.point([round(i*stroke.strength/100) for i in range(256)])
        patch = result.crop(box)
        if stroke.restore:
            patch = Image.composite(original.crop(box), patch, mask)
        else:
            patch.putalpha(ImageChops.multiply(patch.getchannel("A"), ImageChops.invert(mask)))
        result.paste(patch,box)
    return result


@dataclass(frozen=True)
class Region:
    points: tuple
    protect: bool = False
    feather: float = 0
    strength: int = 100
    keep: bool = False
    restore: bool = False
    selection: ColorSelection | None = None


@dataclass(frozen=True)
class Background:
    content: Image.Image | tuple | None = None
    label: str = "Průhledné"
    zoom: float = 1
    position: tuple = (0.5, 0.5)
    overlay: Image.Image | None = None
    overlay_label: str = ""

    @property
    def image(self):
        return self.content if isinstance(self.content, Image.Image) else self.overlay

    def render(self, photo):
        result = composite(photo, self.content, self.zoom, self.position)
        if self.overlay is not None:
            layer = fit_layer(self.overlay, photo.size, self.zoom, self.position)
            if result.mode == "RGB":
                result.paste(layer, mask=layer.getchannel("A"))
            else:
                result = Image.alpha_composite(result, layer)
        return result


@dataclass
class Photo:
    path: Path
    settings: Settings = field(default_factory=Settings)
    regions: list = field(default_factory=list)
    background: Background = field(default_factory=Background)


def rectangle(start, end):
    left, top = start
    right, bottom = end
    return (start, (right, top), end, (left, bottom))


def checkerboard(size):
    board = Image.new("RGB", size, "#e5e9ed")
    draw = ImageDraw.Draw(board)
    step = 16
    for x in range(0, size[0], step):
        first_y = ((x // step) % 2) * step
        for y in range(first_y, size[1], 2 * step):
            draw.rectangle((x, y, x + step - 1, y + step - 1), fill="#bbc4cd")
    return board


def export_batch(photos, folder, events):
    errors = []
    saved = 0
    source_paths = {photo.path for photo in photos}
    for number, photo in enumerate(photos, start=1):
        events.put(("progress", number, photo.path.name))
        try:
            result = photo.settings.render(load_photo(photo.path), photo.regions)
            result = photo.background.render(result)
            base = f"{photo.path.stem}-bez-pozadi"
            index = 1
            while True:
                suffix = "" if index == 1 else f"-{index}"
                target = folder / f"{base}{suffix}.png"
                if target.resolve() not in source_paths and not target.exists():
                    if save_png(result, target, overwrite=False):
                        saved += 1
                        break
                index += 1
        except Exception as error:
            errors.append(f"{photo.path.name}: {error}")
    events.put(("done", saved, errors))


class GreenscreenApp:
    def __init__(self, root):
        self.root = root
        root.title("Greenscreen – odstranění pozadí")
        root.geometry("1160x740")
        root.minsize(900, 620)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.photos = []
        self.current = None
        self.source = None
        self.preview_source = None
        self.preview_size = None
        self.preview_edit = None
        self.preview_state = None
        self.default_green_key = "Zapnuto"
        self.preview_image = None
        self.bounds = None
        self.preview_job = None
        self.loading_controls = False
        self.loading_mask_controls = False
        self.region_index = None
        self.new_region_options = {"feather": 0.7, "strength": 100}
        self.points = []
        self.drag_start = None
        self.region_outline = None
        self.background_drag = None
        self.events = Queue()
        self.exporting = False

        self.instructions = tk.StringVar(value="Přidejte fotografie nebo celou složku.")
        self.status = tk.StringVar()
        self.original = tk.BooleanVar(value=False)
        self.outlines = tk.BooleanVar(value=True)
        self.tool = tk.StringVar(value="polygon")
        self.wand_tolerance = tk.IntVar(value=16)
        self.background_label = tk.StringVar(value="Průhledné")
        self.overlay_label = tk.StringVar()
        self.feather = tk.DoubleVar(value=self.new_region_options["feather"])
        self.mask_action = tk.StringVar(value="erase")
        self.protect_strength = tk.IntVar(value=100)
        self.zoom = tk.DoubleVar(value=100)
        self.view_zoom = 1.0
        self.view_offset = (0,0)
        self.pan_start = None
        self.brush_size = tk.IntVar(value=50)
        self.brush_strength = tk.IntVar(value=100)
        self.brush_active = None
        self.brush_points = []
        self.brush_owner = None
        defaults = Settings()
        self.controls = {
            "green_key": tk.StringVar(value=defaults.green_key),
            "dark_green": tk.BooleanVar(value=defaults.dark_green),
            "soft_green": tk.IntVar(value=defaults.soft_green),
            "strong_green": tk.IntVar(value=defaults.strong_green),
            "spill": tk.IntVar(value=defaults.spill),
            "fringe_width": tk.DoubleVar(value=defaults.fringe_width),
            "match_edge_colors": tk.BooleanVar(value=defaults.match_edge_colors),
            "clear_top": tk.DoubleVar(value=defaults.clear_top),
            "brightness": tk.IntVar(value=defaults.brightness),
            "warmth": tk.IntVar(value=defaults.warmth),
            "contrast": tk.IntVar(value=0),
            "gamma": tk.DoubleVar(value=1),
            "saturation": tk.IntVar(value=0),
            "mask_path": tk.StringVar(value=""),
            "mask_close": tk.DoubleVar(value=0),
            "mask_feather": tk.DoubleVar(value=0),
            "matting_radius": tk.DoubleVar(value=0),
        }
        self.build()
        for variable in self.controls.values():
            variable.trace_add("write", self.settings_changed)
        self.zoom.trace_add("write", self.zoom_changed)
        self.feather.trace_add("write", self.mask_options_changed)
        self.protect_strength.trace_add("write", self.mask_options_changed)
        self.select_photo()

    def build(self):
        frame = ttk.Frame(self.root, padding=12)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)
        frame.rowconfigure(0, weight=1)

        left = ttk.Frame(frame, padding=(0, 0, 10, 0))
        left.grid(row=0, column=0, sticky="nsew")
        ttk.Label(left, text="Fotografie").pack(anchor="w", pady=(0, 8))
        ttk.Button(left, text="Přidat fotografie…", command=self.add_files).pack(fill="x", pady=2)
        ttk.Button(left, text="Přidat složku…", command=self.add_folder).pack(fill="x", pady=2)
        photo_list = ttk.Frame(left)
        photo_list.pack(fill="both", expand=True, pady=8)
        photo_scroll = ttk.Scrollbar(photo_list)
        photo_scroll.pack(side="right", fill="y")
        self.listbox = tk.Listbox(photo_list, width=24, exportselection=False,
                                  yscrollcommand=photo_scroll.set, highlightthickness=1)
        self.listbox.pack(fill="both", expand=True)
        photo_scroll.configure(command=self.listbox.yview)
        self.listbox.bind("<<ListboxSelect>>", self.select_photo)
        ttk.Button(left, text="Odebrat ze seznamu", command=self.remove_selected).pack(fill="x")

        center = ttk.Frame(frame)
        center.grid(row=0, column=1, sticky="nsew")
        bar = ttk.Frame(center)
        bar.pack(fill="x", pady=(0, 8))
        ttk.Checkbutton(bar, text="Originál", variable=self.original, command=self.schedule_preview).pack(side="left")
        ttk.Checkbutton(bar, text="Obrysy výběrů", variable=self.outlines,
                        command=self.schedule_preview).pack(side="left", padx=(10, 0))
        ttk.Button(bar, text="−", command=lambda: self.change_view_zoom(.8)).pack(side="left", padx=3)
        ttk.Button(bar, text="+", command=lambda: self.change_view_zoom(1.25)).pack(side="left")
        ttk.Button(bar, text="Přizpůsobit", command=self.reset_view).pack(side="left", padx=3)
        self.canvas = tk.Canvas(center, background="#252b32", highlightthickness=0, takefocus=True)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", self.schedule_preview)
        self.canvas.bind("<Motion>", self.show_edge_point)
        self.canvas.bind("<Leave>", self.hide_edge_point)
        self.canvas.bind("<KeyPress-Shift_L>", self.hide_edge_point)
        self.canvas.bind("<KeyPress-Shift_R>", self.hide_edge_point)
        self.canvas.bind("<ButtonPress-1>", self.start_region)
        self.canvas.bind("<B1-Motion>", self.drag_region)
        self.canvas.bind("<ButtonRelease-1>", self.end_drag)
        self.canvas.bind("<Button-3>", self.right_press)
        self.canvas.bind("<B3-Motion>", self.brush_move)
        self.canvas.bind("<ButtonRelease-3>", self.brush_end)
        self.canvas.bind("<ButtonPress-2>", self.pan_begin)
        self.canvas.bind("<B2-Motion>", self.pan_move)
        self.canvas.bind("<ButtonRelease-2>", lambda event: setattr(self, "pan_start", None))
        self.canvas.bind("<Return>", self.finish_polygon)
        self.canvas.bind("<Escape>", self.cancel_region)
        self.canvas.bind("<MouseWheel>", self.zoom_with_wheel)
        self.canvas.bind("<Button-4>", self.zoom_with_wheel)
        self.canvas.bind("<Button-5>", self.zoom_with_wheel)
        ttk.Label(center, textvariable=self.instructions, wraplength=460, justify="left").pack(anchor="w", pady=(8, 0))

        right = ttk.Frame(frame, padding=(10, 0, 0, 0))
        right.grid(row=0, column=2, sticky="nsew")
        self.tabs = ttk.Notebook(right)
        self.tabs.pack(fill="x")
        key = ttk.Frame(self.tabs, padding=8)
        masks = ttk.Frame(self.tabs, padding=8)
        back = ttk.Frame(self.tabs, padding=8)
        self.tabs.add(key, text="Klíčování")
        self.tabs.add(masks, text="Masky")
        self.tabs.add(back, text="Pozadí")
        light = ttk.Frame(self.tabs, padding=8)
        self.tabs.add(light, text="Barvy")
        self.back_tab = back
        self.tabs.bind("<<NotebookTabChanged>>", self.cancel_region)
        ttk.Label(key, text="Odstranění zelené").grid(row=0, column=0, sticky="w")
        ttk.Combobox(key, values=("Automaticky", "Zapnuto", "Vypnuto"), state="readonly", width=12,
                     textvariable=self.controls["green_key"]).grid(row=0, column=1, padx=(8, 0), sticky="e")
        ttk.Checkbutton(key, text="Citlivější klíčování ve stínu", variable=self.controls["dark_green"]).grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(4, 6))
        values = [("soft_green", "Měkký práh", 0, 254, 1), ("strong_green", "Silný práh", 1, 255, 1),
                  ("spill", "Potlačení odlesku (%)", 0, 100, 5),
                  ("fringe_width", "Korekce lemu – šířka (%)", 0, 5, 0.2),
                  ("clear_top", "Smazat shora (%)", 0, 100, 0.5)]
        for row, (name, label, minimum, maximum, increment) in enumerate(values, start=2):
            ttk.Label(key, text=label).grid(row=row, column=0, sticky="w", pady=2)
            ttk.Spinbox(key, from_=minimum, to=maximum, increment=increment, width=5,
                        textvariable=self.controls[name]).grid(row=row, column=1, padx=(8, 0), sticky="e")
        ttk.Checkbutton(key, text="Barvu lemu odvodit z popředí", variable=self.controls["match_edge_colors"],
                        command=self.enable_fringe_width).grid(row=7, column=0, columnspan=2, sticky="w", pady=(4, 0))
        ttk.Button(key, text="Použít nastavení u všech", command=self.apply_all).grid(
            row=8, column=0, columnspan=2, sticky="ew", pady=(6, 0))

        for label, value in (("Mnohoúhelník", "polygon"), ("Obdélník", "rectangle"),
                             ("Ořez nad hranou", "above"), ("Ořez pod hranou", "below"),
                             ("Kouzelná hůlka", "wand"), ("Kruhový štětec", "brush")):
            ttk.Radiobutton(masks, text=label, value=value, variable=self.tool,
                            command=self.cancel_region).pack(anchor="w")
        brush_options = ttk.Frame(masks)
        brush_options.pack(fill="x")
        ttk.Label(brush_options, text="Štětec (px originálu)").pack(side="left")
        ttk.Spinbox(brush_options, from_=1, to=1000, increment=5, width=5, textvariable=self.brush_size).pack(side="right")
        brush_opacity = ttk.Frame(masks)
        brush_opacity.pack(fill="x")
        ttk.Label(brush_opacity, text="Síla štětce (%)").pack(side="left")
        ttk.Spinbox(brush_opacity, from_=1, to=100, increment=5, width=5, textvariable=self.brush_strength).pack(side="right")
        wand_options = ttk.Frame(masks)
        wand_options.pack(anchor="w", padx=(15, 0), pady=(2, 0))
        ttk.Label(wand_options, text="Tolerance barvy").pack(side="left", padx=(0, 6))
        ttk.Spinbox(wand_options, from_=0, to=100, increment=2, width=5,
                    textvariable=self.wand_tolerance).pack(side="left")
        ttk.Separator(masks).pack(fill="x", pady=6)
        for label, action in (("Odstranit oblast", "erase"), ("Obnovit z původní fotky", "restore"),
                              ("Chránit před klíčováním", "protect"),
                              ("Ponechat pouze výběr", "keep")):
            ttk.Radiobutton(masks, text=label, value=action, variable=self.mask_action,
                            command=self.cancel_region).pack(anchor="w")
        options = ttk.Frame(masks)
        options.pack(fill="x", pady=4)
        ttk.Label(options, text="Oblast").grid(row=0, column=0, sticky="w")
        self.region_picker = ttk.Combobox(options, state="readonly", width=17)
        self.region_picker.grid(row=0, column=1, columnspan=2, sticky="ew", pady=(0, 5))
        self.region_picker.bind("<<ComboboxSelected>>", lambda _event: self.select_region(self.region_picker.current()))
        ttk.Label(options, text="Ochrana / obnova (%)").grid(row=1, column=0, sticky="w")
        ttk.Spinbox(options, from_=1, to=100, increment=5, width=5,
                    textvariable=self.protect_strength).grid(row=1, column=2, padx=(5, 0), sticky="e")
        ttk.Label(options, text="Prolnutí (%)").grid(row=2, column=0, sticky="w")
        self.feather_scale = ttk.Scale(options, from_=0, to=MAX_FEATHER, command=self.set_feather)
        self.feather_scale.grid(row=2, column=1, sticky="ew", padx=(6, 0))
        ttk.Spinbox(options, from_=0, to=MAX_FEATHER, increment=0.1, width=5,
                    textvariable=self.feather).grid(row=2, column=2, padx=(5, 0), sticky="e")
        ttk.Button(masks, text="Dokončit výběr", command=self.finish_polygon).pack(fill="x", pady=(4, 2))
        ttk.Button(masks, text="Vzít zpět poslední oblast", command=self.undo_region).pack(fill="x", pady=2)

        ttk.Label(back, textvariable=self.background_label, wraplength=175).pack(anchor="w", pady=(0, 4))
        ttk.Button(back, text="Průhledné", command=self.transparent).pack(fill="x", pady=2)
        ttk.Button(back, text="Vybrat barvu…", command=self.choose_color).pack(fill="x", pady=2)
        ttk.Button(back, text="Vybrat obrázek…", command=self.choose_background).pack(fill="x", pady=2)
        placement = ttk.Frame(back)
        placement.pack(fill="x", pady=(8, 4))
        ttk.Label(placement, text="Přiblížení (%)").pack(side="left")
        self.zoom_box = ttk.Spinbox(placement, from_=100, to=400, increment=10, width=5, textvariable=self.zoom)
        self.zoom_box.pack(side="right")
        ttk.Button(back, text="Zarovnat na střed", command=self.center_background).pack(fill="x", pady=2)
        ttk.Button(back, text="Použít vrstvy u všech", command=self.background_all).pack(fill="x", pady=2)
        ttk.Separator(back).pack(fill="x", pady=6)
        ttk.Label(back, textvariable=self.overlay_label, wraplength=180).pack(anchor="w", pady=(0, 4))
        ttk.Button(back, text="Přidat vrstvu před fotku…", command=self.choose_overlay).pack(fill="x", pady=2)
        ttk.Button(back, text="Odebrat přední vrstvu", command=self.clear_overlay).pack(fill="x", pady=2)

        for row, (label, name, lo, hi, step) in enumerate((("Jas popředí (%)", "brightness", -50, 100, 5), ("Teplota barev", "warmth", -50, 50, 5), ("Kontrast (%)", "contrast", -100, 100, 5), ("Gamma", "gamma", .2, 4, .05), ("Sytost (%)", "saturation", -100, 100, 5))):
            ttk.Label(light, text=label).grid(row=row, column=0, sticky="w", pady=2)
            ttk.Spinbox(light, from_=lo, to=hi, increment=step, width=5,
                        textvariable=self.controls[name]).grid(row=row, column=1, padx=(8, 0))

        ttk.Button(light, text="Analyzovat a navrhnout korekci…", command=self.suggest_balance).grid(row=5, columnspan=2, sticky="ew")
        ttk.Button(light, text="Reset barev", command=self.reset_balance).grid(row=6, columnspan=2, sticky="ew")
        ttk.Button(masks, text="Načíst PNG masku…", command=self.import_mask).pack(fill="x")
        ttk.Button(masks, text="Odebrat PNG masku", command=lambda: self.controls["mask_path"].set("")).pack(fill="x")
        for name, label in (("mask_close", "Spojení mezer (% kratší strany)"), ("mask_feather", "Prolnutí masky (%)"), ("matting_radius", "Alpha matting (%)")):
            line = ttk.Frame(masks)
            line.pack(fill="x")
            ttk.Label(line, text=label).pack(side="left")
            ttk.Spinbox(line, from_=0, to=2, increment=.05, width=5, textvariable=self.controls[name]).pack(side="right")
        ttk.Button(masks, text="Exportovat alfa masku…", command=self.export_alpha).pack(fill="x")
        ttk.Button(masks, text="SAM 2 – navrhnout masku…", command=self.run_sam).pack(fill="x")
        footer = ttk.Frame(frame)
        footer.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(10, 0))
        self.progress = ttk.Progressbar(footer, length=120)
        self.progress.pack(side="left")
        ttk.Label(footer, textvariable=self.status, wraplength=520).pack(side="left", padx=8)
        self.export_all = ttk.Button(footer, text="Exportovat vše…", command=lambda: self.export(False))
        self.export_all.pack(side="right")
        self.export_current = ttk.Button(footer, text="Exportovat tuto fotku…", command=lambda: self.export(True))
        self.export_current.pack(side="right", padx=8)

    def add_files(self):
        names = filedialog.askopenfilenames(parent=self.root, title="Přidat fotografie", filetypes=FILE_TYPES)
        self.add_paths(Path(name) for name in names)

    def add_folder(self):
        folder = filedialog.askdirectory(parent=self.root, title="Vybrat složku s fotografiemi", mustexist=True)
        if folder:
            try:
                self.add_paths(sorted(path for path in Path(folder).iterdir()
                                      if path.is_file() and path.suffix.lower() in FORMATS))
            except OSError as error:
                messagebox.showerror("Složku nelze otevřít", str(error), parent=self.root)

    def add_paths(self, paths):
        if self.photos and not self.settings_changed():
            return
        seen = {photo.path for photo in self.photos}
        first_added = len(self.photos)
        for path in paths:
            path = path.resolve()
            if path not in seen:
                seen.add(path)
                settings = replace(self.current.settings, mask_path="") if self.current else Settings()
                self.photos.append(Photo(path, settings))
                self.listbox.insert("end", path.name)
        if len(self.photos) > first_added:
            self.listbox.selection_clear(0, "end")
            self.listbox.selection_set(first_added)
            self.listbox.see(first_added)
            self.select_photo()

    def remove_selected(self):
        selected = self.listbox.curselection()
        if not selected:
            return
        index = selected[0]
        self.photos.pop(index)
        self.listbox.delete(index)
        if self.photos:
            self.listbox.selection_set(min(index, len(self.photos) - 1))
        self.select_photo()

    def select_photo(self, _event=None):
        selected = self.listbox.curselection()
        self.current = self.photos[selected[0]] if selected else None
        self.view_zoom = 1.0
        self.view_offset = (0,0)
        self.brush_active = None
        self.brush_points = []
        self.source = None
        self.preview_size = None
        self.bounds = None
        self.cancel_region()
        self.refresh_region_picker()
        if self.current:
            self.loading_controls = True
            for name, variable in self.controls.items():
                variable.set(getattr(self.current.settings, name))
            self.loading_controls = False
            try:
                self.source = load_photo(self.current.path)
                self.default_green_key = Settings().resolved(self.source).green_key
            except IMAGE_ERROR as error:
                messagebox.showerror("Fotografii nelze načíst", str(error), parent=self.root)
        self.sync_background()
        self.update_buttons()
        self.schedule_preview()

    def update_buttons(self):
        self.export_current.configure(state="normal" if self.source and not self.exporting else "disabled")
        self.export_all.configure(state="normal" if self.photos and not self.exporting else "disabled")

    def settings_changed(self, *_args):
        if self.loading_controls or not self.current:
            return True
        try:
            settings = Settings(**{name: variable.get() for name, variable in self.controls.items()})
        except tk.TclError:
            self.instructions.set("Zadejte číselné hodnoty nastavení.")
            return False
        if (not 0 <= settings.soft_green < settings.strong_green <= 255
                or not 0 <= settings.spill <= 100 or not 0 <= settings.fringe_width <= 5
                or not 0 <= settings.clear_top <= 100
                or not -50 <= settings.brightness <= 100 or not -50 <= settings.warmth <= 50
                or not -100 <= settings.contrast <= 100 or not .2 <= settings.gamma <= 4
                or not -100 <= settings.saturation <= 100
                or not 0 <= settings.mask_close <= 2 or not 0 <= settings.mask_feather <= 2
                or not 0 <= settings.matting_radius <= 2):
            self.instructions.set("Zkontrolujte rozsah hodnot. Měkký práh musí být nižší než silný.")
            return False
        self.current.settings = settings
        self.update_instructions()
        self.schedule_preview()
        return True

    def apply_all(self):
        if self.current and self.settings_changed():
            for photo in self.photos:
                photo.settings = replace(self.current.settings, mask_path=photo.settings.mask_path)
            self.status.set(f"Nastavení použito u {len(self.photos)} fotografií.")

    def import_mask(self):
        if self.source is None:
            return
        path = filedialog.askopenfilename(parent=self.root, filetypes=[("PNG maska", "*.png")])
        if not path:
            return
        try:
            with Image.open(path) as mask:
                mask.load()
                if mask.size != self.source.size:
                    ratio = (mask.width / mask.height) / (self.source.width / self.source.height)
                    if abs(ratio - 1) > .005:
                        if not messagebox.askyesno("Odlišný poměr stran", "Maska bude roztažena na rozměry fotografie. Pokračovat?", parent=self.root):
                            return
                    self.status.set(f"Maska {mask.size} bude převzorkována na {self.source.size}.")
            self.controls["mask_path"].set(path)
        except IMAGE_ERROR as error:
            messagebox.showerror("Neplatná maska", str(error), parent=self.root)

    def run_sam(self):
        if self.source is None:
            return
        python = filedialog.askopenfilename(parent=self.root, title="Python s nainstalovaným SAM 2", filetypes=[("Python", "python.exe"), ("Všechny", "*")])
        if not python:
            return
        checkpoint = filedialog.askopenfilename(parent=self.root, title="Oficiální SAM 2.1 Tiny checkpoint", filetypes=[("Model", "*.pt")])
        if not checkpoint:
            return
        target = filedialog.asksaveasfilename(parent=self.root, title="Uložit návrh masky SAM 2", defaultextension=".png", filetypes=[("PNG", "*.png")])
        if not target:
            return
        source_photo = self.current
        image = self.source.copy()
        self.status.set("SAM 2: segmentace v externím Pythonu…")
        results = Queue()
        def work():
            try:
                with TemporaryDirectory() as folder:
                    script = Path(folder)/"sam_worker.py"
                    src = Path(folder)/"input.png"
                    out = Path(folder)/"mask.png"
                    script.write_text(SAM_WORKER, encoding="utf-8")
                    image.convert("RGB").save(src)
                    env = os.environ.copy()
                    env.pop("PYTHONHOME", None)
                    env.pop("PYTHONPATH", None)
                    proc = subprocess.run([python, str(script), str(src), checkpoint, str(out)], capture_output=True, text=True, env=env, timeout=1800, cwd=folder)
                    if proc.returncode:
                        raise ValueError((proc.stderr or proc.stdout)[-2500:])
                    with Image.open(out) as mask:
                        mask.convert("L").save(target)
                results.put(None)
            except Exception as error:
                results.put(str(error))
        def poll():
            try:
                error = results.get_nowait()
            except Empty:
                self.root.after(200, poll)
                return
            if error is not None:
                self.status.set("SAM 2: chyba")
                messagebox.showerror("SAM 2", error, parent=self.root)
            else:
                source_photo.settings = replace(source_photo.settings, mask_path=target)
                if self.current is source_photo:
                    self.controls["mask_path"].set(target)
                self.status.set("SAM 2: návrh masky uložen; zkontrolujte výsledek.")
        Thread(target=work, daemon=True).start()
        self.root.after(200, poll)

    def export_alpha(self):
        if self.source is None or not self.settings_changed():
            return
        path = filedialog.asksaveasfilename(parent=self.root, defaultextension=".png", filetypes=[("PNG", "*.png")])
        if path:
            try:
                self.current.settings.render(self.source, self.current.regions).getchannel("A").save(path)
            except IMAGE_ERROR as error:
                messagebox.showerror("Export masky", str(error), parent=self.root)

    def reset_balance(self):
        for name in ("brightness", "warmth", "contrast", "gamma", "saturation"):
            self.controls[name].set(getattr(Settings(), name))

    def suggest_balance(self):
        if self.source is None or not self.settings_changed():
            return
        settings = replace(self.current.settings, brightness=0, warmth=0, contrast=0, gamma=1, saturation=0)
        sample = np.asarray(settings.render(self.source, self.current.regions))[::max(1, min(self.source.size)//500), ::max(1, min(self.source.size)//500)].astype(np.float32)
        rgb = sample[..., :3][sample[..., 3] >= 245] / 255
        if len(rgb) < 32:
            messagebox.showwarning("Analýza", "Nedostatek neprůhledných pixelů.", parent=self.root)
            return
        lum = rgb @ np.array([.2126, .7152, .0722])
        p10, median, p98 = np.percentile(lum, [10, 50, 98])
        gain = float(np.clip(.90 / max(p98, .01), .5, 2))
        brightness = round(100 * (gain - 1))
        mid = float(np.clip(median * (1 + brightness / 100), .01, .99))
        gamma = round(float(np.clip(np.log(mid) / np.log(.42), .6, 2.5)), 2)
        contrast, warmth, saturation = estimate_color(rgb, brightness, gamma)
        if messagebox.askyesno("Návrh korekce", f"Jas {brightness:+d} %, gamma {gamma:.2f}, kontrast {contrast:+d} %, sytost {saturation:+d} %, teplota {warmth:+d}.\\nPercentily jasu: {p10:.3f}, {median:.3f}, {p98:.3f}.\\nJde o heuristický návrh, nikoli kalibraci. Použít?", parent=self.root):
            self.reset_balance()
            self.controls["brightness"].set(brightness)
            self.controls["gamma"].set(gamma)
            self.controls["contrast"].set(contrast)
            self.controls["warmth"].set(warmth)
            self.controls["saturation"].set(saturation)

    def enable_fringe_width(self):
        if self.current and self.controls["match_edge_colors"].get() and not self.current.settings.fringe_width:
            self.controls["fringe_width"].set(2.5)

    def update_instructions(self):
        if not self.current:
            self.instructions.set("Přidejte fotografie nebo celou složku.")
            return
        if self.tabs.select() == str(self.back_tab):
            self.instructions.set("Pozadí posunete tažením v náhledu a přiblížíte kolečkem myši.")
            return
        tool = self.tool.get()
        if tool == "brush":
            hint = "Levým tlačítkem zprůhledníte, pravým obnovíte originál. Kolečko přibližuje, prostřední tlačítko posouvá."
        elif tool == "polygon":
            hint = "Klikáním vyznačte vrcholy. K okraji stačí kliknout poblíž nebo mimo fotku. Dokončete klávesou Enter nebo pravým tlačítkem."
        elif tool == "rectangle":
            hint = "Tažením myší označte obdélník. Začít i skončit můžete mimo fotku."
        elif tool == "wand":
            hint = "Klikněte na barvu v oblasti. Vybere se souvislá plocha. Vyšší tolerance zahrne více odstínů."
        else:
            hint = "Naklikejte hranu po viditelném úseku. K okraji stačí kliknout poblíž nebo mimo fotku. Potvrďte klávesou Enter nebo pravým tlačítkem."
        self.instructions.set(f"{len(self.current.regions)} vybraných oblastí. {hint}")

    def schedule_preview(self, _event=None):
        if self.preview_job is not None:
            self.root.after_cancel(self.preview_job)
        self.preview_job = self.root.after(70, self.draw_preview)

    def draw_preview(self):
        self.preview_job = None
        self.canvas.delete("all")
        self.bounds = None
        width, height = self.canvas.winfo_width(), self.canvas.winfo_height()
        if not self.source:
            text = "Náhled fotografie" if not self.current else "Fotografii nelze načíst"
            self.canvas.create_text(width / 2, height / 2, fill="#e5e9ed", text=text)
            return
        size = (max(1, round((width - 2 * PREVIEW_MARGIN)*self.view_zoom)), max(1, round((height - 2 * PREVIEW_MARGIN)*self.view_zoom)))
        if size != self.preview_size:
            self.preview_source = ImageOps.contain(self.source, size, method=Image.Resampling.LANCZOS)
            self.preview_size = size
            self.preview_state = None
        preview = self.preview_source
        if not self.original.get():
            state = (self.current.settings, tuple(self.current.regions))
            if state != self.preview_state:
                settings = self.current.settings
                if settings.green_key == "Automaticky":
                    settings = replace(settings, green_key=self.default_green_key)
                self.preview_edit = settings.render(preview, self.current.regions)
                self.preview_state = state
            preview = self.current.background.render(self.preview_edit)
        if preview.mode == "RGBA":
            preview = composite(preview, checkerboard(preview.size))
        self.preview_image = ImageTk.PhotoImage(preview)
        left, top = (width - preview.width) // 2 + self.view_offset[0], (height - preview.height) // 2 + self.view_offset[1]
        self.bounds = (left, top, preview.width, preview.height)
        self.canvas.create_image(left, top, image=self.preview_image, anchor="nw")
        if self.outlines.get():
            for index, region in enumerate(self.current.regions):
                if isinstance(region, BrushStroke):
                    continue
                color = "#84eea4" if region.protect else "#ffd044"
                if region.keep:
                    color = "#f39dff"
                if region.restore:
                    color = "#76cfff"
                if len(region.points) == 1:
                    self.mark_point(region.points[0], color)
                else:
                    self.outline((*region.points, region.points[0]), color, selected=index == self.region_index)
        points = sorted(self.points) if self.tool.get() in {"above", "below"} else self.points
        self.outline(points, "#5cdfff")
        for point in points:
            self.mark_point(point, "#5cdfff")

    def point(self, event, for_mask=False):
        if self.bounds is None:
            return None
        left, top, width, height = self.bounds
        span_x, span_y = max(1, width - 1), max(1, height - 1)
        x = (event.x - left) / span_x
        y = (event.y - top) / span_y
        if for_mask:
            distance = 0 if getattr(event, "state", 0) & SHIFT_MASK else self.canvas.winfo_fpixels("8p")
            return self.snap_axis(x, min(0.15, distance / span_x)), self.snap_axis(y, min(0.15, distance / span_y))
        if 0 <= x <= 1 and 0 <= y <= 1:
            return x, y
        return None

    @staticmethod
    def snap_axis(value, threshold):
        if value <= threshold:
            return 0.0
        if value >= 1 - threshold:
            return 1.0
        return value

    def hide_edge_point(self, _event):
        self.canvas.delete("edge-point")

    def show_edge_point(self, event):
        self.hide_edge_point(event)
        if self.brush_mode():
            if self.bounds and self.source:
                try:
                    radius = max(1, self.brush_size.get()) * self.bounds[2]/self.source.width/2
                except tk.TclError:
                    return
                self.canvas.create_oval(event.x-radius,event.y-radius,event.x+radius,event.y+radius,outline="white",width=1,tags=("edge-point",))
            return
        if self.tabs.select() == str(self.back_tab) or self.tool.get() == "wand":
            return
        point = self.point(event, for_mask=True)
        if point is not None and (0 in point or 1 in point):
            self.mark_point(point, "#f6e08d", tags=("edge-point",))

    def mark_point(self, point, color, tags=()):
        left, top, width, height = self.bounds
        x = left + point[0] * (width - 1)
        y = top + point[1] * (height - 1)
        return self.canvas.create_oval(x - 4, y - 4, x + 4, y + 4, fill=color, outline="#252b32", tags=tags)

    def outline(self, points, color, selected=False):
        if len(points) < 2:
            return None
        left, top, width, height = self.bounds
        coords = [(left + x * (width - 1), top + y * (height - 1)) for x, y in points]
        return self.canvas.create_line(*[coordinate for point in coords for coordinate in point],
                                       fill=color, width=2, dash=(5, 3) if selected else ())

    def start_region(self, event):
        if self.brush_mode():
            return self.brush_begin(event, False)
        background = self.tabs.select() == str(self.back_tab)
        tool = self.tool.get()
        point = self.point(event, for_mask=not background and tool != "wand")
        if point is None:
            return
        self.canvas.focus_set()
        if background:
            self.start_background_drag(event)
            return
        if self.region_index is not None:
            self.select_region(0)
        if tool == "wand":
            self.wand_select(point)
        elif tool == "rectangle":
            self.drag_start = point
        else:
            if not self.points or self.points[-1] != point:
                self.points.append(point)
                self.schedule_preview()

    def drag_region(self, event):
        if self.brush_active is not None:
            return self.brush_move(event)
        if self.background_drag is not None:
            self.move_background(event)
            return
        point = self.point(event, for_mask=True)
        if self.drag_start is not None and point is not None:
            if self.region_outline is not None:
                self.canvas.delete(self.region_outline)
            region = rectangle(self.drag_start, point)
            self.region_outline = self.outline((*region, region[0]), "#5cdfff")

    def end_drag(self, event):
        if self.brush_active is not None:
            return self.brush_end(event)
        if self.background_drag is not None:
            self.move_background(event)
            self.background_drag = None
            return
        start = self.drag_start
        if start is None:
            return
        self.drag_start = None
        end = self.point(event, for_mask=True)
        if end is not None and abs(start[0] - end[0]) > 0.002 and abs(start[1] - end[1]) > 0.002:
            self.add_region(rectangle(start, end))
        else:
            self.cancel_region()

    def finish_polygon(self, _event=None):
        if not self.current or not self.points:
            return
        tool = self.tool.get()
        if tool in {"above", "below"}:
            points = sorted(dict(self.points).items())
            if len(points) >= 2:
                edge = 0 if tool == "above" else 1
                self.add_region((*points, (points[-1][0], edge), (points[0][0], edge)), allow_protect=False)
            else:
                self.instructions.set("Hrana potřebuje dva body s různou vodorovnou polohou.")
        elif len(set(self.points)) >= 3:
            self.add_region(tuple(self.points))
        else:
            self.instructions.set("Mnohoúhelník potřebuje alespoň tři různé vrcholy.")

    def wand_select(self, point):
        try:
            tolerance = self.wand_tolerance.get()
        except tk.TclError:
            tolerance = -1
        if not 0 <= tolerance <= 100:
            self.instructions.set("Zadejte toleranci barvy od 0 do 100.")
            return
        selection = select_by_color(self.source, point, tolerance)
        if selection is None:
            self.instructions.set("Původní fotka je v tomto bodě průhledná. Klikněte na místo s obrazem.")
            return
        self.original.set(False)
        self.add_region(selection.outline, selection=selection)

    def region_options(self, use_strength, report_error=True):
        try:
            feather = self.feather.get()
            strength = self.protect_strength.get() if use_strength else 100
            if 0 <= feather <= MAX_FEATHER and 1 <= strength <= 100:
                return {"feather": feather, "strength": strength}
        except (tk.TclError, ValueError):
            pass
        if report_error:
            self.instructions.set(f"Prolnutí musí být 0–{MAX_FEATHER} % a ochrana nebo obnova 1–100 %.")
        return None

    def add_region(self, points, allow_protect=True, selection=None):
        action = self.mask_action.get() if allow_protect else "erase"
        protect = action == "protect"
        restore = action == "restore"
        options = self.region_options(protect or restore)
        if options is not None:
            self.current.regions.append(Region(points, protect=protect, keep=action == "keep",
                                               restore=restore, selection=selection, **options))
            self.cancel_region()
            self.refresh_region_picker()

    def refresh_region_picker(self):
        regions = self.current.regions if self.current else []
        names = ["Nová oblast"]
        for index, region in enumerate(regions, start=1):
            action = "Ochrana" if region.protect else "Ponechání" if region.keep else "Odstranění"
            if region.restore:
                action = "Obnova"
            if isinstance(region, BrushStroke):
                action += " · štětec"
            elif region.selection is not None:
                action += " · hůlka"
            names.append(f"{index}. {action}")
        self.region_picker.configure(values=names)
        self.select_region(len(regions))

    def select_region(self, choice):
        self.region_picker.current(choice)
        self.region_index = choice - 1 if choice else None
        if self.region_index is None:
            options = self.new_region_options
        else:
            region = self.current.regions[self.region_index]
            options = {"feather": region.feather, "strength": region.strength}
        self.loading_mask_controls = True
        try:
            self.feather.set(options["feather"])
            self.protect_strength.set(options["strength"])
            self.feather_scale.set(options["feather"])
        finally:
            self.loading_mask_controls = False
        self.schedule_preview()

    def set_feather(self, value):
        if not self.loading_mask_controls:
            self.feather.set(round(float(value), 1))

    def mask_options_changed(self, *_args):
        if self.loading_mask_controls:
            return
        region = self.current.regions[self.region_index] if self.region_index is not None else None
        if isinstance(region, BrushStroke):
            return
        options = self.region_options(region is None or region.protect or region.restore, report_error=False)
        if options is None:
            return
        self.loading_mask_controls = True
        try:
            self.feather_scale.set(options["feather"])
        finally:
            self.loading_mask_controls = False
        if region is None:
            self.new_region_options = options
        else:
            updated = replace(region, **options)
            if updated != region:
                self.current.regions[self.region_index] = updated
                self.original.set(False)
                self.schedule_preview()

    def cancel_region(self, _event=None):
        self.points.clear()
        self.drag_start = None
        self.region_outline = None
        self.background_drag = None
        self.brush_active = None
        self.brush_points = []
        self.brush_owner = None
        self.update_instructions()
        self.schedule_preview()

    def undo_region(self):
        if self.current and self.current.regions and not self.points:
            self.current.regions.pop()
            self.refresh_region_picker()
        self.cancel_region()

    def transparent(self):
        if self.current:
            self.set_background(content=None, label="Průhledné")

    def choose_color(self):
        if not self.current:
            return
        rgb, label = colorchooser.askcolor(parent=self.root, title="Barva pozadí")
        if rgb is not None:
            self.set_background(content=tuple(round(channel) for channel in rgb), label=label)

    def choose_background(self):
        self.choose_layer(overlay=False)

    def choose_overlay(self):
        self.choose_layer(overlay=True)

    def choose_layer(self, overlay):
        if not self.current:
            return
        title = "Průhledná vrstva před fotografii" if overlay else "Obrázek pozadí"
        types = [("Průhledné PNG", "*.png")] if overlay else FILE_TYPES
        name = filedialog.askopenfilename(parent=self.root, title=title, filetypes=types)
        if not name:
            return
        path = Path(name)
        try:
            layer = load_photo(path)
            if overlay and layer.getchannel("A").getextrema()[0] == 255:
                raise ValueError("Vyberte PNG, které má průhledné části.")
        except IMAGE_ERROR as error:
            messagebox.showerror("Obrázek nelze načíst", str(error), parent=self.root)
            return
        self.original.set(False)
        if overlay:
            self.set_background(overlay=layer, overlay_label=path.name)
        else:
            self.set_background(content=layer.convert("RGB"), label=path.name, zoom=1, position=(0.5, 0.5))

    def clear_overlay(self):
        if self.current:
            self.set_background(overlay=None, overlay_label="")

    def center_background(self):
        if self.current:
            self.set_background(position=(0.5, 0.5))

    def background_all(self):
        if self.current:
            for photo in self.photos:
                photo.background = self.current.background
            self.status.set(f"Vrstvy použity u {len(self.photos)} fotografií.")

    def set_background(self, **changes):
        self.current.background = replace(self.current.background, **changes)
        self.sync_background()
        self.schedule_preview()

    def sync_background(self):
        background = self.current.background if self.current else Background()
        self.background_label.set(background.label)
        self.overlay_label.set(background.overlay_label or "Přední vrstva: žádná")
        self.zoom_box.configure(state="normal" if background.image is not None else "disabled")
        self.loading_controls = True
        self.zoom.set(round(background.zoom * 100, 2))
        self.loading_controls = False

    def zoom_changed(self, *_args):
        if not self.loading_controls and self.current and self.current.background.image is not None:
            try:
                value = self.zoom.get()
            except tk.TclError:
                return
            if 100 <= value <= 400:
                self.current.background = replace(self.current.background, zoom=value / 100)
                self.schedule_preview()

    def zoom_with_wheel(self, event):
        if self.tabs.select() != str(self.back_tab):
            self.change_view_zoom(1.2 if getattr(event,"num",0)==4 or getattr(event,"delta",0)>0 else 1/1.2, event)
            return "break"
        if (self.current and self.current.background.image is not None and not self.original.get()
                and self.tabs.select() == str(self.back_tab) and self.point(event) is not None):
            up = event.num == 4 or event.delta > 0
            zoom = self.current.background.zoom + (0.1 if up else -0.1)
            self.set_background(zoom=round(max(1, min(4, zoom)), 2))
            return "break"

    def brush_mode(self):
        return self.tool.get()=="brush" and self.tabs.select()!=str(self.back_tab)

    def right_press(self,event):
        if self.brush_mode():
            return self.brush_begin(event,True)
        return self.finish_polygon(event)

    def brush_begin(self,event,restore):
        if not self.current or not self.source or self.original.get():
            return
        point = self.point(event)
        if point is None:
            return
        try:
            diameter = max(1,min(1000,self.brush_size.get()))/min(self.source.size)
            strength = max(1,min(100,self.brush_strength.get()))
        except tk.TclError:
            return
        self.canvas.focus_set()
        self.brush_owner = self.current
        self.brush_active = BrushStroke((point,),diameter,restore,strength)
        self.brush_points = [point]
        self.current.regions.append(self.brush_active)
        self.schedule_preview()

    def brush_move(self,event):
        if self.brush_active is None or self.current is not self.brush_owner:
            return
        point = self.point(event)
        if point is None:
            return
        if point != self.brush_points[-1]:
            self.brush_points.append(point)
            self.brush_active = replace(self.brush_active,points=tuple(self.brush_points))
            self.current.regions[-1] = self.brush_active
            self.schedule_preview()
        self.show_edge_point(event)

    def brush_end(self,event):
        if self.brush_active is None:
            return
        self.brush_move(event)
        self.brush_active = None
        self.brush_points = []
        self.brush_owner = None
        self.refresh_region_picker()
        self.schedule_preview()

    def reset_view(self):
        self.view_zoom = 1.0
        self.view_offset = (0,0)
        self.schedule_preview()

    def change_view_zoom(self,factor,event=None):
        old = self.view_zoom
        self.view_zoom = max(1,min(8,old*factor))
        if self.view_zoom == 1:
            self.view_offset=(0,0)
        else:
            ratio = self.view_zoom/old
            center = (self.canvas.winfo_width()/2,self.canvas.winfo_height()/2)
            anchor = (event.x,event.y) if event else center
            self.view_offset=tuple(round((o+c-a)*ratio+a-c) for o,c,a in zip(self.view_offset,center,anchor))
        self.schedule_preview()

    def pan_begin(self,event):
        self.pan_start=(event.x,event.y,self.view_offset)

    def pan_move(self,event):
        if self.pan_start is not None:
            x,y,(ox,oy)=self.pan_start
            self.view_offset=(ox+event.x-x,oy+event.y-y)
            self.schedule_preview()

    def start_background_drag(self, event):
        background = self.current.background
        if background.image is not None and not self.original.get():
            size = self.bounds[2:]
            extent = background_extent(size, background.image.size, background.zoom)
            overflow = tuple(max(0, fitted - shown) for fitted, shown in zip(extent, size))
            self.background_drag = ((event.x, event.y), background.position, overflow)

    def move_background(self, event):
        origin, position, overflow = self.background_drag
        offsets = (event.x - origin[0], event.y - origin[1])
        position = tuple(max(0, min(1, start - move / extra)) if extra > 0.5 else start
                         for start, move, extra in zip(position, offsets, overflow))
        self.current.background = replace(self.current.background, position=position)
        self.schedule_preview()

    def export(self, current_only):
        if not self.settings_changed():
            messagebox.showwarning("Nastavení fotografie", self.instructions.get(), parent=self.root)
            return
        if self.points:
            messagebox.showwarning("Rozpracovaný výběr", "Dokončete nebo zrušte otevřený výběr.", parent=self.root)
            return
        folder = filedialog.askdirectory(parent=self.root, title="Složka pro výsledná PNG", mustexist=True)
        if not folder:
            return
        photos = [self.current] if current_only else self.photos
        snapshots = [replace(photo, regions=list(photo.regions)) for photo in photos]
        self.exporting = True
        self.update_buttons()
        self.progress.configure(maximum=len(snapshots), value=0)
        Thread(target=export_batch, args=(snapshots, Path(folder), self.events), daemon=True).start()
        self.root.after(100, self.poll_export)

    def poll_export(self):
        try:
            while True:
                event, value, detail = self.events.get_nowait()
                if event == "progress":
                    self.progress.configure(value=value - 1)
                    self.status.set(f"Zpracovávám {detail}")
                else:
                    self.exporting = False
                    self.update_buttons()
                    self.progress.configure(value=self.progress["maximum"])
                    self.status.set(f"Uloženo {value} PNG. Chyby: {len(detail)}.")
                    if detail:
                        messagebox.showwarning("Některé fotografie se nepodařilo uložit",
                                               "\n".join(detail[:8]), parent=self.root)
                    return
        except Empty:
            self.root.after(100, self.poll_export)

    def close(self):
        if self.exporting:
            messagebox.showinfo("Probíhá export", "Počkejte na uložení fotografií.", parent=self.root)
        else:
            self.root.destroy()


def self_test(app):
    app.root.update()
    test_photo = Image.new("RGBA", (40, 40), (120, 80, 60, 200))
    test_mask = Image.new("L", (40, 40), 128)
    assert apply_alpha_numpy(test_photo, test_mask).getpixel((0,0)) == (120,80,60,100)
    assert tone_numpy(test_photo, 0, 0, 0, 1, 0).tobytes() == test_photo.tobytes()
    assert tone_numpy(test_photo, 50, 0, 0, 1, 0).getpixel((0,0)) == (180,120,90,200)
    test_mask = Image.new("L", (40,40))
    ImageDraw.Draw(test_mask).rectangle((10,10,30,30), fill=255)
    matte = guided_alpha(test_photo, test_mask, 2)
    assert matte.getpixel((0,0)) == 0 and matte.getpixel((20,20)) == 255
    assert matte.size == test_photo.size
    test_mask.putpixel((20,20),0)
    assert refine_alpha(test_mask, 2, 0).getpixel((20,20)) == 255
    with TemporaryDirectory() as tmp:
        path = Path(tmp)/"small.png"
        Image.new("L",(20,20),128).save(path)
        out = Settings(mask_path=str(path)).render(test_photo, ())
        assert out.getpixel((20,20)) == (120,80,60,100)
    erase = BrushStroke(((.25,.5),(.75,.5)), .15)
    restore = BrushStroke(((.5,.5),), .10, True)
    painted = apply_brushes(test_photo, test_photo, [erase])
    assert painted.getpixel((20,20))[3] == 0
    assert painted.getpixel((0,0)) == test_photo.getpixel((0,0))
    assert apply_brushes(painted,test_photo,[restore]).getpixel((20,20)) == test_photo.getpixel((20,20))
    half = replace(erase,strength=50)
    assert 95 <= apply_brushes(test_photo,test_photo,[half]).getpixel((20,20))[3] <= 105
    compile(SAM_WORKER, "<sam_worker>", "exec")
    fringe = Image.new("RGBA", (160, 160), (0, 0, 0, 0))
    ImageDraw.Draw(fringe).rectangle((35, 40, 120, 120), fill=(152, 145, 88, 255))
    cleaned = Settings(spill=100, fringe_width=5).render(fringe, ())
    assert cleaned.getchannel("A").tobytes() == fringe.getchannel("A").tobytes()
    assert cleaned.getpixel((35, 75)) == (152, 137, 88, 255)
    assert cleaned.getpixel((80, 80)) == fringe.getpixel((80, 80))
    protected = Region(rectangle((0.2, 0.4), (0.25, 0.55)), protect=True)
    cleaned = Settings(spill=100, fringe_width=5).render(fringe, (protected,))
    assert cleaned.getpixel((35, 75)) == fringe.getpixel((35, 75))
    ImageDraw.Draw(fringe).rectangle((41, 40, 120, 120), fill=(152, 122, 88, 255))
    matched = Settings(spill=100, fringe_width=5, match_edge_colors=True).render(fringe, ())
    assert matched.getpixel((35, 75)) == (152, 124, 88, 255)
    assert matched.getpixel((80, 80)) == fringe.getpixel((80, 80))
    assert matched.getchannel("A").tobytes() == fringe.getchannel("A").tobytes()

    image = Image.new("RGBA", (80, 80), (12, 180, 83, 255))
    ImageDraw.Draw(image).rectangle((20, 20, 60, 60), fill=(220, 120, 100, 255))
    image.paste((12, 24, 12, 255), (48, 48, 60, 60))
    with TemporaryDirectory() as directory:
        folder = Path(directory)
        first, second = folder / "Záběr A.png", folder / "Záběr B.png"
        image.save(first)
        image.save(second)
        app.add_paths((first, second))
        app.controls["match_edge_colors"].set(True)
        app.enable_fringe_width()
        assert app.current.settings.fringe_width == 2.5
        app.controls["match_edge_colors"].set(False)
        app.controls["fringe_width"].set(0)
        app.draw_preview()

        def event(x, y):
            left, top, width, height = app.bounds
            return SimpleNamespace(x=round(left + x * (width - 1)), y=round(top + y * (height - 1)))

        app.tool.set("wand")
        app.wand_tolerance.set(5)
        already_keyed = app.current.settings.render(image, ())
        app.start_region(event(0.5, 0.5))
        removed = app.current.regions[-1]
        assert removed.selection is not None
        cut = app.current.settings.render(image, app.current.regions)
        assert cut.getpixel((40, 40))[3] == 0
        assert cut.getpixel((52, 52)) == already_keyed.getpixel((52, 52))
        app.mask_action.set("restore")
        app.start_region(event(0.5, 0.5))
        assert app.current.regions[-1].restore
        restored = app.current.settings.render(image, app.current.regions)
        assert restored.getpixel((40, 40)) == image.getpixel((40, 40))
        assert restored.getpixel((5, 5))[3] == 0
        app.draw_preview()
        app.mask_action.set("erase")
        app.start_region(event(0.5, 0.5))
        assert app.current.settings.render(image, app.current.regions).getpixel((40, 40))[3] == 0
        for _ in range(3):
            app.undo_region()
        app.tool.set("polygon")

        left, top, width, height = app.bounds
        near = SimpleNamespace(x=left + 3, y=top + height // 2, state=0)
        app.show_edge_point(near)
        assert app.canvas.find_withtag("edge-point")
        assert app.point(near, for_mask=True)[0] == 0
        near.state = SHIFT_MASK
        assert app.point(near, for_mask=True)[0] == 3 / (width - 1)
        upper_left = SimpleNamespace(x=left - 8, y=top - 8)
        upper_right = SimpleNamespace(x=left + width + 8, y=top - 8)
        assert app.point(upper_left) is None
        app.start_region(upper_left)
        app.start_region(upper_right)
        app.start_region(event(1, 0.4))
        app.start_region(event(0, 0.4))
        app.finish_polygon()
        region = app.current.regions[-1]
        assert region.points[:2] == ((0, 0), (1, 0))
        result = Settings(green_key="Vypnuto").render(image, [region])
        assert result.getpixel((0, 0))[3] == result.getpixel((79, 31))[3] == 0
        assert result.getpixel((79, 40))[3] == 255
        app.undo_region()

        app.tool.set("rectangle")
        app.start_region(event(0.4, 0.4))
        app.drag_region(event(0.6, 0.6))
        app.end_drag(event(0.6, 0.6))
        app.listbox.selection_clear(0, "end")
        app.listbox.selection_set(1)
        app.select_photo()
        app.draw_preview()
        assert not app.current.regions
        app.tool.set("polygon")
        for point in ((0.25, 0), (0.5, 0), (0.25, 0.5)):
            app.start_region(event(*point))
        app.finish_polygon()
        assert len(app.current.regions) == 1
        app.controls["spill"].set(50)
        app.apply_all()
        assert all(photo.settings.spill == 50 for photo in app.photos)

        export_batch(app.photos, folder, app.events)
        assert app.events.get_nowait()[0] == "progress"
        assert app.events.get_nowait()[0] == "progress"
        assert app.events.get_nowait() == ("done", 2, [])
        with Image.open(folder / "Záběr A-bez-pozadi.png") as a, Image.open(folder / "Záběr B-bez-pozadi.png") as b:
            assert a.getpixel((0, 0))[3] == 0 and b.getpixel((0, 0))[3] == 0
            assert a.getpixel((24, 24))[3] == 255
            assert a.getpixel((40, 40))[3] == 0 and b.getpixel((40, 40))[3] == 255
            assert b.getpixel((22, 24))[3] == 0
        app.tool.set("above")
        first_region = app.current.regions[0]
        app.select_region(0)
        app.feather.set(5)
        app.start_region(event(0.45, 0.4))
        app.start_region(event(0.65, 0.45))
        app.finish_polygon()
        edge = app.current.regions[-1]
        adjusted = app.current.settings.render(image, [edge])
        assert adjusted.getpixel((42, 25))[3] == 0
        assert 0 < adjusted.getpixel((42, 35))[3] < 255
        assert adjusted.getpixel((30, 29))[3] == 255
        app.set_feather("15.0")
        assert app.current.regions[0] == first_region
        softened_edge = app.current.regions[-1]
        assert softened_edge.feather == 15 and softened_edge.points == edge.points
        adjusted = app.current.settings.render(image, [softened_edge])
        assert adjusted.getpixel((42, 30))[3] == 0
        assert 0 < adjusted.getpixel((42, 35))[3] < adjusted.getpixel((42, 40))[3] < 255
        assert adjusted.getpixel((42, 54))[3] == 255

        protect = Region(rectangle((0.59, 0.59), (0.75, 0.75)), protect=True)
        keep = Region(rectangle((0.45, 0.45), (0.76, 0.76)), keep=True)
        shadow = Settings(dark_green=True)
        assert shadow.render(image, ()).getpixel((50, 50))[3] == 0
        assert shadow.render(image, (keep, protect)).getpixel((50, 50)) == image.getpixel((50, 50))
        assert shadow.render(image, (keep, protect)).getpixel((24, 24))[3] == 0
        previously_keyed = image.copy()
        previously_keyed.putpixel((0, 0), (0, 0, 0, 0))
        assert shadow.render(previously_keyed, ()).getpixel((50, 50))[3] == 255

        backdrop = Image.new("RGB", (160, 80), (255, 255, 255))
        overlay = Image.new("RGBA", (160, 80))
        ImageDraw.Draw(overlay).rectangle((0, 40, 159, 79), fill=(0, 0, 255, 128))
        app.set_background(content=backdrop, overlay=overlay)
        app.tabs.select(app.back_tab)
        app.zoom.set(180)
        app.start_region(event(0.5, 0.5))
        app.end_drag(event(0.4, 0.5))
        assert app.current.background.position[0] > 0.5
        assert app.current.background.zoom == 1.8
        export_batch(app.photos, folder, app.events)
        with Image.open(folder / "Záběr A-bez-pozadi-2.png") as a, Image.open(folder / "Záběr B-bez-pozadi-2.png") as b:
            assert a.mode == "RGBA"
            assert b.getpixel((0, 0)) == (255, 255, 255)
            assert b.getpixel((0, 79)) == (127, 127, 255)
        assert ImageTk.PhotoImage(image, master=app.root).width() == 80


def main():
    root = tk.Tk()
    app = GreenscreenApp(root)
    if sys.argv[1:] == ["--self-test"]:
        try:
            self_test(app)
        finally:
            root.destroy()
        return
    app.add_paths(Path(name) for name in sys.argv[1:] if Path(name).is_file())
    root.mainloop()


if __name__ == "__main__":
    main()
