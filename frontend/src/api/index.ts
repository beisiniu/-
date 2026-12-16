import { USE_MOCK } from '../config';
import type { Backend } from './backend';
import { createHttpBackend } from './client';
import { createMockBackend } from '../mocks';

let instance: Backend | null = null;

/** 单一数据源开关：VITE_USE_MOCK=true → mock；false → 真实 /api/v1。 */
export function getBackend(): Backend {
  if (instance) return instance;
  instance = USE_MOCK ? createMockBackend() : createHttpBackend();
  return instance;
}

export type { Backend } from './backend';
export { ApiError } from './client';
