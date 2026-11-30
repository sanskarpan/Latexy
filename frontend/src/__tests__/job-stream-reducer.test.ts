import { describe, test, expect } from 'vitest'
import { buildJobResultRecoveryEvents, streamReducer } from '../hooks/useJobStream'
import { jobStreamReducer, initialState } from '../hooks/useJobStream.reducer'
import type { JobStreamState } from '../hooks/useJobStream.reducer'

// ─── helpers ──────────────────────────────────────────────────────────────────

const BASE_EVENT = {
  event_id: 'evt-1',
  job_id: 'job-1',
  timestamp: 1000,
  sequence: 1,
}

describe('useJobStream REST recovery synthesis', () => {
  test('replays deep ATS and cover-letter output without fabricating a PDF', () => {
    const events = buildJobResultRecoveryEvents('cover-job', {
      success: true,
      job_id: 'cover-job',
      pdf_job_id: null,
      tokens_used: 12,
      analysis_time: 1.5,
      cover_letter_latex: '\\documentclass{letter}\\begin{document}Recovered\\end{document}',
      deep_analysis: {
        overall_score: 91,
        overall_feedback: 'Strong match',
        sections: [],
        ats_compatibility: { score: 90, issues: [], keyword_gaps: [] },
        job_match: null,
        tokens_used: 12,
        analysis_time: 1.5,
        multi_dim_scores: { grammar: 92 },
        industry_key: 'tech_saas',
        industry_label: 'Technology / SaaS',
      },
    })

    expect(events.map((event) => event.type)).toEqual([
      'ats.deep_complete',
      'llm.complete',
      'job.completed',
    ])
    expect(events[events.length - 1]).toMatchObject({ job_id: 'cover-job', pdf_job_id: null })

    const state = events.reduce(streamReducer, initialState)
    const replayedState = [...events, ...events].reduce(streamReducer, initialState)
    expect(state.status).toBe('completed')
    expect(replayedState).toEqual(state)
    expect(state.pdfJobId).toBeNull()
    expect(state.deepAnalysis?.industry_key).toBe('tech_saas')
    expect(state.streamingLatex).toContain('Recovered')
  })

  test('rejects a result whose canonical job identity does not match', () => {
    const events = buildJobResultRecoveryEvents('new-job', {
      success: true,
      job_id: 'old-job',
      pdf_job_id: null,
    })
    expect(events).toEqual([])
  })

  test('carries the additive terminal PDF link from the REST result', () => {
    const events = buildJobResultRecoveryEvents('pdf-job', {
      success: true,
      job_id: 'pdf-job',
      pdf_job_id: 'pdf-job',
      pdf_url: 'https://r2.example.com/render.pdf?X-Amz-Signature=result-secret',
      pdf_url_expires_at: 1_800_000_300,
    })
    const state = events.reduce(streamReducer, initialState)
    expect(state.pdfUrl).toBe('https://r2.example.com/render.pdf?X-Amz-Signature=result-secret')
    expect(state.pdfUrlExpiresAt).toBe(1_800_000_300)
  })
})

// ─── reset ────────────────────────────────────────────────────────────────────

describe('jobStreamReducer — __reset__', () => {
  test('resets to initialState', () => {
    const dirty: JobStreamState = {
      ...initialState,
      status: 'completed',
      pdfJobId: 'abc',
      extractedPdfText: 'some text',
    }
    expect(jobStreamReducer(dirty, { type: '__reset__' })).toEqual(initialState)
  })
})

// ─── job.queued ───────────────────────────────────────────────────────────────

describe('jobStreamReducer — job.queued', () => {
  test('sets status to queued and clears progress', () => {
    const s = jobStreamReducer(
      { ...initialState, status: 'completed', percent: 100 },
      { ...BASE_EVENT, type: 'job.queued', job_type: 'latex', user_id: null, estimated_seconds: 10 },
    )
    expect(s.status).toBe('queued')
    expect(s.percent).toBe(0)
  })
})

// ─── job.started ──────────────────────────────────────────────────────────────

