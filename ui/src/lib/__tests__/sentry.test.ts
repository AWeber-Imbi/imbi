import * as Sentry from '@sentry/react'
import { afterEach, expect, it, vi } from 'vitest'

import { initSentry, stripUrls } from '../sentry'

afterEach(async () => {
  delete window.__IMBI_SENTRY_DSN__
  window.history.replaceState(null, '', '/')
  await Sentry.close()
  vi.unstubAllGlobals()
})

it('sends no login token from the page URL', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response()))
  window.history.replaceState(null, '', '/dashboard#access_token=s3cret')
  window.__IMBI_SENTRY_DSN__ = 'https://key@sentry.example.com/1'
  initSentry()
  const sent: string[] = []
  Sentry.getClient()?.on('beforeEnvelope', (envelope) => {
    sent.push(JSON.stringify(envelope))
  })

  Sentry.addBreadcrumb({ data: { from: '/dashboard#access_token=s3cret' } })
  Sentry.captureException(new Error('boom'))
  await Sentry.flush()

  expect(sent.join()).toContain('/dashboard"')
  expect(sent.join()).not.toContain('s3cret')
})

it('strips URLs in spans and keeps other text', () => {
  const metadata = { url: '/a?b' }
  expect(
    stripUrls({
      message: 'What failed? Issue #12 in div#root',
      sdkProcessingMetadata: metadata,
      spans: [
        {
          data: { 'http.query': '?code=1', url: 'https://imbi/api/x?code=1' },
          description: 'GET /api/x?code=1',
        },
      ],
    }),
  ).toEqual({
    message: 'What failed? Issue #12 in div#root',
    sdkProcessingMetadata: { url: '/a?b' },
    spans: [
      {
        data: { 'http.query': '', url: 'https://imbi/api/x' },
        description: 'GET /api/x',
      },
    ],
  })
})

it.each([
  [
    'Failed ("https://imbi/cb#access_token=s3cret")',
    'Failed ("https://imbi/cb',
  ],
  ["GET '/cb?code=s3cret' failed", "GET '/cb failed"],
  ['url=https://imbi/cb?code=s3cret', 'url=https://imbi/cb'],
  ['url=/cb?code=s3cret', 'url=/cb'],
  ['url:/cb/#access_token=s3cret', 'url:/cb/'],
])('strips a URL after punctuation: %s', (message, expected) => {
  expect(stripUrls({ message })).toEqual({ message: expected })
})
