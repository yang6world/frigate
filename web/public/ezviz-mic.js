// AudioContext resamples the microphone to 16 kHz. Send mono PCM in 20 ms frames.
class EzvizMicrophone extends AudioWorkletProcessor {
  frame = new Int16Array(320);
  offset = 0;

  process(inputs) {
    const samples = inputs[0]?.[0];
    if (!samples) return true;
    for (const sample of samples) {
      this.frame[this.offset++] = Math.max(
        -32768,
        Math.min(32767, sample * 32768),
      );
      if (this.offset === this.frame.length) {
        this.port.postMessage(this.frame.buffer);
        this.offset = 0;
      }
    }
    return true;
  }
}

registerProcessor("ezviz-mic", EzvizMicrophone);
