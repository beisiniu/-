/**
 * MOCK 模式下才提供的“真实研究证据”侧栏数据。
 * 全部来自 evidence/ 下的实测产物，不是 mock 派生值；真实后端接入后这些卡片不再显示。
 */
import {
  PATH_CHECK,
  PROBE,
  SECONDARY_OBJECTIVE,
  SOURCE_GAP_CELL_IDS,
  CBS_FIELDS_ALWAYS_CODED_MISSING,
  CBS_FIELDS_EVER_CODED_MISSING,
  CELL_AUX,
  FIXTURE_NOTES,
  type CellAux,
} from './fixtures';
import { probeRouteEvidence } from './derive';

export interface MockEvidence {
  probe: typeof PROBE;
  pathCheck: typeof PATH_CHECK;
  secondaryObjective: typeof SECONDARY_OBJECTIVE;
  sourceGapCellIds: string[];
  cbsFieldsAlwaysCodedMissing: string[];
  cbsFieldsEverCodedMissing: string[];
  cellAux: Record<string, CellAux>;
  fixtureNotes: typeof FIXTURE_NOTES;
  probeRoute: ReturnType<typeof probeRouteEvidence>;
}

export function buildMockEvidence(): MockEvidence {
  return {
    probe: PROBE,
    pathCheck: PATH_CHECK,
    secondaryObjective: SECONDARY_OBJECTIVE,
    sourceGapCellIds: SOURCE_GAP_CELL_IDS,
    cbsFieldsAlwaysCodedMissing: CBS_FIELDS_ALWAYS_CODED_MISSING,
    cbsFieldsEverCodedMissing: CBS_FIELDS_EVER_CODED_MISSING,
    cellAux: CELL_AUX,
    fixtureNotes: FIXTURE_NOTES,
    probeRoute: probeRouteEvidence(),
  };
}