describe('jobStreamReducer — job.started', () => {
  test('sets status to processing and records stage', () => {
    const s = jobStreamReducer(
      initialState,
      { ...BASE_EVENT, type: 'job.started', worker_id: 'w1', stage: 'latex_compilation' },
    )
    expect(s.status).toBe('processing')
    expect(s.stage).toBe('latex_compilation')
  })

  test('preserves pageCount and extractedPdfText when a later stage starts', () => {
    const s = jobStreamReducer(
      { ...initialState, pageCount: 2, extractedPdfText: 'plain text' },
      { ...BASE_EVENT, type: 'job.started', worker_id: 'w1', stage: 'llm_optimization' },
    )
    expect(s.pageCount).toBe(2)
    expect(s.extractedPdfText).toBe('plain text')
  })
})

// ─── job.progress ─────────────────────────────────────────────────────────────

describe('jobStreamReducer — job.progress', () => {
  test('updates percent, stage, and message', () => {
    const s = jobStreamReducer(
      initialState,
      { ...BASE_EVENT, type: 'job.progress', percent: 50, stage: 'latex_compilation', message: 'Compiling' },
    )
    expect(s.percent).toBe(50)
    expect(s.stage).toBe('latex_compilation')
    expect(s.message).toBe('Compiling')
  })
})

// ─── job.pdf_extracted ────────────────────────────────────────────────────────

describe('jobStreamReducer — job.pdf_extracted', () => {
  test('stores extracted text', () => {
    const text = 'John Doe\njohn@example.com\nEXPERIENCE\n'
    const s = jobStreamReducer(
      initialState,
      { ...BASE_EVENT, type: 'job.pdf_extracted', text, page_count: 1 },
    )
    expect(s.extractedPdfText).toBe(text)
  })

  test('updates pageCount from the event', () => {
    const s = jobStreamReducer(
      { ...initialState, pageCount: null },
      { ...BASE_EVENT, type: 'job.pdf_extracted', text: 'some text', page_count: 2 },
    )
    expect(s.pageCount).toBe(2)
  })

  test('preserves existing pageCount when event page_count is undefined-ish', () => {
    // page_count is typed as number so this won't happen in practice,
    // but we verify ?? logic: if page_count is 0 (falsy) state.pageCount is used
    const s = jobStreamReducer(
      { ...initialState, pageCount: 3 },
      { ...BASE_EVENT, type: 'job.pdf_extracted', text: 'text', page_count: 0 },
    )
    // 0 ?? 3 = 0 (0 is not null/undefined), so pageCount becomes 0
    expect(s.pageCount).toBe(0)
  })

  test('does not touch other state fields', () => {
    const before = { ...initialState, pdfJobId: 'abc', atsScore: 80 }
    const s = jobStreamReducer(
      before,
      { ...BASE_EVENT, type: 'job.pdf_extracted', text: 'text', page_count: 1 },
    )
    expect(s.pdfJobId).toBe('abc')
    expect(s.atsScore).toBe(80)
  })

  test('initialState has extractedPdfText as null', () => {
    expect(initialState.extractedPdfText).toBeNull()
  })
})

// ─── job.completed ────────────────────────────────────────────────────────────

