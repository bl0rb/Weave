"""Building a PaddleOCR PP-StructureV3 pipeline for an OCR profile (P3-23).

The one place that knows how a profile becomes a pipeline, shared by the
conversion (app/services/paddle_service.py) and the model warm-up of the
OCR pod (app/workers/model_warmup.py). Building the pipeline is what
downloads the models into $HOME/.paddlex on first use and loads them.

Deliberately free of app.core: no settings, database or secrets are needed
to build a pipeline, so this module imports in any environment.
"""

from collections.abc import Mapping
from typing import Any


def key(profile: Mapping[str, str]) -> tuple[str, str, bool]:
    """What makes two profiles' pipelines the same: detection model,
    recognition model and whether tables are recognized."""
    return (
        profile['text_detection_model_name'],
        profile['text_recognition_model_name'],
        str(profile.get('use_table_recognition', 'false')).lower() == 'true',
    )


def build(profile: Mapping[str, str]) -> Any:
    """A PP-StructureV3 pipeline for `profile` (an entry of
    paddle_service._PADDLE_PROFILES with pipeline 'ppstructurev3'), on CPU
    with onnxruntime. Raises whatever PaddleOCR raises when it cannot load
    or download a model."""
    from paddleocr import PPStructureV3  # noqa: PLC0415 -- heavy, only where OCR runs

    text_detection, text_recognition, use_table_recognition = key(profile)
    return PPStructureV3(
        use_doc_orientation_classify=False,
        use_doc_unwarping=False,
        use_textline_orientation=False,
        use_formula_recognition=False,
        use_table_recognition=use_table_recognition,
        use_seal_recognition=False,
        use_chart_recognition=False,
        text_detection_model_name=text_detection,
        text_recognition_model_name=text_recognition,
        engine='onnxruntime',
        device='cpu',
    )
