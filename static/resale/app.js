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
