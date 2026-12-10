import { useCallback, useEffect, useState } from "react"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Skeleton } from "@/components/ui/skeleton"
import { Badge } from "@/components/ui/badge"
import { Switch } from "@/components/ui/switch"
import { toast } from "sonner"
import {
  AlertCircle,
  Calendar,
  CreditCard,
  FileText,
  Mail,
  Plus,
  Puzzle,
  RefreshCw,
  Shield,
} from "lucide-react"
import { apiClient } from "@/lib/api"

interface PluginStateRecord {
  id: number
  name: string
  is_enabled: boolean
  tenant_id?: number
  updated_at?: string | null
}

interface PluginStateListResponse {
  ok: boolean
  data: PluginStateRecord[]
}

interface PluginStateItemResponse {
  ok: boolean
  data: PluginStateRecord
}

function getPluginIcon(name: string): React.ReactNode {
  const normalized = name.toLowerCase()
  if (normalized.includes("stripe") || normalized.includes("pay")) {
    return <CreditCard className="h-5 w-5 text-indigo-500" />
  }
  if (normalized.includes("book") || normalized.includes("calendar")) {
    return <Calendar className="h-5 w-5 text-green-500" />
  }
  if (normalized.includes("sso") || normalized.includes("auth") || normalized.includes("security")) {
    return <Shield className="h-5 w-5 text-blue-500" />
  }
  if (normalized.includes("mail") || normalized.includes("email") || normalized.includes("sms")) {
    return <Mail className="h-5 w-5 text-yellow-500" />
  }
  if (normalized.includes("invoice") || normalized.includes("pdf")) {
    return <FileText className="h-5 w-5 text-orange-500" />
  }
  return <Puzzle className="h-5 w-5 text-slate-500" />
}

