import { useEffect, useRef, type RefObject } from 'react'
import { session } from '../services/session'

const listeners = new Set<(workspaceId: string | null) => void>()

/**
 * Report that a change settled after the page that started it was gone (null: account-wide). A
 * page now showing that workspace may have loaded before the change, so it has to fetch again.
 * Failures count too: a request that timed out may still have been applied.
 */
export function announceChange(workspaceId: string | null): void {
  listeners.forEach((listener) => listener(workspaceId))
}

/** Runs `reload` when an announced change concerns the selected workspace. */
export function useRefreshOnChange(reload: () => void): void {
  const reloadRef = useRef(reload)
  useEffect(() => {
    reloadRef.current = reload
  }, [reload])
  useEffect(() => {
    const listener = (workspaceId: string | null) => {
      if (workspaceId === null || workspaceId === session.workspaceId()) reloadRef.current()
    }
    listeners.add(listener)
    return () => {
      listeners.delete(listener)
    }
  }, [])
}

/** False once the component has left the screen, for example after a workspace switch. */
export function useMounted(): RefObject<boolean> {
  const mounted = useRef(true)
  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
    }
  }, [])
  return mounted
}
