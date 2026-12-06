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

document.addEventListener("click", (event) => {
  const opener = event.target.closest("[data-dialog-open]");
  if (opener) document.getElementById(opener.dataset.dialogOpen)?.showModal();
  if (event.target.closest("[data-dialog-close]")) event.target.closest("dialog")?.close();
});

const marketplaceSelection = document.getElementById("preview-selection");
if (marketplaceSelection) {
  const submitButton = marketplaceSelection.elements.intent;
  const checkboxes = Array.from(marketplaceSelection.elements).filter((field) => field.name === "marketplace");

  function updateMarketplaceAction() {
    const modes = new Set(checkboxes.filter((checkbox) => checkbox.checked && !checkbox.disabled)
      .map((checkbox) => checkbox.dataset.marketplaceMode));
    submitButton.disabled = modes.size === 0;
    submitButton.value = modes.has("preview") ? "preview" : "publish";
    if (!modes.size) submitButton.textContent = "Select marketplaces";
    else if (modes.has("preview")) submitButton.textContent = "Preview selected";
    else if (modes.has("composer")) submitButton.textContent = modes.has("api") ? "Publish and prepare listings" : "Prepare browser listings";
    else if (modes.has("api") && modes.has("manual")) submitButton.textContent = "Publish and start manual posting";
    else if (modes.has("api")) submitButton.textContent = "Publish selected";
    else submitButton.textContent = "Start manual posting";
  }

  checkboxes.forEach((checkbox) => checkbox.addEventListener("change", updateMarketplaceAction));
  window.addEventListener("pageshow", updateMarketplaceAction);
  updateMarketplaceAction();
}

const pageDialog = document.querySelector("[data-page-dialog]");
if (pageDialog) {
  const notices = pageDialog.querySelector("[data-review-notices]");
  document.querySelectorAll("main > .notice[role=status]").forEach((notice) => notices.append(notice));
  pageDialog.close();
  pageDialog.showModal();
  pageDialog.addEventListener("cancel", (event) => {
    if (event.target !== pageDialog) return;
    event.preventDefault();
    location.assign(pageDialog.querySelector("[data-return-to-item]").href);
  });

  const reviewForms = Array.from(pageDialog.querySelectorAll("[data-refresh-preview]"));
  const publish = pageDialog.querySelector("[data-publish-review]");
  let refreshing = false;

  async function refreshPreviews(forms, prepare = false) {
    if (refreshing) return;
    refreshing = true;
    publish.disabled = true;
    reviewForms.forEach((form) => { form.querySelector("button").disabled = true; });
    let ready = false;
    for (const form of forms) {
      const row = form.closest("[data-review-row]");
      const status = row.querySelector("[data-review-status]");
      status.hidden = false;
      status.textContent = prepare ? "Preparing preview…" : "Refreshing preview…";
      try {
        const body = new FormData(form);
        body.set("background", "1");
        if (prepare) body.set("prepare", "1");
        const response = await fetch(form.action, { method: "POST", body });
        const result = await response.json().catch(() => null);
        if (!response.ok || !result) throw new Error(result?.message || "The preview could not be refreshed.");
        const screenshot = row.querySelector("[data-review-screenshot]");
        screenshot.hidden = !result.image;
        if (result.image) row.querySelectorAll("[data-review-image]").forEach((img) => { img.src = result.image; });
        status.textContent = result.message;
        status.hidden = !result.message;
        ready = result.ready;
      } catch (error) {
        status.textContent = error.message;
        ready = false;
      }
    }
    publish.disabled = !ready;
    reviewForms.forEach((form) => { form.querySelector("button").disabled = false; });
    refreshing = false;
  }

  reviewForms.forEach((form) => form.addEventListener("submit", (event) => {
    event.preventDefault();
    refreshPreviews([form]);
  }));
  const automatic = reviewForms.filter((form) => form.hasAttribute("data-prepare-listing"));
  if (automatic.length) {
    history.replaceState(history.state, "", location.pathname);
    refreshPreviews(automatic, true);
  }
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
  let frameRequest;
  let refreshPaused = false;
  const refreshUrl = browserControl.dataset.browserRefresh;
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

  function displayFrame(blob) {
    const previous = frameUrl;
    frameUrl = URL.createObjectURL(blob);
    image.src = frameUrl;
    if (previous) URL.revokeObjectURL(previous);
  }

  async function refreshFrame() {
    if (document.hidden || pending || frameRequest || refreshPaused) return;
    const controller = new AbortController();
    frameRequest = controller;
    try {
      const response = await fetch(refreshUrl, { signal: controller.signal, cache: "no-store" });
      if (controller.signal.aborted) return;
      if (response.redirected || response.status === 403 || response.status === 404) {
        refreshPaused = true;
        if (status.hidden) report("Reopen the viewer to resume the preview.");
      } else if (response.status === 409) {
        const result = await response.json();
        if (!controller.signal.aborted && result.code !== "viewer_unavailable") {
          refreshPaused = true;
          if (status.hidden) report(result.error);
        }
      } else if (response.ok && response.headers.get("Content-Type")?.startsWith("image/jpeg")) {
        const frame = await response.blob();
        if (!controller.signal.aborted) displayFrame(frame);
      }
    } catch {
      // Keep the current preview while a request is canceled or the connection recovers.
    } finally {
      frameRequest = undefined;
    }
  }

  async function send(action) {
    if (pending) return;
    pending = true;
    frameRequest?.abort();
    report(action.action === "pick" ? "Identifying the selected OfferUp field…" :
      action.action === "composerphotos" ? "Attaching approved photos…" : "");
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
      refreshPaused = false;
      if (action.action === "pick") {
        const result = await response.json();
        report(`Copy this label into the Sell Hub preparation form: ${result.label}`);
        return;
      }
      displayFrame(await response.blob());
      if (action.action === "composerphotos") report("Check the marketplace preview for upload progress and photo order.");
    } catch (error) {
      report(error.message);
    } finally {
      pending = false;
    }
  }

  if (refreshUrl) setInterval(refreshFrame, 1000);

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
  browserControl.querySelector("[data-viewer-home]")?.addEventListener("click", () => send({ action: "home" }));
  browserControl.querySelectorAll("[data-viewer-tab]").forEach((button) => {
    button.addEventListener("click", () => send({ action: "tab", name: button.dataset.viewerTab }));
  });
  browserControl.querySelectorAll("[data-viewer-scroll]").forEach((button) => {
    button.addEventListener("click", () => send({ action: "scroll", delta: Number(button.dataset.viewerScroll) }));
  });
  browserControl.querySelectorAll("[data-composer-fill]").forEach((button) => {
    button.addEventListener("click", () => send({ action: "composerfill", field: button.dataset.composerFill }));
  });
  browserControl.querySelector("[data-composer-photos]")?.addEventListener("click", () => {
    send({ action: "composerphotos" });
  });
}
