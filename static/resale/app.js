document.addEventListener("alpine:init", () => {
  Alpine.data("upload", () => ({
    fileCount: "",
    countPhotos(event) {
      const count = event.target.files.length;
      this.fileCount = count === 1 ? "1 photo selected" : count > 0 ? count + " photos selected" : "";
    }
  }));
});

document.addEventListener("click", async (event) => {
  const button = event.target.closest("button[data-copy]");
  if (!button) return;
  const element = document.getElementById(button.dataset.copy);
  if (!element) return;
  try {
    await navigator.clipboard.writeText(element.textContent);
    button.textContent = "Copied";
  } catch {
    const range = document.createRange();
    range.selectNodeContents(element);
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
    button.textContent = "Selected for copying";
  }
});

const ebayForm = document.querySelector("[data-ebay-settings]");
if (ebayForm) {
  const keysets = JSON.parse(document.getElementById("ebay-keysets").textContent);
  const { environment, credentials_environment, client_id, client_secret, runame } = ebayForm.elements;
  const savedStatus = ebayForm.querySelector("[data-ebay-saved]");
  const connectForm = document.querySelector("[data-ebay-connect]");

  environment.addEventListener("change", () => {
    const keyset = keysets[environment.value];
    client_id.value = keyset.client_id;
    client_secret.value = "";
    runame.value = keyset.runame;
    credentials_environment.value = environment.value;
    savedStatus.hidden = !keyset.saved;
    if (connectForm) connectForm.hidden = environment.value !== ebayForm.dataset.activeEnvironment;
  });
}

const openaiForm = document.querySelector("[data-openai-verify-url]");
if (openaiForm) {
  const { api_key: key, model, verification, csrfmiddlewaretoken } = openaiForm.elements;
  const fields = openaiForm.querySelector("fieldset");
  const button = openaiForm.querySelector("[data-verify-key]");
  const status = openaiForm.querySelector("[data-verification-status]");
  const currentModel = model.value;
  const hasKey = openaiForm.dataset.hasKey === "true";
  let pending;

  function showStatus(message) {
    status.hidden = !message;
    status.textContent = message;
  }

  function resetVerification() {
    verification.value = "";
    fields.disabled = true;
    model.replaceChildren(new Option(currentModel, currentModel));
  }

  function updateButton() {
    button.disabled = Boolean(pending) || (!hasKey && !key.value.trim());
  }

  key.addEventListener("input", () => {
    pending?.abort();
    pending = undefined;
    resetVerification();
    updateButton();
    showStatus("");
  });
  button.addEventListener("click", async () => {
    resetVerification();
    const controller = new AbortController();
    pending = controller;
    updateButton();
    showStatus("Verifying key…");
    try {
      const response = await fetch(openaiForm.dataset.openaiVerifyUrl, {
        method: "POST",
        body: new URLSearchParams({ api_key: key.value, csrfmiddlewaretoken: csrfmiddlewaretoken.value }),
        signal: controller.signal,
      });
      const result = await response.json();
      if (controller.signal.aborted) return;
      if (!response.ok) {
        showStatus(result.error || "Key verification failed. Try again.");
        return;
      }
      model.replaceChildren(
        new Option("Select a model", ""),
        ...result.models.map((id) => new Option(id, id)),
      );
      model.value = result.models.includes(currentModel) ? currentModel : "";
      verification.value = result.verification;
      fields.disabled = false;
      showStatus("API key verified.");
    } catch {
      if (!controller.signal.aborted) showStatus("Could not verify the key. Try again.");
    } finally {
      if (!controller.signal.aborted) {
        pending = undefined;
        updateButton();
      }
    }
  });
  resetVerification();
  updateButton();
}
const browserControl = document.querySelector("[data-browser-control]");
if (browserControl) {
  const image = browserControl.querySelector("[data-browser-image]");
  const textForm = browserControl.querySelector("[data-browser-text]");
  const status = browserControl.querySelector("[data-browser-status]");
  const csrf = textForm.elements.csrfmiddlewaretoken.value;
  let pending = false;
  let frameUrl;
  const picker = browserControl.querySelector("[data-viewer-pick]");
  const verification = document.querySelector("[data-viewer-verification]");
  const preview = browserControl.querySelector("[data-viewer-preview]");
  const fullSize = browserControl.querySelector("[data-viewer-full-size]");

  function report(message) {
    status.textContent = message;
    status.hidden = !message;
  }

  function setPicking(enabled) {
    picker.setAttribute("aria-pressed", String(enabled));
    preview.toggleAttribute("data-picking", enabled);
  }

  async function send(action) {
    if (pending) return;
    pending = true;
    report(action.action === "pick" ? "Identifying the selected OfferUp field…" : "");
    try {
      const response = await fetch(browserControl.dataset.browserControl, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRFToken": csrf },
        body: JSON.stringify(action),
      });
      if (!response.ok) {
        const result = await response.json();
        if (picker && result.code === "viewer_verification_required") {
          setPicking(false);
          picker.disabled = true;
          verification.textContent = "Verify this browser session to enable the picker.";
          verification.classList.remove("success");
        }
        throw new Error(result.error || "The browser control failed.");
      }
      if (action.action === "pick") {
        const result = await response.json();
        report(`Copy this label into the Sell Hub preparation form: ${result.label}`);
        return;
      }
      const previous = frameUrl;
      frameUrl = URL.createObjectURL(await response.blob());
      image.src = frameUrl;
      if (previous) URL.revokeObjectURL(previous);
    } catch (error) {
      report(error.message);
    } finally {
      pending = false;
    }
  }

  image.addEventListener("click", (event) => {
    if (pending || !image.naturalWidth || !image.naturalHeight) return;
    const box = image.getBoundingClientRect();
    const pick = picker?.getAttribute("aria-pressed") === "true";
    if (pick) setPicking(false);
    send({ action: pick ? "pick" : "click",
      x: Math.floor((event.clientX - box.left) * image.naturalWidth / box.width),
      y: Math.floor((event.clientY - box.top) * image.naturalHeight / box.height) });
  });
  image.addEventListener("keydown", (event) => {
    if (["Enter", "Escape", "Backspace", "Delete", "ArrowUp", "ArrowDown", "ArrowLeft",
         "ArrowRight", "Home", "End"].includes(event.key)) {
      event.preventDefault();
      send({ action: "key", key: event.key });
    }
  });
  textForm.addEventListener("submit", (event) => {
    event.preventDefault();
    if (pending) return;
    const input = textForm.querySelector("[data-viewer-input]");
    const text = input.value;
    input.value = "";
    send({ action: "text", text });
  });
  picker?.addEventListener("click", () => {
    if (pending) return;
    const enabled = picker.getAttribute("aria-pressed") !== "true";
    setPicking(enabled);
    report(enabled ? "Click a field or its label in the OfferUp posting form below." : "");
  });
  fullSize?.addEventListener("click", () => {
    const enabled = preview.toggleAttribute("data-full-size");
    fullSize.setAttribute("aria-pressed", String(enabled));
  });
  browserControl.querySelector("[data-viewer-back]").addEventListener("click", () => send({ action: "back" }));
  browserControl.querySelectorAll("[data-viewer-tab]").forEach((button) => {
    button.addEventListener("click", () => send({ action: "tab", name: button.dataset.viewerTab }));
  });
  browserControl.querySelectorAll("[data-viewer-scroll]").forEach((button) => {
    button.addEventListener("click", () => send({ action: "scroll", delta: Number(button.dataset.viewerScroll) }));
  });
}
