import type { components } from '@/types/api-generated'

// Swarm API types (ADR 0029), from the generated OpenAPI schema.

export type ProjectRun = Schemas['SwarmProjectRun']
export type RunStart = Schemas['SwarmRunStart']
export type Selection = Schemas['SwarmSelection']
export type Swarm = Schemas['Swarm']
export type SwarmCreate = Schemas['SwarmCreate']
export type SwarmRun = Schemas['SwarmRun']
export type SwarmRunState = SwarmRun['state']
export type SwarmSlack = Schemas['SwarmSlack']
export type SwarmVersion = Schemas['SwarmVersion']
export type SwarmVersionDetail = Schemas['SwarmVersionDetail']
export type SwarmWrite = Schemas['SwarmWrite']

type Schemas = components['schemas']
