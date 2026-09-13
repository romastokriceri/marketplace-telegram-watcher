"""
Легкий локальний пре-фільтр фото — щоб не витрачати запити на OpenRouter
comp-vision моделі на завідомо нерелевантні картинки.

Два етапи, від найдешевшого:
  1. Прості евристики (розмір, пропорції, биті файли) — миттєво, без ML.
  2. CLIP zero-shot класифікація — локально, без жодного API-виклику,
     порівнює embedding фото з текстовими промптами ("що шукаємо" /
     "що точно не підходить") і повертає найкращий збіг + впевненість.

Ідея: тільки фото, які пройшли обидва етапи, відправляти далі в
ai_filter.py (платну/лімітовану vision-модель) для фінального рішення.
Або, якщо CLIP сам по собі впевнено класифікує — можна взагалі
пропустити виклик vision-LLM для explicit-негативних кейсів.

Встановлення:
    pip install open_clip_torch torch pillow

При першому запуску CLIP скачає ваги (ViT-B-32 ~350MB), далі працює
повністю офлайн, на CPU — прийнятна швидкість (сотні мс на фото).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import torch
from PIL import Image, UnidentifiedImageError
import open_clip


# ---- етап 1: дешеві евристики ---------------------------------------------

MIN_WIDTH = 200
MIN_HEIGHT = 200
MAX_ASPECT_RATIO = 3.0  # відсікає банери/вузькі смуги-скріншоти


def passes_basic_checks(path: str | Path) -> bool:
    """Швидкий фільтр биті/занадто дрібні/дивної форми зображення."""
    try:
        with Image.open(path) as img:
            img.verify()  # кине виняток, якщо файл битий/обрізаний
        with Image.open(path) as img:  # verify() "з'їдає" handle, відкриваємо знову
            w, h = img.size
    except (UnidentifiedImageError, OSError):
        return False

    if w < MIN_WIDTH or h < MIN_HEIGHT:
        return False
    if max(w, h) / min(w, h) > MAX_ASPECT_RATIO:
        return False
    return True


# ---- етап 2: CLIP zero-shot -------------------------------------------------

# Негативи = лише явний "сміттєвий" клас, де CLIP майже не плутає з
# реальним 3D-товаром. НЕ додавай сюди широкі "character illustration" /
# "cartoon" — іграшкові фігурки (MLP, аніме-фігурки) CLIP часто тягне
# туди й раніше hard-reject'ив легітимні лоти ще до vision-LLM.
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

    @property
    def passed(self) -> bool:
        """Зворотна сумісність: True = не hard-reject (йдемо далі на AI)."""
        return not self.hard_reject


# 09.09.2026: раніше кожен PhotoPrefilter() у __init__ викликав
# open_clip.create_model_and_transforms() напряму — тобто вантажив ~350MB
# ваг моделі з нуля. У продакшені PhotoPrefilter створюється ОКРЕМО на
# кожен унікальний набір keywords (різні watches шукають різне), тож без
# кешу кожен новий watch (і навіть один і той самий після рестарту
# процесу) повторно тягнув би ваги з диска/мережі. Сам текстовий
# embedding (encode_text) дешевий і рахується щоразу окремо — кешується
# тільки важка частина (модель+preprocess+tokenizer), яка від
# positive_prompts не залежить.
_MODEL_CACHE: dict[tuple[str, str], tuple] = {}


def _load_clip(model_name: str, pretrained: str):
    key = (model_name, pretrained)
    cached = _MODEL_CACHE.get(key)
    if cached is None:
        model, _, preprocess = open_clip.create_model_and_transforms(
            model_name, pretrained=pretrained
        )
        tokenizer = open_clip.get_tokenizer(model_name)
        model.eval()
        cached = (model, preprocess, tokenizer)
        _MODEL_CACHE[key] = cached
    return cached


class PhotoPrefilter:
    """
    positive_prompts — текстові описи того, що ви ШУКАЄТЕ на фото
                        (напр. "a photo of a car wheel", "a photo of a tire")
    negative_prompts — ДОДАТКОВІ явні "не те" категорії, специфічні для
                        цього конкретного пошуку, ПОНАД DEFAULT_NEGATIVE_PROMPTS
                        (який підключається завжди автоматично)

    CLIP порівнює фото з усіма промптами разом і обирає найближчий —
    тому негативні приклади важливі, інакше він завжди "притягне" фото
    до найближчого позитивного лейбла навіть коли це щось зовсім інше.
    """

    def __init__(
        self,
        positive_prompts: list[str],
        negative_prompts: list[str] | None = None,
        threshold: float = 0.5,
        model_name: str = "ViT-B-32",
        pretrained: str = "laion2b_s34b_b79k",
    ):
        self.model, self.preprocess, self.tokenizer = _load_clip(model_name, pretrained)

        merged_negative = list(DEFAULT_NEGATIVE_PROMPTS)
        for prompt in negative_prompts or []:
            if prompt not in merged_negative:
                merged_negative.append(prompt)

        self.labels = positive_prompts + merged_negative
        self.n_positive = len(positive_prompts)
        self.threshold = threshold

        with torch.no_grad():
            tokens = self.tokenizer(self.labels)
            text_features = self.model.encode_text(tokens)
            self.text_features = text_features / text_features.norm(dim=-1, keepdim=True)

    def classify(self, path: str | Path) -> ClipVerdict:
        image = self.preprocess(Image.open(path)).unsqueeze(0)
        with torch.no_grad():
            image_features = self.model.encode_image(image)
            image_features = image_features / image_features.norm(dim=-1, keepdim=True)
            similarity = (100.0 * image_features @ self.text_features.T).softmax(dim=-1)

        best_idx = similarity.argmax().item()
        score = similarity[0, best_idx].item()
        is_positive = best_idx < self.n_positive
        # Раніше: passed = positive AND score>=threshold, інакше scheduler
        # трактував як reject. Слабкий positive (score 0.4) або фігурка,
        # яку CLIP плутає з "character card", відсікались як сміття —
        # false negative (напр. My Little Pony figure). Hard-reject лише
        # коли найкращий лейбл — негатив І впевненість висока.
        hard_reject = (not is_positive) and score >= self.threshold
        return ClipVerdict(
            label=self.labels[best_idx],
            score=score,
            is_positive=is_positive,
            hard_reject=hard_reject,
        )


def should_send_to_vision_model(path: str | Path, prefilter: PhotoPrefilter) -> bool:
    """True → фото варте vision-LLM (не явне сміття за CLIP)."""
    if not passes_basic_checks(path):
        return False
    return not prefilter.classify(path).hard_reject


if __name__ == "__main__":
    # Приклад — підставте свої лейбли замість цих.
    # DEFAULT_NEGATIVE_PROMPTS (картки з персонажами, скріншоти, людини,
    # логотипи, порожні фото) підключаються автоматично, тут задаємо лише
    # позитивні лейбли конкретного пошуку.
    prefilter = PhotoPrefilter(
        positive_prompts=[
            "a photo of a car wheel",
            "a photo of a tire",
        ],
    )

    verdict = prefilter.classify("example.jpg")
    print(f"label={verdict.label!r} score={verdict.score:.2f} passed={verdict.passed}")
    print("send to vision model:", should_send_to_vision_model("example.jpg", prefilter))
