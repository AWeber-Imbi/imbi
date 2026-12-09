import { useState } from 'react'

import { AlertCircle, Save, X } from 'lucide-react'

import { ErrorBanner } from '@/components/ui/error-banner'
import { IconPicker } from '@/components/ui/icon-picker'
import { Label } from '@/components/ui/label'
import { RequiredAsterisk } from '@/components/ui/required-asterisk'
import { Textarea } from '@/components/ui/textarea'
import type { Organization, OrganizationCreate } from '@/types'

import { Button } from '../../ui/button'
import { Card, CardContent } from '../../ui/card'
import { FormField } from '../../ui/form-field'
import { Input } from '../../ui/input'
import { FieldGroupsEditor } from './FieldGroupsEditor'

interface OrganizationFormProps {
  error?: null | { message?: string; response?: { data?: { detail?: string } } }
  isLoading?: boolean
  onCancel: () => void
  onSave: (org: OrganizationCreate) => void
  organization: null | Organization
}

export function OrganizationForm({
  error,
  isLoading = false,
  onCancel,
  onSave,
  organization,
}: OrganizationFormProps) {
  const isEditing = !!organization

  const [name, setName] = useState(organization?.name || '')
  const [slug, setSlug] = useState(organization?.slug || '')
  const [description, setDescription] = useState(
    organization?.description || '',
  )
  const [icon, setIcon] = useState(organization?.icon || '')
  const [slackTeamId, setSlackTeamId] = useState(
    organization?.slack_team_id || '',
  )
  const [timezone, setTimezone] = useState(organization?.timezone || 'UTC')
  const [fieldGroups, setFieldGroups] = useState(
    organization?.field_groups ?? [],
  )
  const [errors, setErrors] = useState<Record<string, string>>({})

  const validate = () => {
    const newErrors: Record<string, string> = {}
    if (!name.trim()) newErrors.name = 'Organization name is required'
    if (!slug.trim()) newErrors.slug = 'Slug is required'
    if (slackTeamId.trim() && !/^[A-Z0-9]+$/.test(slackTeamId.trim())) {
      newErrors.slackTeamId =
        'A Slack team ID has only capital letters and numbers, for example T012AB3CD'
    }
    if (fieldGroups.some((g) => !g.label.trim())) {
      newErrors.fieldGroups = 'Every field group needs a label'
    } else if (
      new Set(fieldGroups.map((g) => g.slug)).size !== fieldGroups.length
    ) {
      newErrors.fieldGroups = 'Two field groups have the same slug'
    }
    if (slug && !/^[a-z0-9][a-z0-9-]{0,62}$/.test(slug)) {
      newErrors.slug =
        'Slug must be 1 to 63 characters, lowercase, start with a letter or number, and can only contain letters, numbers, and hyphens'
    }
    setErrors(newErrors)
    return Object.keys(newErrors).length === 0
  }

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault()
    if (!validate()) return

    onSave({
      ...(isEditing && {
        field_groups: fieldGroups.map((g) => ({ ...g, label: g.label.trim() })),
      }),
      description: description.trim() || null,
      icon: icon.trim() || null,
      name: name.trim(),
      slack_team_id: slackTeamId.trim() || null,
      slug: slug.trim(),
      timezone: timezone.trim() || 'UTC',
    })
  }

  const handleNameChange = (value: string) => {
    setName(value)
    if (!isEditing) {
      setSlug(
        value
          .toLowerCase()
          .replace(/[^a-z0-9\s-]/g, '')
          .replace(/\s+/g, '-')
          .replace(/-+/g, '-')
          .replace(/^-/, '')
          .trim(),
      )
    }
  }

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex items-center justify-between">
        <div>
          <h2 className="text-primary text-base font-medium">
            {isEditing ? 'Edit Organization' : 'Create New Organization'}
          </h2>
          <p className="text-secondary mt-1 text-sm">
            {isEditing
              ? 'Update organization information and settings'
              : 'Create a new organization to group projects and control access'}
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Button disabled={isLoading} onClick={onCancel} variant="outline">
            <X className="mr-2 size-4" />
            Cancel
          </Button>
          <Button
            className="bg-action text-action-foreground hover:bg-action-hover"
            disabled={isLoading}
            onClick={handleSubmit}
          >
            <Save className="mr-2 size-4" />
            {isLoading
              ? 'Saving...'
              : isEditing
                ? 'Save Changes'
                : 'Create Organization'}
          </Button>
        </div>
      </div>

      {error && (
        <ErrorBanner
          error={error}
          message={
            error?.response?.data?.detail ||
            error?.message ||
            'An error occurred'
          }
          title="Failed to save organization"
        />
      )}

      {/* Form */}
      <form className="space-y-6" onSubmit={handleSubmit}>
        <Card>
          <CardContent className="space-y-4 pt-6">
            <div
              className={`grid grid-cols-1 gap-4 ${!isEditing ? 'md:grid-cols-2' : ''}`}
            >
              <div>
                <Label className="text-secondary mb-1.5 block text-sm">
                  Organization Name <RequiredAsterisk />
                </Label>
                <Input
                  className={` ${errors.name ? 'border-red-500' : ''}`}
                  disabled={isLoading}
                  onChange={(e) => handleNameChange(e.target.value)}
                  placeholder="e.g., Engineering"
                  value={name}
                />
                {errors.name && (
                  <div className="text-danger mt-1 flex items-center gap-1 text-xs">
                    <AlertCircle className="size-3" />
                    {errors.name}
                  </div>
                )}
              </div>

              {!isEditing && (
                <div>
                  <Label className="text-secondary mb-1.5 block text-sm">
                    Slug <RequiredAsterisk />
                  </Label>
                  <Input
                    className={` ${errors.slug ? 'border-red-500' : ''}`}
                    disabled={isLoading}
                    onChange={(e) => setSlug(e.target.value)}
                    placeholder="e.g., engineering"
                    value={slug}
                  />
                  {errors.slug && (
                    <div className="text-danger mt-1 flex items-center gap-1 text-xs">
                      <AlertCircle className="size-3" />
                      {errors.slug}
                    </div>
                  )}
                </div>
              )}
            </div>

            <div>
              <Label className="text-secondary mb-1.5 block text-sm">
                Description
              </Label>
              <Textarea
                className="resize-none rounded-lg"
                disabled={isLoading}
                onChange={(e) => setDescription(e.target.value)}
                placeholder="Brief description of the organization's purpose"
                rows={3}
                value={description}
              />
            </div>

            <div>
              <Label className="text-secondary mb-1.5 block text-sm">
                Icon
              </Label>
              <IconPicker onChange={setIcon} value={icon} />
            </div>

            <FormField
              description="The Slack bot serves only the members of this organization, in the workspace with this ID. Empty: no Slack workspace."
              error={errors.slackTeamId}
              htmlFor="org-slack-team-id"
              label="Slack team ID"
              touched
            >
              <Input
                className="font-mono"
                disabled={isLoading}
                id="org-slack-team-id"
                onChange={(e) => setSlackTeamId(e.target.value)}
                placeholder="T012AB3CD"
                value={slackTeamId}
              />
            </FormField>

            <FormField
              description="The IANA time zone that gives organization dates, such as release periods, one meaning."
              htmlFor="org-timezone"
              label="Time zone"
            >
              <Input
                disabled={isLoading}
                id="org-timezone"
                onChange={(e) => setTimezone(e.target.value)}
                placeholder="America/New_York"
                value={timezone}
              />
            </FormField>

            {isEditing && (
              <FormField
                description="Groups for the Project details card, in this order. A blueprint property names its group in its x-ui settings. Fields with no group show under Other."
                error={errors.fieldGroups}
                label="Field groups"
                touched
              >
                <FieldGroupsEditor
                  disabled={isLoading}
                  onChange={setFieldGroups}
                  value={fieldGroups}
                />
              </FormField>
            )}
          </CardContent>
        </Card>
      </form>
    </div>
  )
}