describe('jobStreamReducer — job.completed', () => {
  test('sets status to completed and records pdf job id', () => {
    const s = jobStreamReducer(
      initialState,
      {
        ...BASE_EVENT,
        type: 'job.completed',
        pdf_job_id: 'pdf-abc',
        ats_score: 0,
        ats_details: { category_scores: {}, recommendations: [], strengths: [], warnings: [] },
        changes_made: [],
        compilation_time: 1.2,
        optimization_time: 0,
        tokens_used: 0,
        page_count: 1,
      },
    )
    expect(s.status).toBe('completed')
    expect(s.pdfJobId).toBe('pdf-abc')
    expect(s.compilationTime).toBe(1.2)
  })

  test('stores the additive terminal pdf_url from the completion event', () => {
    const s = jobStreamReducer(
      initialState,
      {
        ...BASE_EVENT,
        type: 'job.completed',
        pdf_job_id: 'pdf-abc',
        ats_score: null,
        ats_details: null,
        changes_made: [],
        compilation_time: 1.2,
        optimization_time: 0,
        tokens_used: 0,
        page_count: 1,
        pdf_url: 'https://r2.example.com/event.pdf?X-Amz-Signature=event-secret',
        pdf_url_expires_at: 1_800_000_300,
      },
    )
    expect(s.pdfUrl).toBe('https://r2.example.com/event.pdf?X-Amz-Signature=event-secret')
    expect(s.pdfUrlExpiresAt).toBe(1_800_000_300)
  })

  test('enriches a completed state with a fresh link from /state', () => {
    const completed = jobStreamReducer(initialState, {
      ...BASE_EVENT,
      type: 'job.completed',
      pdf_job_id: 'pdf-abc',
      ats_score: null,
      ats_details: null,
      changes_made: [],
      compilation_time: 1.2,
      optimization_time: 0,
      tokens_used: 0,
      page_count: 1,
      pdf_url: null,
      pdf_url_expires_at: null,
    })
    const enriched = jobStreamReducer(completed, {
      type: '__terminal_pdf__',
      pdf_url: 'https://r2.example.com/state.pdf?X-Amz-Signature=state-secret',
      pdf_url_expires_at: 1_800_000_400,
    })

    expect(enriched.status).toBe('completed')
    expect(enriched.pdfUrl).toBe('https://r2.example.com/state.pdf?X-Amz-Signature=state-secret')
    expect(enriched.pdfUrlExpiresAt).toBe(1_800_000_400)
  })

  test('clears the previous terminal link when a new job is queued', () => {
    const queued = jobStreamReducer(
      {
        ...initialState,
        pdfUrl: 'https://r2.example.com/old.pdf?X-Amz-Signature=old-secret',
        pdfUrlExpiresAt: 1_800_000_300,
      },
      { ...BASE_EVENT, type: 'job.queued', job_type: 'latex', user_id: null, estimated_seconds: 10 },
    )
    expect(queued.pdfUrl).toBeNull()
    expect(queued.pdfUrlExpiresAt).toBeNull()
  })

  test('preserves extractedPdfText set by a prior job.pdf_extracted event', () => {
    const withText = { ...initialState, extractedPdfText: 'extracted content' }
    const s = jobStreamReducer(
      withText,
      {
        ...BASE_EVENT,
        type: 'job.completed',
        pdf_job_id: 'pdf-abc',
        ats_score: 0,
        ats_details: { category_scores: {}, recommendations: [], strengths: [], warnings: [] },
        changes_made: [],
        compilation_time: 1.0,
        optimization_time: 0,
        tokens_used: 0,
        page_count: 1,
      },
    )
    expect(s.extractedPdfText).toBe('extracted content')
  })

  test('clears error on successful completion', () => {
    const withError = { ...initialState, error: 'previous error', errorCode: 'latex_error' }
    const s = jobStreamReducer(
      withError,
      {
        ...BASE_EVENT,
        type: 'job.completed',
        pdf_job_id: 'pdf-abc',
        ats_score: 0,
        ats_details: { category_scores: {}, recommendations: [], strengths: [], warnings: [] },
        changes_made: [],
        compilation_time: 1.0,
        optimization_time: 0,
        tokens_used: 0,
        page_count: 1,
      },
    )
    expect(s.error).toBeNull()
    expect(s.errorCode).toBeNull()
  })

  test('enriches an incomplete completion with the REST fallback pdf id', () => {
    const first = jobStreamReducer(initialState, {
      ...BASE_EVENT,
      type: 'job.completed',
      pdf_job_id: undefined as unknown as string,
      ats_score: null,
      ats_details: null,
      changes_made: [],
      compilation_time: 1,
      optimization_time: 0,
      tokens_used: 0,
      page_count: 1,
    })
    const repaired = jobStreamReducer(first, {
      ...BASE_EVENT,
      event_id: 'evt-rest-complete',
      type: 'job.completed',
      pdf_job_id: 'pdf-from-result',
      ats_score: null,
      ats_details: null,
      changes_made: [],
      compilation_time: 1,
      optimization_time: 0,
      tokens_used: 0,
      page_count: 1,
    })

    expect(repaired.status).toBe('completed')
    expect(repaired.pdfJobId).toBe('pdf-from-result')
  })

  test('still ignores a late cancellation after completion enrichment', () => {
    const completed = jobStreamReducer(initialState, {
      ...BASE_EVENT,
      type: 'job.completed',
      pdf_job_id: 'pdf-abc',
      ats_score: null,
      ats_details: null,
      changes_made: [],
      compilation_time: 1,
      optimization_time: 0,
      tokens_used: 0,
      page_count: 1,
    })
    const afterCancel = jobStreamReducer(completed, {
      ...BASE_EVENT,
      type: 'job.cancelled',
    })

    expect(afterCancel.status).toBe('completed')
    expect(afterCancel.pdfJobId).toBe('pdf-abc')
  })
})

