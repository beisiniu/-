import { useEffect, useId, useRef, useState, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import { USE_MOCK } from '../config';
import { IconCheck, IconX } from './Icons';

export function MockBadge({ small = false, label }: { small?: boolean; label?: string }) {
  if (!USE_MOCK) return null;
  return (
    <span className={`mock-badge${small ? ' small' : ''}`} title="数据来自 src/mocks，未接后端">
      {label ?? 'MOCK 数据 · 未接后端'}
    </span>
  );
}

/** 状态标签：颜色 + 图标 + 文字，不只靠颜色；通过状态不一味绿色。 */
export type StatusTone = 'idle' | 'running' | 'done' | 'stale' | 'failed' | 'cancelled' | 'history' | 'warn' | 'info';

const STATUS_TEXT: Record<StatusTone, string> = {
  idle: '未开始',
  running: '进行中',
  done: '已完成',
  stale: '输入已改需重算',
  failed: '失败',
  cancelled: '已取消',
  history: '历史场景',
  warn: '注意',
  info: '信息',
};

export function StatusPill({
  tone,
  children,
  title,
}: {
  tone: StatusTone;
  children?: ReactNode;
  title?: string;
}) {
  return (
    <span className={`status-pill st-${tone}`} title={title}>
      <span className="st-ico" aria-hidden="true">
        {tone === 'running' ? <span className="spinner sm" /> : tone === 'done' ? <IconCheck size={12} /> : tone === 'failed' ? <IconX size={12} /> : <span className="st-dot" />}
      </span>
      {children ?? STATUS_TEXT[tone]}
    </span>
  );
}

export function Panel({
  title,
  right,
  children,
  icon,
  className = '',
  id,
}: {
  title?: ReactNode;
  right?: ReactNode;
  children: ReactNode;
  icon?: ReactNode;
  className?: string;
  id?: string;
}) {
  return (
    <section className={`panel ${className}`.trim()} id={id} aria-label={typeof title === 'string' ? title : undefined}>
      {title ? (
        <header className="panel-head">
          {icon ? (
            <span className="panel-ico" aria-hidden="true">
              {icon}
            </span>
          ) : null}
          <h3 className="panel-title" tabIndex={-1}>{title}</h3>
          <span className="flex-1" />
          {right ? <span className="panel-right">{right}</span> : null}
        </header>
      ) : null}
      <div className="panel-body">{children}</div>
    </section>
  );
}

export function SubSection({ title, right, children, className = '' }: { title: ReactNode; right?: ReactNode; children: ReactNode; className?: string }) {
  return (
    <section className={`sub-section ${className}`.trim()}>
      <div className="sub-head">
        <h4>{title}</h4>
        <span className="flex-1" />
        {right}
      </div>
      {children}
    </section>
  );
}

export function Stat({
  label,
  value,
  unit,
  sub,
  tone,
  title,
}: {
  label: string;
  value: ReactNode;
  unit?: string;
  sub?: ReactNode;
  tone?: 'default' | 'primary' | 'info' | 'ok' | 'warn' | 'bad';
  title?: string;
}) {
  return (
    <div className={`stat${tone && tone !== 'default' ? ` stat-${tone}` : ''}`} title={title}>
      <div className="stat-label">{label}</div>
      <div className="stat-value">
        {value}
        {unit ? <span className="stat-unit">{unit}</span> : null}
      </div>
      {sub !== undefined && sub !== null && sub !== '' ? <div className="stat-sub">{sub}</div> : null}
    </div>
  );
}

export function StatGrid({ children, cols, className = '' }: { children: ReactNode; cols?: number; className?: string }) {
  return (
    <div
      className={`stat-grid ${className}`.trim()}
      style={cols ? { gridTemplateColumns: `repeat(${cols}, minmax(0, 1fr))` } : undefined}
    >
      {children}
    </div>
  );
}

/** 受控横向滚动容器（窄屏表格在其内部滚动，不让整个页面横向溢出）。 */
export function TableWrap({
  children,
  maxHeight,
  className = '',
}: {
  children: ReactNode;
  maxHeight?: number | string;
  className?: string;
}) {
  return (
    <div
      className={`table-wrap ${className}`.trim()}
      style={maxHeight !== undefined ? { maxHeight } : undefined}
      tabIndex={-1}
    >
      {children}
    </div>
  );
}

export function EmptyState({ icon, children, hint }: { icon?: ReactNode; children: ReactNode; hint?: ReactNode }) {
  return (
    <div className="empty">
      {icon ? (
        <span className="empty-ico" aria-hidden="true">
          {icon}
        </span>
      ) : null}
      <div className="empty-text">
        <div>{children}</div>
        {hint ? <div className="empty-hint">{hint}</div> : null}
      </div>
    </div>
  );
}

export function Notice({
  tone = 'info',
  title,
  children,
}: {
  tone?: 'info' | 'ok' | 'warn' | 'bad' | 'neutral';
  title?: ReactNode;
  children?: ReactNode;
}) {
  return (
    <div className={`notice notice-${tone}`} role={tone === 'bad' ? 'alert' : undefined}>
      {title ? <div className="notice-title">{title}</div> : null}
      {children ? <div className="notice-body">{children}</div> : null}
    </div>
  );
}

export function EvidenceTag({ status, note }: { status: string; note?: string }) {
  return (
    <span className={`tag evidence-${status}`} title={note ?? status}>
      {status}
      {note ? ` · ${note}` : ''}
    </span>
  );
}

// ---------------------------------------------------------------- 表单控件（真正关联 label）

interface FieldShellProps {
  id: string;
  label: string;
  unit?: string;
  hint?: string;
  range?: string;
  children: ReactNode;
}

function FieldShell({ id, label, unit, hint, range, children }: FieldShellProps) {
  return (
    <div className="field">
      <label htmlFor={id} className="field-label">
        <span>{label}</span>
        {unit ? <span className="field-unit">{unit}</span> : null}
        {range ? <span className="field-range">{range}</span> : null}
      </label>
      {children}
      {hint ? <div className="field-hint">{hint}</div> : null}
    </div>
  );
}

export function NumberField({
  label,
  value,
  onChange,
  step = 1,
  min,
  max,
  unit,
  hint,
  disabled,
  title,
}: {
  label: string;
  value: number;
  onChange: (v: number) => void;
  step?: number;
  min?: number;
  max?: number;
  unit?: string;
  hint?: string;
  disabled?: boolean;
  title?: string;
}) {
  const id = useId();
  const range = min !== undefined || max !== undefined ? `${min ?? '—'}–${max ?? '—'}` : undefined;
  return (
    <FieldShell id={id} label={label} unit={unit} hint={hint} range={range}>
      <input
        id={id}
        type="number"
        inputMode="decimal"
        value={Number.isFinite(value) ? value : ''}
        step={step}
        min={min}
        max={max}
        disabled={disabled}
        title={title}
        onChange={(e) => {
          const v = Number(e.target.value);
          if (Number.isFinite(v)) onChange(v);
        }}
      />
    </FieldShell>
  );
}

export function SelectField({
  label,
  value,
  onChange,
  options,
  unit,
  hint,
  disabled,
  title,
}: {
  label: string;
  value: string;
  onChange: (v: string) => void;
  options: Array<{ value: string; label: string; disabled?: boolean }>;
  unit?: string;
  hint?: string;
  disabled?: boolean;
  title?: string;
}) {
  const id = useId();
  return (
    <FieldShell id={id} label={label} unit={unit} hint={hint}>
      <select id={id} value={value} disabled={disabled} title={title} onChange={(e) => onChange(e.target.value)}>
        {options.map((o) => (
          <option key={o.value} value={o.value} disabled={o.disabled}>
            {o.label}
          </option>
        ))}
      </select>
    </FieldShell>
  );
}

export function CheckField({
  label,
  checked,
  onChange,
  hint,
  disabled,
}: {
  label: ReactNode;
  checked: boolean;
  onChange: (v: boolean) => void;
  hint?: string;
  disabled?: boolean;
}) {
  const id = useId();
  return (
    <div className="check-field">
      <label htmlFor={id} className="check-line">
        <input id={id} type="checkbox" checked={checked} disabled={disabled} onChange={(e) => onChange(e.target.checked)} />
        <span>{label}</span>
      </label>
      {hint ? <div className="field-hint">{hint}</div> : null}
    </div>
  );
}

// ---------------------------------------------------------------- 紧凑分段切换

export function SegTabs<T extends string>({
  value,
  onChange,
  items,
  ariaLabel,
  className = '',
}: {
  value: T;
  onChange: (v: T) => void;
  items: Array<{ value: T; label: ReactNode; badge?: ReactNode; title?: string }>;
  ariaLabel: string;
  className?: string;
}) {
  return (
    <div className={`seg-tabs ${className}`.trim()} role="tablist" aria-label={ariaLabel}>
      {items.map((it) => (
        <button
          key={it.value}
          type="button"
          role="tab"
          aria-selected={value === it.value}
          className={`seg-tab${value === it.value ? ' active' : ''}`}
          title={it.title}
          onClick={() => onChange(it.value)}
        >
          {it.label}
          {it.badge !== undefined && it.badge !== null ? <span className="seg-badge">{it.badge}</span> : null}
        </button>
      ))}
    </div>
  );
}

// ---------------------------------------------------------------- 复制按钮

export function CopyButton({ text, label = '复制 ID' }: { text: string; label?: string }) {
  const [done, setDone] = useState(false);
  return (
    <button
      type="button"
      className="btn-ghost sm"
      onClick={() => {
        void (async () => {
          try {
            await navigator.clipboard.writeText(text);
          } catch {
            /* 剪贴板不可用（非安全上下文等）时仍给出提示 */
          }
          setDone(true);
          window.setTimeout(() => setDone(false), 1500);
        })();
      }}
      aria-label={`${label} ${text}`}
      title={text}
    >
      {done ? '已复制' : label}
    </button>
  );
}

// ---------------------------------------------------------------- 抽屉（关闭按钮 / Esc / 焦点管理 / 返回原控件）

export function Drawer({
  open,
  title,
  onClose,
  children,
  width = 420,
  className = '',
}: {
  open: boolean;
  title: ReactNode;
  onClose: () => void;
  children: ReactNode;
  width?: number;
  className?: string;
}) {
  const panelRef = useRef<HTMLDivElement | null>(null);
  const prevFocus = useRef<HTMLElement | null>(null);
  const closeRef = useRef(onClose);
  closeRef.current = onClose;

  useEffect(() => {
    if (!open) return;
    prevFocus.current = (document.activeElement as HTMLElement | null) ?? null;
    const timer = window.setTimeout(() => {
      const el = panelRef.current;
      if (!el) return;
      const auto = el.querySelector<HTMLElement>('[data-autofocus]');
      const first = el.querySelector<HTMLElement>(
        'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
      );
      (auto ?? first ?? el).focus();
    }, 30);
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        e.stopPropagation();
        closeRef.current();
        return;
      }
      if (e.key === 'Tab') {
        const el = panelRef.current;
        if (!el) return;
        const items = Array.from(
          el.querySelectorAll<HTMLElement>(
            'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
          ),
        ).filter((n) => n.offsetParent !== null);
        if (items.length === 0) {
          e.preventDefault();
          return;
        }
        const first = items[0];
        const last = items[items.length - 1];
        if (e.shiftKey && (document.activeElement === first || document.activeElement === el)) {
          e.preventDefault();
          last.focus();
        } else if (!e.shiftKey && document.activeElement === last) {
          e.preventDefault();
          first.focus();
        }
      }
    };
    document.addEventListener('keydown', onKey, true);
    return () => {
      document.removeEventListener('keydown', onKey, true);
      window.clearTimeout(timer);
      const pf = prevFocus.current;
      if (pf && typeof pf.focus === 'function' && document.body.contains(pf)) {
        window.setTimeout(() => pf.focus(), 0);
      }
    };
  }, [open]);

  if (!open) return null;
  return createPortal(
    <div className="drawer-layer">
      <div className="drawer-backdrop" onClick={onClose} aria-hidden="true" />
      <aside
        className={`drawer ${className}`.trim()}
        role="dialog"
        aria-modal="true"
        aria-label={typeof title === 'string' ? title : '抽屉'}
        ref={panelRef}
        tabIndex={-1}
        style={{ width: `min(${width}px, 100vw)` }}
      >
        <header className="drawer-head">
          <h2>{title}</h2>
          <button type="button" className="icon-btn" onClick={onClose} aria-label="关闭抽屉" data-autofocus>
            <IconX size={16} />
          </button>
        </header>
        <div className="drawer-body">{children}</div>
      </aside>
    </div>,
    document.body,
  );
}

// ---------------------------------------------------------------- 键值列表

export function KV({ items }: { items: Array<[ReactNode, ReactNode] | [ReactNode, ReactNode, ReactNode] | null | false | undefined> }) {
  return (
    <dl className="kv">
      {items.filter(Boolean).map((it, i) => {
        const [k, v, extra] = it as [ReactNode, ReactNode, ReactNode?];
        return (
          <div className="kv-row" key={i}>
            <dt>{k}</dt>
            <dd>
              {v}
              {extra ? <> {extra}</> : null}
            </dd>
          </div>
        );
      })}
    </dl>
  );
}
