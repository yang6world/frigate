import { useWs, useWsMessageSubscribe } from "@/api/ws";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { useIsAdmin } from "@/hooks/use-is-admin";
import { cn } from "@/lib/utils";
import { useEffect, useRef } from "react";
import { toast } from "sonner";
import { useTranslation } from "react-i18next";
import { LuLightbulb, LuLightbulbOff, LuLoaderCircle } from "react-icons/lu";

const modes = ["infrared", "white", "smart", "off"] as const;
type Mode = (typeof modes)[number];

type LightState = {
  options: Mode[];
  mode: Mode | "auto" | null;
  available: boolean;
  pending: Mode | null;
  failed: boolean;
  error?: string | null;
};

function readState(payload: unknown): LightState | null {
  if (typeof payload !== "string" || !payload) return null;
  try {
    const state = JSON.parse(payload);
    return Array.isArray(state?.options) ? state : null;
  } catch {
    return null;
  }
}

function errorKey(error: LightState["error"]) {
  if (error === "permission") return "light.permission";
  if (error === "timeout") return "light.timeout";
  return "light.failed";
}

export default function CameraLight({
  camera,
  disabled,
  fullscreen,
}: {
  camera: string;
  disabled: boolean;
  fullscreen: boolean;
}) {
  const { t } = useTranslation(["views/live"]);
  const admin = useIsAdmin();
  const topic = `${camera}/light/state`;
  const { value, send } = useWs(topic, `${camera}/light/set`);
  const request = useRef<{
    mode: string;
    accepted: boolean;
    timer: number;
  } | null>(null);

  useEffect(
    () => () => {
      window.clearTimeout(request.current?.timer);
      request.current = null;
    },
    [camera, admin],
  );

  // Listen for both updates even if React batches pending and completion.
  // Retained failures and commands from HA must not pop up on page load.
  useWsMessageSubscribe((message) => {
    const active = request.current;
    if (!admin || !active || message.topic !== topic) return;
    const result = readState(message.payload);
    if (!result) return;
    if (result.pending) {
      active.accepted = result.pending === active.mode;
      return;
    }
    if (!active.accepted) return;
    window.clearTimeout(active.timer);
    request.current = null;
    if (result.failed) toast.error(t(errorKey(result.error)));
  });

  const state = readState(value.payload);
  if (!admin || !state) return null;

  const changeMode = (mode: string) => {
    if (request.current) return;
    const timer = window.setTimeout(() => {
      request.current = null;
      toast.error(t("light.timeout"));
    }, 20000);
    request.current = { mode, accepted: false, timer };
    send(mode);
  };
  const options = modes.filter((mode) => state.options.includes(mode));
  if (!options.length) return null;

  const current: Mode | "auto" | "unknown" =
    state.mode === "auto" || (state.mode && options.includes(state.mode))
      ? state.mode
      : "unknown";
  const title = `${t("light.title")} · ${t(`light.${current}`)}`;
  const Icon = state.pending
    ? LuLoaderCircle
    : current === "off"
      ? LuLightbulbOff
      : LuLightbulb;
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button
          size="icon"
          className={cn(
            "size-9 shrink-0 rounded-lg text-secondary-foreground md:size-8",
            fullscreen &&
              "rounded-full bg-gradient-to-br from-gray-400 to-gray-500 text-white",
          )}
          title={title}
          aria-label={title}
          disabled={disabled || !state.available || !!state.pending}
        >
          <Icon
            className={cn(
              "size-5",
              state.pending && "animate-spin",
              state.failed && "text-destructive",
            )}
          />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent
        align="end"
        portalProps={
          fullscreen && document.fullscreenElement instanceof HTMLElement
            ? { container: document.fullscreenElement }
            : undefined
        }
      >
        <DropdownMenuLabel>{title}</DropdownMenuLabel>
        {state.failed && (
          <p className="max-w-52 px-2 pb-2 text-xs text-destructive">
            {t(errorKey(state.error))}
          </p>
        )}
        <DropdownMenuSeparator />
        <DropdownMenuRadioGroup value={current} onValueChange={changeMode}>
          {options.map((mode) => (
            <DropdownMenuRadioItem key={mode} value={mode}>
              {t(`light.${mode}`)}
            </DropdownMenuRadioItem>
          ))}
        </DropdownMenuRadioGroup>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
