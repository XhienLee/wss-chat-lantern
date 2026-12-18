"use strict";
// Runs before first paint so the page never flashes the wrong theme.
(() => {
  const root = document.documentElement;
  const system = matchMedia("(prefers-color-scheme: light)");
  const saved = () => { try { return localStorage.getItem("lantern.theme"); } catch { return null; } };
  const apply = () => {
    root.dataset.theme = saved() || (system.matches ? "light" : "dark");
    const bar = document.querySelector('meta[name="theme-color"]');
    if (bar) bar.content = root.dataset.theme === "light" ? "#EEF5F5" : "#0C2431";
  };
  apply();
  system.addEventListener("change", apply);
  document.addEventListener("DOMContentLoaded", apply);
  window.lanternTheme = {
    toggle() {
      try { localStorage.setItem("lantern.theme", root.dataset.theme === "dark" ? "light" : "dark"); } catch { /* the choice just will not persist */ }
      apply();
    },
  };
})();
