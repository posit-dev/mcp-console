// The Great Docs widget opens on Enter or Space. Expose its navigation links
// as a disclosure so Tab and Shift+Tab follow the browser's normal link order.
(() => {
  const widget = document.getElementById("repository-widget");
  const trigger = widget.querySelector(".repo-widget-trigger");
  if (!trigger) return; // The upstream script did not replace the fallback link.

  const links = widget.querySelector(".repo-dropdown");
  links.id = "repository-links";
  trigger.setAttribute("aria-controls", links.id);
  trigger.removeAttribute("aria-haspopup");
  links.removeAttribute("role");
  for (const link of links.querySelectorAll("a")) link.removeAttribute("role");

  links.addEventListener("keydown", (event) => {
    if (event.key === "Escape") trigger.focus();
  });
  widget.addEventListener("focusout", (event) => {
    if (!widget.contains(event.relatedTarget) &&
        trigger.getAttribute("aria-expanded") === "true") {
      trigger.click();
    }
  });
})();
