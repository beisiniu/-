/**
 * 内联 SVG 图标集（无在线图标 CDN）。
 * 所有图标 aria-hidden 且不含任何文字节点，因此放进按钮不会改变 textContent。
 */
import type { ReactNode, SVGProps } from 'react';

export interface IconProps extends Omit<SVGProps<SVGSVGElement>, 'children'> {
  size?: number;
}

function Icon({ size = 16, children, ...rest }: IconProps & { children: ReactNode }) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.7}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
      {...rest}
    >
      {children}
    </svg>
  );
}

/** 品牌标记：深色圆角方块 + 青蓝渐变航线与端点。 */
export function BrandMark({ size = 34 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 40 40" aria-hidden="true" focusable="false">
      <defs>
        <linearGradient id="loft-brand-grad" x1="0" y1="0" x2="1" y2="1">
          <stop offset="0" stopColor="#7df2e3" />
          <stop offset="0.5" stopColor="#38d6c3" />
          <stop offset="1" stopColor="#5b9dff" />
        </linearGradient>
      </defs>
      <rect x="1" y="1" width="38" height="38" rx="11" fill="#0b1524" stroke="rgba(125,242,227,0.45)" strokeWidth="1" />
      <path d="M8 31 C 14 24, 17 27, 22 20 S 30 12, 32 9" fill="none" stroke="url(#loft-brand-grad)" strokeWidth="2.4" strokeLinecap="round" />
      <path d="M9 12 h9 M9 17 h5" stroke="rgba(146,170,208,0.38)" strokeWidth="1.6" strokeLinecap="round" />
      <circle cx="8" cy="31" r="2.8" fill="#0b1524" stroke="#7df2e3" strokeWidth="2" />
      <circle cx="32" cy="9" r="3.2" fill="#7df2e3" />
      <circle cx="32" cy="9" r="6" fill="none" stroke="rgba(125,242,227,0.28)" strokeWidth="1" />
    </svg>
  );
}

export function IconDatabase(p: IconProps) {
  return (
    <Icon {...p}>
      <ellipse cx="12" cy="5.5" rx="7" ry="2.7" />
      <path d="M5 5.5v6.2c0 1.5 3.13 2.7 7 2.7s7-1.2 7-2.7V5.5" />
      <path d="M5 11.7v6.2c0 1.5 3.13 2.7 7 2.7s7-1.2 7-2.7v-6.2" />
    </Icon>
  );
}

export function IconSliders(p: IconProps) {
  return (
    <Icon {...p}>
      <path d="M4 7h9M19 7h1M4 17h1M11 17h9" />
      <circle cx="16" cy="7" r="2.4" />
      <circle cx="8" cy="17" r="2.4" />
    </Icon>
  );
}

export function IconLayers(p: IconProps) {
  return (
    <Icon {...p}>
      <path d="M12 3 3 7.8l9 4.8 9-4.8L12 3Z" />
      <path d="m3 12.2 9 4.8 9-4.8" />
      <path d="m3 16.4 9 4.8 9-4.8" />
    </Icon>
  );
}

export function IconMap(p: IconProps) {
  return (
    <Icon {...p}>
      <path d="M9 4 3 6.2v13.6L9 17.6l6 2.2 6-2.2V4l-6 2.2L9 4Z" />
      <path d="M9 4v13.6M15 6.2v13.6" />
    </Icon>
  );
}

export function IconRoute(p: IconProps) {
  return (
    <Icon {...p}>
      <circle cx="5.5" cy="18.5" r="2.3" />
      <circle cx="18.5" cy="5.5" r="2.3" />
      <path d="M7.8 18.5h4.4a3.4 3.4 0 0 0 0-6.8h-1a3.2 3.2 0 0 1 0-6.2h5.1" />
    </Icon>
  );
}

export function IconFlask(p: IconProps) {
  return (
    <Icon {...p}>
      <path d="M9 3h6M10 3v6.2l-4.9 8.6A2 2 0 0 0 6.8 21h10.4a2 2 0 0 0 1.7-3.2L14 9.2V3" />
      <path d="M7.4 15.2h9.2" />
    </Icon>
  );
}

export function IconPlay(p: IconProps) {
  return (
    <Icon {...p}>
      <path d="M7.5 5.4v13.2L18.6 12 7.5 5.4Z" />
    </Icon>
  );
}

export function IconPause(p: IconProps) {
  return (
    <Icon {...p}>
      <path d="M8.5 5.5v13M15.5 5.5v13" />
    </Icon>
  );
}

export function IconRewind(p: IconProps) {
  return (
    <Icon {...p}>
      <path d="M5 5.5v13" />
      <path d="M19 6.4 10 12l9 5.6V6.4Z" />
    </Icon>
  );
}

export function IconRefresh(p: IconProps) {
  return (
    <Icon {...p}>
      <path d="M19.5 11.2A7.7 7.7 0 0 0 5.6 8.3M4.5 4.5v3.9h3.9" />
      <path d="M4.5 12.8a7.7 7.7 0 0 0 13.9 2.9M19.5 19.5v-3.9h-3.9" />
    </Icon>
  );
}

export function IconDownload(p: IconProps) {
  return (
    <Icon {...p}>
      <path d="M12 4v11M7.6 11.4 12 15.8l4.4-4.4" />
      <path d="M4.5 19.5h15" />
    </Icon>
  );
}

export function IconShield(p: IconProps) {
  return (
    <Icon {...p}>
      <path d="M12 3 5 5.9v5.3c0 4.4 3 8.3 7 10 4-1.7 7-5.6 7-10V5.9L12 3Z" />
      <path d="m9 11.9 2.2 2.2 4-4.2" />
    </Icon>
  );
}

