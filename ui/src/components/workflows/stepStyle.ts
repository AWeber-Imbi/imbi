import {
  Bot,
  BrainCircuit,
  Clock,
  Code,
  type LucideIcon,
  Mail,
  MessageSquare,
  Play,
  Rocket,
  RotateCcw,
  ScrollText,
  Sparkles,
  Split,
  SquareFunction,
  Tag,
  Ticket,
  TicketCheck,
  TicketPlus,
  Timer,
  UserCheck,
  Webhook,
} from 'lucide-react'

import type { StepCategory } from './types'

const ICONS: Record<string, LucideIcon> = {
  agent: Bot,
  assign_ticket: UserCheck,
  condition: Split,
  create_ticket: TicketPlus,
  deploy: Rocket,
  email: Mail,
  get_ticket: Ticket,
  llm_call: BrainCircuit,
  manual: Play,
  model_decision: Sparkles,
  release: Tag,
  rollback: RotateCcw,
  schedule: Clock,
  script: Code,
  search_logs: ScrollText,
  slack: MessageSquare,
  slack_message: MessageSquare,
  update_ticket: TicketCheck,
  wait: Timer,
  webhook: Webhook,
}

// Category tiles follow the mockup (logic blue, action green), which
// matches design.md's knowledge-graph node colours. The mockup's amber
// trigger tile is gray here: design.md keeps amber for the brand,
// primary actions, and warnings.
export const CATEGORY_TILE: Record<StepCategory, string> = {
  action: 'bg-success text-success',
  logic: 'bg-info text-info',
  trigger: 'bg-tertiary text-secondary',
}

export const CATEGORY_LABEL: Record<StepCategory, string> = {
  action: 'Actions',
  logic: 'Logic',
  trigger: 'Triggers',
}

export const CATEGORY_ORDER: StepCategory[] = ['trigger', 'logic', 'action']

export function stepIcon(type: string): LucideIcon {
  return ICONS[type] ?? SquareFunction
}
