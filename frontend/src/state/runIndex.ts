/** 对象 id → run_id 的本地索引（后端没有 object_id → run_id 的查询接口）。 */
const KEY = 'lowair.runIndex.v1';

type Index = Record<string, string>;

function read(): Index {
  try {
    const raw = localStorage.getItem(KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw) as unknown;
    return parsed && typeof parsed === 'object' ? (parsed as Index) : {};
  } catch {
    return {};
  }
}

export function rememberObjectRun(objectId: string | null | undefined, runId: string | null | undefined): void {
  if (!objectId || !runId) return;
  try {
    const index = read();
    if (index[objectId] === runId) return;
    index[objectId] = runId;
    const keys = Object.keys(index);
    if (keys.length > 500) {
      for (const k of keys.slice(0, keys.length - 500)) delete index[k];
    }
    localStorage.setItem(KEY, JSON.stringify(index));
  } catch {
    /* 本地存储不可用时静默降级：只影响历史链路恢复 */
  }
}

export function lookupObjectRun(objectId: string | null | undefined): string | null {
  if (!objectId) return null;
  const index = read();
  return index[objectId] ?? null;
}
