// Live counts, the same way the form counts: words, or characters with a line break as two.
document.querySelectorAll(".counter").forEach((counter) => {
  const box = document.getElementById(counter.dataset.for);
  if (!box) return;
  const limit = Number(box.dataset.limit) || 0;
  const kind = box.dataset.kind || "words";
  const update = () => {
    const n = kind === "words" ? (box.value.match(/\S+/g) || []).length
      : box.value.replace(/\r?\n/g, "\r\n").length;
    counter.textContent = limit ? `${n} of ${limit} ${kind}` : `${n} ${kind}`;
    counter.classList.toggle("over", limit > 0 && n > limit);
  };
  box.addEventListener("input", update);
  update();
});

// Unsaved edits: warn before leaving, and don't approve text that isn't saved.
const edit = document.getElementById("edit");
if (edit) {
  let changed = false;
  const approve = document.querySelectorAll("#approve button");
  edit.addEventListener("input", () => {
    changed = true;
    approve.forEach((button) => { button.disabled = true; button.textContent = "Save your changes first"; });
  });
  document.addEventListener("submit", (event) => { if (event.target === edit) changed = false; });
  window.addEventListener("beforeunload", (event) => { if (changed) event.preventDefault(); });
}
