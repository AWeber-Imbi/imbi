import {
  Activity,
  BookOpen,
  Bot,
  BrainCircuit,
  Clock,
  Code,
  Globe,
  type LucideIcon,
  Mail,
  MessageSquare,
  Play,
  Repeat,
  Rocket,
  RotateCcw,
  ScrollText,
  SmilePlus,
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
  for_each: Repeat,
  get_ticket: Ticket,
  http: Globe,
  llm_call: BrainCircuit,
  manual: Play,
  memory_edit: BookOpen,
  memory_read: BookOpen,
  model_decision: Sparkles,
  release: Tag,
  report_check: Activity,
  rollback: RotateCcw,
  schedule: Clock,
  script: Code,
  search_logs: ScrollText,
  slack: MessageSquare,
  slack_message: MessageSquare,
  slack_reaction: SmilePlus,
  ticket_commented: MessageSquare,
  ticket_fields_changed: Ticket,
  ticket_labels_changed: Ticket,
  ticket_state_changed: Ticket,
  update_ticket: TicketCheck,
  wait: Timer,
  webhook: Webhook,
}

// Tiles follow the outline editor design: logic purple, action blue,
// agents green. The trigger tile is gray: design.md keeps amber for the
// brand, primary actions, and warnings.
const CATEGORY_TILE: Record<StepCategory, string> = {
  action: 'bg-info text-info',
  logic: 'bg-accent text-accent',
  trigger: 'bg-secondary text-secondary',
}

/** What a step is for: the groups of the Add step dialog. */
export const PURPOSES = [
  { label: 'Decide', types: ['condition', 'llm_call', 'model_decision'] },
  { label: 'Repeat and wait', types: ['for_each', 'wait'] },
  {
    label: 'Run code and agents',
    types: ['agent', 'run_swarm', 'run_workflow', 'script'],
  },
  {
    label: 'Tickets',
    types: [
      'assign_ticket',
      'create_ticket',
      'get_ticket',
      'report_check',
      'update_ticket',
    ],
  },
  { label: 'Memory', types: ['memory_edit', 'memory_read'] },
  { label: 'Notify', types: ['email', 'slack'] },
  { label: 'Deploy and release', types: ['deploy', 'release', 'rollback'] },
  { label: 'Observe', types: ['search_logs'] },
  { label: 'HTTP request', types: ['http'] },
] as const

/** The purpose of a step type. The steps of plugins (PagerDuty,
 * Grafana) all observe. */
// ponytail: a plugin step that does not observe needs a purpose in its
// descriptor.
export function purposeOf(type: string): string {
  return (
    PURPOSES.find((p) => (p.types as readonly string[]).includes(type))
      ?.label ?? 'Observe'
  )
}

export function stepIcon(type: string): LucideIcon {
  return ICONS[type] ?? SquareFunction
}

export function tileClass(type: string, category: StepCategory): string {
  return type === 'agent' ? 'bg-success text-success' : CATEGORY_TILE[category]
}
