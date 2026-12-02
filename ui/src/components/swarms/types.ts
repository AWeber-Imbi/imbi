import type { components } from '@/types/api-generated'

// Swarm API types (ADR 0029), from the generated OpenAPI schema.

export type ProjectRun = Schemas['ProjectRun']
export type RunStart = Schemas['RunStart']
export type Selection = Schemas['Selection']
export type Swarm = Schemas['Swarm']
export type SwarmRun = Schemas['imbi__api__endpoints__swarms__Run']
export type SwarmRunState = SwarmRun['state']
export type SwarmVersion = Schemas['SwarmVersion']
export type SwarmVersionDetail = Schemas['SwarmVersionDetail']

type Schemas = components['schemas']
