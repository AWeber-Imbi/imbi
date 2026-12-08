import { ArrowUpRight } from 'lucide-react'

import { List, ListRow, Panel } from './ui'

const RESOURCES = [
  ['API docs', '/docs'],
  ['MCP server', '/mcp/'],
]

/** Links to the APIs of this Imbi, and how to connect the MCP server. */
export function Resources() {
  const base = window.location.origin
  return (
    <Panel title="Resources">
      <List>
        {RESOURCES.map(([name, path]) => (
          <ListRow key={name}>
            <a
              className="hover:text-primary text-secondary flex items-center justify-between"
              href={`${base}${path}`}
              rel="noreferrer"
              target="_blank"
            >
              {name}
              <ArrowUpRight className="text-tertiary size-3" />
            </a>
          </ListRow>
        ))}
      </List>
      <p className="text-overline text-tertiary mt-1 uppercase">
        Connect the MCP server
      </p>
      <code className="bg-secondary text-secondary rounded-md px-2.5 py-2 font-mono text-xs break-all">
        claude mcp add imbi --url {base}/mcp/
      </code>
    </Panel>
  )
}
