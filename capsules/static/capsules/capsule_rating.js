/* Оцінка капсули: зірки 1-5 (підсвічування вибору й наведення), збереження без перезавантаження під результатом,
   підтвердження видалення в «Оцінених капсулах». Усе перевіряє сервер; оцінки не впливають на підбір.
   Після успішного збереження на сторінці капсули блок «Оцінка ШІ» замінюється актуальним фрагментом із сервера
   (доступ, власниця, ключ і наявність оцінки перевіряє лише сервер). Gemini при цьому не викликається. */
(function () {
  "use strict";
  // Підсвічує зірки до upto (наведення) або до вибраного значення.
  function paint(scale, upto) {
    var checked = scale.querySelector("input:checked");
    var value = upto != null ? upto : (checked ? Number(checked.value || 0) : 0);
    scale.querySelectorAll(".sl-crate-star").forEach(function (label, k) { label.classList.toggle("is-on", k < value); });
  }
  document.querySelectorAll("[data-crate-scale]").forEach(function (scale) {
    paint(scale);
    scale.addEventListener("change", function () { paint(scale); });
    scale.querySelectorAll(".sl-crate-star").forEach(function (label, k) {
      label.addEventListener("mouseenter", function () { paint(scale, k + 1); });
    });
    scale.addEventListener("mouseleave", function () { paint(scale); });
  });

  document.addEventListener("submit", function (e) {
    var del = e.target.closest("form[data-crate-confirm]");
    if (del && !window.confirm(del.dataset.crateConfirm)) e.preventDefault();
  });

  // Блок «Оцінка ШІ» з адресою фрагмента від сервера; якщо блоку немає, нічого не робить.
  function refreshAiBlock() {
    var box = document.querySelector("[data-capsule-ai-eval][data-fragment-url]");
    if (!box) return Promise.resolve(false);
    return fetch(box.dataset.fragmentUrl, {credentials: "same-origin", cache: "no-store",
                                           headers: {"X-Requested-With": "fetch"}})
      .then(function (r) { if (!r.ok) throw new Error("HTTP " + r.status); return r.text(); })
      .then(function (html) {
        var tpl = document.createElement("template");
        tpl.innerHTML = html.trim();
        var fresh = tpl.content.querySelector("[data-capsule-ai-eval]");
        if (!fresh) throw new Error("fragment");
        box.replaceWith(fresh);
        return true;
      });
  }

  // Форми під результатом (data-crate-ajax) зберігаються без перезавантаження; форми в «Оцінених капсулах»
  // надсилаються звичайно.
  document.querySelectorAll("form[data-crate-ajax]").forEach(function (form) {
    var status = form.querySelector("[data-crate-status]");
    var button = form.querySelector('button[type="submit"]');
    function say(text, kind) { status.textContent = text; status.className = "small sl-crate-status" + (kind ? " is-" + kind : ""); }
    form.addEventListener("submit", function (e) {
      e.preventDefault();
      if (!form.querySelector('input[name="overall"]:checked')) { say("Поставте загальну оцінку від 1 до 5.", "error"); return; }
      button.disabled = true;
      say("Зберігаю…");
      fetch(form.action, {method: "POST", body: new FormData(form), credentials: "same-origin",
                          headers: {"X-Requested-With": "fetch"}})
        .then(function (r) { return r.json(); })
        .then(function (res) {
          if (!res.ok) { say(res.message || "Не вдалося зберегти оцінку.", "error"); return; }
          say("✓ " + res.message, "done");
          form.querySelector("[data-crate-submit-label]").textContent = "Оновити оцінку";
          // лише після успішного збереження; помилка оновлення блоку не скасовує збережену оцінку
          return refreshAiBlock().catch(function () {
            say("✓ " + res.message + " Блок «Оцінка ШІ» оновиться після перезавантаження сторінки.", "done");
          });
        })
        .catch(function () { say("Немає зв'язку із сервером. Спробуйте ще раз.", "error"); })
        .then(function () { button.disabled = false; });
    });
    form.addEventListener("change", function () { if (status.classList.contains("is-done")) say(""); });
  });
})();
