/**
 * Minimal jsdom declaration for the axe-core regression test. The project only
 * uses the constructor, its window/document, and `window.eval` to inject axe.
 */
declare module 'jsdom' {
  export class JSDOM {
    constructor(html?: string, options?: {
      runScripts?: 'dangerously' | 'outside-only'
      pretendToBeVisual?: boolean
    })
    readonly window: Window & typeof globalThis
  }
}
