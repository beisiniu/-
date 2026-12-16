/**
 * 读取 src/mocks/fixtures/*.json（由 frontend/scripts/generate_fixtures.py 从 evidence/ 生成），
 * 并转换成冻结契约对象。夹具只包含真实取回的数据与研究探针实测值，不含任何“结果”。
 */
import type {
  BenchmarkResult,
  BenchmarkRoute,
  Building,
  CaseBundle,
  DemandCell,
  SourceManifest,
} from '../types/contract';
import { SCHEMA_VERSION } from '../types/contract';

import buildingsRaw from './fixtures/delft_buildings_display.json';
import cellsRaw from './fixtures/delft_demand_cells.json';
import probeRaw from './fixtures/delft_probe_result.json';
import pathCheckRaw from './fixtures/delft_path_check.json';
import secondaryRaw from './fixtures/delft_secondary_objective.json';
import weatherRaw from './fixtures/delft_weather.json';
import amazonRaw from './fixtures/amazon_integrity.json';
import sourcesRaw from './fixtures/delft_sources.json';

export const FIXTURE_NOTES = {
  buildings:
    '建筑轮廓为显示用简化（Douglas-Peucker 0.30 m），禁止用于障碍或安全检查；正式几何由后端案例包提供。',
  cells: '人口网格几何由 WGS84 经 PyProj 转 RD New；unknown 格保留 null，未补 0。',
  probe: '研究可行性探针实测值（evidence/delft_chain_result.json），不是生产结果，也不是放飞许可。',
};

export interface ProbeCandidate {
  id: string;
  building_id: string;
  x: number;
  y: number;
  roof_nap_m: number;
  parent_max_roof_nap_m: number;
  usable_geometry_area_m2: number;
  tilt_degrees: number;
}

export interface ProbeFixture {
  checked_on: string;
  scope: string;
  bbox_rd_m: number[];
  area_km2: number;
  pages_downloaded: number;
  api_initial_numberMatched: number;
  city_objects_in_pages: number;
  unique_buildings: number;
  flat_roof_geometry_candidates: number;
  population_cells: number;
  population_missing_cells: number;
  runtime_seconds_including_network: number;
  limitations: string[];
  algorithm_probe: {
    grid_step_m: number;
    cruise_nap_m: number;
    candidate_count: number;
    demand_count: number;
    positive_population_sum: number;
    finite_od_pairs: number;
    total_od_pairs: number;
    coverage_distance_threshold_m: number;
    max_sites: number;
    selected_candidate_ids: string[];
    covered_population_proxy: number;
    solver_status: number;
    mip_gap: number;
    route_comparison: {
      shortest_m: number;
      risk_weighted_m: number;
      shortest_xy: number[][];
      risk_xy: number[][];
      cruise_nap_m: number;
      risk_weight: number;
    };
    candidates: ProbeCandidate[];
  };
}

export interface PathCheckFixture {
  checked_on: string;
  checked_geometries: number;
  od_pairs_in_network: number;
  scope: string;
  checks: Array<{ path: string; horizontal_obstacle_intersection: boolean; length_matches: boolean }>;
}

export interface SecondaryObjectiveFixture {
  checked_on: string;
  scenario: string;
  results: Array<{ K: number; status: number; coverage: number; weighted_mean_path_m: number; selected_indices: number[] }>;
}

export interface WeatherFixture {
  latitude: number;
  longitude: number;
  elevation_m: number | null;
  hourly_units: Record<string, string>;
  hourly: {
    time: string[];
    temperature_2m: number[];
    precipitation: number[];
    wind_speed_10m: number[];
  };
}

export interface CellAux {
  cbs_missing_code_field_count: number;
  source_gap?: string;
}

export const BBOX_RD: number[] = probeRaw.bbox_rd_m;

export const PROBE = probeRaw as unknown as ProbeFixture;
export const PATH_CHECK = pathCheckRaw as unknown as PathCheckFixture;
export const SECONDARY_OBJECTIVE = secondaryRaw as unknown as SecondaryObjectiveFixture;
export const WEATHER = weatherRaw as unknown as WeatherFixture;
export const PROBE_CANDIDATES: ProbeCandidate[] = PROBE.algorithm_probe.candidates;

export const SOURCE_MANIFESTS: SourceManifest[] = (
  sourcesRaw as unknown as { manifests: SourceManifest[] }
).manifests;

/** 显示用建筑（已按列压缩存储，此处展开为契约对象）。 */
export const BUILDINGS: Building[] = (() => {
  const raw = buildingsRaw as unknown as {
    ids: string[];
    ground_nap_m: number[];
    roof_max_nap_m: number[];
    source_year: number[];
    rings: number[][][];
  };
  return raw.ids.map((id, i) => ({
    building_id: id,
    footprint_rd: { type: 'Polygon' as const, coordinates: [raw.rings[i]] },
    ground_nap_m: raw.ground_nap_m[i],
    roof_max_nap_m: raw.roof_max_nap_m[i],
    source_year: raw.source_year[i],
    quality_flags: [],
    source_feature_id: id,
  }));
})();

export const BUILDING_RINGS: number[][][] = (() => {
  const raw = buildingsRaw as unknown as { rings: number[][][] };
  return raw.rings;
})();

export const CELL_AUX: Record<string, CellAux> = {};

