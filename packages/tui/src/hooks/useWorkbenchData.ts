/**
 * Shared workbench data loader (#1095/#1096).
 *
 * Fetches resumes, collection counts and dock jobs once, then polls jobs every
 * 3s. Used by both the Miller-columns Workbench and the Cockpit shell so the
 * two views see the same best-effort data and never crash without an API.
 */
import { useEffect, useRef } from 'react'
import { useStore } from '@nanostores/react'
import { fetchCollectionCounts, fetchDockJobs, fetchResumes } from '../lib/workbench-data.js'
import { $session } from '../stores/session.js'
import { $workbench, $workbenchRefresh, setData } from '../stores/workbench.js'

export function useWorkbenchData(enabled = true): void {
  // Generation counter guards the poll timer against StrictMode double-mount
  // and against late responses after unmount (#1095).
  const gen = useRef(0)
  const token = useStore($session).token
  const refresh = useStore($workbenchRefresh)

  useEffect(() => {
    if (!enabled) return
    gen.current += 1
    const mine = gen.current
    let timer: ReturnType<typeof setInterval> | null = null

    // Drop the previous account's data immediately only when the owning
    // session changes (not on every layout switch), before fetching.
    if ($workbench.get().dataOwnerToken !== token) {
      setData({ resumes: [], counts: {}, jobs: [], loading: true, dataOwnerToken: token })
    }

    const load = async (): Promise<void> => {
      setData({ loading: true, dataOwnerToken: token })
      try {
        const [resumes, counts, jobs] = await Promise.all([fetchResumes(), fetchCollectionCounts(), fetchDockJobs()])
        if (gen.current !== mine) return
        setData({
          resumes: Array.isArray(resumes) ? resumes : [],
          counts: counts ?? {},
          jobs: Array.isArray(jobs) ? jobs : [],
          loading: false,
        })
      } catch {
        if (gen.current === mine) setData({ loading: false })
      }
    }
    void load()
    timer = setInterval(() => {
      if (gen.current !== mine) return
      void fetchDockJobs()
        .then((jobs) => {
          if (gen.current === mine) setData({ jobs: Array.isArray(jobs) ? jobs : [] })
        })
        .catch(() => {
          // Keep the last dock snapshot on transient poll failures.
        })
    }, 3000)

    return () => {
      gen.current += 1
      if (timer != null) clearInterval(timer)
    }
  }, [enabled, token, refresh])
}
