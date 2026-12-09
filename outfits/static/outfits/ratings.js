/* Оцінювання образів: вікно зі шкалами 1-5 зірок, збереження й видалення без перезавантаження сторінки.
   Сервер перевіряє підписані дані картки (data-token кнопки) і власника; поточні бали картки зберігаються
   в її data-атрибутах. На підбір оцінки впливають лише на сервері, через зворотний зв'язок. */
(function () {
  "use strict";
  document.addEventListener("submit", function (e) {          // підтвердження видалення на сторінці оцінок
    var f = e.target.closest("form[data-confirm]");
    if (f && !window.confirm(f.dataset.confirm)) e.preventDefault();
  });
  var dialog = document.getElementById("rating-dialog");
  if (!dialog || typeof dialog.showModal !== "function") return;
  var form = dialog.querySelector("[data-rating-form]");
  var status = dialog.querySelector("[data-rating-status]");
  var delBtn = dialog.querySelector("[data-rating-delete]");
  var NAMES = ["overall", "weather_fit", "occasion_fit", "look"];
  var current = null;                                  // кнопка картки, з якої відкрито вікно
  var aiSection = dialog.querySelector("[data-ai-eval]");   // оцінка ШІ (лише коли модуль увімкнено)
  function notify(type) {                              // для evaluation.js: вікно відкрито / оцінку збережено
    dialog.dispatchEvent(new CustomEvent(type, {detail: {button: current, token: form.elements.token.value}}));
  }

  function say(text, kind) { status.className = "sl-analyze-status mt-2" + (kind ? " is-" + kind : ""); status.textContent = text || ""; }
  function paint(name) {
    var checked = form.querySelector('input[name="' + name + '"]:checked');
    var value = checked ? Number(checked.value || 0) : 0;
    form.querySelectorAll('[data-stars="' + name + '"] .sl-star').forEach(function (label, k) {
      label.classList.toggle("is-on", k < value);
    });
  }
  function setValue(name, value) {
    var input = form.querySelector('input[name="' + name + '"][value="' + (value || "") + '"]');
    if (input) { input.checked = true; } else {
      form.querySelectorAll('input[name="' + name + '"]').forEach(function (i) { i.checked = false; });
    }
    paint(name);
  }
  function stars(n) { var s = ""; for (var k = 1; k <= 5; k++) s += k <= n ? "★" : "☆"; return s; }
  function updateCard(btn, data) {
    NAMES.forEach(function (n) { btn.dataset[n] = data && data[n] != null ? data[n] : ""; });
    btn.dataset.ratingId = data ? data.id : "";
    btn.querySelector("[data-rate-label]").textContent = data ? "Змінити оцінку" : "Оцінити образ";
    var badge = document.getElementById(btn.getAttribute("aria-describedby"));
    if (!badge) return;
    badge.textContent = "";
    if (data) {
      badge.append("Ваша оцінка: ");
      var v = document.createElement("span"); v.setAttribute("aria-hidden", "true"); v.textContent = stars(data.overall);
      var h = document.createElement("span"); h.className = "visually-hidden"; h.textContent = data.overall + " з 5";
      badge.append(v, h);
    }
  }

  document.addEventListener("click", function (e) {
    var btn = e.target.closest("[data-rate-open]");
    if (!btn) return;
    current = btn;
    form.elements.token.value = btn.dataset.token;
    NAMES.forEach(function (n) { setValue(n, btn.dataset[n]); });
    var hasTemp = btn.dataset.hasTemp === "1";
    dialog.querySelector("[data-weather-criterion]").hidden = !hasTemp;
    if (!hasTemp) setValue("weather_fit", "");
    dialog.querySelector("[data-rating-more]").open = !!(btn.dataset.weather_fit || btn.dataset.occasion_fit || btn.dataset.look);
    delBtn.hidden = !btn.dataset.ratingId;
    say("");
    dialog.showModal();
    notify("rating:open");
  });
  form.addEventListener("change", function (e) { if (NAMES.indexOf(e.target.name) >= 0) paint(e.target.name); });
  dialog.querySelector("[data-rating-cancel]").addEventListener("click", function () { dialog.close(); });

  function post(url, body) {
    return fetch(url, {method: "POST", body: body, credentials: "same-origin",
                       headers: {"X-Requested-With": "fetch", "X-CSRFToken": form.elements.csrfmiddlewaretoken.value}})
      .then(function (r) { return r.json(); });
  }
  form.addEventListener("submit", function (e) {
    e.preventDefault();
    if (!form.querySelector('input[name="overall"]:checked')) { say("Поставте загальну оцінку від 1 до 5 зірок.", "error"); return; }
    say("Зберігаємо…", "busy");
    post(dialog.dataset.saveUrl, new FormData(form)).then(function (res) {
      if (!res.ok) { say(res.message, "error"); return; }
      updateCard(current, res);
      if (!aiSection) { dialog.close(); return; }
      delBtn.hidden = false;                           // вікно лишається: далі можна попросити оцінку ШІ
      say("Оцінку збережено.", "ok");
      notify("rating:saved");
    }).catch(function () { say("Не вдалося зберегти оцінку. Спробуйте ще раз.", "error"); });
  });
  delBtn.addEventListener("click", function () {
    if (!current || !current.dataset.ratingId || !window.confirm("Видалити оцінку цього образу?")) return;
    var body = new FormData(); body.append("csrfmiddlewaretoken", form.elements.csrfmiddlewaretoken.value);
    post(dialog.dataset.deleteUrl.replace("/0/", "/" + current.dataset.ratingId + "/"), body).then(function (res) {
      if (!res.ok) { say("Не вдалося видалити оцінку.", "error"); return; }
      updateCard(current, null);
      dialog.close();
    }).catch(function () { say("Не вдалося видалити оцінку.", "error"); });
  });
})();
