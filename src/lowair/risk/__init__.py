"""风险与暴露：人口代理、参考密度、两条路径策略的代价与暴露指标。

本包只依赖冻结契约与 shapely/numpy，不依赖 routing；routing 依赖本包。
"""

from .exposure import (
    CorridorPopulation,
    CorridorSample,
    build_exposure_metrics,
    corridor_geometry,
    corridor_population,
    length_weighted_density,
    sample_polyline,
)
from .policy import CostModel, build_cost_model
from .population import (
    POPULATION_FIELD,
    REF_MODE_DISABLED_ALL_ZERO,
    REF_MODE_NOT_EVALUATED,
    REF_MODE_P95,
    REF_MODE_P95_POSITIVE,
    UNKNOWN_AREA_TOLERANCE,
    PopulationReference,
    SourceCell,
    area_fraction,
    build_source_cells,
    is_population_unknown,
    length_fraction,
    normalized_density,
    polygonal_part,
    population_reference,
    rd_geometry_to_shapely,
    unknown_region_geometry,
)

__all__ = [
    "POPULATION_FIELD",
    "REF_MODE_DISABLED_ALL_ZERO",
    "REF_MODE_NOT_EVALUATED",
    "REF_MODE_P95",
    "REF_MODE_P95_POSITIVE",
    "UNKNOWN_AREA_TOLERANCE",
    "CorridorPopulation",
    "CorridorSample",
    "CostModel",
    "PopulationReference",
    "SourceCell",
    "area_fraction",
    "build_cost_model",
    "build_exposure_metrics",
    "build_source_cells",
    "corridor_geometry",
    "corridor_population",
    "is_population_unknown",
    "length_fraction",
    "length_weighted_density",
    "normalized_density",
    "polygonal_part",
    "population_reference",
    "rd_geometry_to_shapely",
    "sample_polyline",
    "unknown_region_geometry",
]
