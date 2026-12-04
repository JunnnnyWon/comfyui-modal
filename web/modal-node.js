import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";

const MODAL_PREFIX = "/comfymodal";

let _originalFetchApi = null;

function log(...args) {
  console.log("[comfyui-modal]", ...args);
}

function setJobMessage(message) {
  api.dispatchEvent(new CustomEvent("comfymodal.status", { detail: { message } }));
}

// The server rejects a prompt whose models are neither on this machine nor on
// Modal. When the workflow itself says where to get them, offer to download
// them straight to the Modal volume and queue the prompt again.
async function offerMissingModelDownload(resp, options) {
  if (resp.status !== 400) return resp;
  let data;
  try {
    data = await resp.clone().json();
  } catch {
    return resp;
  }
  const items = data?.modal_missing_models;
  if (!Array.isArray(items) || items.length === 0) return resp;

  const list = items.map((i) => `  ${i.save_path}/${i.filename}`).join("\n");
  const ok = window.confirm(
    `This workflow needs ${items.length} model(s) that are not on Modal yet:\n\n${list}\n\n` +
      "Download them to your Modal volume and run the workflow?",
  );
  if (!ok) return resp;

  setJobMessage(`Downloading ${items.length} model(s) to Modal...`);
  try {
    const dl = await _originalFetchApi(`${MODAL_PREFIX}/models/batch-install`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ items }),
    });
    const result = await dl.json().catch(() => ({}));
    if (!dl.ok || result.status !== "ok") {
      window.alert(`Model download failed: ${result.message || dl.status}`);
      return resp;
    }
  } catch (e) {
    window.alert(`Model download failed: ${e.message}`);
    return resp;
  } finally {
    setJobMessage("");
  }
  log("Missing models downloaded; queueing the prompt again");
  return _originalFetchApi(`${MODAL_PREFIX}/prompt`, options);
}

app.registerExtension({
  name: "comfyui.modal",

  async setup() {
    log("Extension loaded. Patching fetchApi...");

    _originalFetchApi = api.fetchApi.bind(api);
    api.fetchApi = async function (route, options = {}) {
      const isPromptPost =
        options.method === "POST" &&
        (route === "/prompt" || route === "prompt");

      if (isPromptPost) {
        const enabled = window._comfyModalEnabled !== false;
        if (!enabled) {
          return _originalFetchApi(route, options);
        }
        log("Intercepted /prompt POST -> routing to Modal GPU");
        const resp = await _originalFetchApi(`${MODAL_PREFIX}/prompt`, options);
        return offerMissingModelDownload(resp, options);
      }

      if (
        options.method === "POST" &&
        (route === "/model/install" || route === "model/install")
      ) {
        log("Intercepted model/install -> routing to Modal Volume download");
        return _originalFetchApi(`${MODAL_PREFIX}/model/install`, options);
      }

      return _originalFetchApi(route, options);
    };

    log("fetchApi patched. All /prompt POST requests -> Modal GPU.");
  },
});
