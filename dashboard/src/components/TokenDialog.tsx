import { useState } from "react"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { isValidToken, saveToken, verifyToken } from "@/lib/github"

const REPO_NAME = `${import.meta.env.VITE_GITHUB_OWNER || "Lascade-Co"}/${
  import.meta.env.VITE_GITHUB_REPO || "store-reviews"
}`

/**
 * Reusable GitHub-token prompt: paste → validate → verify against the GitHub API
 * → save to this browser, then call onSuccess (used to retry the pending write).
 * Shared by any page that dispatches a workflow (corpus edit/delete today).
 */
export function TokenDialog({
  open,
  onOpenChange,
  onSuccess,
  notice,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  onSuccess: () => void
  notice?: string | null
}) {
  const [draft, setDraft] = useState("")
  const [error, setError] = useState<string | null>(null)
  const [checking, setChecking] = useState(false)

  async function submit() {
    if (!isValidToken(draft)) {
      setError("That doesn't look like a GitHub token.")
      return
    }
    setChecking(true)
    setError(null)
    try {
      const check = await verifyToken(draft)
      if (!check.ok) {
        setError(check.message)
        return
      }
      saveToken(draft)
      setDraft("")
      onOpenChange(false)
      onSuccess()
    } catch (err) {
      // verifyToken can throw on a network/CORS/5xx failure — surface it instead
      // of silently dropping back to "Save token" with no explanation.
      setError(err instanceof Error ? err.message : "Could not verify the token. Check your connection and try again.")
    } finally {
      setChecking(false)
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-lg border-slate-200 bg-white text-slate-900 shadow-xl">
        <DialogHeader>
          <DialogTitle>GitHub access token needed</DialogTitle>
          <DialogDescription>
            {notice ? `${notice} ` : ""}
            Create a fine-grained personal access token with access to ONLY the {REPO_NAME} repository and the single
            permission "Actions: Read and write", then paste it here. It is stored only in this browser.
          </DialogDescription>
        </DialogHeader>
        <Input
          type="password"
          className={`bg-white ${error ? "border-red-500 focus:border-red-500 focus:ring-red-500" : ""}`}
          value={draft}
          placeholder="github_pat_…"
          onChange={(event) => {
            setDraft(event.target.value)
            if (error) setError(null)
          }}
        />
        {error && <p className="text-xs font-medium text-red-500">{error}</p>}
        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)}>
            Cancel
          </Button>
          <Button
            className="bg-indigo-600 text-white hover:bg-indigo-700"
            disabled={!draft.trim() || checking}
            onClick={() => void submit()}
          >
            {checking ? "Verifying…" : "Save token"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
