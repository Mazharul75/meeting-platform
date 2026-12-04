// "Print or save as PDF" buttons (CSP forbids inline onclick handlers).
document.addEventListener("click", (event) => {
  const button = event.target instanceof Element ? event.target.closest("[data-print]") : null;
  if (button) window.print();
});
