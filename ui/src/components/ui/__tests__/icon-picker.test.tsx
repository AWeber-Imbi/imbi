import { Bot } from 'lucide-react'
import { beforeAll, describe, expect, it, vi } from 'vitest'

import { apiUrl } from '@/api/client'
import { getUploadUrl, uploadFile } from '@/api/endpoints'
import { AvatarPicker, IconPicker } from '@/components/ui/icon-picker'
import { iconRegistry } from '@/lib/icon-registry'
import { iconSet as lucideSet } from '@/lib/icon-sets/lucide'
import { fireEvent, render, screen, waitFor } from '@/test/utils'

vi.mock('@/api/endpoints', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/endpoints')>()),
  uploadFile: vi.fn().mockResolvedValue({ id: 'abc123' }),
}))

// The real sets have thousands of icons each and are slow to load. These
// small sets keep more than one group, and a "bot" icon in each set.
const { smallSet } = vi.hoisted(() => ({
  smallSet: (id: string, label: string) => ({
    iconSet: {
      description: label,
      icons: ['bot', 'box'].map((name) => ({
        label: name,
        value: `${id}-${name}`,
      })),
      id,
      label,
      resolve: (value: string) =>
        value.startsWith(`${id}-`) ? () => null : null,
      resolveUrl: () => null,
      valueFormat: `${id}-{name}`,
    },
  }),
}))
vi.mock('@/lib/icon-sets/aws', () => smallSet('aws', 'AWS'))
vi.mock('@/lib/icon-sets/devicon', () => smallSet('devicon', 'Devicon'))
vi.mock('@/lib/icon-sets/phosphor', () => smallSet('phosphor', 'Phosphor'))
vi.mock('@/lib/icon-sets/simple-icons', () =>
  smallSet('simple-icons', 'Simple Icons'),
)
vi.mock('@/lib/icon-sets/tabler', () => smallSet('tabler', 'Tabler'))

