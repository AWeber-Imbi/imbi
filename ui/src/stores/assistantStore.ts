import { create } from 'zustand'

/** The entity on the page the reader is on, offered as chat context. */
export interface AssistantPageContext {
  id: string
  name: string
  slug?: string
  type: string
}

interface ActiveToolUse {
  id: string
  input: string
  name: string
}

interface AssistantMessage {
  content: string
  id: string
  isStreaming?: boolean
  role: 'assistant' | 'user'
  timestamp: Date
  toolUse?: ActiveToolUse[]
}

interface AssistantStore {
  activeToolUse: ActiveToolUse | null
  addMessage: (message: AssistantMessage) => void
  addPageContext: (context: AssistantPageContext) => void
  addPendingToolUse: (tool: ActiveToolUse) => void
  appendStreamingContent: (text: string) => void
  clearConversation: () => void
  clearStreamingContent: () => void
  currentConversationId: null | string
  // The type:id keys of the contexts the reader removed from this new chat.
  dismissedPageContexts: string[]
  dismissPageContext: () => void
  finishStreaming: (messageId: string) => void

  isExpanded: boolean
  isStreaming: boolean
  messages: AssistantMessage[]
  // The page contexts that mounted pages registered, in mount order.
  pageContexts: AssistantPageContext[]
  pendingToolUses: ActiveToolUse[]
  removePageContext: (context: AssistantPageContext) => void
  setActiveToolUse: (tool: ActiveToolUse | null) => void
  setCurrentConversation: (id: null | string) => void
  setExpanded: (expanded: boolean) => void
  setMessages: (messages: AssistantMessage[]) => void
  startStreaming: () => void
  streamingContent: string
}

export const useAssistantStore = create<AssistantStore>()((set, get) => ({
  activeToolUse: null,
  addMessage: (message) =>
    set((state) => ({
      messages: [...state.messages, message],
    })),
  addPageContext: (context) =>
    set((state) => ({ pageContexts: [...state.pageContexts, context] })),
  addPendingToolUse: (tool) =>
    set((state) => ({
      pendingToolUses: [...state.pendingToolUses, tool],
    })),
  appendStreamingContent: (text) =>
    set((state) => ({
      streamingContent: state.streamingContent + text,
    })),
  clearConversation: () =>
    set({
      activeToolUse: null,
      currentConversationId: null,
      // A new conversation offers the page context again.
      dismissedPageContexts: [],
      isStreaming: false,
      messages: [],
      pendingToolUses: [],
      streamingContent: '',
    }),
  clearStreamingContent: () => set({ streamingContent: '' }),
  currentConversationId: null,
  dismissedPageContexts: [],
  dismissPageContext: () => {
    const shown = selectPageContext(get())
    if (!shown) return
    set((state) => ({
      dismissedPageContexts: [...state.dismissedPageContexts, pageKey(shown)],
    }))
  },
  finishStreaming: (messageId) => {
    const state = get()
    const hasOutput =
      state.streamingContent.trim().length > 0 ||
      state.pendingToolUses.length > 0

    if (!hasOutput) {
      set({
        activeToolUse: null,
        isStreaming: false,
        pendingToolUses: [],
        streamingContent: '',
      })
      return
    }

    const assistantMessage: AssistantMessage = {
      content: state.streamingContent,
      id: messageId,
      role: 'assistant',
      timestamp: new Date(),
      toolUse:
        state.pendingToolUses.length > 0 ? state.pendingToolUses : undefined,
    }
    set({
      activeToolUse: null,
      isStreaming: false,
      messages: [...state.messages, assistantMessage],
      pendingToolUses: [],
      streamingContent: '',
    })
  },

  isExpanded: false,

  isStreaming: false,

  messages: [],

  pageContexts: [],

  pendingToolUses: [],

  removePageContext: (context) =>
    set((state) => ({
      pageContexts: state.pageContexts.filter((c) => c !== context),
    })),

  setActiveToolUse: (tool) => set({ activeToolUse: tool }),

  setCurrentConversation: (id) =>
    set({
      activeToolUse: null,
      currentConversationId: id,
      isStreaming: false,
      messages: [],
      pendingToolUses: [],
      streamingContent: '',
    }),

  setExpanded: (expanded) => set({ isExpanded: expanded }),

  setMessages: (messages) => set({ messages }),

  startStreaming: () =>
    set({
      activeToolUse: null,
      isStreaming: true,
      pendingToolUses: [],
      streamingContent: '',
    }),

  streamingContent: '',
}))

/**
 * The page context to offer: the innermost mounted entity, unless the
 * reader removed it from this new chat.
 */
export function selectPageContext(state: {
  dismissedPageContexts: string[]
  pageContexts: AssistantPageContext[]
}): AssistantPageContext | null {
  let top: AssistantPageContext | null = null
  for (const context of state.pageContexts) {
    if (!top || rank(context) >= rank(top)) top = context
  }
  return top && !state.dismissedPageContexts.includes(pageKey(top)) ? top : null
}

function pageKey(context: AssistantPageContext): string {
  return `${context.type}:${context.id}`
}

// React runs child effects first, so mount order cannot say which entity
// is inside which. A ticket or document opens inside a project, never
// the other way round.
// ponytail: fixed rank; use a React context depth if entities nest deeper.
function rank(context: AssistantPageContext): number {
  return context.type === 'Project' ? 0 : 1
}
