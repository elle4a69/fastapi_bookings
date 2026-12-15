import React, { createContext, useContext, useEffect, useState, useMemo, useCallback } from 'react'
import { getAdminAccessToken, apiClient } from '@/lib/api'
import { onWebLogout } from '@/lib/android-bridge'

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
  refreshUser: () => Promise<void>
}

export const AuthContext = createContext<AuthContextValue | null>(null)

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [user, setUser] = useState<AuthUser | null>(null)
  const [isLoading, setIsLoading] = useState<boolean>(true)

  const fetchCurrentUser = useCallback(async () => {
    const token = getAdminAccessToken()
    const headers: HeadersInit = token ? { Authorization: `Bearer ${token}` } : {}

    try {
      const res = await apiClient.get<{ ok: boolean; authenticated: boolean; data: AuthUser | null }>(
        '/api/admin/auth/session',
        { credentials: 'same-origin', headers }
      )
      if (res?.ok && res?.authenticated && res?.data) {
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

  useEffect(() => {
    const handleSessionEnded = () => {
      setUser(null)
      onWebLogout()
    }
    window.addEventListener('fb:admin-session-ended', handleSessionEnded)
    return () => {
      window.removeEventListener('fb:admin-session-ended', handleSessionEnded)
    }
  }, [])

  const role: UserRole | null = user?.role ?? null
  const isOwner = role === 'owner' || role === 'admin'
  const isManager = role === 'manager'
  const isProvider = role === 'provider'
  const isPlatformOwner = Boolean(user?.is_platform_owner || role === 'platform_owner')
  const provider_id = user?.provider_id ?? null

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
      refreshUser: fetchCurrentUser,
    }),
    [user, role, provider_id, isOwner, isManager, isProvider, isPlatformOwner, isLoading, fetchCurrentUser]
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
      refreshUser: async () => {},
    }
  }
  return context
}