// ─── job.failed ───────────────────────────────────────────────────────────────

describe('jobStreamReducer — job.failed', () => {
  test('sets status to failed and records error', () => {
    const s = jobStreamReducer(
      initialState,
      {
        ...BASE_EVENT,
        type: 'job.failed',
        stage: 'latex_compilation',
        error_code: 'latex_error',
        error_message: 'Undefined control sequence',
        retryable: false,
      },
    )
    expect(s.status).toBe('failed')
    expect(s.error).toBe('Undefined control sequence')
    expect(s.errorCode).toBe('latex_error')
  })

  test('sets timeoutError for compile_timeout error code', () => {
    const s = jobStreamReducer(
      initialState,
      {
        ...BASE_EVENT,
        type: 'job.failed',
        stage: 'latex_compilation',
        error_code: 'compile_timeout',
        error_message: 'Timed out',
        retryable: false,
        upgrade_message: 'Upgrade to Pro',
        user_plan: 'free',
      },
    )
    expect(s.timeoutError).not.toBeNull()
    expect(s.timeoutError?.plan).toBe('free')
    expect(s.timeoutError?.upgradeMessage).toBe('Upgrade to Pro')
    expect(s.timeoutError?.seconds).toBe(30)
  })

  test('uses the enforced timeout duration carried by the worker event', () => {
    const s = jobStreamReducer(
      initialState,
      {
        ...BASE_EVENT,
        type: 'job.failed',
        stage: 'latex_compilation',
        error_code: 'compile_timeout',
        error_message: 'Timed out',
        retryable: false,
        upgrade_message: 'Upgrade to Pro',
        user_plan: 'basic',
        timeout_seconds: 150,
      },
    )
    expect(s.timeoutError?.seconds).toBe(150)
  })

  test('does not set timeoutError for non-timeout errors', () => {
    const s = jobStreamReducer(
      initialState,
      {
        ...BASE_EVENT,
        type: 'job.failed',
        stage: 'latex_compilation',
        error_code: 'latex_error',
        error_message: 'Error',
        retryable: false,
      },
    )
    expect(s.timeoutError).toBeNull()
  })
})

// ─── ats.deep_complete ────────────────────────────────────────────────────────

