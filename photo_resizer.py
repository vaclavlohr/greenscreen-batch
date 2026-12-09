"""Lokální dávkové zmenšování fotografií s grafickým rozhraním."""

from dataclasses import dataclass
from io import BytesIO
from itertools import count
from pathlib import Path
from queue import Empty, Queue
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageCms, ImageOps


EXTENSIONS = {".jpg", ".jpeg", ".jfif", ".png", ".webp", ".tif", ".tiff", ".bmp"}
FILE_TYPES = [("Fotografie", " ".join(f"*{ext}" for ext in sorted(EXTENSIONS)))]
PRESETS = {
    "Full HD · 1920 × 1080": (1920, 1080),
    "HD · 1280 × 720": (1280, 720),
    "QHD · 2560 × 1440": (2560, 1440),
    "4K UHD · 3840 × 2160": (3840, 2160),
    "3 : 2 · 1800 × 1200": (1800, 1200),
    "Čtverec · 1080 × 1080": (1080, 1080),
    "Na výšku · 1080 × 1920": (1080, 1920),
}
CUSTOM = "Vlastní rozměry"
FIT = "Vejít se do rozměrů"
CROP = "Přesný rozměr s ořezem"
PAD = "Přesný rozměr s okraji"
MODE_HINTS = {
    FIT: "Zachová celý snímek i poměr stran. Menší fotky nezvětšuje.",
    CROP: "Zachová poměr stran. Podle potřeby zvětší a ořízne snímek ze středu.",
    PAD: "Zachová celý snímek a doplní bílé nebo průhledné okraje. Menší fotky nezvětšuje.",
}
AUTO = "Automaticky (JPEG / PNG)"
SUFFIXES = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}
SRGB = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB"))


@dataclass(frozen=True)
class Options:
    size: tuple[int, int]
    mode: str = FIT
    output_format: str = AUTO
    quality: int = 90

    def __post_init__(self):
        width, height = self.size
        if not (1 <= width <= 16384 and 1 <= height <= 16384 and width * height <= 64_000_000):
            raise ValueError("Zadejte rozměry 1–16 384 px a nejvýše 64 megapixelů celkem.")
        if not 1 <= self.quality <= 100:
            raise ValueError("Kvalita musí být mezi 1 a 100.")


def load_photo(path):
    with Image.open(path) as stored:
        photo = ImageOps.exif_transpose(stored)
        rgba = photo.convert("RGBA") if "A" in photo.getbands() or "transparency" in photo.info else None
        alpha = rgba.getchannel("A") if rgba is not None else None
        profile = photo.info.get("icc_profile")
        if profile:
            source = photo if photo.mode in {"RGB", "L", "LAB", "CMYK"} else photo.convert("RGB")
            try:
                photo = ImageCms.profileToProfile(source, BytesIO(profile), SRGB, outputMode="RGB")
            except ImageCms.PyCMSError:
                photo = source.convert("RGB")
        else:
            photo = photo.convert("RGB")
        if alpha is not None and alpha.getextrema()[0] < 255:
            photo.putalpha(alpha)
        photo.info.clear()
        return photo


