import { createContext, useContext, useState, useCallback, useRef } from 'react'
import type { ReactNode } from 'react'

type ToastLevel = 'success' | 'error' | 'info'

interface Toast {
  id: number
  message: string
  level: ToastLevel
}

interface ToastContextValue {
  show: (message: string, level?: ToastLevel) => void
}

const ToastContext = createContext<ToastContextValue>({ show: () => {} })

// eslint-disable-next-line react-refresh/only-export-components
export function useToast() {
  return useContext(ToastContext)
}

/** Messages appear in a status line along the bottom edge, like a browser's. */
export function ToastProvider({ children }: { children: ReactNode }) {
  const [toasts, setToasts] = useState<Toast[]>([])
  const nextId = useRef(0)

  const show = useCallback((message: string, level: ToastLevel = 'info') => {
    const id = nextId.current++
    setToasts((prev) => [...prev.slice(-2), { id, message, level }])
    setTimeout(() => setToasts((prev) => prev.filter((t) => t.id !== id)), level === 'error' ? 7000 : 4000)
  }, [])

  return (
    <ToastContext.Provider value={{ show }}>
      {children}
      {toasts.length > 0 && (
        <div className="statusline" role="status" aria-live="polite">
          {toasts.map((t) => (
            <span key={t.id} className={t.level === 'error' ? 'msg error' : 'msg'}>
              {t.message}
            </span>
          ))}
        </div>
      )}
    </ToastContext.Provider>
  )
}
