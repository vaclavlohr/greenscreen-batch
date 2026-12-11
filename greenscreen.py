#!/usr/bin/env python3
"""Odstraní zelené pozadí z jedné fotografie nebo celé složky."""

import argparse
from collections import Counter
from io import BytesIO
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile

import cv2
import numpy as np
from PIL import Image, ImageChops, ImageCms, ImageColor, ImageDraw, ImageOps


FORMATS = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".bmp"}
SRGB = ImageCms.createProfile("sRGB")
SRGB_PROFILE = ImageCms.ImageCmsProfile(SRGB).tobytes()


def load_photo(path):
    with Image.open(path) as image:
        image = ImageOps.exif_transpose(image)
        rgba = image.convert("RGBA")
        profile = image.info.get("icc_profile")
        if profile:
            source_profile = ImageCms.ImageCmsProfile(BytesIO(profile))
            source = image if image.mode in {"RGB", "CMYK", "L", "LAB"} else rgba.convert("RGB")
            rgb = ImageCms.profileToProfile(source, source_profile, SRGB, outputMode="RGB")
            rgb.putalpha(rgba.getchannel("A"))
            return rgb
        return rgba


def remove_green(photo, soft_green, strong_green, spill, clear_top, dark_green=False):
    pixels = np.asarray(photo, dtype=np.float32)
    red, green, blue, original_alpha = pixels.transpose(2, 0, 1)
    excess = green - np.maximum(red, blue)
    relative_excess = excess / np.maximum(green, 1)

    # Podmínka pro absolutní i relativní převahu zelené chrání téměř neutrální barvy.
    strength = np.clip((excess - soft_green) / (strong_green - soft_green), 0, 1)
    saturation = np.clip((relative_excess - 0.07) / 0.10, 0, 1)
    key = np.minimum(strength, saturation)
    if dark_green:
        # Ve stínu je absolutní rozdíl malý i u sytého plátna. Vyžadujeme
        # výraznější relativní převahu zelené a účinek zeslabíme na světle.
        dark_strength = np.clip((excess - 3) / 9, 0, 1)
        dark_saturation = np.clip((relative_excess - 0.19) / 0.13, 0, 1)
        shadow = np.clip((140 - green) / 60, 0, 1)
        key = np.maximum(key, np.minimum(dark_strength, dark_saturation) * shadow)
    alpha = np.rint(original_alpha * (1 - key)).astype(np.uint8)
    alpha[:round(photo.height * clear_top / 100)] = 0

    if spill:
        # Korekce zeleného odlesku jen v bezprostředním okolí klíčovaného pozadí.
        footprint = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
        near_background = cv2.dilate(key, footprint)
        green = green - spill * near_background * np.maximum(excess, 0)

    result = np.dstack((red, np.rint(green), blue, alpha)).astype(np.uint8)
    result[alpha == 0] = 0
    return Image.fromarray(result)


def reduce_green_fringe(photo, width, strength, match_colors=False):
    """Reduce green spill near transparent pixels without changing opacity."""
    if not width or not strength:
        return photo
    pixels = np.array(photo)
    alpha = pixels[..., 3]
    solid = (alpha > 80).astype(np.uint8)
    if solid.all():
        return photo
    distance = cv2.distanceTransform(solid, cv2.DIST_L2, 5)
    radius = max(2, min(photo.size) * width / 100)
    edge = (alpha > 0) & (distance < radius)
    if not edge.any():
        return photo

    red, green, blue = pixels[..., :3][edge].astype(np.float32).T
    # A yellow-green reflection can have more red than green. Allow for the
    # warmer color of clean hair and fur while avoiding a blue fringe.
    limit = np.maximum(blue, 0.76 * red + 0.24 * blue)
    weight = np.minimum((radius - distance[edge]) / max(1, radius * 0.65), 1)
    if match_colors:
        clean = (alpha >= 245) & (distance >= max(2, 0.9 * radius))
        if clean.any():
            proximity, labels = cv2.distanceTransformWithLabels((~clean).astype(np.uint8), cv2.DIST_L2, 5,
                                                               labelType=cv2.DIST_LABEL_PIXEL)
            samples = np.empty(int(labels.max()) + 1, dtype=np.float32)
            sample_red, sample_green, sample_blue = pixels[..., :3][clean].astype(np.float32).T
            sample_light = np.maximum(32, np.maximum(sample_red, sample_blue))
            samples[labels[clean]] = (sample_green - 0.76 * sample_red - 0.24 * sample_blue) / sample_light
            # Transfer the local color balance with a bound on the added correction.
            edge_light = np.maximum(32, np.maximum(red, blue))
            local_limit = 0.76 * red + 0.24 * blue + samples[labels[edge]] * edge_light + 2
            extra = np.clip(limit - local_limit, 0, 40)
            confidence = np.clip(2.5 - proximity[edge] / radius, 0, 1)
            limit -= extra * confidence
    correction = strength * weight * np.maximum(green - limit, 0)
    pixels[..., 1][edge] = np.rint(np.maximum(green - correction, 0)).astype(np.uint8)
    return Image.fromarray(pixels)


