import { ApiError } from '@/api/client'
import {
  createAgent,
  createPrompt,
  createPromptVersion,
  setPromptLabel,
  updateAgent,
} from '@/api/endpoints'
import { extractApiErrorDetail } from '@/lib/apiError'
import type { Agent, PromptVersion } from '@/types'

import {
  AGENT_PROMPT_LABEL,
  AGENT_PROMPT_NAMESPACE,
  type AgentDraft,
  agentPromptRef,
  isPromptChanged,
  parsePromptRef,
  promptVersionBody,
  settingsFromDraft,
  versionSummary,
} from './agentDraft'

export interface SaveAgentArgs {
  /**
   * The prompt version that the editor started from, if any. For a new
   * agent it is the version of the agent that is copied.
   */
  baseline: null | PromptVersion
  draft: AgentDraft
  /** The stored agent, or null for a new agent. */
  existing: Agent | null
  orgSlug: string
}

export interface SaveAgentResult {
  agent: Agent
  /** The prompt version that `stable` now points at, if this save wrote one. */
  promptVersion: null | number
}

export type SaveStep = 'agent' | 'prompt-label' | 'prompt-version'

/**
 * A save failed at `step`. `promptVersion` is set when a prompt version
 * was written before the failure, so the message can say so.
 */
export class AgentSaveError extends Error {
  readonly cause: unknown
  readonly promptVersion: null | number
  readonly step: SaveStep

  constructor(step: SaveStep, cause: unknown, promptVersion: null | number) {
    super(saveErrorMessage(step, cause, promptVersion))
    this.name = 'AgentSaveError'
    this.step = step
    this.cause = cause
    this.promptVersion = promptVersion
  }
}

/**
 * Save the editor draft. When the system prompt, the model, or a model
 * parameter changed, write a new prompt version (create the prompt if
 * it does not exist). Then create or update the agent with `prompt_ref`
 * set to `<namespace>/<org-slug>.<slug>@stable` and `prompt_version` set
 * to the new version, so that one save writes one agent version that
 * records both. Then move the `stable` label to the new version. The
 * label moves last because other consumers read `stable`: when the API
 * refuses the agent (for example `owner_team_forbidden`), the label must
 * stay where it was. The agent write does not need the label, because
 * `prompt_version` pins the version.
 *
 * When the prompt did not change, `prompt_version` stays as it is. An
 * agent saved before `prompt_version` existed has none; it then gets
 * the number of the version that the editor loaded.
 *
 * Each step runs only when the step before it succeeded. A failure
 * throws AgentSaveError with the step that failed.
 */
export async function saveAgent({
  baseline,
  draft,
  existing,
  orgSlug,
}: SaveAgentArgs): Promise<SaveAgentResult> {
  const target = promptTarget(existing, draft.slug, orgSlug)
  let promptRef = existing?.prompt_ref ?? null
  let promptVersion: null | number = null

  // A new agent has no prompt yet, so any prompt content is a change.
  if (isPromptChanged(draft.prompt, existing ? baseline : null)) {
    const body = promptVersionBody(
      draft.prompt,
      baseline,
      `Saved from the ${draft.name} agent editor`,
    )
    try {
      promptVersion = await writePromptVersion(
        orgSlug,
        target,
        draft.name,
        body,
      )
    } catch (error) {
      throw new AgentSaveError('prompt-version', error, null)
    }
    promptRef = agentPromptRef(target.namespace, target.slug)
  }

  const document = {
    icon: draft.icon || null,
    name: draft.name.trim(),
    prompt_ref: promptRef,
    prompt_version: promptVersion ?? currentPromptVersion(existing, baseline),
    settings: settingsFromDraft(draft.settings),
    slack_channel: draft.slackChannel.trim() || null,
    slug: existing?.slug ?? draft.slug,
    subagents: draft.subagents,
    tags: draft.tags.map((t) => t.slug),
    team: draft.team,
    tools: draft.tools,
    version_summary: versionSummary(existing, draft, promptVersion),
  }
  let agent: Agent
  try {
    agent = existing
      ? await updateAgent(orgSlug, existing.slug, document)
      : await createAgent(orgSlug, { ...document, enabled: true })
  } catch (error) {
    throw new AgentSaveError('agent', error, promptVersion)
  }
  if (promptVersion !== null) {
    try {
      await setPromptLabel(
        target.namespace,
        target.slug,
        AGENT_PROMPT_LABEL,
        promptVersion,
        orgSlug,
      )
    } catch (error) {
      throw new AgentSaveError('prompt-label', error, promptVersion)
    }
  }
  return { agent, promptVersion }
}

