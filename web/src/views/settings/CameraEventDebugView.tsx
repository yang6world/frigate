import axios from "axios";
import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogTitle,
  DialogDescription,
  DialogTrigger,
} from "@/components/ui/dialog";

type Result = {
  provider: string;
  status: string;
  remaining: number;
  records: { type: string; time: number; payload: string }[];
};

export default function CameraEventDebugView({ camera }: { camera: string }) {
  const { t } = useTranslation(["views/settings"]);
  const [open, setOpen] = useState(false);
  const [data, setData] = useState<Result>();
  const [error, setError] = useState(false);
  const [busy, setBusy] = useState(false);
  const request = useRef({ sequence: 0 }).current;
  const update = useCallback(
    async (action: string) => {
      const current = ++request.sequence;
      if (action !== "read") setBusy(true);
      try {
        const response = await axios.post<Result>(
          `cameras/${encodeURIComponent(camera)}/events/debug/${action}`,
        );
        if (current === request.sequence) {
          setData(response.data);
          setError(false);
        }
      } catch {
        if (current === request.sequence) {
          setError(true);
          setData(undefined);
        }
      } finally {
        if (current === request.sequence) setBusy(false);
      }
    },
    [camera, request],
  );
  useEffect(() => {
    if (!open) return;
    void update("read");
    return () => {
      request.sequence++;
      setData(undefined);
      setBusy(false);
      setError(false);
    };
  }, [open, update, request]);
  useEffect(() => {
    if (!open || busy || !data?.remaining) return;
    const timer = setTimeout(() => void update("read"), 2000);
    return () => clearTimeout(timer);
  }, [open, busy, data, update]);
  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button variant="outline" type="button">
          {t("cameraDebug.title")}
        </Button>
      </DialogTrigger>
      <DialogContent className="flex max-h-[90dvh] w-[95vw] max-w-4xl flex-col gap-3">
        <DialogTitle>
          {t("cameraDebug.title")} · {camera}
        </DialogTitle>
        <DialogDescription>{t("cameraDebug.help")}</DialogDescription>
        {error && <p role="alert">{t("cameraMapping.failed")}</p>}
        <div className="flex flex-wrap items-center gap-2">
          {data && (
            <span className="mr-auto text-sm">
              {data.provider} · {t("cameraDebug." + data.status)}{" "}
              {data.remaining > 0 && (
                <span className="tabular-nums"> · {data.remaining}s</span>
              )}
            </span>
          )}
          <Button
            type="button"
            variant="outline"
            disabled={busy}
            onClick={() => update("read")}
          >
            {t("cameraDebug.reload")}
          </Button>
          {data &&
            (data.remaining > 0 ? (
              <>
                <Button
                  type="button"
                  variant="outline"
                  disabled={busy}
                  onClick={() => update("clear")}
                >
                  {t("cameraDebug.clear")}
                </Button>
                <Button
                  type="button"
                  disabled={busy}
                  onClick={() => update("stop")}
                >
                  {t("cameraDebug.stop")}
                </Button>
              </>
            ) : (
              <Button
                type="button"
                disabled={busy}
                onClick={() => update("start")}
              >
                {t("cameraDebug.start")}
              </Button>
            ))}
        </div>
        <div className="min-h-0 space-y-2 overflow-y-auto">
          {data && data.remaining > 0 && !data.records.length && (
            <p className="py-6 text-center text-muted-foreground">
              {t("cameraDebug.wait")}
            </p>
          )}
          {data?.records.map((item) => (
            <details
              key={item.time + "-" + item.type}
              className="rounded-md border bg-muted/30"
            >
              <summary className="cursor-pointer p-3 text-sm font-medium">
                {new Date(item.time * 1000).toLocaleTimeString()} · {item.type}
              </summary>
              <pre className="whitespace-pre-wrap break-all border-t p-3 text-xs">
                {item.payload}
              </pre>
            </details>
          ))}
        </div>
      </DialogContent>
    </Dialog>
  );
}
