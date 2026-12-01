// Journal bytes stay with the host. Only the bundled Conversation requests a rendered thumbnail.
let host: MessagePort | undefined

export function connectPrivateImages(port: MessagePort) { host = port }

export function requestPrivateImage(threadId: string, messageId: string, show: (url?: string) => void) {
  const channel = new MessageChannel()
  channel.port1.onmessage = event => {
    show(typeof event.data === 'string' ? event.data : undefined)
    channel.port1.close()
  }
  host?.postMessage({ type: 'thumbnail', threadId, messageId }, [channel.port2])
  return () => channel.port1.close()
}

export async function journalThumbnail(threadId: string, messageId: string): Promise<string> {
  const image = new Image()
  image.src = `/v1/threads/${encodeURIComponent(threadId)}/messages/${encodeURIComponent(messageId)}/image`
  await image.decode()
  const scale = Math.min(1, 640 / Math.max(image.naturalWidth, image.naturalHeight))
  const canvas = document.createElement('canvas')
  canvas.width = Math.max(1, Math.round(image.naturalWidth * scale))
  canvas.height = Math.max(1, Math.round(image.naturalHeight * scale))
  canvas.getContext('2d')!.drawImage(image, 0, 0, canvas.width, canvas.height)
  return canvas.toDataURL('image/png')
}
