import { useTranslation } from 'react-i18next'
import { CheckboxField } from './FormControls'
import { useAuth } from '../hooks/use-auth'

// Superuser-only waiver of the outbound address check for one Source/Target.
// Everyone else sees nothing; the server refuses their grant with 403 anyway.
// `locked`: the server re-checks the unchanged URL without the waiver and
// refuses, so the stored waiver can only be removed together with a new URL.
export default function InternalTargetField({ id, checked, onChange, disabled = false, locked = false }) {
  const { t } = useTranslation()
  const { user } = useAuth() ?? {}
  if (user?.is_superuser !== true) return null
  return (
    <div className="space-y-1" data-testid={`${id}-field`}>
      <CheckboxField
        id={id}
        label={t('settings.connector.allow_internal_target', 'Allow an internal address')}
        checked={locked || checked}
        onChange={(event) => onChange(event.target.checked)}
        disabled={disabled || locked}
        help={locked
          ? t(
            'settings.connector.allow_internal_target_locked',
            'This permission stays on while the address is unchanged. To remove it, change the URL to a public address first.',
          )
          : t(
            'settings.connector.allow_internal_target_help',
            'Lets this connection reach a host in a private or local network, such as a Jira server in the same Docker network. The stored token is then sent to that host. Only superusers can change this.',
          )}
        aria-describedby={`${id}-help`}
        data-testid={id}
      />
    </div>
  )
}
