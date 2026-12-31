import { atom, computed } from 'nanostores'
import type { ReactNode } from 'react'

export const $overlay = atom<ReactNode | null>(null)
/** Shared command palette (Ctrl+K) open state, independent of modal overlays. */
export const $commandPalette = atom<boolean>(false)
export const $isBlocked = computed([$overlay, $commandPalette], (overlay, paletteOpen) => overlay !== null || paletteOpen)

export function openOverlay(node: ReactNode): void {
  $overlay.set(node)
}

export function closeOverlay(): void {
  $overlay.set(null)
}

export function openCommandPalette(): void {
  $commandPalette.set(true)
}

export function closeCommandPalette(): void {
  $commandPalette.set(false)
}

export function toggleCommandPalette(): void {
  $commandPalette.set(!$commandPalette.get())
}
