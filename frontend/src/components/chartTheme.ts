/**
 * ECharts 浅色主题：与界面设计令牌一致（浅色专业规划工作台）。
 * 纯本地常量，不引入任何在线资源。
 */
export const CHART = {
  primary: '#0F766E',
  info: '#2563EB',
  blue: '#2563EB',
  amber: '#B45309',
  orange: '#D97706',
  green: '#15803D',
  red: '#B91C1C',
  teal: '#0F766E',
  slate: '#56657A',
  muted: '#8A99AB',
  text: '#56657A',
  legend: '#14253A',
  axis: '#C9D3DE',
  split: 'rgba(86, 101, 122, 0.16)',
  grid: '#DEE6EE',
  tooltipBg: 'rgba(255, 255, 255, 0.98)',
  tooltipBorder: '#DEE6EE',
  barTrack: '#EEF2F6',
} as const;

/** ECharts tooltip 的公共外观（配合 trigger: 'axis' 使用）。 */
export const CHART_TOOLTIP = {
  backgroundColor: CHART.tooltipBg,
  borderColor: CHART.tooltipBorder,
  borderWidth: 1,
  textStyle: { color: '#14253A', fontSize: 12 } as const,
  extraCssText: 'border-radius:8px;box-shadow:0 8px 24px -10px rgba(20,37,58,.25);',
  axisPointer: {
    type: 'line' as const,
    lineStyle: { color: 'rgba(15, 118, 110, 0.45)', type: 'dashed' as const },
  },
};

/** 图例公共外观。 */
export const CHART_LEGEND = {
  top: 0,
  right: 4,
  icon: 'roundRect' as const,
  itemWidth: 12,
  itemHeight: 8,
  itemGap: 14,
  textStyle: { color: CHART.legend, fontSize: 12 } as const,
};

/** 轴样式公共片段。 */
export const CHART_AXIS = {
  axisLine: { lineStyle: { color: CHART.axis } },
  axisTick: { show: false },
  axisLabel: { color: CHART.text, fontSize: 12 },
  splitLine: { lineStyle: { color: CHART.split, type: 'dashed' as const } },
  nameTextStyle: { color: CHART.text, fontSize: 12 },
} as const;
