import { useCallback, useEffect, useState } from 'react'

/** Request one additional page when its marker is reached, including inside scroll containers. */
export function useLoadSentinel(enabled: boolean, onLoad: () => void, revision?: number) {
  const [marker, setMarker] = useState<HTMLElement | null>(null)
  useEffect(() => {
    if (!marker || !enabled) return
    const observer = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) onLoad()
    }, { rootMargin: '80px' })
    observer.observe(marker)
    return () => observer.disconnect()
  }, [marker, enabled, onLoad, revision])
  return setMarker
}

/** Gradually render cached rows while keeping filters and ordering over the complete data. */
export function useLazyList<T>(items: T[], resetKey = '', pageSize = 20) {
  const [limit, setLimit] = useState(pageSize)
  useEffect(() => setLimit(pageSize), [resetKey, pageSize])
  const more = limit < items.length
  const load = useCallback(() => setLimit(current => current + pageSize), [pageSize])
  const marker = useLoadSentinel(more, load, limit)
  return { items: items.slice(0, limit), more, marker }
}
