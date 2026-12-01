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
