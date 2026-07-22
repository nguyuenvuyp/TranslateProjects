from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
from PIL import Image
from rapidocr import RapidOCR


def main() -> None:
    if len(sys.argv) != 3:
        raise SystemExit("usage: python -m book_translator.ocr_worker <image> <output>")
    image_path, output_path = Path(sys.argv[1]), Path(sys.argv[2])
    with Image.open(image_path) as image:
        result = RapidOCR()(np.asarray(image.convert("RGB")))
    texts = [] if result.txts is None else list(result.txts)
    boxes = [] if result.boxes is None else list(result.boxes)
    scores = [] if result.scores is None else list(result.scores)
    payload = {
        "full_text": "\n".join(texts).strip(),
        "lines": [
            {
                "text": text,
                "score": float(score),
                "box": [[float(value) for value in point] for point in box],
            }
            for text, box, score in zip(texts, boxes, scores)
        ],
    }
    if output_path.suffix.lower() == ".json":
        output = json.dumps(payload, ensure_ascii=False)
    else:
        # Backward compatibility for the older flat-text OCR cache.
        output = payload["full_text"]
    output_path.write_text(output, encoding="utf-8")


if __name__ == "__main__":
    main()
