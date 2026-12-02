// @ts-nocheck

// ruleid: ui-color-must-use-a-token
const Hex = <span className="text-[#f0a009]">Pending</span>

// ruleid: ui-color-must-use-a-token
const Rgb = <div className={cn('rounded', active && 'bg-[rgba(0,0,0,0.6)]')} />

// ruleid: ui-color-must-use-a-token
const Inline = <div style={{ color: '#9aa1a9', fontSize: 12 }}>Total</div>

// ok: ui-color-must-use-a-token
const Token = <span className="text-danger bg-surface-primary">Failed</span>

// ok: ui-color-must-use-a-token
const TokenInRgb = <div className="bg-[rgb(var(--brand-rgb)/0.08)]" />

// ok: ui-color-must-use-a-token
const ArbitrarySize = <div className="w-[320px] text-[11px]" />

// ok: ui-color-must-use-a-token
const Dynamic = <div style={{ backgroundColor: series.color }} />

// ok: ui-color-must-use-a-token
// nosemgrep: ui-color-must-use-a-token -- Google brand color, no token
const Brand = { colorClass: 'bg-[#4285f4]' }
