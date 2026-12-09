import type { ReactNode } from 'react'

import { Card } from '@/components/ui/card'
import {
  Field,
  FieldContent,
  FieldDescription,
  FieldLabel,
} from '@/components/ui/field'
import { cn } from '@/lib/utils'

/** One setting: its label and description, and its control at the right. */
export function SettingRow({
  children,
  className,
  description,
  htmlFor,
  label,
}: {
  children: ReactNode
  className?: string
  description: string
  htmlFor?: string
  label: string
}) {
  return (
    <Field
      className={cn(
        'justify-between gap-6 px-6 has-[>[data-slot=field-content]]:items-center',
        className,
      )}
      orientation="horizontal"
    >
      <FieldContent className="min-w-0">
        <FieldLabel
          className="text-primary text-[15px] font-medium"
          htmlFor={htmlFor}
        >
          {label}
        </FieldLabel>
        <FieldDescription className="text-tertiary text-[13.5px]">
          {description}
        </FieldDescription>
      </FieldContent>
      {children}
    </Field>
  )
}

/** A Settings card with the hairline border. */
export function SettingsCard({
  children,
  className,
}: {
  children: ReactNode
  className?: string
}) {
  return <Card className={cn('border-[0.5px]', className)}>{children}</Card>
}

/** The title and the description of a Settings card. */
export function SettingsHeading({
  description,
  title,
}: {
  description?: ReactNode
  title: string
}) {
  return (
    <div>
      <h2 className="text-primary text-[18px] font-medium">{title}</h2>
      {description && (
        <p className="text-tertiary mt-0.5 text-[13.5px]">{description}</p>
      )}
    </div>
  )
}
