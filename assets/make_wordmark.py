"""Cut the Hilbertx wordmark out of its black background.
python assets/make_wordmark.py -> assets/wordmark.png (transparent, cropped) + assets/avatar.png (bot/channel photo)"""
import os
import numpy as np
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
src = Image.open(os.path.join(HERE, "hilbertx-logo-source.webp")).convert("RGB")
a = np.asarray(src).astype(np.float32) / 255.0
alpha = a.max(axis=2)                                   # black = 0, bright letters = 1
alpha = np.clip((alpha - 0.06) / (0.80 - 0.06), 0, 1)   # kill compression noise, solid letters
rgb = np.where(alpha[..., None] > 0, a / np.maximum(a.max(axis=2, keepdims=True), 1e-3), 0)  # un-premultiply
out = np.dstack([rgb, alpha])
img = Image.fromarray((out * 255).round().astype(np.uint8), "RGBA")
img = img.crop(img.getbbox())
img.save(os.path.join(HERE, "wordmark.png"))
src.resize((640, 640), Image.LANCZOS).save(os.path.join(HERE, "avatar.png"))
print("wordmark", img.size)
