import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import type { WebhookSignature } from '@/types'

interface OrgWebhookFieldsProps {
  deliveryIdSelector: string
  disabled: boolean
  onDeliveryIdSelectorChange: (value: string) => void
  onSignatureChange: (value: null | WebhookSignature) => void
  signature: null | WebhookSignature
}

const HMAC_DEFAULT: WebhookSignature = {
  algorithm: 'sha256',
  encoding: 'hex',
  header: '',
  prefix: '',
  scheme: 'hmac-hex',
  secret: 'webhook',
}

const STANDARD_DEFAULT: WebhookSignature = {
  ...HMAC_DEFAULT,
  header: 'webhook-signature',
  prefix: 'v1,',
  scheme: 'standard-webhooks',
}

/** How the gateway verifies and identifies a delivery to a webhook
 * that has no integration. The webhook secret is the signing key. */
export function OrgWebhookFields({
  deliveryIdSelector,
  disabled,
  onDeliveryIdSelectorChange,
  onSignatureChange,
  signature,
}: OrgWebhookFieldsProps) {
  const update = (fields: Partial<WebhookSignature>) =>
    signature && onSignatureChange({ ...signature, ...fields })

  return (
    <div className="space-y-4">
      <p className="text-secondary text-sm">
        With no integration, the rules run once for the organization, with no
        project.
      </p>
      <div>
        <Label
          className="text-secondary mb-1.5 block text-sm"
          htmlFor="webhook-signature-scheme"
        >
          Signature
        </Label>
        <Select
          disabled={disabled}
          onValueChange={(v) =>
            onSignatureChange(
              v === 'hmac-hex'
                ? HMAC_DEFAULT
                : v === 'standard-webhooks'
                  ? STANDARD_DEFAULT
                  : null,
            )
          }
          value={signature?.scheme || 'none'}
        >
          <SelectTrigger id="webhook-signature-scheme">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="none">None (unverified)</SelectItem>
            <SelectItem value="hmac-hex">HMAC of the body</SelectItem>
            <SelectItem value="standard-webhooks">Standard Webhooks</SelectItem>
          </SelectContent>
        </Select>
        <p className="text-tertiary mt-1 text-xs">
          The secret above is the signing key. Actions that start agents or
          workflows skip deliveries that are not verified.
        </p>
      </div>

      {signature && (
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          <div>
            <Label
              className="text-secondary mb-1.5 block text-sm"
              htmlFor="webhook-signature-header"
            >
              Header
            </Label>
            <Input
              className="font-mono text-sm"
              disabled={disabled}
              id="webhook-signature-header"
              onChange={(e) => update({ header: e.target.value.toLowerCase() })}
              placeholder="e.g., x-front-signature"
              value={signature.header}
            />
          </div>
          <div>
            <Label
              className="text-secondary mb-1.5 block text-sm"
              htmlFor="webhook-signature-prefix"
            >
              Token prefix
            </Label>
            <Input
              className="font-mono text-sm"
              disabled={disabled}
              id="webhook-signature-prefix"
              onChange={(e) => update({ prefix: e.target.value })}
              placeholder="e.g., sha256="
              value={signature.prefix}
            />
          </div>
          {signature.scheme === 'hmac-hex' && (
            <>
              <div>
                <Label
                  className="text-secondary mb-1.5 block text-sm"
                  htmlFor="webhook-signature-algorithm"
                >
                  Algorithm
                </Label>
                <Select
                  disabled={disabled}
                  onValueChange={(v) =>
                    update({ algorithm: v as WebhookSignature['algorithm'] })
                  }
                  value={signature.algorithm}
                >
                  <SelectTrigger id="webhook-signature-algorithm">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="sha1">SHA-1</SelectItem>
                    <SelectItem value="sha256">SHA-256</SelectItem>
                    <SelectItem value="sha512">SHA-512</SelectItem>
                  </SelectContent>
                </Select>
              </div>
              <div>
                <Label
                  className="text-secondary mb-1.5 block text-sm"
                  htmlFor="webhook-signature-encoding"
                >
                  Encoding
                </Label>
                <Select
                  disabled={disabled}
                  onValueChange={(v) =>
                    update({ encoding: v as WebhookSignature['encoding'] })
                  }
                  value={signature.encoding}
                >
                  <SelectTrigger id="webhook-signature-encoding">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="hex">Hex</SelectItem>
                    <SelectItem value="base64">Base64</SelectItem>
                  </SelectContent>
                </Select>
              </div>
            </>
          )}
        </div>
      )}

      <div>
        <Label
          className="text-secondary mb-1.5 block text-sm"
          htmlFor="webhook-delivery-id-selector"
        >
          Delivery ID Selector
        </Label>
        <Input
          className="font-mono text-sm"
          disabled={disabled}
          id="webhook-delivery-id-selector"
          onChange={(e) => onDeliveryIdSelectorChange(e.target.value)}
          placeholder="e.g., /id or x-request-id"
          value={deliveryIdSelector}
        />
        <p className="text-tertiary mt-1 text-xs">
          The unique id of a delivery, so a resent delivery does not act twice.
          Values starting with <code>/</code> are JSON pointers into the body;
          other values are HTTP header names.
        </p>
      </div>
    </div>
  )
}
