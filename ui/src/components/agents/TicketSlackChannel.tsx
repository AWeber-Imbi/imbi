import { MessagesSquare } from 'lucide-react'

import { startTicketSlackChannel } from '@/api/endpoints'
import { Button } from '@/components/ui/button'
import type { Ticket } from '@/types'

import { errorMessage, useTicketMutation } from './taskQueries'

/**
 * Open the Slack code channel of a ticket, or ask the Slack bot to make
 * one. The bot invites the caller and sends a direct message when the
 * channel is ready.
 */
export function TicketSlackChannel({
  orgSlug,
  task,
}: {
  orgSlug: string
  task: Ticket
}) {
  const start = useTicketMutation(orgSlug, task.short_id, () =>
    startTicketSlackChannel(orgSlug, task.short_id),
  )
  if (task.slack_channel_id) {
    return (
      <Button asChild size="sm" title="Open in Slack" variant="outline">
        <a
          aria-label="Open in Slack"
          href={`https://slack.com/app_redirect?channel=${encodeURIComponent(task.slack_channel_id)}`}
          rel="noreferrer"
          target="_blank"
        >
          <MessagesSquare className="size-4" />
        </a>
      </Button>
    )
  }
  return (
    <>
      <Button
        aria-label="Start in Slack"
        disabled={start.isPending || start.isSuccess}
        onClick={() => start.mutate(undefined)}
        size="sm"
        title="Start in Slack"
        variant="outline"
      >
        <MessagesSquare className="size-4" />
      </Button>
      {start.isSuccess && (
        <span className="text-secondary text-xs" role="status">
          Check Slack for the channel.
        </span>
      )}
      {start.error && (
        <span className="text-danger text-xs" role="alert">
          {errorMessage(start.error)}
        </span>
      )}
    </>
  )
}
