/**
 * Shared shell contract (#1096).
 *
 * Every layout receives the same dispatcher, so slash commands, the prompt,
 * slash suggestions and job/transcript streaming flow through the same stores
 * and AppShell router regardless of which shell is selected.
 */
export interface ShellProps {
  /** Route an input line through the shared slash command dispatcher. */
  dispatch: (input: string) => void
}
