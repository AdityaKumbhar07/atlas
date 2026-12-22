"""Project Atlas similarity & thumbnail engine (Milestone 1.6)."""

from master_py.similarity.level2 import (
    DEFAULT_PHASH_THRESHOLD,
    MAX_ASPECT_RATIO_DIFF,
    MIN_GRAYSCALE_STDDEV,
    MIN_IMAGE_BYTES,
    MIN_IMAGE_DIM,
    aspect_ratios_compatible,
    clear_pending_similarity_pairs,
    compute_file_phash,
    compute_grayscale_stddev,
    compute_pdf_text_hash,
    hamming_distance_hex,
    normalize_pdf_text,
    run_level2_similarity,
)
from master_py.similarity.thumbs import (
    DEFAULT_THUMB_SIZE,
    DEFAULT_THUMBS_DIR,
    generate_local_thumbnails,
    generate_thumbnail_for_blob,
    thumb_path_for_blob,
)

__all__ = [
    "DEFAULT_PHASH_THRESHOLD",
    "DEFAULT_THUMBS_DIR",
    "DEFAULT_THUMB_SIZE",
    "MAX_ASPECT_RATIO_DIFF",
    "MIN_GRAYSCALE_STDDEV",
    "MIN_IMAGE_BYTES",
    "MIN_IMAGE_DIM",
    "aspect_ratios_compatible",
    "clear_pending_similarity_pairs",
    "compute_file_phash",
    "compute_grayscale_stddev",
    "compute_pdf_text_hash",
    "generate_local_thumbnails",
    "generate_thumbnail_for_blob",
    "hamming_distance_hex",
    "normalize_pdf_text",
    "run_level2_similarity",
    "thumb_path_for_blob",
]
