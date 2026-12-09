"""gen_premium.py — ComfyUI 出两版高级感图标方案（深色底 + 负空间）。"""
import json
import time
import urllib.request
from pathlib import Path

BASE = "http://127.0.0.1:8188"
HERE = Path(__file__).resolve().parent

PROMPTS = {
    "a": (
        "Premium minimalist app icon, dark charcoal-navy rounded square tile color #101418. "
        "Centered emblem: one hair-thin luminous medium blue #2F5FE3 circle drawn as a single "
        "continuous elegant stroke, with a deliberate open gap at the top-right 45 degrees, "
        "and a small solid blue dot sitting precisely inside that gap, like a focus lock mark. "
        "Extreme restraint, flat vector geometry, generous negative space, perfectly balanced "
        "asymmetric composition, no text, no letters, no gradient, no shadow, no 3D, no texture, "
        "luxury technology brand mark, legible at 16 pixels."
    ),
    "b": (
        "Premium minimalist app icon, dark charcoal-navy rounded square tile color #101418. "
        "Centered emblem: two concentric hair-thin luminous medium blue #2F5FE3 circles, "
        "outer ring complete and inner ring open with a small gap at the top, "
        "a single small solid blue dot at the exact center, like a precision instrument dial. "
        "Extreme restraint, flat vector geometry, generous negative space, perfectly centered, "
        "no text, no letters, no gradient, no shadow, no 3D, no texture, "
        "luxury technology brand mark, legible at 16 pixels."
    ),
}


def workflow(text: str, prefix: str, seed: int) -> dict:
    return {"prompt": {
        "1": {"class_type": "UNETLoader", "inputs": {
            "unet_name": "qwen_image_2.1_int8_convrot.safetensors", "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {
            "clip_name": "qwen3vl_8b_w4a8.safetensors", "type": "qwen_image"}},
        "3": {"class_type": "VAELoader", "inputs": {
            "vae_name": "qwen_image_2.1_vae_bf16.safetensors"}},
        "4": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["2", 0], "text": text}},
        "5": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["2", 0], "text": ""}},
        "6": {"class_type": "EmptyLatentImage", "inputs": {
            "width": 1024, "height": 1024, "batch_size": 1}},
        "7": {"class_type": "KSampler", "inputs": {
            "seed": seed, "steps": 25, "cfg": 1.0, "sampler_name": "euler",
            "scheduler": "simple", "denoise": 1.0, "model": ["1", 0],
            "positive": ["4", 0], "negative": ["5", 0], "latent_image": ["6", 0]}},
        "8": {"class_type": "VAEDecode", "inputs": {"samples": ["7", 0], "vae": ["3", 0]}},
        "9": {"class_type": "SaveImage", "inputs": {"filename_prefix": prefix, "images": ["8", 0]}},
    }}


def post(path: str, data: dict | None = None) -> dict:
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(data).encode() if data is not None else None,
        headers={"Content-Type": "application/json"},
        method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def main() -> None:
    ids = {}
    for key, text in PROMPTS.items():
        r = post("/prompt", workflow(text, f"hairline_premium_{key}", 77001 + ord(key)))
        ids[key] = r["prompt_id"]
        print(key, "submitted", ids[key])
    pending = dict(ids)
    t0 = time.time()
    while pending and time.time() - t0 < 420:
        time.sleep(3)
        for key, pid in list(pending.items()):
            h = post(f"/history/{pid}")
            if pid in h:
                e = h[pid]
                if e.get("status", {}).get("status_str") == "error":
                    print(key, "ERROR", e["status"])
                    del pending[key]
                elif e.get("outputs"):
                    imgs = e["outputs"].get("9", {}).get("images", [])
                    print(key, "DONE", [i["filename"] for i in imgs])
                    del pending[key]
    print("remaining:", list(pending))


if __name__ == "__main__":
    main()