vi.mock('@/contexts/OrganizationContext', () => ({
  useOptionalOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))

beforeAll(() => {
  iconRegistry.register(lucideSet)
})

function open(onChange = vi.fn(), value?: string) {
  render(<IconPicker fallback={<Bot />} onChange={onChange} value={value} />)
  fireEvent.click(
    screen.getByRole('button', {
      name: value ? /Change icon$/ : 'Icon preview: none. Choose an icon',
    }),
  )
  return onChange
}

function search(text: string) {
  const input = screen.getByRole('combobox', { name: 'Search icons' })
  fireEvent.change(input, { target: { value: text } })
  return input
}

function selected() {
  return screen
    .getAllByRole('option')
    .find((option) => option.getAttribute('aria-selected') === 'true')
}

describe('IconPicker', () => {
  it('ranks the icons named after the search first', async () => {
    open()
    search('square')
    await waitFor(() =>
      expect(screen.getAllByRole('option')[0]).toHaveAccessibleName(
        'Square (Lucide)',
      ),
    )
  })

  it('renders only the rows in view, and End reaches the last icon', async () => {
    open()
    const footer = await screen.findByText(
      /^[\d,]+ icons$/,
      {},
      { timeout: 10000 },
    )
    const total = Number(footer.textContent!.replace(/\D/g, ''))
    expect(total).toBeGreaterThan(lucideSet.icons.length)
    expect(screen.getAllByRole('option').length).toBeLessThan(200)
    fireEvent.keyDown(screen.getByRole('combobox', { name: 'Search icons' }), {
      key: 'End',
    })
    await waitFor(() =>
      expect(selected()).toHaveAttribute('data-icon-index', String(total - 1)),
    )
  })

  it('groups the icons under a heading per set, Lucide first', async () => {
    open()
    search('bot')
    await screen.findByText(/^[\d,]+ icons$/, {}, { timeout: 10000 })
    const groups = screen.getAllByRole('group')
    expect(groups[0]).toHaveAccessibleName(/^Lucide\d/)
    expect(groups.length).toBeGreaterThan(1)
  })

  it('picks an icon with the arrow keys and Enter', async () => {
    const onChange = open()
    const input = search('bot')
    await waitFor(() => expect(selected()).toBeDefined())
    fireEvent.keyDown(input, { key: 'ArrowRight' })
    await waitFor(() =>
      expect(selected()).toHaveAttribute('data-icon-index', '1'),
    )
    expect(selected()).not.toHaveAccessibleName('Bot (Lucide)')
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(onChange).toHaveBeenCalledWith(expect.stringMatching(/^lucide-bot-/))
  })

  it('leaves Home and End to the search text while typing', async () => {
    open()
    const input = search('bot')
    await waitFor(() => expect(selected()).toBeDefined())
    fireEvent.keyDown(input, { key: 'ArrowRight' })
    await waitFor(() =>
      expect(selected()).toHaveAttribute('data-icon-index', '1'),
    )
    fireEvent.keyDown(input, { key: 'End' })
    fireEvent.keyDown(input, { key: 'Home' })
    expect(selected()).toHaveAttribute('data-icon-index', '1')
  })

  it('takes an avatar upload straight from the tile, with no icon list', async () => {
    const onChange = vi.fn()
    render(<AvatarPicker fallback="GI" onChange={onChange} />)
    fireEvent.click(
      screen.getByRole('button', {
        name: 'Avatar preview: none. Upload an avatar',
      }),
    )
    expect(screen.queryByRole('combobox')).toBeNull()
    fireEvent.change(screen.getByLabelText('Image file'), {
      target: {
        files: [new File(['<svg/>'], 'a.svg', { type: 'image/svg+xml' })],
      },
    })
    await waitFor(() =>
      expect(onChange).toHaveBeenCalledWith(getUploadUrl('acme', 'abc123')),
    )
    expect(uploadFile).toHaveBeenCalledWith('acme', expect.any(File))
  })

  it('uploads an image from inside the picker', async () => {
    const onChange = open()
    fireEvent.change(screen.getByLabelText('Image file'), {
      target: {
        files: [new File(['<svg/>'], 'a.svg', { type: 'image/svg+xml' })],
      },
    })
    await waitFor(() =>
      expect(onChange).toHaveBeenCalledWith(
        '/organizations/acme/uploads/abc123',
      ),
    )
  })

  it('shows the chosen icon by its name, and removes it', () => {
    const onChange = vi.fn()
    render(<IconPicker onChange={onChange} value="lucide-bot-message-square" />)
    expect(
      screen.getByRole('button', {
        name: 'Icon preview: Bot message square. Change icon',
      }),
    ).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Remove icon' }))
    expect(onChange).toHaveBeenCalledWith('')
  })

  it('previews an avatar stored with the API base as the image', () => {
    render(
      <AvatarPicker
        fallback="GI"
        onChange={vi.fn()}
        value="/api/uploads/abc123"
      />,
    )
    const tile = screen.getByRole('button', {
      name: 'Avatar preview: Uploaded image. Change avatar',
    })
    expect(tile.querySelector('img')).toHaveAttribute(
      'src',
      '/api/uploads/abc123',
    )
  })

  it('previews an icon upload of the organization as the image', () => {
    const value = '/organizations/acme/uploads/abc123'
    render(<IconPicker onChange={vi.fn()} value={value} />)
    const tile = screen.getByRole('button', {
      name: 'Icon preview: Uploaded image. Change icon',
    })
    expect(tile.querySelector('img')).toHaveAttribute('src', apiUrl(value))
  })

  it.each([
    {
      file: new File([new Uint8Array(300 * 1024)], 'big.png', {
        type: 'image/png',
      }),
      message: 'The image is 300 KB. Upload one under 256 KB.',
      uploads: false,
    },
    {
      file: new File(['hi'], 'notes.txt', { type: 'text/plain' }),
      message: 'Upload a PNG, JPG or SVG image.',
      uploads: false,
    },
    {
      file: new File(['<svg/>'], 'a.svg', { type: 'image/svg+xml' }),
      message: 'The upload failed. Try again.',
      uploads: true,
    },
  ])('rejects the upload with $message', async ({ file, message, uploads }) => {
    vi.mocked(uploadFile).mockClear()
    if (uploads) vi.mocked(uploadFile).mockRejectedValueOnce(new Error('500'))
    const onChange = vi.fn()
    render(<AvatarPicker fallback="GI" onChange={onChange} />)
    fireEvent.change(screen.getByLabelText('Image file'), {
      target: { files: [file] },
    })
    expect(await screen.findByRole('alert')).toHaveTextContent(message)
    expect(uploadFile).toHaveBeenCalledTimes(uploads ? 1 : 0)
    expect(onChange).not.toHaveBeenCalled()
  })
})
