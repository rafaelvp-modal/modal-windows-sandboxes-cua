const PATHS = {
  check: 'M3.5 8.5l3 3 6-7',
  cross: 'M4.5 4.5l7 7M11.5 4.5l-7 7',
  dash: 'M4.5 8h7',
  chevron: 'M6 4l4 4-4 4',
  up: 'M8 13V3.5M3.75 7.5L8 3.25l4.25 4.25',
  stop: 'M4.5 4.5h7v7h-7z',
  external: 'M6.5 3.5h-3v9h9v-3M9 3.5h3.5V7M12.5 3.5l-6 6',
  expand: 'M9.5 3h3.5v3.5M6.5 13H3V9.5M13 3L9.25 6.75M3 13l3.75-3.75',
  shrink: 'M13 6.5H9.5V3M3 9.5h3.5V13M9.5 6.5L13 3M6.5 9.5L3 13',
  monitor: 'M2.5 3.5h11v7.5h-11zM5.5 13.5h5',
} as const

export function Icon({ name, size = 16 }: { name: keyof typeof PATHS; size?: number }) {
  return (
    <svg className="icon" width={size} height={size} viewBox="0 0 16 16" aria-hidden="true">
      <path
        d={PATHS[name]}
        fill={name === 'stop' ? 'currentColor' : 'none'}
        stroke="currentColor"
        strokeWidth="1.5"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  )
}

/** Four window panes that light up in turn. */
export const Panes = () => (
  <span className="panes" aria-hidden="true">
    <i />
    <i />
    <i />
    <i />
  </span>
)

export const Spinner = () => <span className="spinner" aria-hidden="true" />
