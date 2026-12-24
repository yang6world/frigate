import { baseUrl } from "@/api/baseUrl";
import { useEffect, useRef } from "react";
import { useTranslation } from "react-i18next";
import { toast } from "sonner";

export function useEzvizTalk(
  camera: string,
  active: boolean,
  available: boolean,
  setMic: (enabled: boolean) => void,
) {
  const { t } = useTranslation("views/live");
  const previousCamera = useRef(camera);

  useEffect(() => {
    const changed = previousCamera.current !== camera;
    previousCamera.current = camera;
    if (changed || !available) {
      if (active || changed) setMic(false);
      return;
    }
    if (!active) return;

    let closed = false;
    let audio: AudioContext | undefined;
    let stream: MediaStream | undefined;
    let socket: WebSocket | undefined;
    let node: AudioWorkletNode | undefined;

    const close = () => {
      closed = true;
      node?.disconnect();
      stream?.getTracks().forEach((track) => track.stop());
      socket?.close();
      void audio?.close();
    };
    const fail = () => {
      if (closed) return;
      close();
      setMic(false);
      toast.error(t("twoWayTalk.sdkError"));
    };
    const start = async () => {
      audio = new AudioContext({ sampleRate: 16000 });
      await audio.resume();
      if (closed) return;
      await audio.audioWorklet.addModule(baseUrl + "ezviz-mic.js");
      if (closed) return;
      stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          channelCount: 1,
          echoCancellation: true,
          noiseSuppression: true,
        },
      });
      if (closed) {
        stream.getTracks().forEach((track) => track.stop());
        return;
      }
      stream.getAudioTracks()[0].onended = fail;
      const input = audio.createMediaStreamSource(stream);
      const mic = new AudioWorkletNode(audio, "ezviz-mic", {
        numberOfOutputs: 0,
      });
      node = mic;
      mic.onprocessorerror = fail;
      const ws = new WebSocket(baseUrl.replace(/^http/, "ws") + "ws");
      socket = ws;
      ws.onclose = fail;
      ws.onerror = fail;
      ws.onopen = () => {
        if (closed) return;
        ws.send(JSON.stringify({ topic: camera + "/ezviz_talk" }));
        mic.port.onmessage = ({ data }) => {
          if (ws.readyState === WebSocket.OPEN && ws.bufferedAmount < 3200) {
            ws.send(data);
          }
        };
        input.connect(mic);
      };
    };

    void start().catch(fail);
    return close;
  }, [active, available, camera, setMic, t]);
}