export default function PluginsSettings() {
  const [plugins, setPlugins] = useState<PluginStateRecord[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [togglingName, setTogglingName] = useState<string | null>(null)

  const [newPluginName, setNewPluginName] = useState("")
  const [newPluginEnabled, setNewPluginEnabled] = useState(true)
  const [isCreating, setIsCreating] = useState(false)

  const fetchPlugins = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const res = await apiClient.get<PluginStateListResponse | PluginStateRecord[]>("/api/admin/plugin-states")
      const items = Array.isArray(res) ? res : res?.data
      if (!Array.isArray(items)) {
        throw new Error("Unexpected response format from plugin states endpoint")
      }
      setPlugins(items)
    } catch (err) {
      const message = err instanceof Error ? err.message : "Failed to load plugin states"
      setPlugins([])
      setError(message)
      toast.error(message)
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void fetchPlugins()
  }, [fetchPlugins])

  const handleCreatePlugin = async (e: React.FormEvent) => {
    e.preventDefault()
    const trimmedName = newPluginName.trim()
    if (!trimmedName) {
      toast.error("Please enter a plugin name")
      return
    }

    setIsCreating(true)
    try {
      const res = await apiClient.post<PluginStateItemResponse | PluginStateRecord>("/api/admin/plugin-states", {
        name: trimmedName,
        is_enabled: newPluginEnabled,
      })
      const saved = "data" in res && res.data ? res.data : (res as PluginStateRecord)
      setPlugins((prev) => {
        const exists = prev.some((p) => p.name === saved.name)
        const next = exists
          ? prev.map((p) => (p.name === saved.name ? saved : p))
          : [...prev, saved]
        return next.sort((a, b) => a.name.localeCompare(b.name))
      })
      setNewPluginName("")
      setNewPluginEnabled(true)
      toast.success(`Saved plugin state "${saved.name}"`)
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to register plugin state")
    } finally {
      setIsCreating(false)
    }
  }

  const togglePlugin = async (plugin: PluginStateRecord, nextEnabled: boolean) => {
    setTogglingName(plugin.name)
    setPlugins((prev) =>
      prev.map((p) => (p.name === plugin.name ? { ...p, is_enabled: nextEnabled } : p)),
    )

    try {
      const res = await apiClient.put<PluginStateItemResponse | PluginStateRecord>(
        `/api/admin/plugin-states/${encodeURIComponent(plugin.name)}`,
        { is_enabled: nextEnabled },
      )
      const updated = "data" in res && res.data ? res.data : (res as PluginStateRecord)
      setPlugins((prev) => prev.map((p) => (p.name === plugin.name ? updated : p)))
      toast.success(nextEnabled ? `Enabled "${plugin.name}"` : `Disabled "${plugin.name}"`)
    } catch (err) {
      setPlugins((prev) =>
        prev.map((p) => (p.name === plugin.name ? { ...p, is_enabled: plugin.is_enabled } : p)),
      )
      toast.error(err instanceof Error ? err.message : `Failed to update "${plugin.name}"`)
    } finally {
      setTogglingName(null)
    }
  }

  if (loading) {
    return (
      <div className="space-y-6">
        <Skeleton className="h-10 w-64" />
        <Skeleton className="h-28 w-full" />
        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-6">
          {[1, 2, 3].map((i) => (
            <Skeleton key={i} className="h-[160px] w-full" />
          ))}
        </div>
      </div>
    )
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div>
          <h1 className="text-3xl font-bold tracking-tight">Plugins &amp; Integrations</h1>
          <p className="text-muted-foreground">
            Manage persisted plugin state toggles for this tenant workspace.
          </p>
        </div>
        <Button variant="outline" size="sm" onClick={() => void fetchPlugins()} disabled={loading}>
          <RefreshCw className={`h-4 w-4 mr-2 ${loading ? "animate-spin" : ""}`} />
          Refresh
        </Button>
      </div>

      <Card>
        <CardHeader className="pb-3">
          <CardTitle className="text-base">Register Plugin State</CardTitle>
          <CardDescription>
            Create or update a persisted plugin toggle stored in <code>/api/admin/plugin-states</code>.
          </CardDescription>
        </CardHeader>
        <CardContent>
          <form onSubmit={handleCreatePlugin} className="flex flex-col sm:flex-row items-end gap-4">
            <div className="flex-1 w-full space-y-1.5">
              <Label htmlFor="plugin-name">Plugin Key / Name</Label>
              <Input
                id="plugin-name"
                value={newPluginName}
                onChange={(e) => setNewPluginName(e.target.value)}
                placeholder="e.g. stripe_payments"
                disabled={isCreating}
              />
            </div>
            <div className="flex items-center gap-2 pb-2">
              <Switch
                id="plugin-initial-enabled"
                checked={newPluginEnabled}
                onCheckedChange={setNewPluginEnabled}
                disabled={isCreating}
              />
              <Label htmlFor="plugin-initial-enabled" className="text-sm font-normal">
                Enabled
              </Label>
            </div>
            <Button type="submit" disabled={isCreating || !newPluginName.trim()} className="w-full sm:w-auto gap-1.5">
              <Plus className="h-4 w-4" />
              {isCreating ? "Saving..." : "Save Plugin State"}
            </Button>
          </form>
        </CardContent>
      </Card>

      {error ? (
        <Card className="border-destructive/50 bg-destructive/5">
          <CardContent className="p-6 flex flex-col sm:flex-row items-start sm:items-center justify-between gap-4">
            <div className="flex items-start gap-3">
              <AlertCircle className="h-5 w-5 text-destructive shrink-0 mt-0.5" />
              <div>
                <p className="font-semibold text-sm text-destructive">Failed to load plugin states</p>
                <p className="text-xs text-muted-foreground mt-1">{error}</p>
              </div>
            </div>
            <Button variant="outline" size="sm" onClick={() => void fetchPlugins()}>
              <RefreshCw className="h-3.5 w-3.5 mr-1.5" />
              Retry
            </Button>
          </CardContent>
        </Card>
      ) : plugins.length === 0 ? (
        <Card className="border-dashed">
          <CardContent className="p-10 text-center space-y-2">
            <Puzzle className="h-8 w-8 text-muted-foreground mx-auto" />
            <p className="text-sm font-semibold">No plugin states registered yet</p>
            <p className="text-xs text-muted-foreground max-w-md mx-auto">
              Use the form above to register a plugin state toggle for this tenant.
            </p>
          </CardContent>
        </Card>
      ) : (
        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-6">
          {plugins.map((plugin) => (
            <Card key={plugin.id} className="flex flex-col relative overflow-hidden transition-all hover:shadow-md">
              <CardHeader className="flex flex-row items-start justify-between space-y-0 pb-2">
                <div className="flex items-center gap-3 min-w-0">
                  <div className="p-2 bg-muted rounded-md shrink-0">
                    {getPluginIcon(plugin.name)}
                  </div>
                  <div className="min-w-0">
                    <CardTitle className="text-base truncate">{plugin.name}</CardTitle>
                    <CardDescription className="text-xs mt-1">
                      ID #{plugin.id}
                    </CardDescription>
                  </div>
                </div>
                <Switch
                  checked={plugin.is_enabled}
                  disabled={togglingName === plugin.name}
                  onCheckedChange={(checked) => void togglePlugin(plugin, checked)}
                  aria-label={`Toggle ${plugin.name}`}
                />
              </CardHeader>
              <CardContent className="flex-1 pt-4 flex items-center justify-between gap-2">
                {plugin.is_enabled ? (
                  <Badge variant="default" className="bg-green-500/10 text-green-600 hover:bg-green-500/20 border-green-200">
                    Enabled
                  </Badge>
                ) : (
                  <Badge variant="secondary">Disabled</Badge>
                )}
                <span className="text-xs text-muted-foreground">
                  {plugin.updated_at
                    ? `Updated ${new Date(plugin.updated_at).toLocaleString()}`
                    : "Persisted"}
                </span>
              </CardContent>
            </Card>
          ))}
        </div>
      )}
    </div>
  )
}
