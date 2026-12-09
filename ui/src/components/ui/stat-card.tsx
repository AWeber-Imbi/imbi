import { Sk } from './skeleton'

export interface StatCardProps {
  label: string
  /** Show a value-sized skeleton in place of the value. */
  loading?: boolean
  value: string
  valueColor?: string
}

/**
 * A single headline number above its label, in the flat card shell the
 * reports share. ``valueColor`` takes a CSS variable, never a raw hex.
 */
export function StatCard({ label, loading, value, valueColor }: StatCardProps) {
  return (
    <div className="border-tertiary bg-primary rounded-lg border p-[18px]">
      <div className="text-overline text-tertiary tracking-wide uppercase">
        {label}
      </div>
      {loading ? (
        <div aria-busy className="mt-2">
          <Sk h={28} w={64} />
        </div>
      ) : (
        <div
          className="mt-2 font-mono text-[28px] leading-none tabular-nums"
          style={{ color: valueColor ?? 'var(--text-color-primary)' }}
        >
          {value}
        </div>
      )}
    </div>
  )
}
