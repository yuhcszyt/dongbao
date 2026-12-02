import { concatPcm, pcmLevel, pcmToWav } from './audioLevel'

type MpOwner = {
  start: () => void
  stop: (file: string) => void
  error: () => void
  frame?: (level: number, buffer: ArrayBuffer) => void
}
const bindings = new WeakMap<object, { active: boolean; owner?: MpOwner; meter: boolean }>()

/** 微信录音器是全局单例，只注册一组分发器；取消后晚到事件不会落到新会话。 */
function bindMp(recorder: ReturnType<typeof uni.getRecorderManager>) {
  let binding = bindings.get(recorder)
  if (binding) return binding
  binding = { active: false, meter: false }
  bindings.set(recorder, binding)
  recorder.onStart(() => binding!.owner?.start())
  recorder.onStop((result) => {
    binding!.active = false
    const owner = binding!.owner
    binding!.owner = undefined
    owner?.stop(result.tempFilePath)
  })
  recorder.onError(() => {
    binding!.active = false
    const owner = binding!.owner
    binding!.owner = undefined
    owner?.error()
  })
  recorder.onFrameRecorded?.((result) => {
    const frame = result.frameBuffer
    if (!frame || !binding!.owner?.frame) return
    binding!.owner.frame(pcmLevel(frame), frame)
  })
  return binding
}

function userDataPath(): string {
  const wxEnv = (globalThis as { wx?: { env?: { USER_DATA_PATH?: string } } }).wx?.env?.USER_DATA_PATH
  return typeof wxEnv === 'string' ? wxEnv : ''
}

/** 把 PCM 写到用户目录；微信临时目录不可写，不能用 `${temp}.wav`。 */
function writeWavToUserData(pcm: ArrayBuffer): Promise<string> {
  const base = userDataPath()
  if (!base) return Promise.reject(new Error('录音转存失败，请重试'))
  const fs = uni.getFileSystemManager()
  const out = `${base}/dongbao-cry-${Date.now()}.wav`
  const data = pcmToWav(pcm)
  return new Promise((resolve, reject) => {
    fs.writeFile({
      filePath: out,
      data,
      success: () => resolve(out),
      fail: () => {
        // 部分基础库对 ArrayBuffer 更稳妥的写法是 Uint8Array
        fs.writeFile({
          filePath: out,
          data: new Uint8Array(data),
          success: () => resolve(out),
          fail: () => reject(new Error('录音转存失败，请重试')),
        })
      },
    })
  })
}

function readPcmFile(path: string): Promise<ArrayBuffer> {
  const fs = uni.getFileSystemManager()
  return new Promise((resolve, reject) => {
    fs.readFile({
      filePath: path,
      success: (read) => resolve(read.data as ArrayBuffer),
      fail: () => reject(new Error('无法读取录音，请重试')),
    })
  })
}

