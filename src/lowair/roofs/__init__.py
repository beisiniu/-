"""roofs 模块：屋面提取、站点几何筛选与候选空间分层。"""

from .geometry import (
    INSET_M,
    MAX_TILT_DEG,
    MIN_USABLE_AREA_M2,
    NEAR_MAX_TOLERANCE_M,
)
from .service import (
    TARGET_LOD,
    extract_roof_faces,
    extract_roof_faces_with_report,
    reset_roof_area_hints,
    screen_sites,
    screen_sites_with_report,
    stratify_candidates,
    stratify_candidates_with_report,
)

__all__ = [
    "INSET_M",
    "MAX_TILT_DEG",
    "MIN_USABLE_AREA_M2",
    "NEAR_MAX_TOLERANCE_M",
    "TARGET_LOD",
    "extract_roof_faces",
    "extract_roof_faces_with_report",
    "reset_roof_area_hints",
    "screen_sites",
    "screen_sites_with_report",
    "stratify_candidates",
    "stratify_candidates_with_report",
]
