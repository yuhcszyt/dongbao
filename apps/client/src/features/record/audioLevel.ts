/** 录音帧音量（0–1）与波形条，纯函数，便于单测。 */

/** 整段录音峰值低于此值，视为没录到有效声音（客户端闸门，服务端仍会再检）。 */
export const QUIET_PEAK = 0.02

export const pcmLevel = (frame: ArrayBuffer): number => {
  const samples = new Int16Array(frame.byteLength & 1 ? frame.slice(0, frame.byteLength - 1) : frame)
  if (!samples.length) return 0
  let sum = 0
  for (let index = 0; index < samples.length; index += 1) {
    const sample = samples[index]! / 32768
    sum += sample * sample
  }
  return Math.min(1, Math.sqrt(sum / samples.length))
}

/** mp3 帧无法直接当 PCM；用字节能量驱动波形，只服务可视化。 */
export const frameEnergy = (frame: ArrayBuffer): number => {
  const bytes = new Uint8Array(frame)
  if (!bytes.length) return 0
  let sum = 0
  for (let index = 0; index < bytes.length; index += 1) {
    const sample = (bytes[index]! - 128) / 128
    sum += sample * sample
  }
  return Math.min(1, Math.sqrt(sum / bytes.length) * 1.8)
}

export const isAudiblePeak = (peak: number) => peak >= QUIET_PEAK

/** 用当前电平生成竖条高度（0–1），中间高、两侧低，并带轻微抖动感。 */
export const waveBars = (level: number, count = 16): number[] => {
  const strength = Math.max(0, Math.min(1, level))
  const mid = (count - 1) / 2
  return Array.from({ length: count }, (_, index) => {
    const distance = Math.abs(index - mid) / Math.max(mid, 1)
    const envelope = 1 - distance * 0.65
    const pulse = 0.12 + strength * (0.88 * envelope)
    return Math.max(0.08, Math.min(1, pulse))
  })
}

/** 合并录音帧；微信 onFrameRecorded 给出的是分片 PCM。 */
export const concatPcm = (chunks: ArrayBuffer[]): ArrayBuffer => {
  const total = chunks.reduce((sum, chunk) => sum + chunk.byteLength, 0)
  const merged = new Uint8Array(total)
  let offset = 0
  for (const chunk of chunks) {
    merged.set(new Uint8Array(chunk), offset)
    offset += chunk.byteLength
  }
  return merged.buffer
}

/** 16-bit mono PCM → WAV，供微信 PCM 录音上传（服务端认 RIFF/WAVE）。 */
export const pcmToWav = (pcm: ArrayBuffer, sampleRate = 16_000): ArrayBuffer => {
  const header = new ArrayBuffer(44)
  const view = new DataView(header)
  const dataSize = pcm.byteLength
  const writeString = (offset: number, text: string) => {
    for (let index = 0; index < text.length; index += 1) view.setUint8(offset + index, text.charCodeAt(index))
  }
  writeString(0, 'RIFF')
  view.setUint32(4, 36 + dataSize, true)
  writeString(8, 'WAVE')
  writeString(12, 'fmt ')
  view.setUint32(16, 16, true)
  view.setUint16(20, 1, true)
  view.setUint16(22, 1, true)
  view.setUint32(24, sampleRate, true)
  view.setUint32(28, sampleRate * 2, true)
  view.setUint16(32, 2, true)
  view.setUint16(34, 16, true)
  writeString(36, 'data')
  view.setUint32(40, dataSize, true)
  const wav = new Uint8Array(44 + dataSize)
  wav.set(new Uint8Array(header), 0)
  wav.set(new Uint8Array(pcm), 44)
  return wav.buffer
}
