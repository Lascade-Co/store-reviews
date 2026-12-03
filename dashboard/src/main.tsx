import { StrictMode, useEffect, useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import './index.css'
import App from './App.tsx'
import CorpusView from './CorpusView.tsx'
import { Toaster } from './components/ui/toast'

type View = "reviews" | "corpus"

function currentView(): View {
  return new URLSearchParams(window.location.search).get("view") === "corpus" ? "corpus" : "reviews"
}

/** Tiny URL-driven router: the reviews dashboard, or the corpus viewer at
 * ?view=corpus. Browser back/forward works because navigation uses the History
 * API and we re-read the URL on popstate. */
function Root() {
  const [view, setView] = useState<View>(currentView)
  // True only when WE navigated to the corpus from the reviews view this session,
  // so goBack knows the previous history entry is our own reviews page and not
  // some external site (a deep link straight to ?view=corpus leaves this false).
  const cameFromReviews = useRef(false)

  useEffect(() => {
    const onPop = () => setView(currentView())
    window.addEventListener("popstate", onPop)
    return () => window.removeEventListener("popstate", onPop)
  }, [])

  const goCorpus = () => {
    window.history.pushState({}, "", "?view=corpus")
    cameFromReviews.current = true
    setView("corpus")
  }
  const goBack = () => {
    if (cameFromReviews.current) {
      // Real back restores the previously-selected ?app= — safe, it's our entry.
      cameFromReviews.current = false
      window.history.back()
    } else {
      // Deep-linked straight to ?view=corpus: history.back() could leave the site,
      // so navigate to the reviews root in place instead.
      window.history.pushState({}, "", window.location.pathname)
      setView("reviews")
    }
  }

  // Keep <App> mounted across the corpus round-trip (hidden, not unmounted) so its
  // in-memory state — optimistic "Replied" set and any unsent draft — survives;
  // unmounting it risked re-showing a just-replied review and a duplicate send.
  return (
    <>
      {/* One Toaster for the whole app: App stays mounted (hidden) under the
          corpus view, so a per-view Toaster would portal duplicate toasts. */}
      <Toaster />
      <div style={{ display: view === "corpus" ? "none" : "contents" }}>
        <App onViewCorpus={goCorpus} />
      </div>
      {view === "corpus" && <CorpusView onBack={goBack} />}
    </>
  )
}

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <Root />
  </StrictMode>,
)
