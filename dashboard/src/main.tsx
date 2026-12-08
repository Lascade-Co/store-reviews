import { StrictMode, useEffect, useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import './index.css'
import App from './App.tsx'
import CorpusView from './CorpusView.tsx'
import AppsManager from './AppsManager.tsx'
import { Toaster } from './components/ui/toast'

type View = "reviews" | "corpus" | "apps"

function currentView(): View {
  const view = new URLSearchParams(window.location.search).get("view")
  if (view === "corpus") return "corpus"
  if (view === "apps") return "apps"
  return "reviews"
}

/** Tiny URL-driven router: the reviews dashboard, or the corpus viewer at
 * ?view=corpus. Browser back/forward works because navigation uses the History
 * API and we re-read the URL on popstate. */
function Root() {
  const [view, setView] = useState<View>(currentView)
  // Bumped when leaving "Manage apps" so the home rail re-loads the index and
  // reflects any add/delete/pause done there.
  const [appsRefresh, setAppsRefresh] = useState(0)
  // True only when WE navigated to the corpus from the reviews view this session,
  // so goBack knows the previous history entry is our own reviews page and not
  // some external site (a deep link straight to ?view=corpus leaves this false).
  const cameFromReviews = useRef(false)

  useEffect(() => {
    const onPop = () => setView(currentView())
    window.addEventListener("popstate", onPop)
    return () => window.removeEventListener("popstate", onPop)
  }, [])

  const goView = (target: "corpus" | "apps") => {
    window.history.pushState({}, "", `?view=${target}`)
    cameFromReviews.current = true
    setView(target)
  }
  const goBack = () => {
    // Returning from Manage apps: refresh the home rail from the (rebuilt) index.
    if (view === "apps") setAppsRefresh((n) => n + 1)
    if (cameFromReviews.current) {
      // Real back restores the previously-selected ?app= — safe, it's our entry.
      cameFromReviews.current = false
      window.history.back()
    } else {
      // Deep-linked straight to ?view=…: history.back() could leave the site, so
      // navigate to the reviews view in place instead. Drop only ?view= and keep
      // any ?app= so a deep link like ?app=foo&view=corpus returns to foo.
      const url = new URL(window.location.href)
      url.searchParams.delete("view")
      window.history.pushState({}, "", url.pathname + url.search)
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
      <div style={{ display: view === "reviews" ? "contents" : "none" }}>
        <App onViewCorpus={() => goView("corpus")} onManageApps={() => goView("apps")} refreshSignal={appsRefresh} />
      </div>
      {view === "corpus" && <CorpusView onBack={goBack} />}
      {view === "apps" && <AppsManager onBack={goBack} />}
    </>
  )
}

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <Root />
  </StrictMode>,
)