/** The prompt version that a stored agent uses now, if known. */
function currentPromptVersion(
  existing: Agent | null,
  baseline: null | PromptVersion,
): null | number {
  if (!existing?.prompt_ref) return null
  return existing.prompt_version ?? baseline?.n ?? null
}

/**
 * The prompt that a save writes to. Prompts are global, but agent slugs
 * are unique only in an organization. Thus a prompt slug in the agent
 * namespace starts with the organization slug, so that an agent cannot
 * write to the prompt of an agent in another organization that has the
 * same slug. A stored reference to an unscoped agent prompt (from
 * before this rule) moves to the scoped prompt on the next prompt
 * change. A reference to a different namespace stays as it is.
 */
function promptTarget(
  existing: Agent | null,
  draftSlug: string,
  orgSlug: string,
): { namespace: string; slug: string } {
  const stored = existing?.prompt_ref
    ? parsePromptRef(existing.prompt_ref)
    : null
  if (
    stored &&
    (stored.namespace !== AGENT_PROMPT_NAMESPACE ||
      stored.slug.startsWith(`${orgSlug}.`))
  )
    return stored
  return {
    namespace: AGENT_PROMPT_NAMESPACE,
    slug: `${orgSlug}.${stored?.slug ?? existing?.slug ?? draftSlug}`,
  }
}

function saveErrorMessage(
  step: SaveStep,
  cause: unknown,
  promptVersion: null | number,
): string {
  const detail = extractApiErrorDetail(cause)
  if (step === 'prompt-version')
    return `Could not save the system prompt and model to the prompt CMS: ${detail}. Nothing was saved.`
  if (step === 'prompt-label')
    return `Saved prompt version ${promptVersion} and the agent, but could not move the ${AGENT_PROMPT_LABEL} label to it: ${detail}. The agent uses version ${promptVersion}.`
  if (promptVersion !== null)
    return `Saved prompt version ${promptVersion}, but could not save the agent: ${detail}. The ${AGENT_PROMPT_LABEL} label did not move.`
  return `Could not save the agent: ${detail}.`
}

/**
 * Write a new version of the prompt and return its number. When the
 * prompt does not exist, create it; its first version is the body.
 */
async function writePromptVersion(
  orgSlug: string,
  target: { namespace: string; slug: string },
  agentName: string,
  body: ReturnType<typeof promptVersionBody>,
): Promise<number> {
  try {
    const version = await createPromptVersion(
      target.namespace,
      target.slug,
      body,
      orgSlug,
    )
    return version.n
  } catch (error) {
    if (!(error instanceof ApiError) || error.status !== 404) throw error
    // Create only the agent's own prompt. A 404 for a default prompt
    // that the agent refers to is an error.
    if (target.namespace !== AGENT_PROMPT_NAMESPACE) throw error
  }
  const prompt = await createPrompt(
    {
      default_label: AGENT_PROMPT_LABEL,
      description: `System prompt and model for the ${agentName} agent.`,
      kind: 'generative',
      name: agentName,
      namespace: target.namespace,
      slug: target.slug,
      version: body,
    },
    orgSlug,
  )
  return prompt.latest_version || 1
}
