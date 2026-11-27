"""Grafické zpracování fotografií se zeleným pozadím."""

from dataclasses import dataclass, field
from pathlib import Path
from queue import Empty, Queue
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
import sys
import tkinter as tk
from tkinter import colorchooser, filedialog, messagebox, ttk

from PIL import Image, ImageCms, ImageDraw, ImageOps, ImageTk

from greenscreen import FORMATS, clear_regions, composite, load_photo, remove_green, save_png


IMAGE_ERROR = (OSError, ValueError, ImageCms.PyCMSError, Image.DecompressionBombError)
FILE_TYPES = [("Fotografie", " ".join(f"*{extension}" for extension in sorted(FORMATS))),
              ("Všechny soubory", "*")]


@dataclass(frozen=True)
class Settings:
    green_key: bool = True
    soft_green: int = 8
    strong_green: int = 45
    spill: int = 85
    clear_top: float = 0

    def render(self, photo, regions):
        if self.green_key:
            photo = remove_green(photo, self.soft_green, self.strong_green, self.spill / 100, self.clear_top)
        elif self.clear_top:
            photo = photo.copy()
            top = round(photo.height * self.clear_top / 100)
            photo.paste((0, 0, 0, 0), (0, 0, photo.width, top))
        return clear_regions(photo, regions)


@dataclass
class Photo:
    path: Path
    settings: Settings = field(default_factory=Settings)
    regions: list = field(default_factory=list)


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