def resize_photo(photo, options):
    if options.mode == CROP:
        return ImageOps.fit(photo, options.size, Image.Resampling.LANCZOS)
    photo.thumbnail(options.size, Image.Resampling.LANCZOS)
    if options.mode == PAD and photo.size != options.size:
        fill = (0, 0, 0, 0) if photo.mode == "RGBA" else "white"
        padded = Image.new(photo.mode, options.size, fill)
        offset = tuple((target - actual) // 2 for target, actual in zip(options.size, photo.size))
        padded.paste(photo, offset)
        return padded
    return photo


def write_photo(photo, source, folder, options):
    output_format = options.output_format
    if output_format == AUTO:
        output_format = "PNG" if photo.mode == "RGBA" else "JPEG"
    if output_format == "JPEG" and photo.mode == "RGBA":
        opaque = Image.new("RGB", photo.size, "white")
        opaque.paste(photo, mask=photo.getchannel("A"))
        photo = opaque

    name = f"{source.stem}-{photo.width}x{photo.height}"
    extension = SUFFIXES[output_format]
    save_options = {"quality": options.quality, "optimize": True} if output_format == "JPEG" else {}
    if output_format == "WEBP":
        save_options["quality"] = options.quality
    with BytesIO() as data:
        photo.save(data, format=output_format, icc_profile=SRGB.tobytes(), **save_options)
        for index in count(1):
            suffix = "" if index == 1 else f"-{index}"
            path = folder / f"{name}{suffix}{extension}"
            try:
                file = path.open("xb")
            except FileExistsError:
                continue
            try:
                with file:
                    file.write(data.getbuffer())
            except OSError:
                path.unlink(missing_ok=True)
                raise
            return path


def run_batch(files, folder, options, report):
    errors = []
    saved = 0
    for index, path in enumerate(files):
        report(("progress", index, path.name))
        try:
            photo = resize_photo(load_photo(path), options)
            write_photo(photo, path, folder, options)
            saved += 1
        except Exception as error:
            errors.append(f"{path.name}: {error}")
    report(("done", saved, errors))


class ResizerApp:
    def __init__(self, root):
        self.root = root
        root.title("Zmenšení fotek")
        root.geometry("760x480")
        root.minsize(680, 420)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.files = []
        self.running = False
        self.events = Queue()

        self.preset = tk.StringVar(value=next(iter(PRESETS)))
        self.width = tk.StringVar(value="1920")
        self.height = tk.StringVar(value="1080")
        self.mode = tk.StringVar(value=FIT)
        self.format = tk.StringVar(value=AUTO)
        self.quality = tk.StringVar(value="90")
        self.hint = tk.StringVar(value=MODE_HINTS[FIT])
        self.status = tk.StringVar(value="Přidejte fotky, které chcete zmenšit.")
        self.build()
        self.width.trace_add("write", self.select_matching_preset)
        self.height.trace_add("write", self.select_matching_preset)

    def build(self):
        frame = ttk.Frame(self.root, padding=16)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)

        inputs = ttk.LabelFrame(frame, text="Fotografie", padding=10)
        inputs.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        toolbar = ttk.Frame(inputs)
        toolbar.pack(fill="x", pady=(0, 8))
        self.add_files_button = ttk.Button(toolbar, text="Přidat fotky…", command=self.add_files)
        self.add_files_button.pack(side="left", padx=(0, 5))
        self.add_folder_button = ttk.Button(toolbar, text="Přidat složku…", command=self.add_folder)
        self.add_folder_button.pack(side="left")
        list_area = ttk.Frame(inputs)
        list_area.pack(fill="both", expand=True)
        scroll = ttk.Scrollbar(list_area)
        scroll.pack(side="right", fill="y")
        self.listbox = tk.Listbox(list_area, width=28, selectmode="extended", exportselection=False,
                                  yscrollcommand=scroll.set)
        self.listbox.pack(fill="both", expand=True)
        scroll.configure(command=self.listbox.yview)
        self.remove_button = ttk.Button(inputs, text="Odebrat výběr", command=self.remove_selected)
        self.remove_button.pack(anchor="w", pady=(8, 0))

        settings = ttk.LabelFrame(frame, text="Výstup", padding=10)
        settings.grid(row=0, column=1, sticky="nsew")
        settings.columnconfigure(1, weight=1)
        self.add_combo(settings, 0, "Předvolba", self.preset, (*PRESETS, CUSTOM), self.use_preset)

        ttk.Label(settings, text="Šířka × výška").grid(row=1, column=0, sticky="w", pady=5)
        dimensions = ttk.Frame(settings)
        dimensions.grid(row=1, column=1, sticky="w", padx=(8, 0))
        ttk.Entry(dimensions, textvariable=self.width, width=7).pack(side="left")
        ttk.Label(dimensions, text=" × ").pack(side="left")
        ttk.Entry(dimensions, textvariable=self.height, width=7).pack(side="left")
        ttk.Label(dimensions, text=" px").pack(side="left")

        self.add_combo(settings, 2, "Přizpůsobení", self.mode, tuple(MODE_HINTS), self.update_hint)
        ttk.Label(settings, textvariable=self.hint, wraplength=276, justify="left").grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(0, 8))
        self.add_combo(settings, 4, "Soubor", self.format, (AUTO, "JPEG", "PNG", "WEBP"))
        ttk.Label(settings, text="Kvalita JPEG / WebP").grid(row=5, column=0, sticky="w", pady=5)
        ttk.Spinbox(settings, from_=1, to=100, textvariable=self.quality, width=7).grid(
            row=5, column=1, sticky="w", padx=(8, 0))

        footer = ttk.Frame(frame)
        footer.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(12, 0))
        footer.columnconfigure(0, weight=1)
        self.progress = ttk.Progressbar(footer)
        self.progress.grid(row=0, column=0, sticky="ew", padx=(0, 12))
        self.start_button = ttk.Button(footer, text="Zmenšit a uložit…", command=self.start)
        self.start_button.grid(row=0, column=1)
        ttk.Label(footer, textvariable=self.status, wraplength=620).grid(row=1, column=0, columnspan=2, sticky="w")
        self.update_buttons()

    @staticmethod
    def add_combo(parent, row, label, variable, values, callback=None):
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", pady=5)
        combo = ttk.Combobox(parent, textvariable=variable, values=values, width=22, state="readonly")
        combo.grid(row=row, column=1, sticky="ew", padx=(8, 0))
        if callback is not None:
            combo.bind("<<ComboboxSelected>>", callback)

    def use_preset(self, _event):
        if self.preset.get() in PRESETS:
            width, height = PRESETS[self.preset.get()]
            self.width.set(str(width))
            self.height.set(str(height))

    def select_matching_preset(self, *_args):
        size = (self.width.get(), self.height.get())
        match = next((name for name, (w, h) in PRESETS.items() if (str(w), str(h)) == size), CUSTOM)
        self.preset.set(match)

    def update_hint(self, _event):
        self.hint.set(MODE_HINTS[self.mode.get()])

    def add_files(self):
        paths = filedialog.askopenfilenames(parent=self.root, title="Přidat fotky", filetypes=FILE_TYPES)
        self.add_paths(Path(path) for path in paths)

    def add_folder(self):
        folder = filedialog.askdirectory(parent=self.root, title="Složka s fotkami", mustexist=True)
        if folder:
            try:
                paths = sorted(path for path in Path(folder).iterdir()
                               if path.is_file() and path.suffix.lower() in EXTENSIONS)
                self.add_paths(paths)
            except OSError as error:
                messagebox.showerror("Složku nelze otevřít", str(error), parent=self.root)

    def add_paths(self, paths):
        known = set(self.files)
        for path in paths:
            path = path.resolve()
            if path not in known:
                known.add(path)
                self.files.append(path)
                self.listbox.insert("end", path.name)
        self.update_buttons()
        self.status.set(f"Vybrané fotky: {len(self.files)}")

    def remove_selected(self):
        for index in reversed(self.listbox.curselection()):
            self.files.pop(index)
            self.listbox.delete(index)
        self.update_buttons()
        self.status.set(f"Vybrané fotky: {len(self.files)}")

    def update_buttons(self):
        input_state = "disabled" if self.running else "normal"
        self.add_files_button.configure(state=input_state)
        self.add_folder_button.configure(state=input_state)
        batch_state = "normal" if self.files and not self.running else "disabled"
        self.remove_button.configure(state=batch_state)
        self.start_button.configure(state=batch_state)

    def start(self):
        output_format = self.format.get()
        try:
            size = (int(self.width.get()), int(self.height.get()))
            quality = 90 if output_format == "PNG" else int(self.quality.get())
        except ValueError:
            messagebox.showwarning("Nastavení výstupu", "Rozměry a kvalitu zadejte jako celá čísla.", parent=self.root)
            return
        try:
            options = Options(size, self.mode.get(), output_format, quality)
        except ValueError as error:
            messagebox.showwarning("Nastavení výstupu", str(error), parent=self.root)
            return
        folder = filedialog.askdirectory(parent=self.root, title="Kam uložit zmenšené fotky?", mustexist=True)
        if folder:
            self.running = True
            self.update_buttons()
            self.progress.configure(maximum=len(self.files), value=0)
            Thread(target=run_batch, args=(tuple(self.files), Path(folder), options, self.events.put), daemon=True).start()
            self.root.after(70, self.poll)

    def poll(self):
        try:
            while True:
                event, value, detail = self.events.get_nowait()
                if event == "progress":
                    self.progress.configure(value=value)
                    self.status.set(f"Zpracovávám {detail}")
                else:
                    self.running = False
                    self.progress.configure(value=self.progress["maximum"])
                    self.update_buttons()
                    self.status.set(f"Uložené fotky: {value}. Chyby: {len(detail)}.")
                    if detail:
                        messagebox.showwarning("Některé soubory se nepodařilo zpracovat",
                                               "\n".join(detail[:8]), parent=self.root)
                    return
        except Empty:
            self.root.after(70, self.poll)

    def close(self):
        if self.running:
            messagebox.showinfo("Probíhá ukládání", "Počkejte na dokončení zpracování.", parent=self.root)
        else:
            self.root.destroy()


