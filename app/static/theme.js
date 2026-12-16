/* 主题切换：默认跟随系统偏好，手动选择存 localStorage。内联脚本已在首帧前设置，此处仅兜底。 */
(function () {
  if (!document.documentElement.dataset.theme) {
    try {
      var s = localStorage.getItem("theme");
      var p = window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
      var t = s === "dark" || s === "light" ? s : p;
      document.documentElement.dataset.theme = t;
    } catch (e) {}
  }
  window.__setTheme = function (t) {
    localStorage.setItem("theme", t);
    document.documentElement.dataset.theme = t;
  };
})();