def export_batch(photos, folder, background, events):
    errors = []
    saved = 0
    source_paths = {photo.path for photo in photos}
    for number, photo in enumerate(photos, start=1):
        events.put(("progress", number, photo.path.name))
        try:
            result = photo.settings.render(load_photo(photo.path), photo.regions)
            result = composite(result, background)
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
        self.background = None
        self.preview_image = None
        self.bounds = None
        self.preview_job = None
        self.loading_controls = False
        self.points = []
        self.drag_start = None
        self.region_outline = None
        self.events = Queue()
        self.exporting = False

        self.instructions = tk.StringVar(value="Přidejte fotografie nebo celou složku.")
        self.status = tk.StringVar()
        self.original = tk.BooleanVar(value=False)
        self.outlines = tk.BooleanVar(value=True)
        self.tool = tk.StringVar(value="polygon")
        self.background_label = tk.StringVar(value="Průhledné")
        defaults = Settings()
        self.controls = {
            "green_key": tk.BooleanVar(value=defaults.green_key),
            "soft_green": tk.IntVar(value=defaults.soft_green),
            "strong_green": tk.IntVar(value=defaults.strong_green),
            "spill": tk.IntVar(value=defaults.spill),
            "clear_top": tk.DoubleVar(value=defaults.clear_top),
        }
        self.build()
        for variable in self.controls.values():
            variable.trace_add("write", self.settings_changed)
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
        self.canvas = tk.Canvas(center, background="#252b32", highlightthickness=0, takefocus=True)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", self.schedule_preview)
        self.canvas.bind("<ButtonPress-1>", self.start_region)
        self.canvas.bind("<B1-Motion>", self.drag_region)
        self.canvas.bind("<ButtonRelease-1>", self.end_drag)
        self.canvas.bind("<Button-3>", self.finish_polygon)
        self.canvas.bind("<Return>", self.finish_polygon)
        self.canvas.bind("<Escape>", self.cancel_region)
        ttk.Label(center, textvariable=self.instructions, wraplength=460, justify="left").pack(anchor="w", pady=(8, 0))

        right = ttk.Frame(frame, padding=(10, 0, 0, 0))
        right.grid(row=0, column=2, sticky="nsew")
        key = ttk.LabelFrame(right, text="Nastavení fotografie", padding=8)
        key.pack(fill="x", pady=(0, 8))
        ttk.Checkbutton(key, text="Odstranit zelenou", variable=self.controls["green_key"]).grid(
            row=0, column=0, columnspan=2, sticky="w")
        values = [("soft_green", "Měkký práh", 0, 254, 1), ("strong_green", "Silný práh", 1, 255, 1),
                  ("spill", "Potlačení odlesku (%)", 0, 100, 5), ("clear_top", "Smazat shora (%)", 0, 100, 0.5)]
        for row, (name, label, minimum, maximum, increment) in enumerate(values, start=1):
            ttk.Label(key, text=label).grid(row=row, column=0, sticky="w", pady=2)
            ttk.Spinbox(key, from_=minimum, to=maximum, increment=increment, width=5,
                        textvariable=self.controls[name]).grid(row=row, column=1, padx=(8, 0))
        ttk.Button(key, text="Použít nastavení u všech", command=self.apply_all).grid(
            row=5, column=0, columnspan=2, sticky="ew", pady=(6, 0))

        masks = ttk.LabelFrame(right, text="Oblasti k odstranění", padding=8)
        masks.pack(fill="x", pady=(0, 8))
        for label, value in (("Mnohoúhelník", "polygon"), ("Obdélník", "rectangle")):
            ttk.Radiobutton(masks, text=label, value=value, variable=self.tool,
                            command=self.cancel_region).pack(anchor="w")
        ttk.Button(masks, text="Uzavřít mnohoúhelník", command=self.finish_polygon).pack(fill="x", pady=(4, 2))
        ttk.Button(masks, text="Vzít zpět poslední oblast", command=self.undo_region).pack(fill="x", pady=2)

        back = ttk.LabelFrame(right, text="Výstupní pozadí", padding=8)
        back.pack(fill="x", pady=(0, 8))
        ttk.Label(back, textvariable=self.background_label, wraplength=175).pack(anchor="w", pady=(0, 4))
        ttk.Button(back, text="Průhledné", command=self.transparent).pack(fill="x", pady=2)
        ttk.Button(back, text="Vybrat barvu…", command=self.choose_color).pack(fill="x", pady=2)
        ttk.Button(back, text="Vybrat obrázek…", command=self.choose_background).pack(fill="x", pady=2)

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
                settings = self.current.settings if self.current else Settings()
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
        self.source = None
        self.bounds = None
        self.cancel_region()
        if self.current:
            self.loading_controls = True
            for name, variable in self.controls.items():
                variable.set(getattr(self.current.settings, name))
            self.loading_controls = False
            try:
                self.source = load_photo(self.current.path)
            except IMAGE_ERROR as error:
                messagebox.showerror("Fotografii nelze načíst", str(error), parent=self.root)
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
                or not 0 <= settings.spill <= 100 or not 0 <= settings.clear_top <= 100):
            self.instructions.set("Měkký práh musí být nižší než silný. Procenta musí být mezi 0 a 100.")
            return False
        self.current.settings = settings
        self.update_instructions()
        self.schedule_preview()
        return True

    def apply_all(self):
        if self.current and self.settings_changed():
            for photo in self.photos:
                photo.settings = self.current.settings
            self.status.set(f"Nastavení použito u {len(self.photos)} fotografií.")

    def update_instructions(self):
        if not self.current:
            self.instructions.set("Přidejte fotografie nebo celou složku.")
            return
        if self.tool.get() == "polygon":
            hint = "Klikáním vyznačte vrcholy. Oblast dokončete pravým tlačítkem nebo klávesou Enter."
        else:
            hint = "Tažením myší označte obdélník."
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
        preview = ImageOps.contain(self.source, (max(1, width - 12), max(1, height - 12)),
                                  method=Image.Resampling.LANCZOS)
        if not self.original.get():
            preview = self.current.settings.render(preview, self.current.regions)
            if self.background is not None:
                background = self.background
                if isinstance(background, Image.Image):
                    background = ImageOps.contain(background, (preview.width * 2, preview.height * 2),
                                                  method=Image.Resampling.LANCZOS)
                preview = composite(preview, background)
        if preview.mode == "RGBA":
            preview = composite(preview, checkerboard(preview.size))
        self.preview_image = ImageTk.PhotoImage(preview)
        left, top = (width - preview.width) // 2, (height - preview.height) // 2
        self.bounds = (left, top, preview.width, preview.height)
        self.canvas.create_image(left, top, image=self.preview_image, anchor="nw")
        if self.outlines.get():
            for region in self.current.regions:
                self.outline((*region, region[0]), "#ffd044")
        self.outline(self.points, "#5cdfff")

    def point(self, event, clamp=False):
        if self.bounds is None:
            return None
        left, top, width, height = self.bounds
        x = (event.x - left) / max(1, width - 1)
        y = (event.y - top) / max(1, height - 1)
        if clamp:
            return max(0, min(x, 1)), max(0, min(y, 1))
        if 0 <= x <= 1 and 0 <= y <= 1:
            return x, y
        return None

    def outline(self, points, color):
        if not points:
            return None
        left, top, width, height = self.bounds
        coords = [(left + x * (width - 1), top + y * (height - 1)) for x, y in points]
        if len(coords) == 1:
            x, y = coords[0]
            return self.canvas.create_oval(x - 3, y - 3, x + 3, y + 3, fill=color, outline="#252b32")
        return self.canvas.create_line(*[coordinate for point in coords for coordinate in point], fill=color, width=2)

    def start_region(self, event):
        point = self.point(event)
        if point is None:
            return
        self.canvas.focus_set()
        if self.tool.get() == "rectangle":
            self.drag_start = point
        else:
            if not self.points or self.points[-1] != point:
                self.points.append(point)
                self.schedule_preview()

    def drag_region(self, event):
        point = self.point(event, clamp=True)
        if self.drag_start is not None and point is not None:
            if self.region_outline is not None:
                self.canvas.delete(self.region_outline)
            region = rectangle(self.drag_start, point)
            self.region_outline = self.outline((*region, region[0]), "#5cdfff")

    def end_drag(self, event):
        start = self.drag_start
        if start is None:
            return
        end = self.point(event, clamp=True)
        if end is not None and abs(start[0] - end[0]) > 0.002 and abs(start[1] - end[1]) > 0.002:
            self.current.regions.append(rectangle(start, end))
        self.cancel_region()

    def finish_polygon(self, _event=None):
        if self.current and len(self.points) >= 3:
            self.current.regions.append(tuple(self.points))
            self.cancel_region()
        elif self.points:
            self.instructions.set("Mnohoúhelník potřebuje alespoň tři vrcholy.")

    def cancel_region(self, _event=None):
        self.points.clear()
        self.drag_start = None
        self.region_outline = None
        self.update_instructions()
        self.schedule_preview()

    def undo_region(self):
        if self.current and self.current.regions and not self.points:
            self.current.regions.pop()
        self.cancel_region()

    def transparent(self):
        self.background = None
        self.background_label.set("Průhledné")
        self.schedule_preview()

    def choose_color(self):
        rgb, label = colorchooser.askcolor(parent=self.root, title="Barva pozadí")
        if rgb is not None:
            self.background = tuple(round(channel) for channel in rgb)
            self.background_label.set(label)
            self.schedule_preview()

    def choose_background(self):
        name = filedialog.askopenfilename(parent=self.root, title="Obrázek pozadí", filetypes=FILE_TYPES)
        if name:
            try:
                self.background = load_photo(Path(name)).convert("RGB")
            except IMAGE_ERROR as error:
                messagebox.showerror("Pozadí nelze načíst", str(error), parent=self.root)
                return
            self.background_label.set(Path(name).name)
            self.schedule_preview()

    def export(self, current_only):
        if not self.settings_changed():
            messagebox.showwarning("Nastavení fotografie", self.instructions.get(), parent=self.root)
            return
        if self.points:
            messagebox.showwarning("Rozpracovaný výběr", "Dokončete nebo zrušte otevřený mnohoúhelník.", parent=self.root)
            return
        folder = filedialog.askdirectory(parent=self.root, title="Složka pro výsledná PNG", mustexist=True)
        if not folder:
            return
        photos = [self.current] if current_only else self.photos
        snapshots = [Photo(photo.path, photo.settings, list(photo.regions)) for photo in photos]
        self.exporting = True
        self.update_buttons()
        self.progress.configure(maximum=len(snapshots), value=0)
        Thread(target=export_batch, args=(snapshots, Path(folder), self.background, self.events), daemon=True).start()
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
    image = Image.new("RGBA", (80, 80), (12, 180, 83, 255))
    ImageDraw.Draw(image).rectangle((20, 20, 60, 60), fill=(220, 120, 100, 255))
    with TemporaryDirectory() as directory:
        folder = Path(directory)
        first, second = folder / "Záběr A.png", folder / "Záběr B.png"
        image.save(first)
        image.save(second)
        app.add_paths((first, second))
        app.draw_preview()

        def event(x, y):
            left, top, width, height = app.bounds
            return SimpleNamespace(x=round(left + x * (width - 1)), y=round(top + y * (height - 1)))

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

        export_batch(app.photos, folder, None, app.events)
        assert app.events.get_nowait()[0] == "progress"
        assert app.events.get_nowait()[0] == "progress"
        assert app.events.get_nowait() == ("done", 2, [])
        with Image.open(folder / "Záběr A-bez-pozadi.png") as a, Image.open(folder / "Záběr B-bez-pozadi.png") as b:
            assert a.getpixel((0, 0))[3] == 0 and b.getpixel((0, 0))[3] == 0
            assert a.getpixel((24, 24))[3] == 255
            assert a.getpixel((40, 40))[3] == 0 and b.getpixel((40, 40))[3] == 255
            assert b.getpixel((22, 24))[3] == 0
        export_batch(app.photos, folder, (255, 255, 255), app.events)
        with Image.open(folder / "Záběr A-bez-pozadi-2.png") as background:
            assert background.getpixel((40, 40)) == (255, 255, 255)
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
