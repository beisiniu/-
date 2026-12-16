/**
 * MOCK 实验矩阵（压力测试工作台）。
 * 行结构与真实后端 experiment.json 一致：
 *   { experiment, variant_id, params, status, reason, metrics }
 * 未实现的变体以 status=failed + reason 明示，不伪造数值。
 */
import type {
  ExperimentNetworkSummary,
  ExperimentResult,
  ExperimentRow,
  ExperimentRunRequest,
  ExperimentSolutionSummary,
  Solution,
} from '../types/contract';
import {
  type MockParams,
  cloneParams,
  deriveNetwork,
  deriveOutage,
  deriveSimulation,
  deriveTaskSet,
  solveSiting,
} from './derive';

function solutionSummary(s: Solution): ExperimentSolutionSummary {
  return {
    solution_id: s.solution_id,
    algorithm: String(s.algorithm),
    selected_sites: [...s.selected_sites],
    assignment_count: s.assignments.length,
    objective: { ...s.objective },
    coverage_metrics: s.coverage_metrics,
    status: Number(s.status),
    solver_message: s.solver_message,
    mip_gap: s.mip_gap,
    dual_bound: s.dual_bound,
    runtime_ms: s.runtime_ms,
    stage_status: { ...s.stage_status },
    input_hash: s.input_hash,
  };
}

function networkSummary(net: ReturnType<typeof deriveNetwork>['network']): ExperimentNetworkSummary {
  const reasons: Record<string, number> = {};
  for (const e of net.edges) {
    if (!e.eligible) for (const c of e.reason_codes) reasons[c] = (reasons[c] ?? 0) + 1;
  }
  return {
    network_id: net.network_id,
    candidate_count: net.candidates.length,
    receiver_count: net.receivers.length,
    cell_count: net.cells.length,
    route_count: net.routes.length,
    edge_count: net.edges.length,
    eligible_edge_count: net.edges.filter((e) => e.eligible).length,
    ineligible_reason_counts: reasons,
    warnings: [...net.warnings],
    input_hash: net.input_hash,
    runtime_ms: net.runtime_ms,
  };
}

const unsupported = (experiment: string, variant: string): ExperimentRow => ({
  experiment,
  variant_id: variant,
  params: {},
  status: 'failed',
  reason: {
    code: 'UNSUPPORTED_CAPABILITY',
    message: 'MOCK 后端未实现该实验变体；真实后端由 POST /experiment-runs 计算。',
  },
  metrics: {},
});

