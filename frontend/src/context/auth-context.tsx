import React, { createContext, useContext, useEffect, useState, useMemo, useCallback } from 'react'
import { getAdminAccessToken, apiClient } from '@/lib/api'

export type UserRole = 'owner' | 'manager' | 'provider' | 'admin' | 'platform_owner'

export interface AuthUser {
  id: number
  login: string
  role: UserRole
  provider_id: number | null
  company?: string
  tenant_id?: number
  email?: string
  first_name?: string
  last_name?: string
  avatar_url?: string
  chatwoot_sso_url?: string | null
  is_platform_owner?: boolean
}

interface AuthContextValue {
  user: AuthUser | null
  role: UserRole | null
  provider_id: number | null
  isOwner: boolean
  isManager: boolean
  isProvider: boolean
  isPlatformOwner: boolean
  isLoading: boolean
  chatwootSsoUrl: string | null
  refreshUser: () => Promise<void>
}

export const AuthContext = createContext<AuthContextValue | null>(null)

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [user, setUser] = useState<AuthUser | null>(null)
  const [isLoading, setIsLoading] = useState<boolean>(true)

  const fetchCurrentUser = useCallback(async () => {
    const token = getAdminAccessToken()
    if (!token) {
      setUser(null)
      setIsLoading(false)
      return
    }

    try {
      const res = await apiClient.get<{ ok: boolean; data: AuthUser }>('/api/admin/auth/me')
      if (res?.ok && res?.data) {
        setUser(res.data)
      } else {
        setUser(null)
      }
    } catch {
      setUser(null)
    } finally {
      setIsLoading(false)
    }
  }, [])

  useEffect(() => {
    fetchCurrentUser()
  }, [fetchCurrentUser])

  const role: UserRole | null = user?.role ?? null
  const isOwner = role === 'owner' || role === 'admin'
  const isManager = role === 'manager'
  const isProvider = role === 'provider'
  const isPlatformOwner = Boolean(user?.is_platform_owner || role === 'platform_owner')
  const provider_id = user?.provider_id ?? null

  const chatwootSsoUrl = user?.chatwoot_sso_url || (typeof window !== 'undefined' ? localStorage.getItem('chatwoot_sso_url') : null)

  const value = useMemo<AuthContextValue>(
    () => ({
      user,
      role,
      provider_id,
      isOwner,
      isManager,
      isProvider,
      isPlatformOwner,
      isLoading,
      chatwootSsoUrl,
      refreshUser: fetchCurrentUser,
    }),
    [user, role, provider_id, isOwner, isManager, isProvider, isPlatformOwner, isLoading, chatwootSsoUrl, fetchCurrentUser]
  )

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>
}

export function useAuth(): AuthContextValue {
  const context = useContext(AuthContext)
  if (!context) {
    // Fail-closed default state for components rendered outside AuthProvider
    return {
      user: null,
      role: null,
      provider_id: null,
      isOwner: false,
      isManager: false,
      isProvider: false,
      isPlatformOwner: false,
      isLoading: false,
      chatwootSsoUrl: null,
      refreshUser: async () => {},
    }
  }
  return context
}
