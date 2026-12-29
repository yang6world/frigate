import type { ObjectFieldTemplateProps } from "@rjsf/utils";
import { ObjectFieldTemplate } from "../../theme/templates/ObjectFieldTemplate";

export function CameraEventFields(props: ObjectFieldTemplateProps) {
  const {
    mode = "model",
    hybrid = "precision",
    source = "frigate",
    ptz,
    ptz_speed: speed,
    talk,
    sdk_local: local,
  } = props.formData ?? {};
  const visible = new Set(["mode", "source"]);
  const receiving = mode === "camera" || mode === "hybrid";
  if (mode === "hybrid") {
    visible.add("hybrid");
    if (hybrid === "precision") visible.add("inference_interval");
  }
  if (receiving) {
    visible.add("timeout");
    if (source === "yi_mqtt") {
      visible.add("topic_prefix");
      visible.add("max_on_seconds");
    }
    if (source === "onvif") visible.add("onvif_source");
    if (source !== "frigate") visible.add("bindings");
  }
  const sdk = source === "hcnetsdk";
  const supportsPtz = sdk || source === "hikvision" || source === "onvif";
  // Keep active options editable when switching away from their provider.
  if (sdk || talk) visible.add("talk");
  if (sdk || local) visible.add("sdk_local");
  if (ptz || supportsPtz) visible.add("ptz");
  if ((ptz && (sdk || source === "hikvision")) || (!sdk && speed === 0))
    visible.add("ptz_speed");
  if (ptz && (sdk || source === "hikvision")) {
    visible.add("ptz_zoom");
    visible.add("ptz_focus");
  }
  if ((ptz && mode === "model") || props.formData?.autotracking?.enabled)
    visible.add("autotracking");
  if (supportsPtz && (ptz || (sdk && talk) || receiving)) {
    ["host", "port", "password"].forEach((key) => visible.add(key));
    if (!sdk || !local) visible.add("user");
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
