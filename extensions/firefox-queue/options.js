const DEFAULT_BASE = "http://127.0.0.1:43125";
const base = document.getElementById("base");
const msg = document.getElementById("msg");

browser.storage.local.get({ panelBase: DEFAULT_BASE }).then((v) => {
  base.value = v.panelBase || DEFAULT_BASE;
});

document.getElementById("f").addEventListener("submit", (e) => {
  e.preventDefault();
  const value = base.value.trim().replace(/\/+$/, "") || DEFAULT_BASE;
  browser.storage.local.set({ panelBase: value }).then(() => {
    msg.textContent = "Сохранено";
  });
});
