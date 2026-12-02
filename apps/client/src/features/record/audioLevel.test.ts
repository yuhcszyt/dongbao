import { expect, it } from 'vitest'
import { concatPcm, frameEnergy, isAudiblePeak, pcmLevel, pcmToWav, QUIET_PEAK, waveBars } from './audioLevel'

it('pcmLevel 从 Int16 帧算出 0–1 音量', () => {
  const silent = new Int16Array(64)
  expect(pcmLevel(silent.buffer)).toBe(0)

  const loud = new Int16Array(64)
  for (let index = 0; index < loud.length; index += 1) loud[index] = index % 2 ? 20000 : -20000
  const level = pcmLevel(loud.buffer)
  expect(level).toBeGreaterThan(QUIET_PEAK)
  expect(level).toBeLessThanOrEqual(1)
})

it('waveBars 跟电平升高', () => {
  const quiet = waveBars(0.05)
  const loud = waveBars(0.8)
  expect(quiet).toHaveLength(16)
  expect(loud.every((height, index) => height >= quiet[index]!)).toBe(true)
  expect(isAudiblePeak(0.01)).toBe(false)
  expect(isAudiblePeak(QUIET_PEAK)).toBe(true)
})

it('pcmToWav 写出可识别的 RIFF/WAVE 头', () => {
  const pcm = new Int16Array([0, 1000, -1000, 0]).buffer
  const wav = new Uint8Array(pcmToWav(pcm, 16_000))
  expect(String.fromCharCode(...wav.slice(0, 4))).toBe('RIFF')
  expect(String.fromCharCode(...wav.slice(8, 12))).toBe('WAVE')
  expect(wav.byteLength).toBe(44 + pcm.byteLength)
})

it('concatPcm 按顺序拼帧', () => {
  const a = new Uint8Array([1, 2]).buffer
  const b = new Uint8Array([3, 4, 5]).buffer
  expect(Array.from(new Uint8Array(concatPcm([a, b])))).toEqual([1, 2, 3, 4, 5])
})

it('frameEnergy 对非静音帧给出正电平', () => {
  const quiet = new Uint8Array(32).fill(128)
  const loud = new Uint8Array(32)
  for (let index = 0; index < loud.length; index += 1) loud[index] = index % 2 ? 255 : 0
  expect(frameEnergy(quiet.buffer)).toBe(0)
  expect(frameEnergy(loud.buffer)).toBeGreaterThan(QUIET_PEAK)
})
