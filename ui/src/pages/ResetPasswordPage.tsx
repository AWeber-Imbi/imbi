import { useState } from 'react'

import { Link, useSearchParams } from 'react-router-dom'

import { confirmPasswordReset } from '@/api/endpoints'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { usePageTitle } from '@/hooks/usePageTitle'
import { extractApiErrorDetail } from '@/lib/apiError'

/**
 * Sets a password with the token of a password reset email, for
 * example the email of an organization invite. No sign-in is needed.
 */
export function ResetPasswordPage() {
  usePageTitle('Set password')
  const [searchParams] = useSearchParams()
  const token = searchParams.get('token') ?? ''
  const [password, setPassword] = useState('')
  const [confirm, setConfirm] = useState('')
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)
  const [done, setDone] = useState(false)

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (password !== confirm) {
      setError('The passwords are not the same')
      return
    }
    setError('')
    setSaving(true)
    try {
      await confirmPasswordReset(token, password)
      setDone(true)
    } catch (err: unknown) {
      setError(extractApiErrorDetail(err, 'The password was not set.'))
    } finally {
      setSaving(false)
    }
  }

  return (
    <div className="bg-tertiary flex min-h-screen items-center justify-center">
      <div className="border-tertiary bg-primary w-full max-w-md rounded-xl border p-8">
        <h1 className="text-primary mb-6 text-xl font-semibold">
          Set your password
        </h1>
        {!token ? (
          <p className="text-secondary text-sm">
            The link has no token. Use the link in your email.
          </p>
        ) : done ? (
          <div className="space-y-4">
            <p className="text-secondary text-sm">Your password is set.</p>
            <Button asChild className="w-full">
              <Link to="/login">Go to sign in</Link>
            </Button>
          </div>
        ) : (
          <form className="space-y-4" onSubmit={handleSubmit}>
            {error && (
              <p className="text-danger text-sm" role="alert">
                {error}
              </p>
            )}
            <div>
              <Label className="mb-1.5 block text-sm" htmlFor="new-password">
                New password
              </Label>
              <Input
                autoComplete="new-password"
                id="new-password"
                onChange={(e) => {
                  setPassword(e.target.value)
                  setError('')
                }}
                type="password"
                value={password}
              />
            </div>
            <div>
              <Label
                className="mb-1.5 block text-sm"
                htmlFor="confirm-password"
              >
                Confirm password
              </Label>
              <Input
                autoComplete="new-password"
                id="confirm-password"
                onChange={(e) => {
                  setConfirm(e.target.value)
                  setError('')
                }}
                type="password"
                value={confirm}
              />
            </div>
            <Button
              className="w-full"
              disabled={saving || !password || !confirm}
              type="submit"
            >
              {saving ? 'Setting password...' : 'Set password'}
            </Button>
          </form>
        )}
      </div>
    </div>
  )
}
