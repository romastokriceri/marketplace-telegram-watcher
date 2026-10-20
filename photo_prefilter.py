"""
Легкий локальний пре-фільтр фото — щоб не витрачати запити до OmniRouter
comp-vision моделі на завідомо нерелевантні картинки.

Два етапи, від найдешевшого:
  1. Прості евристики (розмір, пропорції, биті файли) — миттєво, без ML.
  2. CLIP zero-shot класифікація — локально, без жодного API-виклику.

Встановлення:
    pip install open_clip_torch torch pillow
    # Windows: також VC++ Redistributable (інакше c10.dll WinError 126)
    # https://aka.ms/vs/17/release/vc_redist.x64.exe

Torch/open_clip імпортуються ЛІНИВО — відсутність DLL не валить увесь бот
(scheduler вимикає лише PHOTO_PREFILTER).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

MIN_WIDTH = 200
MIN_HEIGHT = 200
MAX_ASPECT_RATIO = 3.0

_MODEL_CACHE: dict[tuple[str, str], tuple] = {}
_CLIP_IMPORT_ERROR: BaseException | None = None


def clip_deps_available() -> bool:
    """True, якщо torch+open_clip+PIL реально вантажаться."""
    try:
        _ensure_clip_deps()
        return True
    except Exception:
        return False


def _ensure_clip_deps() -> tuple[Any, Any, Any]:
    """Повертає (torch, open_clip, Image). Кешує помилку імпорту."""
    global _CLIP_IMPORT_ERROR
    if _CLIP_IMPORT_ERROR is not None:
        raise ImportError(str(_CLIP_IMPORT_ERROR)) from _CLIP_IMPORT_ERROR
    try:
        import torch
        import open_clip
        from PIL import Image
    except Exception as exc:  # ImportError, OSError (WinError 126), etc.
        _CLIP_IMPORT_ERROR = exc
        raise ImportError(
            f"photo_prefilter deps unavailable: {exc}. "
            "Install VC++ Redistributable + torch/open_clip/pillow, "
            "or set PHOTO_PREFILTER_ENABLED=0"
        ) from exc
    return torch, open_clip, Image


def passes_basic_checks(path: str | Path) -> bool:
    """Швидкий фільтр биті/занадто дрібні/дивної форми зображення."""
    try:
        _, _, Image = _ensure_clip_deps()
        from PIL import UnidentifiedImageError
    except Exception:
        return False

    try:
        with Image.open(path) as img:
            img.verify()
        with Image.open(path) as img:
            w, h = img.size
    except Exception:
        return False

    if w < MIN_WIDTH or h < MIN_HEIGHT:
        return False
    if max(w, h) / min(w, h) > MAX_ASPECT_RATIO:
        return False
    return True


DEFAULT_NEGATIVE_PROMPTS: list[str] = [
    "a photo of a real human person face selfie",
    "a screenshot of a phone settings menu with text",
    "a website logo or banner image with no product",
    "a blank or empty white image",
    "a flat rectangular trading card or TCG card lying on a table",
]


@dataclass
class ClipVerdict:
    label: str
    score: float
    is_positive: bool
    hard_reject: bool
    confident_accept: bool = False

    @property
    def passed(self) -> bool:
        return not self.hard_reject


def _load_clip(model_name: str, pretrained: str):
    torch, open_clip, _Image = _ensure_clip_deps()
    key = (model_name, pretrained)
    cached = _MODEL_CACHE.get(key)
    if cached is None:
        model, _, preprocess = open_clip.create_model_and_transforms(
            model_name, pretrained=pretrained
        )
        tokenizer = open_clip.get_tokenizer(model_name)
        model.eval()
        cached = (torch, model, preprocess, tokenizer)
        _MODEL_CACHE[key] = cached
    return cached


class PhotoPrefilter:
    def __init__(
        self,
        positive_prompts: list[str],
        negative_prompts: list[str] | None = None,
        threshold: float = 0.5,
        model_name: str = "ViT-B-32",
        pretrained: str = "laion2b_s34b_b79k",
    ):
        self.torch, self.model, self.preprocess, self.tokenizer = _load_clip(
            model_name, pretrained
        )

        merged_negative = list(DEFAULT_NEGATIVE_PROMPTS)
        for prompt in negative_prompts or []:
            if prompt not in merged_negative:
                merged_negative.append(prompt)

        self.labels = positive_prompts + merged_negative
        self.n_positive = len(positive_prompts)
        self.threshold = threshold

        with self.torch.no_grad():
            tokens = self.tokenizer(self.labels)
            text_features = self.model.encode_text(tokens)
            self.text_features = text_features / text_features.norm(
                dim=-1, keepdim=True
            )

    def classify(self, path: str | Path) -> ClipVerdict:
        _, _, Image = _ensure_clip_deps()
        image = self.preprocess(Image.open(path)).unsqueeze(0)
        with self.torch.no_grad():
            image_features = self.model.encode_image(image)
            image_features = image_features / image_features.norm(
                dim=-1, keepdim=True
            )
            similarity = (100.0 * image_features @ self.text_features.T).softmax(
                dim=-1
            )

        best_idx = similarity.argmax().item()
        score = similarity[0, best_idx].item()
        is_positive = best_idx < self.n_positive
        hard_reject = (not is_positive) and score >= self.threshold
        confident_accept = is_positive and score >= self.threshold
        return ClipVerdict(
            label=self.labels[best_idx],
            score=score,
            is_positive=is_positive,
            hard_reject=hard_reject,
            confident_accept=confident_accept,
        )


def should_send_to_vision_model(path: str | Path, prefilter: PhotoPrefilter) -> bool:
    if not passes_basic_checks(path):
        return False
    return not prefilter.classify(path).hard_reject
