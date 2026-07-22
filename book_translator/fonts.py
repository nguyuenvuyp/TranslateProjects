from __future__ import annotations

import os
from pathlib import Path


def font_files() -> dict[str, Path]:
    """Resolve a Unicode and multilingual-capable font family on Windows or Linux."""
    configured = os.getenv("BOOK_FONT_DIR", "").strip()
    candidates = []
    if configured:
        directory = Path(configured)
        candidates.append({
            "regular": directory / "regular.ttf",
            "bold": directory / "bold.ttf",
            "italic": directory / "italic.ttf",
            "bold_italic": directory / "bold-italic.ttf",
        })
    candidates.extend([
        {
            "regular": Path(r"C:\Windows\Fonts\arial.ttf"),
            "bold": Path(r"C:\Windows\Fonts\arialbd.ttf"),
            "italic": Path(r"C:\Windows\Fonts\ariali.ttf"),
            "bold_italic": Path(r"C:\Windows\Fonts\arialbi.ttf"),
        },
        {
            "regular": Path(r"C:\Windows\Fonts\segoeui.ttf"),
            "bold": Path(r"C:\Windows\Fonts\segoeuib.ttf"),
            "italic": Path(r"C:\Windows\Fonts\segoeuii.ttf"),
            "bold_italic": Path(r"C:\Windows\Fonts\segoeuiz.ttf"),
        },
        {
            "regular": Path(r"C:\Windows\Fonts\msyh.ttc"),
            "bold": Path(r"C:\Windows\Fonts\msyhbd.ttc"),
            "italic": Path(r"C:\Windows\Fonts\msyhl.ttc"),
            "bold_italic": Path(r"C:\Windows\Fonts\msyhbd.ttc"),
        },
        {
            "regular": Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
            "bold": Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
            "italic": Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Oblique.ttf"),
            "bold_italic": Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-BoldOblique.ttf"),
        },
    ])
    for family in candidates:
        if family["regular"].exists():
            return {
                style: path if path.exists() else family["regular"]
                for style, path in family.items()
            }
    raise RuntimeError(
        "No Unicode-capable TrueType font was found. Install Arial/DejaVu Sans/Segoe UI/Microsoft YaHei "
        "or configure BOOK_FONT_DIR with regular.ttf, bold.ttf, italic.ttf and bold-italic.ttf."
    )
