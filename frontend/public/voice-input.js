class VoiceInput extends AudioWorkletProcessor {
  buffer = new Int16Array(1600)
  offset = 0
  process(inputs) {
    for (const sample of inputs[0]?.[0] ?? []) {
      this.buffer[this.offset++] = Math.max(-1, Math.min(1, sample)) * 32767
      if (this.offset === this.buffer.length) {
        this.port.postMessage(this.buffer.buffer)
        this.offset = 0
      }
    }
    return true
  }
}
registerProcessor('voice-input', VoiceInput)

