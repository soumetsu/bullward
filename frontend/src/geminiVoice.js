// Gemini Live voice client for the /api/chat/voice websocket. Not mounted in the Chat agent since Prompt 78
// (owner decision 2026-12-18). Retained for the planned spoken alerts feature (spoken notifications for alerts
// and events, owner request 2026-12-18).
export function startVoice(context, status, update, capture) {
  let audio, stream, socket, input, closed = false, next = 0
  const playing = new Set()
  function silence() {
    for (const source of playing) source.stop()
    playing.clear()
    next = 0
  }
  function stop(reason = '') {
    if (closed) return
    closed = true
    clearTimeout(timer)
    silence()
    input?.disconnect()
    stream?.getTracks().forEach(track => track.stop())
    socket?.close()
    audio?.close()
    status(false, reason)
  }
  const timer = setTimeout(() => stop('Voice connection timed out.'), 35000)
  async function open() {
    audio = new AudioContext({ sampleRate: 16000 })
    await audio.resume()
    await audio.audioWorklet.addModule('/voice-input.js')
    if (closed) return
    stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true } })
    if (closed) return stream.getTracks().forEach(track => track.stop())
    stream.getAudioTracks()[0].onended = () => stop('Microphone disconnected.')
    input = new AudioWorkletNode(audio, 'voice-input')
    input.onprocessorerror = () => stop('Microphone processing failed.')
    socket = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/api/chat/voice')
    socket.binaryType = 'arraybuffer'
    socket.onopen = () => { if (!closed) socket.send(JSON.stringify(context)) }
    socket.onclose = event => stop(event.reason || 'Voice disconnected. Try again.')
    socket.onmessage = ({ data }) => {
      if (closed) return
      try {
        if (data instanceof ArrayBuffer) {
          const pcm = new Int16Array(data)
          const buffer = audio.createBuffer(1, pcm.length, 24000)
          buffer.copyToChannel(Float32Array.from(pcm, n => n / 32768), 0)
          const source = audio.createBufferSource()
          source.buffer = buffer
          source.connect(audio.destination)
          playing.add(source)
          source.onended = () => playing.delete(source)
          next = Math.max(next, audio.currentTime)
          source.start(next)
          next += buffer.duration
          return
        }
        const event = JSON.parse(data)
        if (event.requestChart) {
          socket.send(JSON.stringify(capture?.() ?? {}))
          return
        }
        if (event.ready) {
          clearTimeout(timer)
          input.port.onmessage = ({ data }) => {
            if (socket.readyState === WebSocket.OPEN && socket.bufferedAmount < 64000) socket.send(data)
          }
          audio.createMediaStreamSource(stream).connect(input)
          input.connect(audio.destination)
          status(true, 'Microphone on · Gemini Live')
        }
        if (event.interrupted) silence()
        update(event)
      } catch { stop('Voice playback failed. Try again.') }
    }
  }
  open().catch(error => stop(error.name === 'NotAllowedError' ? 'Allow microphone access to use voice.' : 'Audio unavailable. Check your microphone and use localhost or HTTPS.'))
  return stop
}

