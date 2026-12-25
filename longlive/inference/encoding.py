"""JPEG encoders shared by the model worker and offline replay."""

import io

from PIL import Image


def compress(rgb):
    result = []
    for frame in rgb:
        dst = io.BytesIO()
        Image.fromarray(frame).save(dst, format="JPEG", quality=90)
        result.append(dst.getvalue())
    return result


def native_jpeg(rgb):
    """Same RGB input and JPEG quality, a native CPU encode per frame.

    This backend is provided by the pinned model runtime. Copy the small
    read-only NumPy block once to avoid writable aliases to shared data.
    """
    import torch
    from torchvision.io import encode_jpeg

    frames = torch.from_numpy(rgb.copy()).permute(0, 3, 1, 2)
    return [encode_jpeg(frame, quality=90).numpy().tobytes() for frame in frames]