export function IconTarget(p: IconProps) {
  return (
    <Icon {...p}>
      <circle cx="12" cy="12" r="7.4" />
      <circle cx="12" cy="12" r="2.4" />
      <path d="M12 2.2v3M12 18.8v3M2.2 12h3M18.8 12h3" />
    </Icon>
  );
}

export function IconInfo(p: IconProps) {
  return (
    <Icon {...p}>
      <circle cx="12" cy="12" r="9" />
      <path d="M12 11v5.4M12 7.5h.01" />
    </Icon>
  );
}

export function IconAlert(p: IconProps) {
  return (
    <Icon {...p}>
      <path d="M12 3.6 3.2 19.6h17.6L12 3.6Z" />
      <path d="M12 10v2.6M12 16.2h.01" />
    </Icon>
  );
}

export function IconCheck(p: IconProps) {
  return (
    <Icon {...p}>
      <path d="m5 12.6 4.4 4.4L19 7.4" />
    </Icon>
  );
}

export function IconX(p: IconProps) {
  return (
    <Icon {...p}>
      <path d="M6 6l12 12M18 6 6 18" />
    </Icon>
  );
}

export function IconClock(p: IconProps) {
  return (
    <Icon {...p}>
      <circle cx="12" cy="12" r="9" />
      <path d="M12 7v5.2l3.4 2" />
    </Icon>
  );
}

export function IconActivity(p: IconProps) {
  return (
    <Icon {...p}>
      <path d="M3 12h4l3-7 4 14 3-7h4" />
    </Icon>
  );
}

export function IconCpu(p: IconProps) {
  return (
    <Icon {...p}>
      <rect x="6" y="6" width="12" height="12" rx="2.6" />
      <rect x="10" y="10" width="4" height="4" rx="1" fill="currentColor" stroke="none" />
      <path d="M9.2 3v3M14.8 3v3M9.2 18v3M14.8 18v3M3 9.2h3M3 14.8h3M18 9.2h3M18 14.8h3" />
    </Icon>
  );
}

export function IconFile(p: IconProps) {
  return (
    <Icon {...p}>
      <path d="M7 3h7l5 5v13H7V3Z" />
      <path d="M14 3v5h5M10 13h6M10 17h6" />
    </Icon>
  );
}

export function IconPackage(p: IconProps) {
  return (
    <Icon {...p}>
      <path d="M12 3 4 7v10l8 4 8-4V7l-8-4Z" />
      <path d="M4 7l8 4 8-4M12 11v10M8 5l8 4" />
    </Icon>
  );
}

export function IconHistory(p: IconProps) {
  return (
    <Icon {...p}>
      <path d="M4 12a8 8 0 1 0 2.3-5.6L4 8.6" />
      <path d="M4 4.2v4.4h4.4M12 8v4.2l3 1.8" />
    </Icon>
  );
}

export function IconGrid(p: IconProps) {
  return (
    <Icon {...p}>
      <rect x="4" y="4" width="7" height="7" rx="1.6" />
      <rect x="13" y="4" width="7" height="7" rx="1.6" />
      <rect x="4" y="13" width="7" height="7" rx="1.6" />
      <rect x="13" y="13" width="7" height="7" rx="1.6" />
    </Icon>
  );
}

export function IconBuilding(p: IconProps) {
  return (
    <Icon {...p}>
      <path d="M3.5 21h17M6 21V5.4L12 3v18M12 21V9.4l6-2V21" />
      <path d="M8.6 8.6h.01M8.6 12h.01M8.6 15.4h.01M14.6 11.6h.01M14.6 15h.01" />
    </Icon>
  );
}

export function IconUsers(p: IconProps) {
  return (
    <Icon {...p}>
      <circle cx="9" cy="8" r="3.2" />
      <path d="M3 20c0-3.3 2.7-6 6-6s6 2.7 6 6" />
      <path d="M16 5.1a3.2 3.2 0 0 1 0 5.8M17.6 14.4c2 .9 3.4 3 3.4 5.6" />
    </Icon>
  );
}

export function IconList(p: IconProps) {
  return (
    <Icon {...p}>
      <path d="M8.5 6H20M8.5 12H20M8.5 18H20M4.2 6h.01M4.2 12h.01M4.2 18h.01" />
    </Icon>
  );
}

export function IconChart(p: IconProps) {
  return (
    <Icon {...p}>
      <path d="M4 4v16h16" />
      <path d="M8.5 16v-4.5M12.5 16V8M16.5 16v-6.5" />
    </Icon>
  );
}

export function IconBan(p: IconProps) {
  return (
    <Icon {...p}>
      <circle cx="12" cy="12" r="9" />
      <path d="m5.7 5.7 12.6 12.6" />
    </Icon>
  );
}

export function IconCompass(p: IconProps) {
  return (
    <Icon {...p}>
      <circle cx="12" cy="12" r="9" />
      <path d="m15.6 8.4-2 5.2-5.2 2 2-5.2 5.2-2Z" />
    </Icon>
  );
}

export function IconZap(p: IconProps) {
  return (
    <Icon {...p}>
      <path d="M13 3 5 13.6h6L10 21l8-10.6h-6L13 3Z" />
    </Icon>
  );
}

export function IconArrowRight(p: IconProps) {
  return (
    <Icon {...p}>
      <path d="M4.5 12h15M13.5 6l6 6-6 6" />
    </Icon>
  );
}

export function IconArrowUpRight(p: IconProps) {
  return (
    <Icon {...p}>
      <path d="M7 17 17 7M8.5 7H17v8.5" />
    </Icon>
  );
}
