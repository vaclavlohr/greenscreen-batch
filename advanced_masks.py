"""Run in a separate Python environment with SAM2 and PyMatting installed."""
import argparse
import cv2
import numpy as np
from PIL import Image, ImageOps

def main():
    p = argparse.ArgumentParser()
    p.add_argument("mode", choices=["sam2", "matting"])
    p.add_argument("photo")
    p.add_argument("seed")
    p.add_argument("output")
    p.add_argument("--checkpoint")
    p.add_argument("--config", default="configs/sam2.1/sam2.1_hiera_t.yaml")
    p.add_argument("--radius", type=int, default=12)
    args = p.parse_args()
    with Image.open(args.photo) as im:
        rgb = np.array(ImageOps.exif_transpose(im).convert("RGB"))
    h,w = rgb.shape[:2]
    with Image.open(args.seed) as im:
        seed = np.array(im.convert("L").resize((w,h), Image.Resampling.LANCZOS))
    if args.mode == "sam2":
        import torch
        from sam2.build_sam import build_sam2
        from sam2.automatic_mask_generator import SAM2AutomaticMaskGenerator
        device = "cuda" if torch.cuda.is_available() else "cpu"
        model = build_sam2(args.config, args.checkpoint, device=device, apply_postprocessing=False)
        scale = min(1, 1536/max(h,w))
        small = cv2.resize(rgb, (max(1,round(w*scale)),max(1,round(h*scale))))
        prior = cv2.resize(seed, (small.shape[1],small.shape[0])) >= 128
        union = np.zeros(prior.shape, bool)
        with torch.inference_mode():
            for item in SAM2AutomaticMaskGenerator(model).generate(small):
                m = item["segmentation"]
                if m.any() and np.count_nonzero(m & prior)/np.count_nonzero(m) >= .7:
                    union |= m
        if not union.any():
            raise ValueError("SAM2 found no objects matching the foreground seed.")
        alpha = cv2.resize(union.astype(np.uint8)*255,(w,h),interpolation=cv2.INTER_LINEAR)
    else:
        from pymatting import estimate_alpha_cf
        scale = min(1, 1200/max(h,w))
        size = (max(1,round(w*scale)),max(1,round(h*scale)))
        small = cv2.resize(rgb,size).astype(np.float64)/255
        a = cv2.resize(seed,size)
        r = max(1,round(args.radius*scale))
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*r+1,2*r+1))
        fg = cv2.erode((a>=250).astype(np.uint8),kernel)>0
        bg = cv2.erode((a<=5).astype(np.uint8),kernel)>0
        trimap = np.full(a.shape,.5)
        trimap[fg]=1
        trimap[bg]=0
        if not fg.any() or not bg.any():
            raise ValueError("Trimap needs known foreground and background.")
        matte = estimate_alpha_cf(small,trimap) if (~(fg|bg)).any() else trimap
        alpha = cv2.resize(np.rint(np.clip(matte,0,1)*255).astype(np.uint8),(w,h),interpolation=cv2.INTER_LINEAR)
        fullkernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*args.radius+1,2*args.radius+1))
        alpha[cv2.erode((seed>=250).astype(np.uint8),fullkernel)>0]=255
        alpha[cv2.erode((seed<=5).astype(np.uint8),fullkernel)>0]=0
    Image.fromarray(alpha).save(args.output)

if __name__ == "__main__":
    main()
