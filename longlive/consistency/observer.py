"""CPU CLIP observer loaded offline from verified assets."""

from hashlib import sha256
from io import BytesIO
from pathlib import Path

import torch
from PIL import Image
from torch.nn.functional import normalize
from transformers import CLIPImageProcessor, CLIPModel, CLIPTokenizer

from longlive.consistency.assets import verify_clip


class Observer:
    def __init__(self, path: Path):
        verify_clip(path)
        self.model = CLIPModel.from_pretrained(
            path, local_files_only=True, use_safetensors=False, weights_only=True
        ).eval()
        self.tokenizer = CLIPTokenizer.from_pretrained(path, local_files_only=True)
        self.preprocess = CLIPImageProcessor.from_pretrained(
            path, local_files_only=True
        )
        self.features = None
        self.texts = None
        self._last = None
        self.evaluations = 0

    @torch.inference_mode()
    def scores(self, jpeg: bytes, texts: tuple[str, ...]) -> tuple[float, ...]:
        """Cosines, not probabilities. Reuse a simultaneous check on the same image."""
        key = sha256(jpeg).digest()
        if self.texts != texts:
            tokens = self.tokenizer(
                list(texts),
                padding=True,
                truncation=True,
                max_length=77,
                return_tensors="pt",
            )
            self.features = normalize(self.model.get_text_features(**tokens), dim=-1)
            self.texts = texts
            self._last = None
        if self._last is not None and self._last[0] == key:
            return self._last[1]
        with Image.open(BytesIO(jpeg)) as img:
            pixels = self.preprocess(images=img.convert("RGB"), return_tensors="pt")[
                "pixel_values"
            ]
        image = normalize(self.model.get_image_features(pixel_values=pixels), dim=-1)
        self.evaluations += 1
        values = tuple((image @ self.features.T)[0].tolist())
        self._last = (key, values)
        return values

    def vote(self, jpeg: bytes, texts: tuple[str, ...]):
        values = self.scores(jpeg, texts)
        return values.index(max(values))


def warm_observer(observer, width, height):
    from longlive.prompts import PROMPTS
    from longlive.consistency.policy import candidates

    buf = BytesIO()
    Image.new("RGB", (width, height)).save(buf, "JPEG")
    observer.vote(buf.getvalue(), candidates(PROMPTS[1], PROMPTS[9])[1])
