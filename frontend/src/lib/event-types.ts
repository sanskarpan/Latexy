/**
 * Typed event definitions for the Latexy event-driven architecture.
 * Shared between WebSocket messages and the useJobStream hook.
 */

export type EventType =
  | 'job.queued'
  | 'job.started'
  | 'job.progress'
  | 'job.completed'
  | 'job.failed'
  | 'job.cancelled'
  | 'job.retrying'
  | 'job.pdf_extracted'
  | 'artifact.ready'
  | 'context.ready'
  | 'section.ready'
  | 'patch.ready'
  | 'review.ready'
  | 'llm.token'
  | 'llm.complete'
  | 'log.line'
  | 'ats.deep_complete'
  | 'sys.heartbeat'
  | 'document.convert_complete'

export interface BaseEvent {
  event_id: string
  job_id: string
  timestamp: number
  sequence: number
  type: EventType
}

/** Preview readiness does not accept an AI proposal or complete a job. */
export interface RenderArtifact {
  artifact_id: string
  source_sha256: string
  content_revision?: number | null
  document_id?: string | null
  branch: 'draft' | 'candidate'
  owner_epoch: number
  compiler: string
  settings_sha256: string
  pdf_sha256: string
  pdf_size: number
  page_count: number
  preview_url: string
  geometry_url?: string | null
}

export interface ArtifactReadyEvent extends BaseEvent, RenderArtifact { type: 'artifact.ready' }

export interface SemanticReadyEvent extends BaseEvent {
  type: 'context.ready' | 'section.ready' | 'patch.ready' | 'review.ready'
  run_id: string; document_id: string; content_revision: number; source_sha256: string; branch: 'candidate'
  patch?: import('./resume-engine-types').SemanticPatch; provisional?: boolean
  final_patch_ids?: string[]; rejected_patch_ids?: string[]; warnings?: string[]; missing_evidence?: string[]
}

// ------------------------------------------------------------------ //
//  Job Lifecycle Events                                               //
// ------------------------------------------------------------------ //

export interface JobQueuedEvent extends BaseEvent {
  type: 'job.queued'
  job_type: string
  user_id: string | null
  estimated_seconds: number
}

export interface JobStartedEvent extends BaseEvent {
  type: 'job.started'
  worker_id: string
  stage: string
}

export interface JobProgressEvent extends BaseEvent {
  type: 'job.progress'
  percent: number
  stage: string
  message: string
}

export interface ATSDetails {
  category_scores?: Record<string, number>
  recommendations?: string[]
  strengths?: string[]
  warnings?: string[]
  industry_label?: string | null
  industry_key?: string | null
  locale_key?: string | null
  locale_label?: string | null
  score_threshold?: number
  calibration_statement?: string | null
}

export interface ChangeEntry {
  section: string
  change_type: 'added' | 'modified' | 'removed'
  reason: string
}

export interface JobCompletedEvent extends BaseEvent {
  type: 'job.completed'
  /** Null for terminal jobs that produce no PDF (for example cover-letter generation). */
  pdf_job_id: string | null
  /** null when the job never ran ATS scoring (e.g. a plain compile with no JD) */
  ats_score: number | null
  ats_details: ATSDetails | null
  changes_made: ChangeEntry[]
  compilation_time: number
  optimization_time: number
  tokens_used: number
  page_count?: number | null
  /** Short-lived owner-scoped PDF link; absent on failure/duplicate paths. */
  pdf_url?: string | null
  /** Unix seconds at which the additive pdf_url expires. */
  pdf_url_expires_at?: number | null
}

export interface JobFailedEvent extends BaseEvent {
  type: 'job.failed'
  stage: string
  error_code: string
  /** Bounded provider/telemetry class; absent on older payloads. */
  error_class?: string
  /** Safe provider HTTP status; absent when no response was received. */
  provider_status?: number
  error_message: string
  retryable: boolean
  /** Present when compilation failed after LLM succeeded — allows "apply anyway" UX */
  optimized_latex?: string
  changes_made?: Array<{ section: string; change_type: string; reason: string }>
  /** Present when error_code === 'compile_timeout' */
  upgrade_message?: string
  user_plan?: string
  timeout_seconds?: number
}

export interface JobCancelledEvent extends BaseEvent {
  type: 'job.cancelled'
}

