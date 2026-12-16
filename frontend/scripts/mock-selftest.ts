/**
 * MOCK 引擎自检（开发工具，不参与构建产物）。
 * 用法：npm run selftest
 * 作用：在 Node 里直接跑一遍 src/mocks 的派生链，打印关键计数并做断言，
 * 便于在没有浏览器的环境里核对 mock 数据是否自洽（不代表后端结果）。
 */
import {
  DEFAULT_PARAMS,
  cloneParams,
  deriveAddOne,
  deriveForceSite,
  deriveNetwork,
  deriveOutage,
  deriveSimulation,
  deriveTaskSet,
  solveSiting,
} from '../src/mocks/derive';

function assert(cond: boolean, msg: string): void {
  if (!cond) {
    console.error(`ASSERT FAILED: ${msg}`);
    process.exitCode = 1;
  }
}

const t0 = Date.now();
const params = cloneParams(DEFAULT_PARAMS);
const bundle = deriveNetwork(params);
console.log(`network: ${bundle.network.candidates.length} 候选 / ${bundle.network.receivers.length} 接收点 / ${bundle.network.routes.length} 路径 / ${bundle.network.edges.length} 边 / ${Date.now() - t0} ms`);
console.log(`eligible edges: ${bundle.network.edges.filter((e) => e.eligible).length}`);
console.log(`no-receiver cells: ${bundle.cellReceiver.size - [...bundle.cellReceiver.values()].filter(Boolean).length}`);

const sol = solveSiting(bundle, 'milp', 2);
console.log(`milp K=2: ${sol.selected_sites.join(', ')} 覆盖 ${sol.coverage_metrics.covered_weight}/${sol.coverage_metrics.total_weight} 平均 ${sol.objective.weighted_mean_delivery_s}s`);

const taskSet = deriveTaskSet(bundle, params.ordersPer100ResidentsPerDay, params.seed);
console.log(`tasks: ${taskSet.tasks.length}`);

const sim = deriveSimulation(bundle, sol, taskSet, params.simulation);
console.log('metrics:', JSON.stringify(sim.metrics));

// 断言：任何 delivered 事件都不早于任务释放时间
let bad = 0;
for (const t of sim.task_states) {
  const ev = sim.events.find((e) => e.task_id === t.task_id && e.type === 'delivered');
  if (!ev) continue;
  if (ev.time_s < t.release_s) {
    bad++;
    if (bad <= 3) {
      console.error(`BAD delivered<release: ${t.task_id} release=${t.release_s} delivered=${ev.time_s} status=${t.status} site=${t.assigned_site}`);
      for (const e of sim.events.filter((x) => x.task_id === t.task_id)) {
        console.error(`   ev ${e.type} t=${e.time_s} drone=${e.drone_id} payload=${JSON.stringify(e.payload)}`);
      }
    }
  }
}
assert(bad === 0, `${bad} 个任务的 delivered 事件早于 release`);

// 断言：同一架无人机不同时执行两个任务（事件时间线不重叠）
const perDrone = new Map<string, Array<[number, number]>>();
for (const e of sim.events) {
  if (!e.drone_id) continue;
  if (e.type === 'takeoff') {
    const arr = perDrone.get(e.drone_id) ?? [];
    arr.push([e.time_s, -1]);
    perDrone.set(e.drone_id, arr);
  }
  if (e.type === 'turnaround_complete') {
    const arr = perDrone.get(e.drone_id) ?? [];
    arr.push([e.time_s, 1]);
    perDrone.set(e.drone_id, arr);
  }
}
for (const [drone, marks] of perDrone) {
  marks.sort((a, b) => a[0] - b[0]);
  let open = 0;
  for (const [, kind] of marks) {
    open += kind === -1 ? 1 : -1;
    assert(open <= 1, `无人机 ${drone} 出现重叠任务`);
  }
}

// 两种策略差异统计
const byOd = new Map<string, number[]>();
for (const r of bundle.network.routes) {
  const key = `${r.from_id}|${r.to_id}`;
  const arr = byOd.get(key) ?? [];
  arr.push(r.horizontal_m);
  byOd.set(key, arr);
}
let differing = 0;
for (const [, lens] of byOd) if (new Set(lens.map((x) => x.toFixed(3))).size > 1) differing++;
console.log(`OD 对：${byOd.size}，两种策略长度不同的 OD：${differing}`);

// 决策
const addOne = deriveAddOne(bundle, sol);
const force = deriveForceSite(bundle, sol, bundle.sites[0].site_id);
const outage = deriveOutage(bundle, sol, sol.selected_sites[0]);
console.log('add_one deltas:', JSON.stringify(addOne.deltas));
console.log('force deltas:', JSON.stringify(force.deltas));
console.log('outage deltas:', JSON.stringify(outage.deltas));

// 同一任务集两次仿真结果一致（可复现）
const sim2 = deriveSimulation(bundle, sol, taskSet, params.simulation);
assert(
  JSON.stringify(sim.events.map((e) => [e.time_s, e.type, e.task_id, e.drone_id])) ===
    JSON.stringify(sim2.events.map((e) => [e.time_s, e.type, e.task_id, e.drone_id])),
  '两次仿真事件不一致',
);

console.log(process.exitCode ? 'SELFTEST: FAILED' : 'SELFTEST: OK');