export async function runMockExperiments(
  baseParams: MockParams,
  req: ExperimentRunRequest,
  onProgress?: (done: number, total: number, label: string) => void,
): Promise<ExperimentResult> {
  const k = baseParams.siting.k_max;
  const baseBundle = deriveNetwork(cloneParams(baseParams));
  const baseSolution = solveSiting(baseBundle, 'milp', k);
  const rows: ExperimentRow[] = [];
  const plan: Array<[string, string, Record<string, unknown>]> = [];

  for (const name of req.experiments) {
    if (name === 'k_budget') {
      for (const kv of req.k_values.length > 0 ? req.k_values : [1, 2, 3]) {
        plan.push([name, `k${kv}`, { k: kv }]);
      }
    } else if (name === 'siting_algorithms') {
      for (const a of ['random', 'greedy', 'milp']) plan.push([name, a, { algorithm: a }]);
    } else if (name === 'demand_multiplier') {
      for (const m of req.demand_multipliers.length > 0 ? req.demand_multipliers : [0.5, 1, 2]) {
        plan.push([name, `x${m}`, { multiplier: m }]);
      }
    } else if (name === 'weather_levels') {
      for (const w of req.wind_levels_mps.length > 0 ? req.wind_levels_mps : [5, 10, 15]) {
        plan.push([name, `wind${w}`, { wind_speed_mps: w }]);
      }
    } else if (name === 'site_outage') {
      plan.push([name, 'base', {}]);
    } else if (name === 'route_policies') {
      for (const p of ['shortest', 'low_exposure']) plan.push([name, p, { policy: p }]);
    } else {
      plan.push([name, 'unsupported', {}]);
    }
  }

  let done = 0;
  for (const [name, variant, params] of plan) {
    onProgress?.(done, plan.length, `${name}:${variant}`);
    await new Promise((r) => setTimeout(r, 0));
    done++;
    if (variant === 'unsupported') {
      rows.push(unsupported(name, variant));
      continue;
    }
    if (name === 'k_budget') {
      const sol = solveSiting(baseBundle, 'milp', Number(params.k));
      rows.push({ experiment: name, variant_id: variant, params, status: 'ok', reason: null, metrics: solutionSummary(sol) });
    } else if (name === 'siting_algorithms') {
      const sol = solveSiting(baseBundle, params.algorithm as 'random' | 'greedy' | 'milp', k);
      rows.push({ experiment: name, variant_id: variant, params, status: 'ok', reason: null, metrics: solutionSummary(sol) });
    } else if (name === 'demand_multiplier') {
      const p = cloneParams(baseParams);
      p.ordersPer100ResidentsPerDay = baseParams.ordersPer100ResidentsPerDay * Number(params.multiplier);
      const ts = deriveTaskSet(baseBundle, p.ordersPer100ResidentsPerDay, p.seed);
      const sim = deriveSimulation(baseBundle, baseSolution, ts, p.simulation);
      rows.push({
        experiment: name,
        variant_id: variant,
        params,
        status: 'ok',
        reason: null,
        metrics: {
          orders_per_100_residents_per_day: p.ordersPer100ResidentsPerDay,
          task_set_id: ts.task_set_id,
          task_count: ts.tasks.length,
          metrics: sim.metrics,
        },
      });
    } else if (name === 'weather_levels') {
      const p = cloneParams(baseParams);
      p.weather = { ...p.weather, wind_speed_mps: Number(params.wind_speed_mps), evidence_status: 'assumed' };
      const bundle = deriveNetwork(p);
      const sol = solveSiting(bundle, 'milp', k);
      rows.push({
        experiment: name,
        variant_id: variant,
        params,
        status: 'ok',
        reason: null,
        metrics: {
          wind_speed_mps: Number(params.wind_speed_mps),
          aircraft_max_wind_mps: p.aircraft.max_wind_mps,
          network: networkSummary(bundle.network),
          solution: solutionSummary(sol),
        },
      });
    } else if (name === 'route_policies') {
      const p = cloneParams(baseParams);
      p.route = { ...p.route, policy: params.policy as 'shortest' | 'low_exposure' };
      const bundle = deriveNetwork(p);
      const sol = solveSiting(bundle, 'milp', k);
      rows.push({
        experiment: name,
        variant_id: variant,
        params,
        status: 'ok',
        reason: null,
        metrics: { network: networkSummary(bundle.network), solution: solutionSummary(sol) },
      });
    } else if (name === 'site_outage') {
      const outages = baseSolution.selected_sites.map((siteId) => {
        const d = deriveOutage(baseBundle, baseSolution, siteId);
        return {
          site_id: siteId,
          decision_id: d.decision_id,
          deltas: { ...d.deltas },
          notes: [...d.notes],
        };
      });
      rows.push({
        experiment: name,
        variant_id: variant,
        params,
        status: 'ok',
        reason: null,
        metrics: { base_solution: solutionSummary(baseSolution), outages },
      });
    }
  }

  return {
    scenario_id: req.scenario_id,
    rows,
    row_count: rows.length,
    ok_count: rows.filter((r) => r.status === 'ok').length,
    failed_count: rows.filter((r) => r.status !== 'ok').length,
    base_k: k,
    base_network: networkSummary(baseBundle.network),
  };
}