/**
 * Transient event emitted before a worker retries. The core reducer does not
 * model a state transition for it (the following job.started/job.progress does),
 * but it belongs in the wire contract so the UI can show the retry attempt.
 */
export interface JobRetryingEvent {
  type: 'job.retrying'
  job_id: string
  worker_id?: string | null
  stage: string
  attempt: number
  error_message?: string | null
  event_id?: string
  timestamp?: number
  sequence?: number
}

// ------------------------------------------------------------------ //
//  Streaming Events                                                   //
// ------------------------------------------------------------------ //

export interface LLMTokenEvent extends BaseEvent {
  type: 'llm.token'
  token: string
}

export interface LLMStreamCompleteEvent extends BaseEvent {
  type: 'llm.complete'
  full_content: string
  tokens_total: number
}

export interface LogLineEvent extends BaseEvent {
  type: 'log.line'
  source: string
  line: string
  is_error: boolean
}

// ------------------------------------------------------------------ //
//  ATS Deep Analysis Events (Layer 2)                                //
// ------------------------------------------------------------------ //

export interface ATSDeepSection {
  name: string
  score: number
  strengths: string[]
  improvements: string[]
  rewrite_suggestion?: string
}

export interface ATSDeepCompatibility {
  score: number
  issues: string[]
  keyword_gaps: string[]
}

export interface ATSJobMatch {
  score: number
  matched_requirements: string[]
  missing_requirements: string[]
  recommendation: string
}

export interface ATSDeepAnalysis {
  overall_score: number
  overall_feedback: string
  sections: ATSDeepSection[]
  ats_compatibility: ATSDeepCompatibility
  job_match: ATSJobMatch | null
  tokens_used: number
  analysis_time: number
  multi_dim_scores?: Record<string, number>
  industry_key?: string
  industry_label?: string
}

export interface ATSDeepCompleteEvent extends BaseEvent {
  type: 'ats.deep_complete'
  overall_score: number
  overall_feedback: string
  sections: ATSDeepSection[]
  ats_compatibility: ATSDeepCompatibility
  job_match: ATSJobMatch | null
  tokens_used: number
  analysis_time: number
  multi_dim_scores?: Record<string, number>
  industry_key?: string
  industry_label?: string
}

// ------------------------------------------------------------------ //
//  PDF text extraction event (ATS pre-flight, Layer 2)              //
// ------------------------------------------------------------------ //

export interface PDFTextExtractedEvent extends BaseEvent {
  type: 'job.pdf_extracted'
  text: string
  page_count: number
}

// ------------------------------------------------------------------ //
//  System Events                                                      //
// ------------------------------------------------------------------ //

export interface HeartbeatEvent extends BaseEvent {
  type: 'sys.heartbeat'
  server_time: number
}

export interface DocumentConvertCompleteEvent extends BaseEvent {
  type: 'document.convert_complete'
  source_format: string
  latex_content: string
  tokens_used: number
  conversion_time: number
}

// ------------------------------------------------------------------ //
//  Union type                                                         //
// ------------------------------------------------------------------ //

export type AnyEvent =
  | SemanticReadyEvent
  | ArtifactReadyEvent
  | JobQueuedEvent
  | JobStartedEvent
  | JobProgressEvent
  | JobCompletedEvent
  | JobFailedEvent
  | JobCancelledEvent
  | JobRetryingEvent
  | LLMTokenEvent
  | LLMStreamCompleteEvent
  | LogLineEvent
  | ATSDeepCompleteEvent
  | PDFTextExtractedEvent
  | HeartbeatEvent
  | DocumentConvertCompleteEvent

// ------------------------------------------------------------------ //
//  WebSocket protocol messages                                        //
// ------------------------------------------------------------------ //

export type WSClientMessage =
  | { type: 'subscribe'; job_id: string; last_event_id?: string }
  | { type: 'unsubscribe'; job_id: string }
  | { type: 'cancel'; job_id: string }
  | { type: 'ping' }

export type WSServerMessage =
  | { type: 'subscribed'; job_id: string; replayed_count: number }
  | { type: 'unsubscribed'; job_id: string }
  | { type: 'cancelled'; job_id: string }
  | { type: 'pong'; server_time: number }
  | { type: 'event'; event: AnyEvent }
  | { type: 'error'; code: string; message: string }