export const CELLS: DemandCell[] = (() => {
  const raw = cellsRaw as unknown as { cells: Array<DemandCell & { _aux?: CellAux }> };
  return raw.cells.map((c) => {
    if (c._aux) CELL_AUX[c.cell_id] = c._aux;
    const { _aux: _ignored, ...cell } = c;
    return cell as DemandCell;
  });
})();

export const SOURCE_GAP_CELL_IDS: string[] = (
  cellsRaw as unknown as { source_gap_cell_ids: string[] }
).source_gap_cell_ids;

export const CBS_FIELDS_ALWAYS_CODED_MISSING: string[] = (
  cellsRaw as unknown as { cbs_fields_always_coded_missing: string[] }
).cbs_fields_always_coded_missing;

export const CBS_FIELDS_EVER_CODED_MISSING: string[] = (
  cellsRaw as unknown as { cbs_fields_ever_coded_missing: string[] }
).cbs_fields_ever_coded_missing;

export const POPULATION_YEAR = (cellsRaw as unknown as { population_year: number }).population_year;

/** 案例包（mock）：字段取自真实夹具，质量摘要由夹具统计得到。 */
export const CASE_BUNDLE: CaseBundle = (() => {
  const buildingCount = BUILDINGS.length;
  const missingHeight = BUILDINGS.filter((b) => b.roof_max_nap_m === null).length;
  const unknownCells = CELLS.filter((c) => c.population_count === null).length;
  return {
    case_id: 'delft-500m-2026-12-14',
    schema_version: SCHEMA_VERSION,
    case_type: 'delft_urban',
    bbox_rd: BBOX_RD,
    source_manifests: SOURCE_MANIFESTS,
    quality_summary: {
      building_count: buildingCount,
      rejected_building_count: 0,
      roof_face_count: PROBE.flat_roof_geometry_candidates,
      site_candidate_count: PROBE_CANDIDATES.length,
      demand_cell_count: CELLS.length,
      unknown_population_cell_count: unknownCells,
      no_receiver_cell_count: 0,
      missing_height_count: missingHeight,
      duplicate_feature_count: 0,
      partial: false,
      warnings: [
        '屋顶面几何（RoofFace）未包含在本夹具中：evidence 只提供 16 个候选的数值属性，屋顶面多边形由后端 T04 产出。',
        '逐点拒绝原因未包含在本夹具中；被拒绝屋顶的说明由后端 T04 产出。',
        'CBS 源文件在样区内缺 1 个 100 m 格，按 unknown 保留（未补 0、未删除）。',
        '建筑轮廓为显示用简化几何，不得用于障碍或安全检查。',
      ],
    },
    capabilities: ['urban_routing', 'siting', 'simulation'],
    bundle_hash: `mock-bundle-${buildingCount}-${CELLS.length}`,
  };
})();

export const AMAZON_BENCHMARK: BenchmarkResult = (() => {
  const raw = amazonRaw as unknown as {
    checked_on: string;
    route_count: number;
    id_sets_equal: boolean;
    all_matrices_complete: boolean;
    all_sequences_complete: boolean;
    summary: Array<{
      station: string;
      date: string;
      stops: number;
      dropoffs: number;
      packages: number;
      matrix_complete: boolean;
      sequence_complete: boolean;
      package_example_fields: string[];
      sparse_time_windows: number;
    }>;
    source_files: Array<{ file: string; url: string; status: number; bytes: number; sha256: string }>;
    license_id: string;
  };
  const routes: BenchmarkRoute[] = raw.summary.map((s, i) => ({
    route_id: `RouteID_mock_${String(i + 1).padStart(2, '0')}`,
    station_code: s.station,
    date: s.date,
    stop_count: s.stops,
    package_count: s.packages,
    dropoff_count: s.dropoffs,
    matrix_shape: null,
    matrix_complete: s.matrix_complete,
    matrix_asymmetric_pairs: null,
    max_asymmetry_s: null,
    sequence_complete: s.sequence_complete,
    sparse_time_window_count: s.sparse_time_windows,
    nan_fields: [],
    observations: s.package_example_fields,
    mass_observed: false,
    errors: [],
    source_hash: raw.source_files[0]?.sha256 ?? 'unknown',
  }));
  return {
    case_id: 'amazon_almrrc13_v1',
    run_kind: 'benchmark',
    task: 'amazon_integrity',
    route_count: raw.route_count,
    total_packages: routes.reduce((a, r) => a + r.package_count, 0),
    total_stops: routes.reduce((a, r) => a + r.stop_count, 0),
    all_passed: raw.all_matrices_complete && raw.all_sequences_complete && raw.id_sets_equal,
    routes,
    license_id: raw.license_id,
    notes: [
      'MOCK 夹具：真实后端的 benchmark.json 含 matrix_shape / nan_fields / observations 等逐条字段。',
      '这是独立业务验证集：不是 Delft 订单，不移植坐标，不验证 Delft 三维安全。',
      '真实包裹重量未观测（mass_observed=false），不得据此宣称载重规则基于观测。',
    ],
    input_hash: `mock-bench-${raw.route_count}`,
    runtime_ms: 0,
  };
})();

export const AMAZON_SUMMARY_RAW = (
  amazonRaw as unknown as {
    summary: Array<{
      station: string;
      date: string;
      stops: number;
      dropoffs: number;
      packages: number;
      matrix_complete: boolean;
      sequence_complete: boolean;
      package_example_fields: string[];
      sparse_time_windows: number;
    }>;
  }
).summary;
