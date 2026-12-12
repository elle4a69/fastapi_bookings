import { LogOutIcon, SettingsIcon, UserRoundIcon } from "lucide-react"
import { useNavigate } from "react-router-dom"

import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuGroup,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { cn } from "@/lib/utils"
import { endAdminSession } from "@/lib/api"
import { useAuth } from "@/context/auth-context"

type UserMenuProps = {
  compact?: boolean
  className?: string
}

export function UserMenu({ compact = false, className }: UserMenuProps) {
  const navigate = useNavigate()
  const { user, role, isProvider } = useAuth()

  const handleLogout = () => {
    endAdminSession(navigate)
  }

  const roleLabel =
    role === 'owner' || role === 'admin' ? 'Owner / Admin' :
    role === 'manager' ? 'Manager' :
    role === 'provider' ? 'Technician / Provider' :
    role === 'platform_owner' ? 'Platform Owner' :
    role ?? 'Signed Out'

  const initials = (user?.first_name && user?.last_name)
    ? `${user.first_name[0]}${user.last_name[0]}`.toUpperCase()
    : (user?.login || 'Admin').slice(0, 2).toUpperCase()

  const displayName = (user?.first_name || user?.last_name)
    ? `${user.first_name || ''} ${user.last_name || ''}`.trim()
    : (user?.login || 'Staff Member')

  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <button
          type="button"
          aria-label={user?.login ? `${displayName}${role ? ` (${roleLabel})` : ''}` : "User profile menu"}
          className={cn(
            "flex min-w-0 items-center gap-2 rounded-lg p-1.5 text-left outline-none transition-colors hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring",
            compact ? "max-w-48" : "w-full",
            className,
          )}
        >
          <Avatar className="h-8 w-8">
            {user?.avatar_url && (
              <AvatarImage src={user.avatar_url} alt={displayName} />
            )}
            <AvatarFallback className="text-xs bg-primary text-primary-foreground font-semibold">{initials}</AvatarFallback>
          </Avatar>
          <span className="min-w-0 flex-1 group-data-[collapsible=icon]:hidden">
            <span className="block truncate text-sm font-medium">{displayName}</span>
            <span className="block truncate text-xs text-muted-foreground">{roleLabel}</span>
          </span>
        </button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="min-w-56">
        <DropdownMenuLabel>
          <span className="block text-sm text-foreground">{displayName}</span>
          {user?.email && <span className="block text-xs text-muted-foreground truncate">{user.email}</span>}
          <span className="font-normal text-xs text-muted-foreground capitalize">
            {role ? `${roleLabel} workspace` : 'Signed Out'}
          </span>
        </DropdownMenuLabel>
        <DropdownMenuSeparator />
        <DropdownMenuGroup>
          <DropdownMenuItem onSelect={() => navigate(isProvider ? '/admin/my-profile' : '/admin')}>
            <UserRoundIcon />
            {isProvider ? 'My Profile' : 'Account'}
          </DropdownMenuItem>
          {!isProvider && (
            <DropdownMenuItem onSelect={() => navigate('/admin/settings/business')}>
              <SettingsIcon />
              Business settings
            </DropdownMenuItem>
          )}
        </DropdownMenuGroup>
        <DropdownMenuSeparator />
        <DropdownMenuGroup>
          <DropdownMenuItem variant="destructive" onSelect={handleLogout}>
            <LogOutIcon />
            Log out
          </DropdownMenuItem>
        </DropdownMenuGroup>
      </DropdownMenuContent>
    </DropdownMenu>
  )
}
