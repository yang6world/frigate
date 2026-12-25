import type { FieldProps } from "@rjsf/utils";
import axios from "axios";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui/button";
import type { ConfigFormContext } from "@/types/configForm";
import CameraEventDebugView from "@/views/settings/CameraEventDebugView";

type Binding = { event: string; label: string };
type Capabilities = {
  declared: string[];
  observed: string[];
  labels: string[];
  source: string;
};

export function EventBindings(props: FieldProps) {
  const context = props.registry.formContext as ConfigFormContext;
  const camera = context.cameraName;
  const form = context.formData;
  const baseline = context.baselineFormData;
  const fields =
    form?.source === "yi_mqtt"
      ? ["source", "topic_prefix"]
      : [
          "source",
          "host",
          "channel",
          "port",
          "https",
          "user",
          "password",
          "ezviz_local",
          "onvif_source",
        ];
  const changed = fields.some(
    (field) => (form?.[field] ?? "") !== (baseline?.[field] ?? ""),
  );
  return (
    <Bindings
      key={JSON.stringify([
        camera,
        form?.source,
        changed,
        context.eventProviderReady,
      ])}
      {...props}
      changed={changed}
    />
  );
}

function Bindings({
  formData,
  onChange,
  fieldPathId,
  disabled,
  readonly,
  registry,
  changed,
}: FieldProps & { changed: boolean }) {
  const { t } = useTranslation(["views/settings"]);
  const context = registry.formContext as ConfigFormContext;
  const [caps, setCaps] = useState<Capabilities>();
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState(false);
  const [event, setEvent] = useState("");
  const [label, setLabel] = useState("");
  const rows: Binding[] = Array.isArray(formData) ? formData : [];
  const available = [
    ...new Set([...(caps?.observed ?? []), ...(caps?.declared ?? [])]),
  ].sort();
  const locked = disabled || readonly;
  const waiting = context.eventProviderReady === false;
  const yi = context.formData?.source === "yi_mqtt";
  const prefix = String(context.formData?.topic_prefix ?? "").trim();
  async function read() {
    setLoading(true);
    setFailed(false);
    setEvent("");
    setLabel("");
    setCaps(undefined);
    try {
      const { data } = await axios.post<Capabilities>(
        `cameras/${encodeURIComponent(context.cameraName ?? "")}/events/capabilities`,
      );
      if (data.source !== context.formData?.source) setFailed(true);
      else setCaps(data);
    } catch {
      setFailed(true);
    } finally {
      setLoading(false);
    }
  }
  const selectClass =
    "min-w-0 rounded-md border border-input bg-background p-2 text-sm text-foreground";
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h4 className="mr-auto text-sm font-medium">
          {t("cameraMapping.title")}
        </h4>
        {!locked && !changed && !waiting && context.cameraName && (
          <CameraEventDebugView camera={context.cameraName} />
        )}
        <Button
          type="button"
          variant="outline"
          disabled={
            locked || changed || waiting || loading || !context.cameraName
          }
          onClick={read}
        >
          {loading ? t("cameraMapping.reading") : t("cameraMapping.read")}
        </Button>
      </div>
      {yi && (
        <p className="break-all text-sm">
          {prefix
            ? t("cameraMapping.yiTopic", { prefix })
            : t("cameraMapping.yiPrefix")}
        </p>
      )}
      {!changed && !waiting && available.length > 0 && (
        <p className="text-sm text-muted-foreground">
          {t("cameraMapping.help")}
        </p>
      )}
      {rows.map((row, i) => (
        <div
          key={row.event + "-" + row.label + "-" + i}
          className="flex items-center justify-between gap-2 rounded border p-2 text-sm"
        >
          <span className="break-all">
            {row.event} → {row.label}
          </span>
          <Button
            type="button"
            variant="ghost"
            disabled={locked}
            onClick={() =>
              onChange(
                rows.filter((_, j) => j !== i),
                fieldPathId.path,
              )
            }
          >
            {t("cameraMapping.remove")}
          </Button>
        </div>
      ))}
      {(changed || waiting || failed) && (
        <p role="status" className="text-sm text-muted-foreground">
          {t(
            changed
              ? "cameraMapping.restart"
              : waiting
                ? "cameraMapping.waiting"
                : "cameraMapping.failed",
          )}
        </p>
      )}
      {caps && available.length === 0 && (
        <p role="status" className="text-sm text-muted-foreground">
          {t(yi ? "cameraMapping.yiEmpty" : "cameraMapping.empty")}
        </p>
      )}
      {caps && available.length > 0 && !changed && (
        <div className="grid gap-2 sm:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_auto]">
          <select
            aria-label={t("cameraMapping.event")}
            className={selectClass}
            value={event}
            onChange={(e) => setEvent(e.target.value)}
            disabled={locked}
          >
            <option value="">{t("cameraMapping.event")}</option>
            {available.map((key) => (
              <option key={key} value={key}>
                {key} ·{" "}
                {caps.observed.includes(key)
                  ? t("cameraMapping.observed")
                  : t("cameraMapping.declared")}
              </option>
            ))}
          </select>
          <select
            aria-label={t("cameraMapping.label")}
            className={selectClass}
            value={label}
            onChange={(e) => setLabel(e.target.value)}
            disabled={locked}
          >
            <option value="">{t("cameraMapping.label")}</option>
            {caps.labels.map((value) => (
              <option key={value} value={value}>
                {value}
              </option>
            ))}
          </select>
          <Button
            type="button"
            disabled={
              locked ||
              !available.includes(event) ||
              !caps.labels.includes(label) ||
              rows.some((r) => r.event === event && r.label === label)
            }
            onClick={() =>
              onChange([...rows, { event, label }], fieldPathId.path)
            }
          >
            {t("cameraMapping.add")}
          </Button>
        </div>
      )}
    </div>
  );
}