describe('jobStreamReducer — ats.deep_complete', () => {
  test('stores deep analysis result', () => {
    const s = jobStreamReducer(
      initialState,
      {
        ...BASE_EVENT,
        type: 'ats.deep_complete',
        overall_score: 82,
        overall_feedback: 'Good resume.',
        sections: [],
        ats_compatibility: { score: 90, issues: [], keyword_gaps: [] },
        job_match: null,
        tokens_used: 500,
        analysis_time: 3.2,
        multi_dim_scores: { grammar: 90, bullet_clarity: 75 },
      },
    )
    expect(s.deepAnalysis?.overall_score).toBe(82)
    expect(s.deepAnalysis?.multi_dim_scores?.grammar).toBe(90)
  })

  test('hydrates analysis after a recovered completion event', () => {
    const completed = jobStreamReducer(
      initialState,
      {
        ...BASE_EVENT,
        type: 'job.completed',
        pdf_job_id: 'deep-job',
        ats_score: 82,
        ats_details: null,
        changes_made: [],
        compilation_time: 0,
        optimization_time: 3,
        tokens_used: 500,
      },
    )
    const recovered = jobStreamReducer(completed, {
      ...BASE_EVENT,
      type: 'ats.deep_complete',
      overall_score: 82,
      overall_feedback: 'Good resume.',
      sections: [],
      ats_compatibility: { score: 90, issues: [], keyword_gaps: [] },
      job_match: null,
      tokens_used: 500,
      analysis_time: 3.2,
      multi_dim_scores: { grammar: 90 },
      industry_key: 'tech_saas',
      industry_label: 'Technology / SaaS',
    })
    expect(recovered.status).toBe('completed')
    expect(recovered.deepAnalysis?.multi_dim_scores?.grammar).toBe(90)
    expect(recovered.deepAnalysis?.industry_key).toBe('tech_saas')
  })
})

describe('jobStreamReducer — recovered generated output', () => {
  test('hydrates cover-letter LaTeX after completion', () => {
    const completed = jobStreamReducer(
      initialState,
      {
        ...BASE_EVENT,
        type: 'job.completed',
        pdf_job_id: 'cover-job',
        ats_score: null,
        ats_details: null,
        changes_made: [],
        compilation_time: 0,
        optimization_time: 1,
        tokens_used: 10,
      },
    )
    const recovered = jobStreamReducer(completed, {
      ...BASE_EVENT,
      type: 'llm.complete',
      full_content: '\\documentclass{article}\\begin{document}Recovered\\end{document}',
      tokens_total: 10,
    })
    expect(recovered.status).toBe('completed')
    expect(recovered.streamingLatex).toContain('Recovered')
  })
})

// ─── log.line ─────────────────────────────────────────────────────────────────

describe('jobStreamReducer — log.line', () => {
  test('appends log lines', () => {
    let s = jobStreamReducer(
      initialState,
      { ...BASE_EVENT, type: 'log.line', source: 'pdflatex', line: 'line 1', is_error: false },
    )
    s = jobStreamReducer(
      s,
      { ...BASE_EVENT, type: 'log.line', source: 'pdflatex', line: 'line 2', is_error: false },
    )
    expect(s.logLines).toHaveLength(2)
    expect(s.logLines[1].line).toBe('line 2')
  })

  test('parses page count from pdflatex output line', () => {
    const s = jobStreamReducer(
      initialState,
      {
        ...BASE_EVENT,
        type: 'log.line',
        source: 'pdflatex',
        line: 'Output written on resume.pdf (2 pages, 48237 bytes).',
        is_error: false,
      },
    )
    expect(s.pageCount).toBe(2)
  })
})

// ─── job.cancelled ────────────────────────────────────────────────────────────

describe('jobStreamReducer — job.cancelled', () => {
  test('sets status to cancelled', () => {
    const s = jobStreamReducer(
      { ...initialState, status: 'processing' },
      { ...BASE_EVENT, type: 'job.cancelled' },
    )
    expect(s.status).toBe('cancelled')
  })
})

// ─── llm.token / llm.complete ─────────────────────────────────────────────────

describe('jobStreamReducer — llm events', () => {
  test('accumulates tokens in streamingLatex', () => {
    let s = jobStreamReducer(
      initialState,
      { ...BASE_EVENT, type: 'llm.token', token: '\\doc' },
    )
    s = jobStreamReducer(s, { ...BASE_EVENT, type: 'llm.token', token: 'umentclass' })
    expect(s.streamingLatex).toBe('\\documentclass')
  })

  test('llm.complete replaces streaming content', () => {
    const s = jobStreamReducer(
      { ...initialState, streamingLatex: 'partial' },
      { ...BASE_EVENT, type: 'llm.complete', full_content: '\\documentclass{article}', tokens_total: 10 },
    )
    expect(s.streamingLatex).toBe('\\documentclass{article}')
    expect(s.tokensUsed).toBe(10)
  })
})