def region_mask(size, regions):
    """Build a union of weighted polygons, with a transition outside each edge."""
    width, height = size
    mask = Image.new("L", size)
    for region in regions:
        points = [(round(x * (width - 1)), round(y * (height - 1))) for x, y in region.points]
        radius = min(size) * region.feather / 100
        margin = int(np.ceil(radius))
        left = max(0, min(x for x, _ in points) - margin)
        top = max(0, min(y for _, y in points) - margin)
        right = min(width, max(x for x, _ in points) + margin + 1)
        bottom = min(height, max(y for _, y in points) + margin + 1)
        box = (left, top, right, bottom)
        patch = Image.new("L", (right - left, bottom - top))
        ImageDraw.Draw(patch).polygon([(x - left, y - top) for x, y in points], fill=255)
        if radius > 1:
            outside = np.asarray(ImageChops.invert(patch))
            distance = cv2.distanceTransform(outside, cv2.DIST_L2, 5)
            distance *= -1 / radius
            distance += 1
            np.clip(distance, 0, 1, out=distance)
            # Smoothstep softens both ends of the opacity ramp without blurring the image.
            distance *= distance * (3 - 2 * distance)
            distance *= 255
            np.rint(distance, out=distance)
            patch = Image.fromarray(distance.astype(np.uint8))
        if region.strength < 100:
            patch = patch.point([round(value * region.strength / 100) for value in range(256)])
        mask.paste(ImageChops.lighter(mask.crop(box), patch), box)
    return mask


def apply_regions(photo, original, regions):
    protected = [region for region in regions if region.protect]
    kept = [region for region in regions if region.keep]
    erased = [region for region in regions if not region.protect and not region.keep]
    if protected and photo is not original:
        protection = region_mask(photo.size, protected)
        restored = Image.composite(original.convert("RGBa"), photo.convert("RGBa"), protection).convert("RGBA")
        # Ponechat přesné hodnoty mimo přechod, i u už průhledných PNG.
        photo = photo.copy()
        photo.paste(restored, mask=protection.point([0] + [255] * 255))
        photo.paste(original, mask=protection.point([0] * 255 + [255]))
    if kept or erased:
        alpha = photo.getchannel("A")
        if kept:
            alpha = ImageChops.multiply(alpha, region_mask(photo.size, kept))
        if erased:
            alpha = ImageChops.multiply(alpha, ImageChops.invert(region_mask(photo.size, erased)))
        photo = photo.copy()
        photo.putalpha(alpha)
        photo.paste((0, 0, 0, 0), mask=alpha.point([255] + [0] * 255))
    return photo


def background_extent(size, background_size, zoom):
    width, height = size
    scale = max(width / background_size[0], height / background_size[1]) * zoom
    return tuple(dimension * scale for dimension in background_size)


def fit_layer(layer, size, zoom, position):
    width, height = background_extent(size, layer.size, zoom)
    crop_width = min(layer.width, size[0] * layer.width / width)
    crop_height = min(layer.height, size[1] * layer.height / height)
    left = (layer.width - crop_width) * position[0]
    top = (layer.height - crop_height) * position[1]
    box = (left, top, min(left + crop_width, layer.width), min(top + crop_height, layer.height))
    return layer.resize(size, Image.Resampling.LANCZOS, box=box)


def composite(photo, background, zoom=1, position=(0.5, 0.5)):
    if background is None:
        return photo
    if isinstance(background, Image.Image):
        backdrop = background if background.mode == "RGB" else background.convert("RGB")
        canvas = fit_layer(backdrop, photo.size, zoom, position)
    else:
        canvas = Image.new("RGB", photo.size, background)
    canvas.paste(photo, mask=photo.getchannel("A"))
    return canvas