/** 首页采集与 AI 补充共用，释放设备与本次回调。 */
export function createVoiceCapture(handlers: {
  started: () => void
  stopped: (file: string | Blob, duration: number, capturedAt: string) => void
  failed: (message: string, stillRecording?: boolean) => void
  /** 可选：实时音量 0–1（哭声页波形用）。开启后小程序改走 PCM 帧回调，停录封装成 WAV。 */
  level?: (value: number) => void
}, options: { minimumMs?: number; shortMessage?: string } = {}) {
  const minimumMs = options.minimumMs ?? 2000
  const meter = typeof handlers.level === 'function'
  let generation = 0
  let startedAt = 0
  let timer: ReturnType<typeof setTimeout> | undefined
  let levelTimer: ReturnType<typeof setInterval> | undefined
  let stopNative: (() => void) | undefined
  let release: (() => void) | undefined
  let starting = false
  let recording = false
  let pcmChunks: ArrayBuffer[] = []

  function clean() {
    clearTimeout(timer)
    clearInterval(levelTimer)
    levelTimer = undefined
    release?.()
    release = undefined
    stopNative = undefined
    starting = false
    recording = false
  }

  function cancel() {
    generation++
    pcmChunks = []
    const stop = stopNative
    clean()
    try { stop?.() } catch { /* 取消不能阻塞关闭 */ }
  }

  async function start() {
    if (starting || recording) return
    starting = true
    const current = ++generation
    pcmChunks = []
    const begin = () => {
      if (current !== generation) return
      starting = false
      recording = true
      startedAt = Date.now()
      timer = setTimeout(stop, 60_000)
      handlers.started()
    }
    const finish = (file: string | Blob) => {
      if (current !== generation) return
      const duration = Math.min(60_000, Date.now() - startedAt)
      const stamp = new Date(startedAt).toISOString()
      pcmChunks = []
      clean()
      generation++
      if (duration < minimumMs) handlers.failed(options.shortMessage ?? '没听完整，请再说一遍，至少说两秒。')
      else handlers.stopped(file, duration, stamp)
    }
    const failConvert = (error: Error) => {
      if (current !== generation) return
      pcmChunks = []
      clean()
      generation++
      handlers.failed(error.message || '录音转存失败，请重试')
    }
    const done = (file: string | Blob) => {
      if (!(meter && typeof file === 'string')) {
        finish(file)
        return
      }
      // 优先用帧缓存封 WAV，写到 USER_DATA_PATH；微信临时目录不可写。
      const chunks = pcmChunks
      pcmChunks = []
      if (chunks.length) {
        void writeWavToUserData(concatPcm(chunks)).then(finish, failConvert)
        return
      }
      if (/\.wav$/i.test(file)) {
        finish(file)
        return
      }
      void readPcmFile(file)
        .then((pcm) => writeWavToUserData(pcm))
        .then(finish, failConvert)
    }
    try {
      if (import.meta.env.UNI_PLATFORM === 'h5') {
        if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === 'undefined') throw new Error('unsupported')
        const stream = await navigator.mediaDevices.getUserMedia({ audio: true })
        if (current !== generation) { stream.getTracks().forEach((track) => track.stop()); return }
        const mimeType = MediaRecorder.isTypeSupported('audio/mp4') ? 'audio/mp4' : 'audio/webm'
        const recorder = new MediaRecorder(stream, { mimeType })
        const chunks: Blob[] = []
        let analyser: AnalyserNode | undefined
        let data: Uint8Array | undefined
        if (meter) {
          const context = new AudioContext()
          const source = context.createMediaStreamSource(stream)
          analyser = context.createAnalyser()
          analyser.fftSize = 256
          source.connect(analyser)
          data = new Uint8Array(analyser.frequencyBinCount)
          levelTimer = setInterval(() => {
            if (!analyser || !data || current !== generation) return
            analyser.getByteTimeDomainData(data)
            let sum = 0
            for (let index = 0; index < data.length; index += 1) {
              const sample = (data[index]! - 128) / 128
              sum += sample * sample
            }
            handlers.level?.(Math.min(1, Math.sqrt(sum / data.length) * 2))
          }, 80)
          release = () => {
            clearInterval(levelTimer)
            levelTimer = undefined
            recorder.onstop = null
            recorder.onerror = null
            void context.close()
            stream.getTracks().forEach((track) => track.stop())
          }
        } else {
          release = () => { recorder.onstop = null; recorder.onerror = null; stream.getTracks().forEach((track) => track.stop()) }
        }
        recorder.ondataavailable = (event) => { if (event.data.size) chunks.push(event.data) }
        recorder.onstop = () => done(new Blob(chunks, { type: mimeType }))
        recorder.onerror = () => { if (current === generation) { cancel(); handlers.failed('录音失败，请检查麦克风权限后重试。') } }
        stopNative = () => { if (recorder.state === 'recording') recorder.stop() }
        recorder.start()
        begin()
      } else {
        const recorder = uni.getRecorderManager()
        const onError = () => { if (current === generation) { cancel(); handlers.failed('无法录音，请检查微信麦克风权限后重试。') } }
        const binding = bindMp(recorder)
        if (binding.active) throw new Error('recorder busy')
        const owner: MpOwner = {
          start: begin,
          stop: done,
          error: onError,
          frame: meter
            ? (value, buffer) => {
              if (current !== generation) return
              pcmChunks.push(buffer.slice(0))
              handlers.level?.(value)
            }
            : undefined,
        }
        binding.active = true
        binding.meter = meter
        binding.owner = owner
        release = () => { if (binding.owner === owner) binding.owner = undefined }
        stopNative = () => recorder.stop()
        recorder.start({
          duration: 60_000,
          format: meter ? 'PCM' : 'wav',
          sampleRate: 16_000,
          numberOfChannels: 1,
          ...(meter ? { frameSize: 4 } : {}),
        })
      }
    } catch {
      if (current === generation) { cancel(); handlers.failed('无法录音，请检查麦克风权限后重试。') }
    }
  }

  function stop() {
    if (!recording) return
    if (Date.now() - startedAt < minimumMs) { handlers.failed(options.shortMessage ?? '请再说一会儿，说完点“说完了”。', true); return }
    recording = false
    clearTimeout(timer)
    try { stopNative?.() } catch { cancel(); handlers.failed('录音没有完成，请重新说一遍。') }
  }

  return { start, stop, cancel }
}