def self_test():
    with TemporaryDirectory() as work:
        folder = Path(work)
        original = folder / "Na výšku.jpg"
        png = folder / "s průhledností.png"
        broken = folder / "poškozený.jpg"
        exif = Image.Exif()
        exif[274] = 6
        Image.new("RGB", (320, 240), "red").save(original, exif=exif)
        Image.new("RGBA", (80, 120), (24, 96, 128, 128)).save(png)
        broken.write_text("invalid", encoding="utf-8")
        assert load_photo(original).size == (240, 320)
        options = Options((160, 120))
        reports = []
        run_batch((original, broken, png), folder, options, reports.append)
        assert reports[-1][:2] == ("done", 2) and len(reports[-1][2]) == 1
        with Image.open(folder / "Na výšku-90x120.jpg") as photo:
            assert photo.size == (90, 120) and 274 not in photo.getexif()
        with Image.open(folder / "s průhledností-80x120.png") as photo:
            assert photo.getpixel((0, 0))[3] == 128
        small = load_photo(png)
        assert resize_photo(small.copy(), Options((160, 120), CROP)).size == (160, 120)
        padded = resize_photo(small.copy(), Options((160, 120), PAD))
        assert padded.size == (160, 120) and padded.getpixel((0, 0))[3] == 0
        assert padded.getpixel((80, 60))[3] == 128
        assert write_photo(small, png, folder, options).name == "s průhledností-80x120-2.png"
        jpeg = write_photo(padded, png, folder, Options((160, 120), output_format="JPEG"))
        with Image.open(jpeg) as photo:
            assert photo.getpixel((0, 0)) == (255, 255, 255)
        webp = write_photo(padded, png, folder, Options((160, 120), output_format="WEBP"))
        with Image.open(webp) as photo:
            assert photo.size == (160, 120) and photo.getpixel((0, 0))[3] == 0


def main():
    root = tk.Tk()
    app = ResizerApp(root)
    if sys.argv[1:] == ["--self-test"]:
        try:
            root.update()
            app.preset.set("Na výšku · 1080 × 1920")
            app.use_preset(None)
            assert (app.width.get(), app.height.get()) == ("1080", "1920")
            app.width.set("300")
            assert app.preset.get() == CUSTOM
            self_test()
        finally:
            root.destroy()
        return
    root.mainloop()


if __name__ == "__main__":
    main()