def save_png(image, path, overwrite):
    path.parent.mkdir(parents=True, exist_ok=True)
    if overwrite:
        with NamedTemporaryFile(dir=path.parent, suffix=".png", delete=False) as temporary:
            temp_path = Path(temporary.name)
        try:
            image.save(temp_path, icc_profile=SRGB_PROFILE)
            temp_path.replace(path)
        finally:
            temp_path.unlink(missing_ok=True)
        return True

    # PNG se nejprve zakóduje v paměti. Výhradní vytvoření chrání existující výstup.
    with BytesIO() as encoded:
        image.save(encoded, format="PNG", icc_profile=SRGB_PROFILE)
        try:
            destination = path.open("xb")
        except FileExistsError:
            return False
        try:
            with destination:
                destination.write(encoded.getbuffer())
        except (OSError, KeyboardInterrupt):
            path.unlink(missing_ok=True)
            raise
    return True


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, metavar="VSTUP", help="fotografie nebo složka")
    parser.add_argument("output", type=Path, metavar="VYSTUP", help="složka pro výsledná PNG")
    parser.add_argument("--recursive", action="store_true", help="zpracovat i podsložky")
    parser.add_argument("--clear-top", type=float, default=0, metavar="PROCENTA",
                        help="odstranit horní část záběru v procentech výšky (0–100)")
    parser.add_argument("--soft-green", type=int, default=8,
                        help="převaha zelené, od které začíná průhlednost (výchozí 8)")
    parser.add_argument("--strong-green", type=int, default=45,
                        help="převaha zelené pro plnou průhlednost (výchozí 45)")
    parser.add_argument("--spill", type=float, default=0.85,
                        help="síla potlačení zeleného odlesku, 0–1 (výchozí 0.85)")
    backgrounds = parser.add_mutually_exclusive_group()
    backgrounds.add_argument("--background", metavar="BARVA", help='barva pozadí, např. "#f5f5f5"')
    backgrounds.add_argument("--background-image", type=Path, help="fotografie pro nové pozadí")
    parser.add_argument("--overwrite", action="store_true", help="přepsat existující výstupy")
    args = parser.parse_args()

    if not 0 <= args.clear_top <= 100 or not 0 <= args.spill <= 1:
        parser.error("--clear-top musí být v rozsahu 0–100 a --spill v rozsahu 0–1")
    if not 0 <= args.soft_green < args.strong_green <= 255:
        parser.error("Prahy musí splňovat 0 <= soft-green < strong-green <= 255")
    if args.background:
        try:
            args.background = ImageColor.getcolor(args.background, "RGB")
        except ValueError as error:
            parser.error(str(error))
    return args


def find_photos(input_path, output_path, background_path, recursive):
    if input_path.is_file():
        return input_path.parent, [input_path]
    if not input_path.is_dir():
        raise ValueError(f"Vstup neexistuje nebo není soubor ani složka: {input_path}")
    if input_path.is_relative_to(output_path):
        raise ValueError("Výstup musí být v samostatné složce nebo v nové podsložce vstupu.")

    candidates = input_path.rglob("*") if recursive else input_path.iterdir()
    photos = sorted(path for path in candidates
                    if path.suffix.lower() in FORMATS and path.is_file()
                    and not path.resolve().is_relative_to(output_path)
                    and path.resolve() != background_path)
    return input_path, photos


def main():
    args = parse_args()
    input_path, output_path = args.input.resolve(), args.output.resolve()
    background_path = args.background_image.resolve() if args.background_image else None

    try:
        input_root, photos = find_photos(input_path, output_path, background_path, args.recursive)
        if not photos:
            raise ValueError("Ve vstupu nebyly nalezeny žádné podporované obrázky.")
        if output_path.exists() and not output_path.is_dir():
            raise ValueError(f"Výstupní cesta není složka: {output_path}")
        background = load_photo(background_path).convert("RGB") if background_path else None
    except (OSError, ValueError, ImageCms.PyCMSError, Image.DecompressionBombError) as error:
        print(f"Chyba: {error}", file=sys.stderr)
        return 1

    outputs = [output_path / photo.relative_to(input_root).with_suffix(".png") for photo in photos]
    counts = Counter(str(path).casefold() for path in outputs)
    source_paths = {photo.resolve() for photo in photos} | {background_path}
    saved = skipped = failed = 0

    for source, destination in zip(photos, outputs):
        try:
            if counts[str(destination).casefold()] > 1 or destination.resolve() in source_paths:
                raise ValueError(f"Kolize názvu výstupu {destination}. Zvol jinou složku nebo přejmenuj vstupy.")
            if destination.exists() and not args.overwrite:
                skipped += 1
                print(f"Vynecháno: {destination}")
                continue
            photo = load_photo(source)
            result = remove_green(photo, args.soft_green, args.strong_green, args.spill, args.clear_top)
            result = composite(result, background if background is not None else args.background)

            if save_png(result, destination, args.overwrite):
                saved += 1
                print(f"Uloženo: {destination}")
            else:
                skipped += 1
                print(f"Vynecháno: {destination}")
        except (OSError, ValueError, ImageCms.PyCMSError, Image.DecompressionBombError) as error:
            failed += 1
            print(f"Chyba u {source}: {error}", file=sys.stderr)

    print(f"Uloženo {saved}, vynecháno {skipped}, chyby {failed}.")
    return int(failed > 0)


if __name__ == "__main__":
    raise SystemExit(main())
