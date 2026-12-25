import type { ObjectFieldTemplateProps } from "@rjsf/utils";
import { ObjectFieldTemplate } from "../../theme/templates/ObjectFieldTemplate";

export function CameraEventFields(props: ObjectFieldTemplateProps) {
  const {
    mode = "model",
    hybrid = "precision",
    source = "frigate",
    ptz,
    ezviz_ptz: legacy,
    ezviz_talk: talk,
    ezviz_local: local,
  } = props.formData ?? {};
  const visible = new Set(["mode", "source"]);
  const receiving = mode === "camera" || mode === "hybrid";
  if (mode === "hybrid") {
    visible.add("hybrid");
    if (hybrid === "precision") visible.add("inference_interval");
  }
  if (receiving) {
    visible.add("source");
    visible.add("timeout");
    if (source === "yi_mqtt") {
      visible.add("topic_prefix");
      visible.add("max_on_seconds");
    }
    if (source === "onvif") visible.add("onvif_source");
    if (["hikvision", "ezviz"].includes(source)) visible.add("channel");
    if (["hikvision", "onvif"].includes(source)) visible.add("https");
    if (source !== "frigate") visible.add("bindings");
  }
  const sdk = source === "hcnetsdk" || source === "ezviz";
  if (legacy || source === "frigate") visible.add("ezviz_ptz");
  if (sdk || source === "frigate" || talk) visible.add("ezviz_talk");
  if (ptz || (!legacy && (sdk || source === "hikvision" || source === "onvif")))
    visible.add("ptz");
  if (ptz && source !== "onvif") {
    if (source !== "ezviz") visible.add("ptz_speed");
    visible.add("ptz_zoom");
    visible.add("ptz_focus");
  }
  if ((ptz && mode === "model") || props.formData?.autotracking?.enabled)
    visible.add("autotracking");
  if (
    ptz ||
    legacy ||
    talk ||
    (receiving && (sdk || source === "hikvision" || source === "onvif"))
  ) {
    ["host", "port", "password"].forEach((key) => visible.add(key));
    if (sdk || source === "frigate") visible.add("ezviz_local");
    if ((!sdk && source !== "frigate") || !local) visible.add("user");
    if (source === "hikvision" || source === "onvif") visible.add("https");
    if (source === "hikvision" || sdk) visible.add("channel");
  }

  return (
    <ObjectFieldTemplate
      {...props}
      properties={props.properties.filter((field) => visible.has(field.name))}
    />
  );
}
