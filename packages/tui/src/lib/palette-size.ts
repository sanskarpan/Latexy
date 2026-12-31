/**
 * Command palette geometry (#1096), following lazygit's popup proportions:
 *   width  = clamp(floor(4 * cols / 7), floor 80, max 90)  (never wider than terminal)
 *   height = at most 3/4 of the terminal rows
 *   centred in the terminal
 * Nested popups are offset by +2 columns / +1 row from the base popup.
 *
 * Kept pure so the geometry can be tested without a TTY.
 */
export const PALETTE_MIN_WIDTH = 80
export const PALETTE_MAX_WIDTH = 90
export const PALETTE_HEIGHT_RATIO = 3 / 4
export const NESTED_POPUP_OFFSET_X = 2
export const NESTED_POPUP_OFFSET_Y = 1

export interface PaletteGeometryOptions {
  /** Offset down/right for a popup spawned from another popup. */
  nested?: boolean
  /** Desired content height (rows); clamped to the 3/4-terminal ceiling. */
  contentRows?: number
}

export interface PaletteGeometry {
  width: number
  height: number
  maxHeight: number
  left: number
  top: number
  nested: boolean
}

function dimension(value: number | undefined, fallback: number): number {
  if (value == null || !Number.isFinite(value)) return fallback
  return Math.max(1, Math.floor(value))
}

export function measurePaletteGeometry(
  terminalCols: number | undefined = 80,
  terminalRows: number | undefined = 24,
  options: PaletteGeometryOptions = {},
): PaletteGeometry {
  const cols = dimension(terminalCols, 80)
  const rows = dimension(terminalRows, 24)

  const proportional = Math.floor((cols * 4) / 7)
  const preferred = Math.min(proportional, PALETTE_MAX_WIDTH)
  // Lazygit floors the popup at 80 columns, but never draw wider than the terminal.
  const width = Math.min(cols, Math.max(PALETTE_MIN_WIDTH, preferred))

  const maxHeight = Math.max(1, Math.floor(rows * PALETTE_HEIGHT_RATIO))
  const desiredHeight = options.contentRows == null ? maxHeight : dimension(options.contentRows, maxHeight)
  const height = Math.min(maxHeight, desiredHeight)

  const baseLeft = Math.max(0, Math.floor((cols - width) / 2))
  const baseTop = Math.max(0, Math.floor((rows - height) / 2))
  const nested = options.nested === true
  const maxLeft = Math.max(0, cols - width)
  const left = nested ? Math.min(maxLeft, baseLeft + NESTED_POPUP_OFFSET_X) : baseLeft
  const top = nested ? Math.max(0, baseTop + NESTED_POPUP_OFFSET_Y) : baseTop

  return { width, height, maxHeight, left, top, nested }
}
