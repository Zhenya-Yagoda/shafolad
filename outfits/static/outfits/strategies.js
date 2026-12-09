/* «Показати ще» для блоків стратегій: на телефоні - окремо для кожного блоку, на широкому екрані - одна кнопка
   для обох блоків (рядки 3-4 з'являються одночасно й лишаються вирівняними). Лише показ; відбір не змінюється. */
(function () {
  "use strict";
  var grid = document.querySelector("[data-strategy-grid]");
  if (!grid) return;
  grid.addEventListener("click", function (e) {
    var b = e.target.closest("[data-show-more]");
    if (!b) return;
    var which = b.dataset.showMore === "all" ? ["c", "p"] : [b.dataset.showMore];
    which.forEach(function (w) { grid.classList.add("is-open-" + w); });
    grid.querySelectorAll("[data-show-more]").forEach(function (btn) {
      var w = btn.dataset.showMore;
      var open = w === "all" ? grid.classList.contains("is-open-c") && grid.classList.contains("is-open-p")
                             : grid.classList.contains("is-open-" + w);
      if (open) { btn.hidden = true; btn.setAttribute("aria-expanded", "true"); }
    });
  });
})();
